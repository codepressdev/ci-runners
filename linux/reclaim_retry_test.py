"""The reclaim retry (reclaim_retry.py): a job lost to a spot reclaim is re-run once, on-demand.

The real scheduler drives the real EC2 spot provider against the fake EC2 endpoint (ec2_spot/fake_ec2.py) and a fake
GitHub that answers the run, attempt-jobs and re-run calls by their REST paths. Time is the injected clock.
"""

import asyncio
import base64
import importlib
import json
import os
import time
import unittest
from unittest import mock

import ci_runtime_config
import json_schema
import providers_test
import reclaim_retry
import runtime_schemas_test
import scheduler
from ec2_spot import fake_ec2, provider
from ec2_spot.provider import TAG_JOB, TAG_MARKET, TAG_TOKEN
from ec2_spot.provider_test import LABELS, PROVIDER, settings
from scheduler_test import REPO, payload

RUN = 70


class RunsApi:
    """The Actions REST calls the reclaim retry makes, on top of scheduler_test.FakeGithub."""

    def __init__(self, gh):
        self.runs = {}  # run id -> {"status", "run_attempt"}
        self.attempt_jobs = {}  # (run id, attempt) -> [{"id", "name", "conclusion"}]
        self.posts, self.reads = [], []
        self.refuse = None  # an exception every POST raises
        self.refuse_after_effect = False  # the POST takes effect, then raises `refuse` (its answer was lost)
        self.during_post = None  # called inside the POST, after GitHub created the new attempt, before it answers
        self.run_error = None  # an exception every run read raises
        self.late_effect = False  # a POST takes effect only after the next run read (GitHub applies it later)
        self.actors = {}  # (run id, attempt) -> its triggering_actor's type: "Bot" for the App's re-runs
        gh.repo, gh.request, gh.pages = REPO, self.request, self.pages

    def request(self, method, path, body=None, memo=False):
        if method == "POST":
            self.posts.append(path)
            if self.refuse is not None and not self.refuse_after_effect:
                raise self.refuse
            if (path.endswith("/rerun-failed-jobs") or path.endswith("/rerun")) and not self.late_effect:
                self.apply_rerun()
            elif self.late_effect:
                self.late = True
            if self.during_post is not None:
                self.during_post()
            if self.refuse is not None:
                raise self.refuse
            return None
        self.reads.append(path)
        if self.run_error is not None:
            raise self.run_error
        if getattr(self, "late", False):  # read the run first, then GitHub applies the re-run
            answer = dict(self.runs[RUN])
            self.late = False
            self.apply_rerun()
            return answer
        prefix = f"/repos/{REPO}/actions/runs/"
        assert path.startswith(prefix), path
        if "/attempts/" in path:  # GET …/runs/{run_id}/attempts/{n}: that attempt, with who started it
            run_id, _, attempt = path[len(prefix):].split("/")
            actor = self.actors.get((int(run_id), int(attempt)), "User")  # None: GitHub names no actor
            return {"id": int(run_id), "run_attempt": int(attempt),
                    "triggering_actor": None if actor is None else {"type": actor}}
        run_id = int(path[len(prefix):])
        return dict(self.runs[run_id]) if run_id in self.runs else None

    def apply_rerun(self):
        run = self.runs[RUN]
        run["run_attempt"] += 1
        run["status"] = "queued"
        self.actors[RUN, run["run_attempt"]] = "Bot"

    def pages(self, path, key, memo=False, per_page=100):
        self.reads.append(path)
        prefix = f"/repos/{REPO}/actions/runs/"
        run, _, attempt, _ = path[len(prefix):].split("/")
        return [dict(job) for job in self.attempt_jobs[int(run), int(attempt)]]


def Refused(detail):
    return scheduler.GithubError(403, detail, "/rerun")


def Lost(detail):
    """A request whose answer never arrived: what scheduler.GitHub.send raises on a timeout or a dropped connection."""
    return scheduler.GithubError(None, detail, "/rerun")


def Gone(detail):
    return scheduler.GithubError(404, detail, "/runs")


class ReclaimRetryTests(providers_test.PluginCase):
    """The real scheduler with the ec2_spot plugin loaded from config.json, its real listener, fake EC2 and GitHub."""

    async def asyncSetUp(self):
        self.ec2 = fake_ec2.FakeEc2(lambda: self.clock())
        self.addCleanup(self.ec2.close)
        spot = {**settings(self.ec2.url), "classes": {"spot-x": {"max_instances": 2, "instance_types": ["m7i.large"]}}}
        self.raw = {**providers_test.BASE,
                    "providers": {"plugins": [{"module": "ec2_spot", "provider": PROVIDER, "settings": spot}]},
                    "classes": [{"name": "small"}, {"name": "spot-x", "provider": PROVIDER, "labels": LABELS}]}
        patch = mock.patch.dict(os.environ, fake_ec2.ENV)
        patch.start()
        self.addCleanup(patch.stop)
        await super().asyncSetUp()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        self.api = RunsApi(self.gh)
        self.server = self.listen(**self.sched.listener_options())

    def load(self, raw=None, **kwargs):
        return super().load(raw, importer=importlib.import_module)

    async def settle(self, passes=5):
        for _ in range(passes):
            await self.sched.idle()
            await self.fleet.settle()
            self.sched.step()
        await self.sched.idle()
        await self.fleet.settle()

    def deliver(self, job_id, status, attempt=1, name="build", **extra):
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))  # a fresh delivery, never stale
        self.sched.on_webhook("workflow_job", payload(job_id, status, labels=LABELS, run_id=RUN, run_attempt=attempt,
                                                      name=name, created_at=created, **extra))

    async def post(self, path, instance_id, token, **body):
        return await asyncio.to_thread(providers_test.post, self.server, path,
                                       json.dumps({"instance": instance_id, **body}).encode(), f"Bearer {token}")

    def launches(self):
        """The market of each CreateFleet, in order."""
        return [params["TargetCapacitySpecification.DefaultTargetCapacityType"]
                for params in self.ec2.params("CreateFleet")]

    async def start(self, job_id, attempt=1, name="build"):
        """A queued job of the spot class gets its instance and runner, and starts: (instance id, token, vm)."""
        self.gh.jobs[job_id] = {"id": job_id, "status": "queued", "labels": LABELS}
        self.deliver(job_id, "queued", attempt, name)
        await self.settle()
        instance_id = next(i for i, item in self.ec2.instances.items() if item["tags"][TAG_JOB] == str(job_id))
        token = self.tokens()[self.ec2.instances[instance_id]["tags"][TAG_TOKEN]]
        vm = next(vm for vm in self.sched.vms if vm.id == instance_id)
        self.assertEqual((await self.post("/host/hello", instance_id, token))[0], 200)
        self.deliver(job_id, "in_progress", attempt, name, runner=vm.runner_name)
        await self.settle()
        return instance_id, token, vm

    def tokens(self):
        out = {}
        for params in self.ec2.params("CreateLaunchTemplateVersion"):
            data = json.loads(base64.b64decode(params["LaunchTemplateData.UserData"]))
            out[provider.digest(data["token"])] = data["token"]
        return out

    async def lose(self, job_id, instance_id, token, vm, attempt=1, name="build", interrupt=True):
        """The instance gets a spot notice (or not), its runner dies, and GitHub fails the job."""
        if interrupt:
            self.assertEqual(await self.post("/host/interrupt", instance_id, token, action="terminate"),
                             (200, {"recorded": True}))
        self.deliver(job_id, "completed", attempt, name, runner=vm.runner_name, conclusion="failure")
        await self.settle()

    def complete_run(self, attempt, jobs):
        self.api.runs[RUN] = {"id": RUN, "status": "completed", "run_attempt": attempt}
        self.api.attempt_jobs[RUN, attempt] = jobs

    async def test_an_interrupted_failed_job_is_rerun_once_after_its_run_completes_and_on_demand(self):
        self.assertIsNotNone(self.sched.retry)  # on by default with the ec2_spot module
        instance_id, token, vm = await self.start(1)
        self.assertEqual(self.launches(), ["spot"])
        self.api.runs[RUN] = {"id": RUN, "status": "in_progress", "run_attempt": 1}
        await self.lose(1, instance_id, token, vm)
        # The run has not completed (another job still runs): nothing is re-run yet, the run is read again later.
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.sched.status()["retry"]["runs_waiting"], 1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"},
                              {"id": 9, "name": "lint", "conclusion": "success"}])
        self.clock.advance(30)
        await self.settle()
        self.assertEqual(self.api.posts, [f"/repos/{REPO}/actions/runs/{RUN}/rerun-failed-jobs"])
        self.assertIn(f"/repos/{REPO}/actions/runs/{RUN}/attempts/1/jobs", self.api.reads)
        # The re-run job (attempt 2, same name) is launched on-demand.
        new_instance, new_token, new_vm = await self.start(2, attempt=2)
        self.assertEqual(self.launches(), ["spot", "on-demand"])
        self.assertIs(self.sched.jobs[2].retry, True)
        self.assertEqual(self.ec2.instances[new_instance]["tags"][TAG_MARKET], "on-demand")
        # Its timeline row names the call that started it.
        self.deliver(2, "completed", 2, runner=new_vm.runner_name, conclusion="success")
        await self.settle()
        rows = {row["job_id"]: row for row in map(json.loads, self.rows)}
        self.assertEqual(rows[2]["reclaim_retry"], {"rerun_of_job": 1, "rerun_of_attempt": 1,
                                                    "call": "rerun-failed-jobs", "at": self.sched.retry.reruns[RUN, "build"]["at"]})
        self.assertNotIn("reclaim_retry", rows[1])
        status = self.sched.status()["retry"]
        self.assertEqual({key: status[key] for key in ("enabled", "max_per_job", "interrupts", "reruns", "rerun_calls",
                                                       "retry_jobs", "runs_waiting")},
                         {"enabled": True, "max_per_job": 1, "interrupts": 1, "reruns": 1, "rerun_calls": 1,
                          "retry_jobs": 1, "runs_waiting": 0})
        # /status.json and the timeline rows match their published schemas, the new `retry` and `reclaim_retry` too.
        document = runtime_schemas_test.wire(self.sched.status())
        self.assertEqual(json_schema.format_errors(json_schema.errors(runtime_schemas_test.schema("status"), document)), [])
        for row in rows.values():
            self.assertEqual(json_schema.format_errors(
                json_schema.errors(runtime_schemas_test.schema("timelines"), row)), [])
        # Decided once: later passes call nothing more.
        self.clock.advance(300)
        await self.settle()
        self.assertEqual(len(self.api.posts), 1)

    async def test_a_job_given_to_a_runner_after_its_instances_notice_is_rerun_once_on_demand(self):
        # The instance launched for job 1 is configured; its runner is idle when the spot notice comes, so the notice
        # names no run. GitHub then gives the runner job 2 (same labels), which dies with the instance.
        self.gh.jobs[1] = {"id": 1, "status": "queued", "labels": LABELS}
        self.deliver(1, "queued", name="lint")
        await self.settle()
        [instance_id] = self.ec2.instances
        token = self.tokens()[self.ec2.instances[instance_id]["tags"][TAG_TOKEN]]
        vm = next(vm for vm in self.sched.vms if vm.id == instance_id)
        self.assertEqual((await self.post("/host/hello", instance_id, token))[0], 200)
        self.assertEqual(await self.post("/host/interrupt", instance_id, token, action="terminate"),
                         (200, {"recorded": True}))
        self.assertEqual(self.sched.status()["retry"]["interrupts_unbound"], 1)
        self.gh.jobs[2] = {"id": 2, "status": "queued", "labels": LABELS}
        self.deliver(2, "queued", name="build")
        self.clock.advance(6)
        self.deliver(2, "in_progress", name="build", runner=vm.runner_name)
        await self.settle()
        self.assertIs(self.sched.jobs[2].vm, vm)
        self.assertEqual(self.fleet.counters["interrupts_late_bound"], 1)
        self.assertEqual(self.sched.retry.interrupts[2]["run_id"], RUN)
        self.complete_run(1, [{"id": 2, "name": "build", "conclusion": "failure"},
                              {"id": 1, "name": "lint", "conclusion": "success"}])
        self.deliver(2, "completed", name="build", runner=vm.runner_name, conclusion="failure")
        await self.settle()
        self.assertEqual(self.api.posts, [f"/repos/{REPO}/actions/runs/{RUN}/rerun-failed-jobs"])
        markets = self.launches()
        await self.start(3, attempt=2, name="build")
        self.assertEqual(self.launches(), [*markets, "on-demand"])
        self.assertIs(self.sched.jobs[3].retry, True)
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(len(self.api.posts), 1)
        status = self.sched.status()["retry"]
        self.assertEqual((status["interrupts"], status["reruns"]), (1, 1))

    async def test_a_failed_job_with_no_interrupt_record_is_not_rerun(self):
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm, interrupt=False)
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.api.reads, [])  # not even read: nothing was interrupted
        self.assertEqual(self.sched.status()["retry"]["reruns"], 0)

    async def test_a_second_interruption_of_the_rerun_does_not_start_a_third_attempt(self):
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.assertEqual(len(self.api.posts), 1)
        instance_id, token, vm = await self.start(2, attempt=2)
        self.complete_run(2, [{"id": 2, "name": "build", "conclusion": "failure"}])
        await self.lose(2, instance_id, token, vm, attempt=2)
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(len(self.api.posts), 1)  # max_per_job 1: no third attempt
        status = self.sched.status()["retry"]
        self.assertEqual((status["interrupts"], status["limit_reached"], status["reruns"]), (2, 1, 1))

    def replace_controller(self):
        """A new controller: a fresh scheduler with no state.json, so no re-run on record, and its own listener."""
        self.sched = self.make()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        self.server = self.listen(**self.sched.listener_options())

    async def test_a_controller_that_lost_its_state_never_reruns_a_job_twice(self):
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"},
                              {"id": 9, "name": "lint", "conclusion": "success"}])
        await self.lose(1, instance_id, token, vm)
        self.assertEqual(len(self.api.posts), 1)  # attempt 2, started by the App
        self.replace_controller()
        self.assertEqual(self.sched.retry.reruns, {})
        instance_id, token, vm = await self.start(2, attempt=2)
        self.complete_run(2, [{"id": 2, "name": "build", "conclusion": "failure"},
                              {"id": 9, "name": "lint", "conclusion": "success"}])
        await self.lose(2, instance_id, token, vm, attempt=2)
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(len(self.api.posts), 1)  # GitHub's history counts the first re-run: no third attempt
        self.assertIn(f"/repos/{REPO}/actions/runs/{RUN}/attempts/2", self.api.reads)
        status = self.sched.status()["retry"]
        self.assertEqual((status["interrupts"], status["limit_reached"], status["reruns"]), (1, 1, 0))

    async def test_with_max_per_job_2_a_state_loss_still_holds_the_limit_on_later_attempts(self):
        self.sched.retry.max_per_job = 2
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.assertEqual(len(self.api.posts), 1)  # attempt 2, the first re-run
        self.replace_controller()
        self.sched.retry.max_per_job = 2
        self.api.actors[RUN, 2] = None  # GitHub names no actor for it: it may be ours, so it counts
        instance_id, token, vm = await self.start(2, attempt=2)
        self.complete_run(2, [{"id": 2, "name": "build", "conclusion": "failure"}])
        await self.lose(2, instance_id, token, vm, attempt=2)
        self.assertEqual(len(self.api.posts), 2)  # attempt 3, the second re-run: history counted one
        self.assertEqual(self.sched.retry.reruns[RUN, "build"]["count"], 2)
        instance_id, token, vm = await self.start(3, attempt=3)
        self.complete_run(3, [{"id": 3, "name": "build", "conclusion": "failure"}])
        await self.lose(3, instance_id, token, vm, attempt=3)
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(len(self.api.posts), 2)  # no third re-run
        self.assertEqual(self.sched.status()["retry"]["limit_reached"], 1)

    async def test_a_controller_that_lost_its_state_still_reruns_a_job_a_person_reran(self):
        self.api.runs[RUN] = {"id": RUN, "status": "completed", "run_attempt": 2}
        self.api.attempt_jobs[RUN, 1] = [{"id": 1, "name": "build", "conclusion": "failure"}]
        self.api.actors[RUN, 2] = "User"  # someone pressed "Re-run failed jobs"
        self.replace_controller()
        instance_id, token, vm = await self.start(2, attempt=2)
        self.complete_run(2, [{"id": 2, "name": "build", "conclusion": "failure"}])
        await self.lose(2, instance_id, token, vm, attempt=2)
        self.assertEqual(self.api.posts, [f"/repos/{REPO}/actions/runs/{RUN}/rerun-failed-jobs"])
        self.assertEqual(self.sched.retry.reruns[RUN, "build"]["count"], 1)

    async def test_only_the_interrupted_job_is_rerun_when_another_job_failed_for_real(self):
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"},
                              {"id": 9, "name": "lint", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.assertEqual(self.api.posts, [f"/repos/{REPO}/actions/jobs/1/rerun"])
        self.assertEqual(self.sched.retry.reruns[RUN, "build"]["call"], "rerun-job")

    async def test_an_interrupted_job_that_succeeded_is_not_rerun(self):
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "success"}])
        self.assertEqual(await self.post("/host/interrupt", instance_id, token, action="terminate"),
                         (200, {"recorded": True}))
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success")
        self.clock.advance(30)
        await self.settle()
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.sched.status()["retry"]["not_failed"], 1)

    async def test_a_run_someone_reran_first_is_left_alone(self):
        instance_id, token, vm = await self.start(3, name="test")
        self.api.runs[RUN] = {"id": RUN, "status": "in_progress", "run_attempt": 2}  # re-run by hand meanwhile
        await self.lose(3, instance_id, token, vm, name="test")
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.sched.status()["retry"]["superseded"], 1)

    async def test_a_refused_rerun_is_counted_and_not_repeated(self):
        self.api.refuse = Refused("Resource not accessible by integration")
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.sched.status()["retry"]["rerun_failed"], 1)

    async def test_a_restart_between_the_notice_and_the_runs_end_still_reruns_the_job(self):
        self.sched.state_path = self.tmp / "state.json"
        instance_id, token, vm = await self.start(1)
        self.api.runs[RUN] = {"id": RUN, "status": "in_progress", "run_attempt": 1}
        await self.lose(1, instance_id, token, vm)
        self.sched.save()
        saved = json.loads((self.tmp / "state.json").read_text())["reclaim_retry"]
        restarted = reclaim_retry.ReclaimRetry({"max_per_job": 1, "check_s": 30}, lambda: self.gh, self.sched.blocking,
                                               self.sched.spawn, self.clock, lambda *a, **k: None)
        restarted.load(saved)
        self.assertEqual(list(restarted.interrupts), [1])
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        restarted.tick(self.clock())
        await self.sched.idle()
        self.assertEqual(self.api.posts, [f"/repos/{REPO}/actions/runs/{RUN}/rerun-failed-jobs"])
        self.assertEqual(restarted.dump()["reruns"][0]["count"], 1)

    async def test_on_a_controller_only_host_the_lost_job_is_rerun_on_demand(self):
        # How an EC2 spot deployment runs: no local class, host.mode controller, so no fcd and no local pool.
        self.raw = {**self.raw, "host": {"mode": "controller"},
                    "classes": [{"name": "spot-x", "provider": PROVIDER, "labels": LABELS}]}
        self.sched = self.make()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        self.server = self.listen(**self.sched.listener_options())
        self.assertTrue(self.sched.controller)
        self.assertIsNotNone(self.sched.retry)  # retry is on by default with the ec2_spot module, controller or not
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.assertEqual(self.api.posts, [f"/repos/{REPO}/actions/runs/{RUN}/rerun-failed-jobs"])
        await self.start(2, attempt=2)
        self.assertEqual(self.launches(), ["spot", "on-demand"])
        self.assertEqual(self.sched.status()["retry"]["reruns"], 1)

    async def test_the_rerun_launches_on_demand_even_when_its_webhook_beats_the_posts_answer(self):
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        self.gh.jobs[2] = {"id": 2, "status": "queued", "labels": LABELS}
        # GitHub sends the attempt-2 job's "queued" webhook while the re-run call has not answered yet.
        self.api.during_post = lambda: self.deliver(2, "queued", attempt=2)
        await self.lose(1, instance_id, token, vm)
        self.assertIs(self.sched.jobs[2].retry, True)
        self.assertEqual(self.launches(), ["spot", "on-demand"])

    async def test_a_rerun_whose_answer_was_lost_still_counts_and_launches_on_demand(self):
        self.api.refuse, self.api.refuse_after_effect = Lost("timed out"), True  # GitHub took it; the reply was lost
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.api.refuse = None
        status = self.sched.status()["retry"]
        self.assertEqual((status["rerun_calls"], status["rerun_failed"]), (1, 0))
        instance_id, token, vm = await self.start(2, attempt=2)
        self.assertEqual(self.launches(), ["spot", "on-demand"])
        self.complete_run(2, [{"id": 2, "name": "build", "conclusion": "failure"}])
        await self.lose(2, instance_id, token, vm, attempt=2)
        self.assertEqual(len(self.api.posts), 1)  # max_per_job 1: still no third attempt

    async def test_a_refused_rerun_is_undone_and_a_lost_one_is_kept(self):
        retry = self.sched.retry
        for refusal, kept in ((Refused("no"), False), (Lost("timed out"), True)):
            with self.subTest(status=refusal.status):
                retry.reruns.clear()
                retry.decided.clear()
                self.api.refuse = refusal
                retry.record({"job_id": 40, "run_id": RUN, "run_attempt": 1, "job_name": "build", "at": self.clock()})
                self.complete_run(1, [{"id": 40, "name": "build", "conclusion": "failure"}])
                await retry.check(RUN, 1)
                self.assertEqual(self.api.runs[RUN]["run_attempt"], 1)  # GitHub did not take it (yet)
                # A 4xx is certain: nothing counts against max_per_job. A lost answer may still be applied, so its
                # record stays: the limit holds and the re-run job, if it comes, is launched on-demand.
                self.assertEqual((RUN, "build") in retry.reruns, kept)

    async def test_a_rerun_github_applies_after_the_confirming_read_is_still_on_demand_and_counted(self):
        self.api.refuse, self.api.refuse_after_effect, self.api.late_effect = Lost("timed out"), True, True
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.api.refuse = None
        self.assertEqual(self.api.runs[RUN]["run_attempt"], 2)  # applied after the scheduler's re-read
        instance_id, token, vm = await self.start(2, attempt=2)
        self.assertEqual(self.launches(), ["spot", "on-demand"])
        self.complete_run(2, [{"id": 2, "name": "build", "conclusion": "failure"}])
        await self.lose(2, instance_id, token, vm, attempt=2)
        self.assertEqual(len(self.api.posts), 1)  # max_per_job 1: no third attempt

    async def test_the_limit_outlives_the_two_day_notice_horizon(self):
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        instance_id, token, vm = await self.start(2, attempt=2)
        self.clock.advance(reclaim_retry.FORGET_S + 1)  # attempt 2 waited more than two days (an approval, say)
        self.sched.retry.tick(self.clock())
        self.assertIn((RUN, "build"), self.sched.retry.reruns)
        self.complete_run(2, [{"id": 2, "name": "build", "conclusion": "failure"}])
        self.sched.retry.record({"job_id": 2, "run_id": RUN, "run_attempt": 2, "job_name": "build",
                                 "at": self.clock()})
        await self.sched.retry.check(RUN, 2)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.sched.status()["retry"]["limit_reached"], 1)

    async def test_two_interrupted_jobs_sharing_a_name_get_one_rerun_between_them(self):
        instance_id, token, vm = await self.start(1)
        self.sched.retry.record({"job_id": 5, "run_id": RUN, "run_attempt": 1, "job_name": "build",
                                 "at": self.clock()})
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"},
                              {"id": 5, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.assertEqual(self.api.posts, [f"/repos/{REPO}/actions/jobs/1/rerun"])
        self.assertEqual(self.sched.retry.reruns[RUN, "build"]["count"], 1)
        self.assertEqual(self.sched.status()["retry"]["limit_reached"], 1)

    async def test_a_run_that_no_longer_exists_is_dropped(self):
        self.api.run_error = Gone("Not Found")
        instance_id, token, vm = await self.start(1)
        await self.lose(1, instance_id, token, vm)
        reads = len(self.api.reads)
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(len(self.api.reads), reads)  # not read again
        self.assertEqual(self.sched.status()["retry"]["runs_waiting"], 0)

    async def test_retry_off_records_nothing_and_never_calls_github(self):
        self.raw = {**self.raw, "retry": {"enabled": False}}
        self.sched = self.make()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        self.server = self.listen(**self.sched.listener_options())
        self.assertIsNone(self.sched.retry)
        self.assertNotIn("retry", self.sched.status())
        instance_id, token, vm = await self.start(1)
        self.complete_run(1, [{"id": 1, "name": "build", "conclusion": "failure"}])
        await self.lose(1, instance_id, token, vm)
        self.assertEqual((self.api.posts, self.api.reads), ([], []))
        self.assertEqual(len(self.fleet.interrupts), 1)  # the provider still records the notice


class ConfigTests(unittest.TestCase):
    PLUGIN = {"providers": {"plugins": [{"module": "ec2_spot", "provider": "ec2"}]}}

    def test_on_by_default_only_with_the_ec2_spot_provider(self):
        self.assertEqual(ci_runtime_config.retry({}), {"enabled": False, "max_per_job": 1, "check_s": 30})
        self.assertEqual(ci_runtime_config.retry(self.PLUGIN)["enabled"], True)
        other = {"providers": {"plugins": [{"module": "acme_spot", "provider": "ec2"}]}}
        self.assertEqual(ci_runtime_config.retry(other)["enabled"], False)
        self.assertEqual(ci_runtime_config.retry({**other, "retry": {"enabled": True}})["enabled"], True)
        self.assertEqual(ci_runtime_config.retry({**self.PLUGIN, "retry": {"enabled": False, "max_per_job": 2}}),
                         {"enabled": False, "max_per_job": 2, "check_s": 30})

    def test_bad_values_are_refused(self):
        for section in ([], {"enabled": "yes"}, {"max_per_job": -1}, {"max_per_job": True}, {"check_s": 0},
                        {"retries": 1}):
            with self.subTest(section=section), self.assertRaises(ci_runtime_config.RuntimeConfigError):
                ci_runtime_config.retry({"retry": section})


if __name__ == "__main__":
    unittest.main()
