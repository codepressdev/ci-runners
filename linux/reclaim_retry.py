"""The automatic re-run of a job lost to a spot reclaim: config.json `retry` (ci_runtime_config.retry).

A capacity provider plugin that reports spot interruptions (the EC2 spot provider's /host/interrupt) hands each
notice to the scheduler (providers.Context.interrupted), which keeps it here: run id, run attempt, job id, job name
and when. Then:

1. The run of an interrupted job is read every `check_s` (GET …/actions/runs/{run_id}) until it completes; a job
   that completes failed or cancelled with a notice on record has its run read at once.
2. Once that attempt of the run has completed, its jobs are read (GET …/runs/{run_id}/attempts/{attempt}/jobs).
   Only a failed job (failure, cancelled, timed_out) with a notice on record is re-run, and only while its
   (run, job name) has had fewer than `max_per_job` re-runs. When every failed job of the attempt is such a job,
   the run's failed jobs are re-run together (POST …/runs/{run_id}/rerun-failed-jobs); otherwise each of them is
   re-run on its own (POST …/actions/jobs/{job_id}/rerun): the scheduler never asks GitHub to re-run a job
   without a notice. GitHub itself re-runs the dependents of every job it re-runs (both calls do), whatever their
   own conclusion; that is GitHub's rule, and those dependents' re-runs are not counted against `max_per_job`.
   A controller that lost its state (a replacement controller has no state.json) does not know the re-runs the
   previous one asked for, so for a job of attempt 2 or later with no re-run on record the run's history on GitHub
   stands in: each earlier attempt that a bot started (`triggering_actor.type` "Bot", as this App's re-runs are, or
   no actor given) while that job had failed in the attempt before it counts as one re-run, and is counted into the
   record of the re-run that follows. A person's re-run never counts.
   Each attempt of a run is decided once. A run someone already re-ran (its attempt moved on) is left alone, and
   a run that no longer exists (404) is dropped. A run still incomplete FORGET_S after its notice is not re-run.
   The re-run is recorded before its POST is sent, so the re-run job is marked even when GitHub's webhook for it
   arrives before the POST's answer. A definite refusal (4xx) undoes the record. An answer that never arrived (no
   status, or a 5xx) keeps it: GitHub may apply the call later, and a kept record can only hold back a re-run, never
   allow one past `max_per_job`. The run is read again to say which it was (`taken` in the log).
3. The re-run job (the next attempt, same job name) is marked `job.retry` when the scheduler sees it, so the EC2
   provider's market_for launches it on-demand, and `job.reclaim_retry` names the call, which the scheduler writes
   into that job's timeline row.

The re-run calls need the GitHub App's Actions permission at read and write (docs/github-app.md); `doctor` checks
it while retry is on. Everything here runs on the scheduler's event loop; GitHub calls go through its `blocking`.
State survives a restart through state.json (dump/load). Stdlib only.
"""

import collections

FAILED = frozenset({"failure", "cancelled", "timed_out"})  # conclusions that make a job worth re-running
FORGET_S = 2 * 86400  # a notice or a watched run older than this is dropped
# A decision and a re-run count are kept as long as GitHub lets the run be re-run (30 days), so `max_per_job` holds.
RERUN_FORGET_S = 31 * 86400
COUNTERS = ("interrupts", "interrupts_unbound", "runs_checked", "reruns", "rerun_calls", "rerun_failed",
            "limit_reached", "not_failed", "superseded", "read_failed", "retry_jobs")


class ReclaimRetry:
    def __init__(self, settings, client, blocking, spawn, clock, log, changed=lambda: None):
        """`client()`: the primary repository's GitHub client (request, pages, repo). `blocking(fn, *args)` runs a
        call off the loop, `spawn(coro)` starts a task, `changed()` says the state to save has changed."""
        self.max_per_job = settings["max_per_job"]
        self.check_s = settings["check_s"]
        self.client, self.blocking, self.spawn = client, blocking, spawn
        self.clock, self.log, self.changed = clock, log, changed
        self.interrupts = {}  # job id -> {"job_id", "run_id", "run_attempt", "job_name", "at"}
        self.waiting = {}  # (run id, attempt) -> {"due", "since"}: runs read until they complete
        self.decided = {}  # (run id, attempt) -> when it was decided (once per attempt)
        self.reruns = {}  # (run id, job name) -> {"count", "attempt", "job_id", "call", "at"}: the last re-run asked
        self.checking = set()
        self.counters = collections.Counter()

    # --------------------------------------------------------------- inputs

    def record(self, notice):
        """A spot notice from the provider (its `interrupts` record). One without a run or a job id is counted
        and dropped: nothing can be re-run for it."""
        job_id, run_id = notice.get("job_id"), notice.get("run_id")
        attempt = notice.get("run_attempt") or 1
        if type(job_id) is not int or type(run_id) is not int or type(attempt) is not int:
            self.counters["interrupts_unbound"] += 1
            self.log("reclaim_interrupt_unbound", job=job_id, run=run_id, instance=notice.get("instance"))
            return
        now = self.clock()
        self.interrupts[job_id] = {"job_id": job_id, "run_id": run_id, "run_attempt": attempt,
                                   "job_name": notice.get("job_name"), "at": notice.get("at") or now}
        self.counters["interrupts"] += 1
        if (run_id, attempt) not in self.decided:
            self.waiting.setdefault((run_id, attempt), {"due": now + self.check_s, "since": now})
        self.log("reclaim_interrupt", job=job_id, run=run_id, attempt=attempt, name=notice.get("job_name"))
        self.changed()

    def observe(self, job):
        """Every job the scheduler observes: mark the re-run of a reclaimed job, and read the run of an
        interrupted job at once when it completes failed."""
        rerun = self.reruns.get((job.run_id, job.name))
        if (rerun is not None and job.run_attempt == rerun["attempt"] + 1 and job.id != rerun["job_id"]
                and not getattr(job, "retry", False)):
            job.retry = True
            job.reclaim_retry = {"rerun_of_job": rerun["job_id"], "rerun_of_attempt": rerun["attempt"],
                                 "call": rerun["call"], "at": rerun["at"]}
            self.counters["retry_jobs"] += 1
            self.log("reclaim_retry_job", job=job.id, run=job.run_id, attempt=job.run_attempt, of=rerun["job_id"])
        notice = self.interrupts.get(job.id)
        if notice is not None and job.status == "completed" and job.conclusion in FAILED:
            key = (notice["run_id"], notice["run_attempt"])
            if key not in self.decided:
                entry = self.waiting.setdefault(key, {"due": 0.0, "since": self.clock()})
                entry["due"] = min(entry["due"], self.clock())

    def tick(self, now):
        """Every planning pass: read the runs that are due, and forget what is too old to matter."""
        for key, entry in list(self.waiting.items()):
            if now - entry["since"] >= FORGET_S:
                del self.waiting[key]
            elif entry["due"] <= now and key not in self.checking:
                self.checking.add(key)
                self.spawn(self.check(*key))
        for table, at, horizon in ((self.interrupts, lambda v: v["at"], FORGET_S),
                                   (self.decided, lambda v: v, RERUN_FORGET_S),
                                   (self.reruns, lambda v: v["at"], RERUN_FORGET_S)):
            for key in [key for key, value in table.items() if at(value) < now - horizon]:
                del table[key]

    # ---------------------------------------------------------------- decide

    async def check(self, run_id, attempt):
        key = (run_id, attempt)
        try:
            await self.decide(run_id, attempt)
        except Exception as error:  # noqa: BLE001 - a read that fails is tried again after check_s
            if getattr(error, "status", None) == 404 and key in self.waiting:
                self.log("reclaim_retry_skipped", run=run_id, attempt=attempt, reason="run_not_found")
                self.settle(key)
                return
            self.counters["read_failed"] += 1
            self.log("reclaim_run_read_failed", run=run_id, attempt=attempt,
                     status=getattr(error, "status", None), error=f"{type(error).__name__}: {str(error)[:200]}")
            if key in self.waiting:
                self.waiting[key]["due"] = self.clock() + self.check_s
        finally:
            self.checking.discard(key)

    async def decide(self, run_id, attempt):
        client = self.client()
        key = (run_id, attempt)
        if key not in self.waiting:
            return  # forgotten, or decided, since it was due
        run = await self.blocking(client.request, "GET", f"/repos/{client.repo}/actions/runs/{run_id}")
        self.counters["runs_checked"] += 1
        if not run:
            self.settle(key)
            return
        if (run.get("run_attempt") or 1) != attempt:
            self.counters["superseded"] += 1
            self.log("reclaim_retry_skipped", run=run_id, attempt=attempt, reason="superseded",
                     current_attempt=run.get("run_attempt"))
            self.settle(key)
            return
        if run.get("status") != "completed":
            if key in self.waiting:
                self.waiting[key]["due"] = self.clock() + self.check_s
            return
        jobs = await self.blocking(client.pages, f"/repos/{client.repo}/actions/runs/{run_id}/attempts/{attempt}/jobs",
                                   "jobs")
        failed = [job for job in jobs if job.get("conclusion") in FAILED]
        lost = [job for job in failed if job.get("id") in self.interrupts]
        # Before the attempt is settled: a read that fails here is tried again after check_s.
        history = await self.history(client, run_id, attempt, {job.get("name") for job in lost})
        self.settle(key)
        if not lost:
            self.counters["not_failed"] += 1
            self.log("reclaim_retry_skipped", run=run_id, attempt=attempt, reason="no_interrupted_job_failed",
                     failed=[job.get("id") for job in failed])
            return
        taken = collections.Counter()  # re-runs this decision adds per (run, name): two jobs may share a name
        eligible = []
        for job in lost:
            name = job.get("name")
            if self.count(run_id, name) + history[name] + taken[name] < self.max_per_job:
                eligible.append(job)
                taken[name] += 1
        if len(eligible) < len(lost):
            self.counters["limit_reached"] += len(lost) - len(eligible)
            self.log("reclaim_retry_skipped", run=run_id, attempt=attempt, reason="max_per_job",
                     jobs=[job.get("id") for job in lost if job not in eligible], max_per_job=self.max_per_job,
                     **({"github_history": dict(history)} if history else {}))
        if not eligible:
            return
        if len(eligible) == len(failed):  # every failed job of the attempt was lost to a reclaim
            path = f"/repos/{client.repo}/actions/runs/{run_id}/rerun-failed-jobs"
            await self.request_rerun(client, path, run_id, attempt, attempt, eligible, "rerun-failed-jobs", history)
            return
        before = attempt  # the run's attempt before each call: each accepted call starts the next one
        for job in eligible:  # a job without a notice is never asked for
            path = f"/repos/{client.repo}/actions/jobs/{job['id']}/rerun"
            if await self.request_rerun(client, path, run_id, attempt, before, [job], "rerun-job", history):
                before += 1

    async def history(self, client, run_id, attempt, names):
        """(job name -> re-runs a bot started for it, by the run's attempts on GitHub) for the names of `names` with
        no re-run on record here: what a controller that lost its state cannot otherwise know."""
        names = {name for name in names if (run_id, name) not in self.reruns}
        counts = collections.Counter()
        if not names or attempt < 2:
            return counts
        base = f"/repos/{client.repo}/actions/runs/{run_id}/attempts"
        for later in range(2, attempt + 1):
            run = await self.blocking(client.request, "GET", f"{base}/{later}") or {}
            actor = (run.get("triggering_actor") or {}).get("type")
            if actor is not None and actor != "Bot":
                continue  # a person's re-run is not ours; one GitHub does not attribute may be, and counts
            before = await self.blocking(client.pages, f"{base}/{later - 1}/jobs", "jobs")
            for name in names:
                if any(job.get("name") == name and job.get("conclusion") in FAILED for job in before):
                    counts[name] += 1
        if counts:
            self.log("reclaim_retry_history", run=run_id, attempt=attempt, reruns=dict(counts))
        return counts

    def settle(self, key):
        self.waiting.pop(key, None)
        self.decided[key] = self.clock()
        self.changed()

    def count(self, run_id, name):
        rerun = self.reruns.get((run_id, name))
        return 0 if rerun is None else rerun["count"]

    async def request_rerun(self, client, path, run_id, attempt, before, jobs, call, history=None):
        """POST one re-run call for `jobs` (of `attempt`, failed), recorded first; whether GitHub took it. `history`:
        re-runs of a name found on GitHub only (history()), counted into its record so that later decisions, which
        read the record and not the history, still hold `max_per_job`."""
        keys = [(run_id, job.get("name")) for job in jobs]
        previous = {key: self.reruns.get(key) for key in keys}
        now = self.clock()
        counts = {}
        for job, key in zip(jobs, keys):
            counts[key] = counts.get(key, self.count(*key) + (history or {}).get(key[1], 0)) + 1
            self.reruns[key] = {"count": counts[key], "attempt": attempt, "job_id": job["id"],
                                "call": call, "at": now}
        self.changed()
        try:
            await self.blocking(client.request, "POST", path)
        except Exception as error:  # noqa: BLE001 - a refused re-run is logged and counted, never repeated
            status = getattr(error, "status", None)
            taken = False  # a definite refusal (4xx): GitHub did not take it
            if status is None or status >= 500:  # the answer never arrived: GitHub may take it, even later
                taken = None
                try:
                    run = await self.blocking(client.request, "GET", f"/repos/{client.repo}/actions/runs/{run_id}")
                    taken = True if ((run or {}).get("run_attempt") or 1) > before else None
                except Exception:  # noqa: BLE001 - still unknown: the record stays
                    pass
            self.log("reclaim_rerun_failed", run=run_id, attempt=attempt, jobs=[job.get("id") for job in jobs],
                     path=path, status=status, error=f"{type(error).__name__}: {str(error)[:200]}",
                     taken={True: "yes", False: "no", None: "unknown, kept"}[taken],
                     **({"fix": "give the GitHub App Actions: Read and write (docs/github-app.md)"}
                        if status == 403 else {}))
            if taken:
                self.accepted(run_id, attempt, jobs, call)
                return True
            self.counters["rerun_failed"] += 1
            if taken is False:
                for key, value in previous.items():
                    if value is None:
                        self.reruns.pop(key, None)
                    else:
                        self.reruns[key] = value
                self.changed()
            return False
        self.accepted(run_id, attempt, jobs, call)
        return True

    def accepted(self, run_id, attempt, jobs, call):
        self.counters["rerun_calls"] += 1
        self.counters["reruns"] += len(jobs)
        self.log("reclaim_rerun", run=run_id, attempt=attempt, call=call, jobs=[job["id"] for job in jobs],
                 names=[job.get("name") for job in jobs])

    # ---------------------------------------------------------------- views

    def view(self):
        """/status.json's `retry`."""
        return {"enabled": True, "max_per_job": self.max_per_job, "interrupts_recorded": len(self.interrupts),
                "runs_waiting": len(self.waiting), "runs_decided": len(self.decided),
                "reruns_remembered": len(self.reruns), **{name: self.counters[name] for name in COUNTERS}}

    def dump(self):
        """What state.json keeps, so a restart between a notice and its run's end still re-runs the job."""
        return {"interrupts": list(self.interrupts.values()),
                "waiting": [[run, attempt, entry["since"]] for (run, attempt), entry in self.waiting.items()],
                "decided": [[run, attempt, at] for (run, attempt), at in self.decided.items()],
                "reruns": [{"run_id": run, "job_name": name, **value} for (run, name), value in self.reruns.items()],
                "counters": {name: self.counters[name] for name in COUNTERS if self.counters[name]}}

    def load(self, saved):
        """The state dump() wrote; anything malformed is skipped. Watched runs are read at the next tick."""
        if not isinstance(saved, dict):
            return
        try:
            for notice in saved.get("interrupts") or ():
                self.interrupts[int(notice["job_id"])] = {
                    "job_id": int(notice["job_id"]), "run_id": int(notice["run_id"]),
                    "run_attempt": int(notice["run_attempt"]), "job_name": notice.get("job_name"),
                    "at": float(notice["at"])}
            for run, attempt, since in saved.get("waiting") or ():
                self.waiting[int(run), int(attempt)] = {"due": 0.0, "since": float(since)}
            for run, attempt, at in saved.get("decided") or ():
                self.decided[int(run), int(attempt)] = float(at)
            for item in saved.get("reruns") or ():
                self.reruns[int(item["run_id"]), item.get("job_name")] = {
                    "count": int(item["count"]), "attempt": int(item["attempt"]), "job_id": int(item["job_id"]),
                    "call": str(item["call"]), "at": float(item["at"])}
            for name, value in (saved.get("counters") or {}).items():
                if name in COUNTERS and type(value) is int:
                    self.counters[name] = value
        except (KeyError, TypeError, ValueError) as error:
            self.log("reclaim_state_skipped", error=f"{type(error).__name__}: {error}")
