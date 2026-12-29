"""#25553: the scheduler serves every repository in config.json `repositories`.

The real GitHub client runs behind the scheduler against a fake network (FakeNetwork), so the paths asserted are
the requests GitHub would get. fcd, the host and the clock are scheduler_test's fakes.
"""

import contextlib
import http.client
import io
import json
from pathlib import Path
import re
import types
import unittest
from unittest import mock
import urllib.error

import route_guard
import scheduler
import scheduler_test
from scheduler_test import MEDIUM, REPO, SMALL, FakeResponse, SchedulerCase, iso, payload

TEMPLATE = "acme/gadgets"
IDS = {REPO: 4242, TEMPLATE: 5151}
# Main's Vm.PERSISTED before multi-repository serving, copied verbatim: main reads a state row as Vm(**{k: row[k] for k in PERSISTED if k in row}).
MAIN_PERSISTED = (
    "kind", "created_t", "id", "provider", "runner_name", "state", "ready_t",
    "claimed_t", "assigned_t", "runner_id", "job_id", "phases_ms", "pid",
    "peak_rss", "cpu_usec", "disk_written", "peak_scratch",
    "guest_anon_peak", "guest_cache_peak", "guest_available_min", "shape", "admission_reservation",
    "online_t", "never_online_counted", "tools_ready", "guest_ip", "repository",
)  # fmt: skip
_SAVED = json.loads(Path(__file__).with_name("scheduler.main-state.json").read_text())  # saved by main's scheduler
# Its rows name the primary repository it was saved for: here that is REPO.
MAIN_STATE = {**_SAVED, "vms": [{**row, **({"repository": REPO} if row.get("repository") else {})}
                                for row in _SAVED["vms"]]}


class FakeNetwork:
    """GitHub's REST API for the scheduler's client: runs, runners and JIT mints per repository, with every
    request recorded as (method, path, body)."""

    def __init__(self):
        self.sent = []
        self.heads = {}  # (repository, run id) -> head repository full_name (default: the repository itself)
        self.registered = {}  # repository -> listed runners
        self.refuse_mint = {}  # repository -> HTTP status its mints get
        self.mint_answers = {}  # repository -> statuses its next mints get, one each (None: no answer), then refuse_mint's
        self.down = set()  # repositories every request about fails for (404: the App is not installed there)
        self.queued_runs = {}  # repository -> [(run, [workflow_job])]: its queued runs and their jobs
        self.job_lookup_fails = set()  # repositories whose single-job lookups get a 500 (their listings still work)
        self.minted = 0

    def __call__(self, request, timeout):
        path = request.full_url.split("api.github.com", 1)[1]
        method = request.get_method()
        self.sent.append((method, path, json.loads(request.data) if request.data else None))
        repository, rest = re.fullmatch(r"/repos/([^/]+/[^/]+)/actions/(.*)", path).groups()
        if repository in self.down:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
        if rest == "runners/generate-jitconfig":
            if self.mint_answers.get(repository):
                status = self.mint_answers[repository].pop(0)
                if status is None:
                    raise http.client.RemoteDisconnected("Remote end closed connection without response")
                raise urllib.error.HTTPError(request.full_url, status, "Unavailable", {}, io.BytesIO(b"{}"))
            if repository in self.refuse_mint:
                raise urllib.error.HTTPError(request.full_url, self.refuse_mint[repository], "Not Found", {}, io.BytesIO(b"{}"))
            self.minted += 1
            return FakeResponse({"encoded_jit_config": f"ENC-{repository}", "runner": {"id": 900 + self.minted}})
        if rest.startswith("runners?"):
            return FakeResponse({"runners": self.registered.get(repository, [])})
        if method == "DELETE":
            return FakeResponse(None)
        if match := re.fullmatch(r"runs/(\d+)", rest):
            run_id = int(match.group(1))
            return FakeResponse({"id": run_id, "event": "push", "head_branch": "main",
                                 "head_repository": {"full_name": self.heads.get((repository, run_id), repository)},
                                 "repository": {"full_name": repository, "id": IDS.get(repository, 1)}})
        if match := re.fullmatch(r"runs/(\d+)/jobs\?.*", rest):
            jobs = [jobs for run, jobs in self.queued_runs.get(repository, []) if run["id"] == int(match.group(1))]
            return FakeResponse({"jobs": jobs[0] if jobs else [], "total_count": len(jobs[0]) if jobs else 0})
        if re.fullmatch(r"jobs/\d+", rest) and repository in self.job_lookup_fails:
            raise urllib.error.HTTPError(request.full_url, 500, "Server Error", {}, io.BytesIO(b"{}"))
        if rest.startswith("runs?"):
            runs = [run for run, _jobs in self.queued_runs.get(repository, [])] if "status=queued" in rest else []
            return FakeResponse({"workflow_runs": runs, "total_count": len(runs)})
        raise AssertionError(f"unexpected request {method} {path}")

    def paths(self, method, pattern):
        return [path for sent_method, path, _ in self.sent if sent_method == method and re.search(pattern, path)]


def webhook(job_id, status, repository=REPO, **kwargs):
    delivery = payload(job_id, status, **kwargs)
    return {**delivery, "repository": {"full_name": repository, "id": IDS.get(repository, 1)}}


class RepositoriesCase(SchedulerCase):
    repositories = (REPO, TEMPLATE)
    policies = {}  # Config.repository_priority / repository_max_vms

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.network = FakeNetwork()
        self.sched = self.make(repositories=self.repositories, **self.policies)
        self.sched.callers_path = self.tmp / "callers.json"

    def make(self, **overrides):
        sched = super().make(**overrides)
        github = scheduler.GitHub(sched.cfg, opener=lambda request, timeout: self.network(request, timeout),
                                  sleep=lambda _s: None)
        github.token = types.SimpleNamespace(get=lambda: "ghs_TEST", expires_at=float("inf"))
        sched.github = github
        return sched

    def send(self, job_id, status, repository=REPO, **kwargs):
        kwargs.setdefault("created_at", iso(self.clock() - scheduler_test.T0))  # delivered as it happens
        self.sched.on_webhook("workflow_job", webhook(job_id, status, repository, **kwargs))

    def callers(self):
        return json.loads(self.sched.callers_path.read_text())["callers"]

    def mints(self):
        return [(path, body) for method, path, body in self.network.sent
                if method == "POST" and path.endswith("/actions/runners/generate-jitconfig")]

    async def logged(self, coroutine):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            await coroutine
        return [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]


class OneRepositoryTests(RepositoriesCase):
    repositories = (REPO,)

    async def test_a_codepress_job_sequence_mints_at_codepress_exactly_as_before(self):
        self.fcd.slot_ips = ["172.31.240.2"]
        self.send(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.assertEqual(self.mints(), [(f"/repos/{REPO}/actions/runners/generate-jitconfig",
                                         {"name": vm.runner_name, "runner_group_id": 1,
                                          "labels": SMALL, "work_folder": "_work"})])
        self.assertEqual(self.network.paths("GET", r"/runs/\d+$"), [f"/repos/{REPO}/actions/runs/7"])
        self.send(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        await self.settle()
        self.assertEqual(self.callers()["172.31.240.2"]["repository"], REPO)
        self.send(1, "completed", runner=vm.runner_name, conclusion="success", completed_at=iso(20),
                  steps=[{"started_at": iso(10)}])
        await self.settle()
        [row] = [json.loads(line) for line in self.rows]
        self.assertNotIn("repository", row)  # a primary row is written as on main; the reporter reads it as the primary's
        self.assertEqual(self.network.paths("DELETE", "runners"), [f"/repos/{REPO}/actions/runners/{vm.runner_id or 901}"])
        self.assertEqual({path.split("/actions/")[0] for _method, path, _body in self.network.sent}, {f"/repos/{REPO}"})

    async def test_placement_room_is_mains_with_one_repository(self):
        # With one repository the per-repository room is main's computation: held() is the class block, whatever
        # caused it, and /place's room for codepress's run is the room main computed.
        def same():
            for kind in self.sched.classes.names:
                self.assertEqual(self.sched.held(kind, REPO), self.sched.blocked(kind), kind)
            self.assertEqual(self.sched.router_headroom(REPO), self.sched.router_headroom())
            self.assertEqual(self.sched.router_capacity({"small": 1}, REPO), self.sched.router_capacity({"small": 1}))

        same()
        self.network.refuse_mint[REPO] = 403
        self.send(1, "queued")
        await self.logged(self.settle())
        self.assertTrue(self.sched.blocked("small"))  # a failed mint blocks the class, as on main
        same()
        self.assertEqual(self.sched.router_headroom(REPO)["small"], 0)
        self.clock.advance(1.0)
        self.sched.fail("medium", "assign")
        same()

    async def test_a_second_repositorys_webhook_is_dropped_while_config_lists_one(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.send(1, "queued", repository=TEMPLATE)
        await self.settle()
        self.assertEqual((self.sched.jobs, self.sched.vms, self.mints()), ({}, [], []))
        self.assertIn("repository_ignored", err.getvalue())


class TwoRepositoriesTests(RepositoriesCase):
    async def test_an_app_template_job_mints_at_app_template_and_callers_names_it(self):
        self.fcd.slot_ips = ["172.31.240.5"]
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        await self.settle()
        vm = self.only_vm()
        self.assertEqual(self.network.paths("GET", r"/runs/\d+$"), [f"/repos/{TEMPLATE}/actions/runs/70"])
        self.assertEqual(self.mints(), [(f"/repos/{TEMPLATE}/actions/runners/generate-jitconfig",
                                         {"name": vm.runner_name, "runner_group_id": 1,
                                          "labels": SMALL, "work_folder": "_work"})])
        self.assertEqual(self.fcd.jit[vm.id], f"ENC-{TEMPLATE}")
        self.assertEqual(self.callers()["172.31.240.5"],
                         {"repository": TEMPLATE, "repository_id": IDS[TEMPLATE], "runner_name": vm.runner_name,
                          "vm": vm.id, "job_id": None, "head_branch": None, "event": None})
        self.send(1, "in_progress", repository=TEMPLATE, run_id=70, runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        await self.settle()
        self.assertEqual(self.callers()["172.31.240.5"]["job_id"], 1)
        self.send(1, "completed", repository=TEMPLATE, run_id=70, runner=vm.runner_name, conclusion="success",
                  completed_at=iso(20), steps=[{"started_at": iso(10)}])
        await self.settle()
        [row] = [json.loads(line) for line in self.rows]
        self.assertEqual(row["repository"], TEMPLATE)  # the reporter sends this as the job's repository
        self.assertEqual(self.network.paths("DELETE", "runners"), [f"/repos/{TEMPLATE}/actions/runners/901"])
        self.assertEqual(self.callers(), {})

    async def test_an_unconfigured_repositorys_webhook_mints_nothing_and_is_logged_once(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.send(1, "queued", repository="acme/other")
            self.send(2, "queued", repository="acme/other")
        await self.settle()
        self.assertEqual((self.sched.jobs, self.sched.vms, self.mints()), ({}, [], []))
        self.assertEqual([path for _method, path, _body in self.network.sent if "acme/other" in path], [])
        logged = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
        self.assertEqual([(e["event"], e["repository"]) for e in logged if e["event"] == "repository_ignored"],
                         [("repository_ignored", "acme/other")])
        self.assertEqual(self.sched.counters["ignored_repository"], 2)

    async def test_a_codepress_warm_runner_is_never_given_to_an_app_template_job(self):
        self.sched.cfg.warm = {"small": 1}
        await self.settle()
        warm = self.only_vm()
        self.assertEqual((warm.state, warm.repository), ("assigned", REPO))
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        await self.settle()
        template = [vm for vm in self.sched.vms if vm is not warm]
        self.assertEqual([(vm.state, vm.repository) for vm in template], [("assigned", TEMPLATE)])
        self.assertEqual((warm.state, warm.repository, warm.job_id), ("assigned", REPO, None))
        self.assertEqual([path for path, _ in self.mints()], [f"/repos/{REPO}/actions/runners/generate-jitconfig",
                                                            f"/repos/{TEMPLATE}/actions/runners/generate-jitconfig"])
        # The codepress runner does not cover the app-template job: it is unserved until its own runner is online.
        warm.online_t = template[0].online_t = self.clock()
        view = self.sched.queue_views(self.clock())[TEMPLATE]["small"]
        self.assertEqual((view["queued"], view["unserved"]), (1, 0))  # its own runner is there for it
        self.assertEqual(self.sched.queue_view(self.clock())["small"]["queued"], 0)  # codepress's view: not its job
        template[0].state = "creating"  # without it the job waits: codepress's idle runner does not cover it
        self.assertEqual(self.sched.queue_views(self.clock())[TEMPLATE]["small"]["unserved"], 1)
        self.assertEqual(self.sched.queue_view(self.clock())["small"]["unserved"], 0)
        template[0].state = "assigned"
        # A surplus is each repository's own: the warm runner is not reaped for the app-template job, nor kept for it.
        self.clock.advance(self.sched.cfg.orphan_s)
        self.sched.reap(self.clock())
        await self.sched.idle()
        self.assertIn(warm, self.sched.vms)

    async def test_an_unminted_ready_vm_is_minted_for_whichever_repository_needs_it(self):
        self.sched.create("small")
        await self.sched.idle()
        [ready] = self.sched.vms
        self.assertEqual((ready.state, ready.repository), ("ready", None))
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        await self.settle()
        self.assertEqual(self.only_vm(), ready)
        self.assertEqual((ready.state, ready.repository), ("assigned", TEMPLATE))

    async def test_an_app_template_fork_pr_run_is_untrusted_and_mints_nothing(self):
        self.network.heads[TEMPLATE, 70] = "someone/gadgets"
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        await self.settle()
        self.assertIs(self.sched.jobs[1].trusted, False)
        self.assertEqual((self.sched.vms, self.mints()), ([], []))
        self.assertEqual(self.sched.queue_view(self.clock())["small"]["queued"], 0)
        # The same run id in codepress is a different run: its own trust, its own lookup.
        self.send(2, "queued", run_id=70)
        await self.settle()
        self.assertIs(self.sched.jobs[2].trusted, True)
        self.assertEqual(self.sched.runs[TEMPLATE, 70], False)
        self.assertEqual(self.sched.runs[REPO, 70], True)
        self.assertEqual([path for path, _ in self.mints()], [f"/repos/{REPO}/actions/runners/generate-jitconfig"])

    async def test_an_app_template_run_is_placed_without_remote_hosts_or_spill(self):
        self.sched.oidc = mock.Mock()
        seen = {}
        self.sched._place_authenticated = lambda request, trusted=False, primary=True, repository=None: (
            seen.update(trusted=trusted, primary=primary, repository=repository) or ((200, {"routes": {}}), None))
        for repository, primary in ((TEMPLATE, False), (REPO, True)):
            with self.subTest(repository=repository):
                self.sched.oidc.verify.return_value = {"run_id": "70", "run_attempt": "1", "repository": repository}
                code, _answer = await self.sched.place(
                    {"run_id": "70", "run_attempt": "1", "workflow": "CI", "counts": {"small": 1},
                     "spill_counts": {"small": 1}}, "Bearer x")
                self.assertEqual((code, seen["primary"], seen["repository"]), (200, primary, repository))
        # Only the primary's run was looked up for spill trust.
        self.assertEqual(self.network.paths("GET", r"/runs/\d+$"), [f"/repos/{REPO}/actions/runs/70"])

    async def test_a_mint_refused_for_app_template_keeps_serving_codepress(self):
        # The App is not installed on app-template: its mint is refused, it waits out its own backoff, its job stays
        # queued on GitHub (the router's timeout sends it hosted), and codepress's jobs are served meanwhile.
        self.network.refuse_mint[TEMPLATE] = 404
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.send(1, "queued", repository=TEMPLATE, run_id=70)
            await self.settle()
        failed = [json.loads(line) for line in err.getvalue().splitlines()
                  if line.startswith("{") and json.loads(line)["event"] == "mint_failed"]
        self.assertEqual([event["repo"] for event in failed], [TEMPLATE])
        [vm] = self.sched.vms
        self.assertEqual((vm.state, vm.repository), ("ready", None))  # no registration: back to the pool, not destroyed
        self.assertFalse(self.sched.blocked("small"))
        self.send(2, "queued")
        await self.settle()
        self.assertEqual((vm.state, vm.repository), ("assigned", REPO))
        self.assertEqual(self.sched.jobs[1].status, "queued")
        # Once its backoff is over the app-template job is tried again, on a VM of its own.
        del self.network.refuse_mint[TEMPLATE]
        self.clock.advance(self.sched.cfg.backoff_max_s)
        await self.settle()
        self.assertEqual(sorted(v.repository for v in self.sched.vms), sorted([REPO, TEMPLATE]))

    async def test_a_transient_mint_failure_for_app_template_is_tried_again(self):
        # The same bounded retry as the primary's, before mint_failed_elsewhere's own backoff.
        self.network.mint_answers[TEMPLATE] = [503, None]
        events = await self.logged(self.run_template_job())
        self.assertEqual(len(self.mints()), 3)
        [vm] = self.sched.vms
        self.assertEqual((vm.state, vm.repository), ("assigned", TEMPLATE))
        self.assertEqual([e["event"] for e in events if e["event"].startswith("mint_")],
                         ["mint_retry", "mint_retry", "mint_recovered"])
        self.assertNotIn(TEMPLATE, self.sched.repository_backoff)

    async def test_app_template_mints_that_keep_failing_take_its_own_backoff_after_three_attempts(self):
        self.network.mint_answers[TEMPLATE] = [502, 502, 502, 502]
        events = await self.logged(self.run_template_job())
        self.assertEqual(len(self.mints()), 3)
        self.assertEqual(self.network.mint_answers[TEMPLATE], [502])  # no 4th attempt
        [failed] = [e for e in events if e["event"] == "mint_failed"]
        self.assertEqual((failed["repo"], failed["status"]), (TEMPLATE, 502))
        self.assertIn(TEMPLATE, self.sched.repository_backoff)
        self.assertFalse(self.sched.blocked("small"))  # the primary's class is not held
        self.assertEqual(self.sched.counters["failed_mint_repository"], 1)

    async def test_an_app_template_probe_is_retried_despite_the_hold_its_own_mint_armed(self):
        # A never-online probe arms its repository's hold as it mints; that hold stops the others, not its own retry.
        signals = self.sched.signals(TEMPLATE)
        signals.never_online_streak["small"] = self.sched.cfg.never_online_threshold
        signals.never_online_delay["small"] = 300
        self.network.mint_answers[TEMPLATE] = [503]
        await self.logged(self.run_template_job())
        self.assertEqual(len(self.mints()), 2)
        [vm] = self.sched.vms
        self.assertEqual((vm.state, vm.repository), ("assigned", TEMPLATE))
        self.assertGreater(signals.never_online_until["small"], self.clock())  # still holds the next probe

    async def run_template_job(self):
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        await self.settle()

    async def test_a_rate_limited_mint_is_not_tried_again_and_the_hold_applies(self):
        self.network.mint_answers[REPO] = [429, 429]
        self.send(1, "queued")
        await self.logged(self.settle(passes=4))
        self.assertEqual(len(self.mints()), 1)
        self.assertIsNotNone(self.sched.github.limit.until)  # GitHub.send noted the rate-limit hold
        self.assertGreater(self.sched.github.limit.until, self.sched.github.now())
        self.assertEqual(self.sched.counters["failed_mint"], 1)

    async def test_a_failed_codepress_mint_does_not_hold_back_app_template(self):
        # A refused mint for the primary blocks the class exactly as before multi-repository serving (/status.json's blocked_until, which
        # the route guard reads, and the class's backoff for codepress's own mints). app-template's mints do not
        # depend on codepress's, so its job is still minted for and assigned while codepress waits.
        self.sched = self.make(repositories=self.repositories, backoff_min_s=1000.0, backoff_max_s=1000.0)
        self.sched.callers_path = self.tmp / "callers.json"
        self.network.refuse_mint[REPO] = 403
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.send(1, "queued")
            await self.settle()
            self.assertTrue(self.sched.blocked("small"))
            self.send(2, "queued", repository=TEMPLATE, run_id=70)
            await self.settle()
        failed = [json.loads(line) for line in err.getvalue().splitlines()
                  if line.startswith("{") and json.loads(line)["event"] == "mint_failed"]
        self.assertEqual([event.get("repo") for event in failed], [REPO])
        self.assertTrue(self.sched.blocked("small"))  # still blocked for codepress: no second codepress mint
        self.assertGreater(self.sched.status()["admission"]["blocked_until"]["small"], self.clock())
        self.assertEqual([path for path, _ in self.mints()], [f"/repos/{REPO}/actions/runners/generate-jitconfig",
                                                            f"/repos/{TEMPLATE}/actions/runners/generate-jitconfig"])
        self.assertEqual([(vm.state, vm.repository) for vm in self.sched.vms if vm.state != "gone"],
                         [("assigned", TEMPLATE)])
        # A class block of any other cause (an assign failure, say) still holds every repository.
        self.clock.advance(1.0)  # a later failure: its block is not the mint's
        self.sched.fail("small", "assign")
        self.assertTrue(self.sched.held("small", TEMPLATE))
        # Once codepress's backoff ends its job is minted for again.
        del self.network.refuse_mint[REPO]
        self.clock.advance(self.sched.cfg.backoff_max_s)
        await self.settle()
        self.assertIn(("assigned", REPO), [(vm.state, vm.repository) for vm in self.sched.vms])

    async def test_codepress_failing_its_listings_still_polls_and_checks_app_template(self):
        # A failed codepress listing fails the poll and the online check exactly as before multi-repository serving, but only once the
        # other repositories are handled: app-template's queued run is still found (its webhook was never
        # delivered) and its runner still judged online.
        run = {"id": 70, "run_attempt": 1, "status": "queued", "path": ".github/workflows/ci.yml",
               "created_at": iso(0), "updated_at": iso(0), "name": "CI", "head_repository": {"full_name": TEMPLATE},
               "repository": {"full_name": TEMPLATE, "id": IDS[TEMPLATE]}}
        self.network.queued_runs[TEMPLATE] = [(run, [payload(1, "queued", run_id=70)["workflow_job"]])]
        self.network.down.add(REPO)
        self.sched.runs_seen[(5, 1)] = {"updated": None, "t": 0.0}  # a codepress run read before: kept, as on main
        await self.logged(self.sched.poll_demand())
        self.assertEqual((self.sched.counters["poll_failed"], self.sched.counters["polls"]), (1, 0))
        self.assertEqual([(job.id, job.repository) for job in self.sched.jobs.values()], [(1, TEMPLATE)])
        self.assertIn((5, 1), self.sched.runs_seen)
        self.sched.cfg.warm = {"small": 1}
        self.network.down.discard(REPO)  # codepress's warm runner is minted, then its listings fail again
        await self.settle()
        self.network.down.add(REPO)
        primary = next(vm for vm in self.sched.vms if vm.repository == REPO)
        vm = next(vm for vm in self.sched.vms if vm.repository == TEMPLATE)
        self.network.registered[TEMPLATE] = [{"id": 2, "name": vm.runner_name, "status": "online", "busy": False}]
        self.sched.jobs.clear()  # an idle runner, so the online check looks at it
        vm.job_id = None
        before = self.sched.counters["online_check_failed"]
        await self.logged(self.sched.check_online())
        self.assertEqual(self.sched.counters["online_check_failed"], before + 1)  # codepress's listing failed
        self.assertIsNotNone(vm.online_t)  # app-template's runner was still judged
        self.assertIsNone(primary.online_t)
        self.assertFalse(primary.releasing)  # codepress's is not judged at all, as on main

    async def test_app_template_is_placed_with_room_while_only_codepress_is_blocked(self):
        # The router's room for a class mirrors the planner: a block from codepress's failed mint holds codepress's
        # runs alone; app-template's run sees the class's room, and codepress's sees none, as before multi-repository serving.
        self.sched.fail("small", "mint")
        self.sched.mint_block["small"] = self.sched.blocked_until["small"]
        self.assertEqual(self.sched.router_headroom(REPO).get("small", 0), 0)
        self.assertEqual(self.sched.router_headroom().get("small", 0), 0)
        self.assertGreater(self.sched.router_headroom(TEMPLATE).get("small", 0), 0)
        # Any other block holds every repository's runs.
        self.sched.fail("small", "assign")
        self.clock.advance(0.5)
        self.assertEqual(self.sched.router_headroom(TEMPLATE).get("small", 0), 0)

    def guard_reasons(self):
        """Every reason the route guard would give, from this scheduler's status, to pull codepress's routes."""
        import route_guard
        status = json.loads(json.dumps(self.sched.status(), default=str))
        service, immediate = route_guard.judge(route_guard_config(), status, capacity={})
        return [*service, *immediate]

    async def test_app_template_waiting_on_failed_mints_never_pulls_codepress_routes(self):
        # F5: app-template's mints are refused (the App not installed there), so its job waits well past the guard's
        # queued_unserved_s (90 s) and starts late. Its queue and its slow start show under status.json
        # `repositories`; the top-level queue and latency windows the guard reads are codepress's alone, and codepress
        # is served, so the guard has no reason to pull codepress's routes.
        self.sched = self.make(repositories=self.repositories, backoff_min_s=1000.0, backoff_max_s=1000.0)
        self.sched.callers_path = self.tmp / "callers.json"
        self.network.refuse_mint[TEMPLATE] = 403
        await self.logged(self.sched_send_and_settle(1, TEMPLATE, run_id=70))
        self.clock.advance(200)
        await self.logged(self.sched_send_and_settle(2, REPO))
        codepress = next(vm for vm in self.sched.vms if vm.repository == REPO)
        codepress.online_t = self.clock()
        status = json.loads(json.dumps(self.sched.status(), default=str))
        self.assertIsNone(status["queue"]["small"]["oldest_unserved_s"])
        self.assertGreater(status["repositories"][TEMPLATE]["queue"]["small"]["oldest_unserved_s"], 90)
        self.assertGreater(status["repositories"][TEMPLATE]["mint_backoff_until"], self.clock())
        self.assertEqual([reason for reason in self.guard_reasons() if "queued_unserved" in reason], [])
        # The app-template job then starts, 10 minutes after it was queued: a slow start of app-template's alone.
        offset = self.clock() - scheduler_test.T0
        self.send(1, "in_progress", repository=TEMPLATE, run_id=70, steps=[{"started_at": iso(offset + 400)}])
        self.clock.advance(400)
        await self.settle()
        status = json.loads(json.dumps(self.sched.status(), default=str))
        self.assertEqual(status["latency_windows"]["600"]["count"], 0)
        self.assertEqual(status["repositories"][TEMPLATE]["latency_windows"]["600"]["count"], 1)
        self.assertEqual([reason for reason in self.guard_reasons() if "slow_start" in reason or "queued" in reason], [])

    async def test_an_app_template_held_matrix_job_is_not_unserved_until_its_own_matrix_finishes(self):
        # The held-matrix-job rule in another repository's view: app-template's shard 8 sat held beside its own idle runner
        # (`max-parallel`), a newer app-template job took that runner, and shard 1 still runs. It is queued and counted
        # unserved, but not waiting for the server until a job of its own matrix finishes: a codepress job with the
        # same run id and name finishing does not let it go. Codepress's top-level queue never shows it.
        self.sched.cfg.warm = {}
        shard = "terminal-full-shard ({}/14)"
        self.send(10, "in_progress", repository=TEMPLATE, run_id=70, name=shard.format(1),
                  runner="fc-ci-elsewhere-1", steps=[{"started_at": iso(0)}])
        self.send(1, "queued", repository=TEMPLATE, run_id=70, name=shard.format(8), created_at=iso(0))
        await self.settle()
        runner = self.only_vm()
        self.assertEqual(runner.repository, TEMPLATE)
        runner.online_t = self.clock()
        for _ in range(4):  # the guard and reporter read /status.json every 15 s
            self.clock.advance(15)
            self.sched.status()
        self.assertGreaterEqual(self.sched.jobs[1].held_s, self.sched.cfg.held_proof_s)
        self.host.snap["mem_psi"] = 99.0  # no replacement VM: shard 8 stays uncovered
        late = int(self.clock() - scheduler_test.T0)
        self.send(3, "queued", repository=TEMPLATE, run_id=71, created_at=iso(late))
        self.send(3, "in_progress", repository=TEMPLATE, run_id=71, runner=runner.runner_name,
                  steps=[{"started_at": iso(late + 1)}])
        await self.settle()
        # A codepress job of the same run id and matrix name finishes: not app-template's matrix.
        self.send(20, "in_progress", run_id=70, name=shard.format(2), runner="fc-ci-elsewhere-2",
                  steps=[{"started_at": iso(late)}])
        self.send(20, "completed", run_id=70, name=shard.format(2), runner="fc-ci-elsewhere-2", conclusion="success",
                  completed_at=iso(late + 2), steps=[{"started_at": iso(late)}])
        await self.settle()
        self.assertEqual(self.sched.jobs[20].status, "completed")
        for _ in range(20):
            self.clock.advance(15)
            status = json.loads(json.dumps(self.sched.status(), default=str))
        small = status["repositories"][TEMPLATE]["queue"]["small"]
        self.assertEqual((small["queued"], small["idle_runners"], small["unserved"]), (1, 0, 1))
        self.assertIsNone(small["oldest_unserved_s"])
        self.assertEqual((status["queue"]["small"]["queued"], status["queue"]["small"]["oldest_unserved_s"]), (0, None))
        # App-template's shard 1 finishes: GitHub may let shard 8 go, so its wait counts from that finish.
        done = int(self.clock() - scheduler_test.T0)
        self.send(10, "completed", repository=TEMPLATE, run_id=70, name=shard.format(1), runner="fc-ci-elsewhere-1",
                  conclusion="success", completed_at=iso(done), steps=[{"started_at": iso(0)}])
        await self.settle()
        self.clock.advance(95)
        status = json.loads(json.dumps(self.sched.status(), default=str))
        self.assertEqual(status["repositories"][TEMPLATE]["queue"]["small"]["oldest_unserved_s"],
                         self.clock() - (scheduler_test.T0 + done))
        self.assertEqual((status["queue"]["small"]["queued"], status["queue"]["small"]["oldest_unserved_s"]), (0, None))

    async def sched_send_and_settle(self, job_id, repository, **kwargs):
        self.send(job_id, "queued", repository=repository, **kwargs)
        await self.settle()

    async def test_app_template_runners_never_online_never_throttle_codepress(self):
        # F6: app-template's runners never come online (a runner problem of its own). Its breaker holds app-template
        # and shows under `repositories`; codepress's breaker, runner-health windows and creates are untouched, and
        # the guard gets no runners_never_online flag.
        for job_id in range(1, 8):
            self.send(job_id, "queued", repository=TEMPLATE, run_id=70)
        await self.logged(self.settle())
        template_vms = [vm for vm in self.sched.vms if vm.repository == TEMPLATE and vm.state == "assigned"]
        self.assertGreaterEqual(len(template_vms), self.sched.cfg.never_online_threshold)
        self.network.registered[TEMPLATE] = []  # registered at GitHub, never online
        self.clock.advance(self.sched.cfg.runner_never_online_s + 1)
        await self.logged(self.sched.check_online())
        await self.sched.idle()
        template = self.sched.signals(TEMPLATE)
        self.assertGreaterEqual(template.never_online_streak["small"], self.sched.cfg.never_online_threshold)
        self.assertTrue(self.sched.held("small", TEMPLATE))
        self.assertEqual((self.sched.never_online_streak["small"], self.sched.never_online_until["small"]), (0, 0.0))
        status = json.loads(json.dumps(self.sched.status(), default=str))
        self.assertFalse(status["admission"]["runner_failure_hold"]["small"])
        self.assertTrue(status["repositories"][TEMPLATE]["runner_failure_hold"]["small"])
        self.assertEqual(status["runner_health_windows"]["300"]["small"]["runner_never_online"], 0)
        self.assertGreaterEqual(status["repositories"][TEMPLATE]["runner_health_windows"]["300"]["small"]
                                ["runner_never_online"], self.sched.cfg.never_online_threshold)
        self.assertEqual([reason for reason in self.guard_reasons() if "never_online" in reason], [])
        # Codepress is not throttled: its job gets a runner of its own straight away.
        self.assertFalse(self.sched.held("small", REPO))
        self.send(100, "queued")
        await self.logged(self.settle())
        self.assertIn(("assigned", REPO), [(vm.state, vm.repository) for vm in self.sched.vms])
        self.assertGreater(self.sched.router_headroom(REPO).get("small", 0), 0)

    async def test_app_template_recovers_through_one_probe_after_its_breaker_trips(self):
        # F7: once app-template's breaker trips and its backoff ends, one probe runner is minted at app-template (not
        # bounced back to ready by its own re-armed backoff), the next waits for that probe, and the probe coming
        # online closes the breaker.
        for job_id in range(1, 8):
            self.send(job_id, "queued", repository=TEMPLATE, run_id=70)
        await self.logged(self.settle())
        self.network.registered[TEMPLATE] = []
        self.clock.advance(self.sched.cfg.runner_never_online_s + 1)
        await self.logged(self.sched.check_online())
        await self.sched.idle()
        template = self.sched.signals(TEMPLATE)
        self.assertGreaterEqual(template.never_online_streak["small"], self.sched.cfg.never_online_threshold)
        self.assertEqual([vm for vm in self.sched.vms if vm.repository == TEMPLATE and vm.state in scheduler.CLAIMED], [])
        mints = len(self.network.paths("POST", f"/repos/{TEMPLATE}/actions/runners/generate-jitconfig"))
        self.clock.advance(template.never_online_until["small"] - self.clock() + 1)
        await self.logged(self.settle())
        probes = [vm for vm in self.sched.vms if vm.repository == TEMPLATE and vm.state in scheduler.CLAIMED]
        self.assertEqual([vm.state for vm in probes], ["assigned"])  # minted, one at a time
        self.assertEqual(len(self.network.paths("POST", f"/repos/{TEMPLATE}/actions/runners/generate-jitconfig")),
                         mints + 1)
        self.assertGreater(template.never_online_until["small"], self.clock())  # the next probe waits for this one
        self.network.registered[TEMPLATE] = [{"id": 2, "name": probes[0].runner_name, "status": "online", "busy": False}]
        await self.logged(self.sched.check_online())
        await self.sched.idle()
        self.assertEqual((template.never_online_streak["small"], template.never_online_until["small"]), (0, 0.0))
        self.assertFalse(self.sched.held("small", TEMPLATE))

    async def test_a_held_repositorys_stuck_jobs_take_no_room_from_codepress(self):
        # F9: app-template's mints are refused, so the planner creates nothing for its queued jobs. They must not
        # count in the room /place reads for codepress's run: that room is the room with no app-template jobs.
        self.sched = self.make(repositories=self.repositories, backoff_min_s=1000.0, backoff_max_s=1000.0)
        self.network.refuse_mint[TEMPLATE] = 403
        self.send(1, "queued", repository=TEMPLATE, run_id=70, labels=MEDIUM)
        await self.logged(self.settle())
        self.assertTrue(self.sched.held("medium", TEMPLATE))  # its first mint was refused: it waits out its backoff
        for job_id in range(2, 40):
            self.send(job_id, "queued", repository=TEMPLATE, run_id=70, labels=MEDIUM)
        await self.logged(self.settle())
        self.assertEqual(self.sched.count("medium", scheduler.PIPELINE), 1)  # nothing is created for them
        room = self.sched.router_headroom(REPO)
        stuck = {job_id: job for job_id, job in self.sched.jobs.items() if job.repository == TEMPLATE}
        for job_id in stuck:
            del self.sched.jobs[job_id]
        self.assertEqual(room, self.sched.router_headroom(REPO))  # the same VMs, without app-template's jobs
        self.sched.jobs.update(stuck)
        self.sched.repository_backoff.clear()  # app-template served again: its jobs are what the planner creates for
        self.assertFalse(self.sched.held("medium", TEMPLATE))
        self.assertNotEqual(self.sched.router_headroom(REPO), room)  # then they do take room

    async def test_a_runner_online_clears_the_primarys_breaker_but_never_another_repositorys(self):
        # An app-template runner coming online proves the host can bring a small runner online, so it clears
        # codepress's tripped breaker. The other way round it does not: codepress's runner coming online leaves
        # app-template's breaker as it was (repository breakers stay separate except toward the primary).
        def runner(n, repository):
            return scheduler.Vm(id=f"v{n}", kind="small", state="assigned", runner_name=f"r{n}",
                                created_t=self.clock(), repository=repository)
        for n in range(self.sched.cfg.never_online_threshold):
            self.sched.runner_never_online(runner(n, REPO), self.clock())
            self.sched.runner_never_online(runner(100 + n, TEMPLATE), self.clock())
        template = self.sched.signals(TEMPLATE)
        tripped = (template.never_online_streak["small"], template.never_online_until["small"],
                   template.never_online_delay["small"])
        self.assertGreaterEqual(tripped[0], self.sched.cfg.never_online_threshold)
        self.assertGreater(tripped[1], self.clock())
        self.sched.runner_online(runner(51, REPO), self.clock())
        self.assertEqual((self.sched.never_online_streak["small"], self.sched.never_online_until["small"]), (0, 0.0))
        self.assertEqual((template.never_online_streak["small"], template.never_online_until["small"],
                          template.never_online_delay["small"]), tripped)
        # Codepress tripped again: app-template's runner coming online clears both.
        for n in range(self.sched.cfg.never_online_threshold):
            self.sched.runner_never_online(runner(200 + n, REPO), self.clock())
        self.assertGreater(self.sched.never_online_until["small"], self.clock())
        self.sched.runner_online(runner(52, TEMPLATE), self.clock())
        self.assertEqual((template.never_online_streak["small"], template.never_online_until["small"]), (0, 0.0))
        self.assertEqual((self.sched.never_online_streak["small"], self.sched.never_online_until["small"],
                          self.sched.never_online_delay["small"]), (0, 0.0, 0.0))

    async def test_another_repositorys_in_flight_burst_holds_one_step_and_leaves_the_primary_alone(self):
        # For app-template's own breaker: runners booting at its trip do not escalate it, a failed probe does,
        # and none of it touches codepress's breaker.
        booted = self.clock() - 60
        def runner(n, assigned_t):
            return scheduler.Vm(id=f"v{n}", kind="small", state="assigned", runner_name=f"r{n}",
                                created_t=assigned_t, assigned_t=assigned_t, repository=TEMPLATE)
        for n in range(self.sched.cfg.never_online_threshold + 20):
            self.sched.runner_never_online(runner(n, booted), self.clock())
            self.clock.advance(5)
        template = self.sched.signals(TEMPLATE)
        self.assertEqual(template.never_online_delay["small"], self.sched.cfg.never_online_backoff_s)
        self.assertLess(template.never_online_until["small"],
                        template.never_online_hold_t["small"] + self.sched.cfg.never_online_backoff_s + 1)
        self.clock.advance(template.never_online_until["small"] - self.clock())
        probe_at = self.clock()
        self.clock.advance(self.sched.cfg.runner_never_online_s)
        self.sched.runner_never_online(runner(99, probe_at), self.clock())
        self.assertEqual(template.never_online_delay["small"], 2 * self.sched.cfg.never_online_backoff_s)
        self.assertEqual((self.sched.never_online_streak["small"], self.sched.never_online_until["small"],
                          self.sched.never_online_delay["small"], self.sched.never_online_hold_t["small"]),
                         (0, 0.0, 0.0, 0.0))

    async def test_placement_estimates_follow_the_shared_first_come_pool(self):
        # Ready VMs go to the oldest unserved jobs across repositories (claim_local), so an app-template run's wait
        # counts codepress's backlog too; codepress's run counts its own backlog only, never app-template's.
        seen = {}
        self.sched.router.place = lambda request, unserved, **kwargs: seen.update(unserved=dict(unserved)) or {}
        self.sched.router.config["enabled"] = True
        held = self.make(repositories=self.repositories, backoff_min_s=1000.0, backoff_max_s=1000.0)
        held.router.place, held.router.config["enabled"] = self.sched.router.place, True
        self.sched = held
        self.network.refuse_mint[REPO] = self.network.refuse_mint[TEMPLATE] = 403  # nobody's jobs get runners
        for job_id in range(1, 4):
            self.send(job_id, "queued")
        for job_id in range(10, 12):
            self.send(job_id, "queued", repository=TEMPLATE, run_id=70)
        await self.logged(self.settle())
        views = self.sched.queue_views(self.clock())
        self.assertEqual((views[REPO]["small"]["unserved"], views[TEMPLATE]["small"]["unserved"]), (3, 2))
        body = {"run_id": "80", "run_attempt": "1", "workflow": "CI", "counts": {"small": 1}}
        self.sched._place_authenticated(body, trusted=True, primary=False, repository=TEMPLATE)
        self.assertEqual(seen["unserved"]["small"], 5)  # behind every repository's backlog
        self.sched._place_authenticated({**body, "run_id": "81"}, trusted=True)
        self.assertEqual(seen["unserved"]["small"], 3)  # codepress: its own backlog only

    async def test_a_runner_of_a_repository_no_longer_configured_is_retired(self):
        # config.json dropped a repository while one of its runners was idle: adopted, it serves nothing here.
        self.fcd.vms["vm-gone"] = {"class": "small", "state": "assigned"}
        row = {**MAIN_STATE["vms"][1], "id": "vm-gone", "repository": "acme/gone", "runner_id": 55,
               "guest_ip": "172.31.240.9"}
        (self.tmp / "state.json").write_text(json.dumps({**MAIN_STATE, "vms": [row]}))
        self.sched.state_path = self.tmp / "state.json"
        await self.sched.adopt()
        [vm] = self.sched.vms
        self.clock.advance(self.sched.cfg.orphan_s + 1)
        vm.assigned_t = 0.0
        self.sched.reap(self.clock())
        await self.sched.idle()
        self.assertIn(vm.state, ("destroying", "gone"))
        self.assertEqual(self.network.paths("DELETE", "runners"), ["/repos/acme/gone/actions/runners/55"])

    async def test_the_reconcile_lists_and_sweeps_each_repositorys_runners(self):
        orphan = {"id": 77, "name": scheduler.RUNNER_PREFIX + "f" * 32, "status": "offline", "busy": False}
        self.network.registered = {REPO: [], TEMPLATE: [orphan]}
        await self.sched.reconcile()
        self.assertEqual(self.network.paths("GET", r"/actions/runners\?"),
                         [f"/repos/{REPO}/actions/runners?per_page=100&page=1",
                          f"/repos/{TEMPLATE}/actions/runners?per_page=100&page=1"])
        self.assertEqual(self.network.paths("DELETE", "runners"), [f"/repos/{TEMPLATE}/actions/runners/77"])
        self.assertEqual({path.split("/actions/")[0] for path in self.network.paths("GET", r"/runs\?status=")},
                         {f"/repos/{REPO}", f"/repos/{TEMPLATE}"})
        self.assertIsNotNone(self.sched.reconciled_at)

    async def test_one_repositorys_failed_listing_does_not_fail_the_reconcile(self):
        orphan = {"id": 77, "name": scheduler.RUNNER_PREFIX + "f" * 32, "status": "offline", "busy": False}
        self.network.registered = {REPO: [orphan]}
        self.network.down.add(TEMPLATE)
        events = await self.logged(self.sched.reconcile())
        self.assertIsNotNone(self.sched.reconciled_at)  # the route guard's reconcile age stays fresh for codepress
        self.assertIn("reconcile_repository_failed", [e["event"] for e in events])
        self.assertEqual((self.sched.counters["reconcile_failed"], self.sched.counters["reconcile_repository_failed"]),
                         (0, 1))
        self.assertEqual(self.network.paths("DELETE", "runners"), [f"/repos/{REPO}/actions/runners/77"])
        self.assertEqual(self.guard_service(), [])

    async def test_the_stall_rule_counts_both_repositories_starts_and_the_primarys_waits(self):
        # The route guard's reader over this scheduler's real /status.json: a job of app-template that started, one that waits.
        self.send(2, "queued", repository=TEMPLATE)
        await self.settle()
        [vm] = self.sched.vms
        now = iso(self.clock() - scheduler_test.T0)
        self.send(2, "in_progress", repository=TEMPLATE, runner=vm.runner_name, steps=[{"started_at": now}])
        self.host.snap["mem_available_gib"] = 1.0  # no room for another VM
        self.send(1, "queued")
        self.send(3, "queued", repository=TEMPLATE, labels=MEDIUM)
        await self.settle()
        self.clock.advance(200)
        status = json.loads(json.dumps(self.sched.status()))
        view = route_guard.read_starts(status, ("small", "medium"))
        self.assertEqual((view.bound, view.bound_600), ({"small": 1, "medium": 0}, 1))
        self.assertEqual(view.waits, {"small": 200.0, "medium": None})
        self.assertEqual((status["starts"]["oldest_wait_s"], status["starts"]["since_last_start_s"]), (200.0, 200.0))

    def guard_service(self):
        """What the route guard reads from this scheduler's status: the reasons it would pull the routes for."""
        import route_guard
        status = json.loads(json.dumps(self.sched.status(), default=str))
        service, _immediate = route_guard.judge(route_guard_config(), status)
        return [reason for reason in service if reason == "scheduler_reconcile_stale"]

    async def test_the_primarys_failed_listing_fails_the_reconcile_as_before(self):
        # Multi-repository serving changes nothing for the primary: its failed listing fails the reconcile, the reconcile age is not
        # advanced, and the route guard sees it go stale exactly as with one repository. The other repository is
        # still reconciled meanwhile.
        outcomes = {}
        for repositories in ((REPO,), (REPO, TEMPLATE)):
            self.network = FakeNetwork()
            self.sched = self.make(repositories=repositories)
            self.network.down.add(REPO)
            events = await self.logged(self.sched.reconcile())
            self.clock.advance(1000)
            outcomes[repositories] = (self.sched.reconciled_at, self.sched.counters["reconcile_failed"],
                                      [e["event"] for e in events if e["event"].startswith("reconcile")],
                                      self.network.paths("DELETE", "runners"), self.guard_service())
            self.clock.advance(-1000)
        self.assertEqual(outcomes[(REPO,)], (None, 1, ["reconcile_failed"], [], ["scheduler_reconcile_stale"]))
        self.assertEqual(outcomes[(REPO, TEMPLATE)], outcomes[(REPO,)])
        self.assertTrue(self.network.paths("GET", f"/repos/{TEMPLATE}/actions/runs"))  # app-template was still read

    async def test_a_failed_job_lookup_fails_the_reconcile_only_for_the_primary(self):
        # A tracked job missing from its repository's listing is looked up on its own. App-template's failed lookup
        # is logged like its failed listing: the reconcile stays fresh for codepress and the job waits for the next
        # look. Codepress's failed lookup fails the reconcile exactly as with one repository.
        self.network.job_lookup_fails.add(TEMPLATE)
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        await self.logged(self.settle())
        events = await self.logged(self.sched.reconcile())
        self.assertIsNotNone(self.sched.reconciled_at)
        self.assertEqual((self.sched.counters["reconcile_failed"], self.sched.counters["reconcile_repository_failed"]),
                         (0, 1))
        self.assertIn("reconcile_repository_failed", [e["event"] for e in events])
        self.assertIn(1, self.sched.jobs)  # not dropped: looked up again next time
        self.assertEqual(self.guard_service(), [])
        outcomes = {}
        for repositories in ((REPO,), (REPO, TEMPLATE)):
            self.network = FakeNetwork()
            self.network.job_lookup_fails.add(REPO)
            self.sched = self.make(repositories=repositories)
            self.send(2, "queued")
            await self.logged(self.settle())
            events = await self.logged(self.sched.reconcile())
            outcomes[repositories] = (self.sched.reconciled_at, self.sched.counters["reconcile_failed"],
                                      [e["event"] for e in events if e["event"].startswith("reconcile")])
        self.assertEqual(outcomes[(REPO,)], (None, 1, ["reconcile_failed"]))
        self.assertEqual(outcomes[(REPO, TEMPLATE)], outcomes[(REPO,)])

    async def test_a_failed_listing_does_not_make_that_repositorys_runners_look_unregistered(self):
        # The online check reads each repository's runners. A failed listing is not a list without the runner: the
        # VM is kept, not released as never online, and the class is not held back for the other repositories.
        self.sched.cfg.warm = {"small": 1}
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        await self.settle()
        template = next(vm for vm in self.sched.vms if vm.repository == TEMPLATE)
        primary = next(vm for vm in self.sched.vms if vm.repository == REPO)
        self.network.down.add(TEMPLATE)
        self.network.registered = {REPO: [{"id": 1, "name": primary.runner_name, "status": "online", "busy": False}]}
        self.clock.advance(self.sched.cfg.runner_online_s + 1)
        await self.logged(self.sched.check_online())
        self.assertIsNotNone(primary.online_t)
        self.assertIsNone(template.online_t)
        self.assertFalse(template.releasing)
        self.assertIn(template, self.sched.vms)
        self.assertEqual(self.sched.never_online_streak["small"], 0)
        self.assertEqual(self.sched.counters["runners_listing_repository_failed"], 1)
        # Next look, with app-template readable again, the runner is online.
        self.network.down.discard(TEMPLATE)
        self.network.registered[TEMPLATE] = [{"id": 2, "name": template.runner_name, "status": "online", "busy": False}]
        await self.sched.check_online()
        self.assertIsNotNone(template.online_t)
        # With the primary's listing failing, the check fails as it always did: nothing is judged.
        self.network.down.add(REPO)
        before = self.sched.counters["online_check_failed"]
        await self.logged(self.sched.check_online())
        self.assertEqual(self.sched.counters["online_check_failed"], before + 1)


def route_guard_config():
    import route_guard
    return route_guard.Config(repo=REPO, app={}, root=Path("."), status_url="http://127.0.0.1/status.json")


class PriorityTests(RepositoriesCase):
    """#27054: waiting jobs are served by (priority, age); a repository never holds more than its max_vms of a class.
    Here app-template is at the lowest priority with a cap of 2 small VMs, as the server is configured after install."""

    policies = {"repository_priority": {TEMPLATE: -10}, "repository_max_vms": {TEMPLATE: {"small": 2}}}

    async def ready_vm(self):
        """One booted, unminted small VM, before any job is queued (no planning pass runs until the test asks)."""
        self.sched.create("small")
        await self.sched.idle()
        [vm] = self.sched.vms
        self.assertEqual((vm.state, vm.repository), ("ready", None))
        return vm

    async def queue(self, *jobs):
        """Queue (job id, repository) in order, a minute apart, and let their runs be verified (trusted)."""
        for job_id, repository in jobs:
            self.send(job_id, "queued", repository=repository, run_id=70 if repository == TEMPLATE else 7)
            self.clock.advance(60)
        await self.sched.idle()
        self.assertTrue(all(self.sched.jobs[job_id].trusted for job_id, _ in jobs))

    async def test_a_codepress_job_gets_the_ready_vm_before_an_older_app_template_job(self):
        for policies in (self.policies, {}):  # set as after install, and a config without the fields
            with self.subTest(policies=policies):
                self.sched = self.make(repositories=self.repositories, **policies)
                ready = await self.ready_vm()
                await self.queue((1, TEMPLATE), (2, REPO))  # app-template's job is the older one
                self.assertEqual(self.sched.repositories_view(self.clock(), self.sched.queue_views(self.clock()))
                                 [TEMPLATE]["waiting"]["priority"]["small"], 1)
                self.sched.claim_local("small", [ready])
                await self.sched.idle()
                self.assertEqual((ready.state, ready.repository), ("assigned", REPO))
                self.assertEqual([path for path, _ in self.mints()][-1:],
                                 [f"/repos/{REPO}/actions/runners/generate-jitconfig"])

    async def test_an_app_template_job_alone_gets_the_ready_vm(self):
        # No starvation: with no codepress job waiting, the lowest priority is served at once.
        ready = await self.ready_vm()
        await self.queue((1, TEMPLATE))
        self.sched.claim_local("small", [ready])
        await self.sched.idle()
        self.assertEqual((ready.state, ready.repository), ("assigned", TEMPLATE))
        view = self.sched.repositories_view(self.clock(), self.sched.queue_views(self.clock()))[TEMPLATE]
        self.assertEqual(view["waiting"], {"priority": {"small": 0, "medium": 0, "large": 0, "fast": 0},
                                           "max_vms": {"small": 0, "medium": 0, "large": 0, "fast": 0}})

    async def test_app_template_at_its_cap_waits_while_ready_vms_go_to_codepress(self):
        await self.queue((1, TEMPLATE), (2, TEMPLATE), (3, TEMPLATE))
        await self.settle()
        # Two VMs are created and minted for it; its third job wants none (no VM is booted for it) and stays queued.
        self.assertEqual(sorted((vm.state, vm.repository) for vm in self.sched.vms), [("assigned", TEMPLATE)] * 2)
        self.assertEqual(self.sched.missing_local("small"), 0)
        self.assertNotIn("small", self.sched.oldest_unserved(["small"]))
        self.assertEqual(self.sched.jobs[3].status, "queued")
        # A ready VM is not given to it either.
        self.sched.create("small")
        await self.sched.idle()
        [ready] = [vm for vm in self.sched.vms if vm.state == "ready"]
        self.sched.claim_local("small", [ready])
        await self.sched.idle()
        self.assertEqual((ready.state, ready.repository), ("ready", None))
        status = self.sched.status()["repositories"][TEMPLATE]
        self.assertEqual((status["priority"], status["primary_priority"], status["max_vms"]), (-10, 1, {"small": 2}))
        self.assertEqual((status["waiting"]["max_vms"]["small"], status["waiting"]["priority"]["small"]), (1, 0))
        # A codepress job gets it.
        await self.queue((4, REPO))
        self.sched.claim_local("small", [ready])
        await self.sched.idle()
        self.assertEqual((ready.state, ready.repository), ("assigned", REPO))
        # Once one of its runs finishes, app-template is under its cap again and its waiting job gets a VM.
        [first] = [vm for vm in self.sched.vms if vm.repository == TEMPLATE][:1]
        self.send(1, "in_progress", repository=TEMPLATE, run_id=70, runner=first.runner_name, steps=[{"started_at": iso(10)}])
        self.send(1, "completed", repository=TEMPLATE, run_id=70, runner=first.runner_name, conclusion="success",
                  completed_at=iso(20), steps=[{"started_at": iso(10)}])
        await self.settle()
        held = [vm for vm in self.sched.vms if vm.repository == TEMPLATE and vm.state in scheduler.CLAIMED]
        self.assertEqual(len(held), 2)
        for vm in held:  # GitHub lists them online, so both cover its two queued jobs and nothing waits on the cap
            vm.online_t = self.clock()
        self.assertEqual(self.sched.status()["repositories"][TEMPLATE]["waiting"]["max_vms"]["small"], 0)

    async def test_place_answers_server_for_a_repository_with_hosted_off(self):
        # Template branches cut before the template's route change still run the old route job; with `"hosted": false` its
        # runs are never sent to paid runners, however long the wait or with the guard's health off. Codepress still is.
        self.sched = self.make(repositories=self.repositories, repository_hosted_off=(TEMPLATE,), **self.policies)
        self.sched.router.config.update(enabled=True, max_wait_s=1)
        self.sched.router_headroom = lambda repository=None: {}
        self.sched.router_capacity = lambda unserved, repository=None: {}
        (self.tmp / "guard").mkdir(exist_ok=True)
        for job_id in range(1, 40):  # a backlog nobody can serve within max_wait_s
            self.send(job_id, "queued")
        await self.sched.idle()
        for health in ("on", "off"):
            with self.subTest(health=health):
                (self.tmp / "guard" / "state.json").write_text(json.dumps({"desired": health}))
                body = {"run_id": f"9{len(health)}", "run_attempt": "1", "workflow": "CI", "counts": {"small": 3}}
                (status, template), _ = self.sched._place_authenticated(body, trusted=True, primary=False,
                                                                        repository=TEMPLATE)
                self.assertEqual(template["routes"]["small"], {**template["routes"]["small"], "route": "server",
                                                                "reason": "repository_hosted_off"})
                (status, codepress), _ = self.sched._place_authenticated({**body, "run_id": f"8{len(health)}"},
                                                                         trusted=True)
                self.assertEqual(codepress["routes"]["small"]["route"], "hosted")
        self.assertFalse(self.sched.status()["repositories"][TEMPLATE]["hosted"])

    async def test_the_planner_orders_a_codepress_class_before_an_older_app_template_class(self):
        # A medium codepress job is younger than app-template's small one, yet comes first in the planner's order, so
        # a growth refusal of codepress's VM holds app-template's back, never the other way round.
        await self.queue((1, TEMPLATE))
        self.send(2, "queued", run_id=7, labels=MEDIUM)
        await self.sched.idle()
        oldest = self.sched.oldest_unserved(["small", "medium"])
        self.assertLess(oldest["medium"], oldest["small"])
        self.assertEqual(oldest["medium"], self.sched.jobs[2].queued_at)
        cfg = self.sched.cfg
        snap = {"mem_available_gib": 1000.0, "mem_psi": 0.0, "cpu_psi": 0.0, "slice_high": None, "slice_max": None,
                "slice_current": None}
        with mock.patch.object(scheduler, "admission", side_effect=lambda _cfg, _snap, _pending, _starting, kind, *rest:
                               "slice_growth" if kind == "medium" and rest else None):
            creates, refused = scheduler.plan_creates(cfg, snap, {"small": 1, "medium": 1}, oldest, [], [], {})
        self.assertEqual((creates, refused), ([], ["slice_growth", "slice_growth"]))  # small waits behind medium


class FloorTests(RepositoriesCase):
    """#27139: app-template, still at the lowest priority, has a floor of 2 small VMs: while it holds fewer, its oldest
    queued jobs go ahead of codepress's for the next ready VMs. Above the floor, plain priority order."""

    policies = {"repository_priority": {TEMPLATE: -10}, "repository_max_vms": {TEMPLATE: {"small": 12}},
                "repository_min_vms": {TEMPLATE: {"small": 2}}}
    queue = PriorityTests.queue

    async def ready_vms(self, count):
        """`count` booted, unminted small VMs (no planning pass runs until the test asks)."""
        for _ in range(count):
            self.sched.create("small")
        await self.sched.idle()
        ready = [vm for vm in self.sched.vms if vm.state == "ready"]
        self.assertEqual(len(ready), count)
        return ready

    def assigned(self):
        return sorted(vm.repository for vm in self.sched.vms if vm.state in scheduler.CLAIMED)

    async def test_under_its_floor_app_template_gets_two_of_four_ready_vms_for_its_two_oldest_jobs(self):
        ready = await self.ready_vms(4)
        await self.queue(*[(job_id, REPO) for job_id in range(1, 11)], *[(job_id, TEMPLATE) for job_id in range(11, 16)])
        wants, _capped = self.sched.local_wants("small")
        oldest = sorted(self.sched.jobs[job_id].queued_at for job_id in range(11, 16))[:2]
        self.assertEqual([(rank, at, repository) for _warm, rank, at, _order, repository in wants[:2]],
                         [(-1, oldest[0], TEMPLATE), (-1, oldest[1], TEMPLATE)])
        # The rest keep plain priority: codepress's oldest next, app-template's other three last.
        self.assertEqual([repository for *_key, repository in wants[2:4]], [REPO, REPO])
        self.assertEqual([entry[2] for entry in wants[2:4]], sorted(self.sched.jobs[j].queued_at for j in (1, 2)))
        self.assertEqual([entry[-1] for entry in wants[-3:]], [TEMPLATE] * 3)
        self.sched.claim_local("small", ready)
        await self.sched.idle()
        self.assertEqual(self.assigned(), sorted([REPO, REPO, TEMPLATE, TEMPLATE]))
        status = self.sched.status()["repositories"]
        self.assertEqual(status[TEMPLATE]["min_vms"], {"small": 2})
        # At its floor now, its three remaining jobs wait behind codepress's again.
        self.assertTrue(all(entry[1] >= 0 for entry in self.sched.local_wants("small")[0]))

    async def test_at_its_floor_app_template_gets_no_ready_vm_while_codepress_jobs_wait(self):
        first = await self.ready_vms(2)
        await self.queue((1, TEMPLATE), (2, TEMPLATE))
        self.sched.claim_local("small", first)
        await self.sched.idle()
        self.assertEqual(self.sched.holding("small", TEMPLATE), 2)
        ready = await self.ready_vms(4)
        await self.queue((3, TEMPLATE), (4, TEMPLATE), (5, TEMPLATE), *[(job_id, REPO) for job_id in range(6, 16)])
        self.sched.claim_local("small", ready)
        await self.sched.idle()
        self.assertEqual(self.assigned(), sorted([REPO] * 4 + [TEMPLATE] * 2))

    async def test_a_floor_with_no_queued_jobs_holds_no_vm_back(self):
        ready = await self.ready_vms(4)
        await self.queue(*[(job_id, REPO) for job_id in range(1, 11)])
        self.sched.claim_local("small", ready)
        await self.sched.idle()
        self.assertEqual(self.assigned(), [REPO] * 4)
        # With fewer codepress jobs than ready VMs, the spare ones stay unminted for whoever queues next.
        self.sched = self.make(repositories=self.repositories, **self.policies)
        ready = await self.ready_vms(4)
        await self.queue((1, REPO), (2, REPO))
        self.sched.claim_local("small", ready)
        await self.sched.idle()
        self.assertEqual(self.assigned(), [REPO] * 2)
        self.assertEqual(sorted((vm.state, vm.repository) for vm in ready if vm.state == "ready"), [("ready", None)] * 2)

    async def test_a_floor_never_lifts_the_warm_target(self):
        # Only the primary has a warm target; a floor of its own bumps its queued jobs, never its warm entries.
        self.sched = self.make(repositories=self.repositories, warm={"small": 2}, repository_min_vms={REPO: {"small": 2}})
        wants, _ = self.sched.local_wants("small")
        self.assertEqual([entry[:2] for entry in wants], [(True, 0), (True, 0)])
        await self.queue((1, REPO))
        wants, _ = self.sched.local_wants("small")
        self.assertEqual([entry[:2] for entry in wants], [(False, -1), (True, 0), (True, 0)])

    async def test_a_floor_above_max_vms_is_clamped_to_it(self):
        sched = self.make(repositories=self.repositories, repository_max_vms={TEMPLATE: {"small": 1}},
                          repository_min_vms={TEMPLATE: {"small": 5, "medium": 1}})
        self.assertEqual(sched.min_vms, {TEMPLATE: {"small": 1, "medium": 1}})


    def trip_primary(self, streak=12, delay=3600.0, until=None):
        """Codepress's small breaker tripped, as it once did (streak 12, delay 3600 s); its hold ended unless `until`."""
        self.sched.never_online_streak["small"] = streak
        self.sched.never_online_delay["small"] = delay
        self.sched.never_online_until["small"] = self.clock() - 1 if until is None else until

    def runner(self, n, repository):
        return scheduler.Vm(id=f"v{n}", kind="small", state="assigned", runner_name=f"r{n}",
                            created_t=self.clock(), repository=repository)

    async def test_the_primarys_probe_claimed_for_app_template_clears_the_primarys_breaker_once_online(self):
        # Codepress's hold ends, so plan() creates one probe (and create() re-arms codepress's hold); app-template,
        # under its floor, takes that VM. The probe coming online at app-template clears codepress's breaker, and the
        # next plan wants more than the one probe VM.
        self.trip_primary()
        await self.queue((1, TEMPLATE), (2, TEMPLATE), *[(job_id, REPO) for job_id in range(3, 8)])
        self.trip_primary()  # queue() advanced the clock: the hold is over when planning starts
        await self.logged(self.settle())
        [probe] = [vm for vm in self.sched.vms if vm.kind == "small"]
        self.assertEqual((probe.state, probe.repository), ("assigned", TEMPLATE))
        self.assertEqual(self.sched.never_online_streak["small"], 12)
        self.assertGreater(self.sched.never_online_until["small"], self.clock())  # re-armed by the probe's create()
        self.network.registered[TEMPLATE] = [{"id": 2, "name": probe.runner_name, "status": "online", "busy": False}]
        logged = await self.logged(self.sched.check_online())
        await self.sched.idle()
        self.assertEqual((self.sched.never_online_streak["small"], self.sched.never_online_until["small"],
                          self.sched.never_online_delay["small"]), (0, 0.0, 0.0))
        self.assertIn({"kind": "small", "streak": 12, "repository": TEMPLATE},
                      [{k: row.get(k) for k in ("kind", "streak", "repository")} for row in logged
                       if row.get("event") == "never_online_cleared"])
        self.sched.plan(self.clock())
        self.assertGreater(self.sched.last_decision["wanted"].get("small", 0), 1)

    async def test_a_probe_that_never_comes_online_keeps_the_primarys_breaker_tripped(self):
        # As before the never-online breaker fix: codepress's own probe failing doubles its delay, capped at the max; a probe that went to
        # app-template and failed counts for app-template alone and leaves codepress's hold as create() re-armed it.
        self.trip_primary(delay=600.0)
        self.sched.runner_never_online(self.runner(1, REPO), self.clock())
        self.assertEqual(self.sched.never_online_streak["small"], 13)
        self.assertEqual(self.sched.never_online_delay["small"], 1200.0)
        self.assertEqual(self.sched.never_online_until["small"], self.clock() + 1200.0)
        self.trip_primary()
        self.sched.runner_never_online(self.runner(2, REPO), self.clock())
        self.assertEqual(self.sched.never_online_delay["small"], self.sched.cfg.never_online_backoff_max_s)
        self.assertEqual(self.sched.never_online_until["small"], self.clock() + self.sched.cfg.never_online_backoff_max_s)
        self.trip_primary(until=self.clock() + 3600.0)
        self.sched.runner_never_online(self.runner(3, TEMPLATE), self.clock())
        self.assertEqual((self.sched.never_online_streak["small"], self.sched.never_online_until["small"],
                          self.sched.never_online_delay["small"]), (12, self.clock() + 3600.0, 3600.0))
        self.assertEqual(self.sched.signals(TEMPLATE).never_online_streak["small"], 1)

    async def test_a_breaker_loaded_from_state_json_clears_on_the_first_online_runner_of_any_repository(self):
        for repository in (TEMPLATE, REPO):
            with self.subTest(repository=repository):
                self.sched = self.make(repositories=self.repositories, **self.policies)
                self.sched.state_path = self.tmp / "state.json"
                health = {"streak": 12, "until": self.clock() + 3600.0, "delay": 3600.0,
                          "runner_never_online": [], "job_bound": []}
                self.sched.state_path.write_text(json.dumps({"v": 1, "vms": [], "runner_health": {"small": health}}))
                await self.sched.adopt()
                self.assertEqual(self.sched.never_online_streak["small"], 12)
                self.sched.runner_online(self.runner(1, repository), self.clock())
                self.assertEqual((self.sched.never_online_streak["small"], self.sched.never_online_until["small"],
                                  self.sched.never_online_delay["small"]), (0, 0.0, 0.0))

class PriorityRoomTests(RepositoriesCase):
    """#28519: while a codepress job is refused for room, no VM is started for app-template in any class (all share the
    host's memory and CPU), its min_vms floor excepted; with no codepress backlog, or admission.priority_room false,
    the planner decides exactly as before. Policies as on the server: app-template at -10, max_vms 50, min_vms 2."""

    policies = {"repository_priority": {TEMPLATE: -10}, "repository_max_vms": {TEMPLATE: {"small": 50}},
                "repository_min_vms": {TEMPLATE: {"small": 2}}}
    queue = PriorityTests.queue

    def holding_floor(self):
        """App-template already holds its floor of two small VMs, running jobs 901 and 902."""
        for n in (1, 2):
            self.sched.vms.append(scheduler.Vm(id=f"held{n}", kind="small", state="assigned", runner_name=f"held{n}",
                                               created_t=self.clock(), repository=TEMPLATE, job_id=900 + n))

    async def queue_medium(self, job_id):
        self.send(job_id, "queued", run_id=7, labels=MEDIUM)
        self.clock.advance(60)
        await self.sched.idle()
        self.assertTrue(self.sched.jobs[job_id].trusted)

    def plan(self, refuse, sched=None):
        """One plan() with admission refusing {class: reason} and allowing the rest: (creates, the decision). Creates
        are recorded, not started, so the scheduler's state stays as the test set it."""
        sched = sched or self.sched
        started = []

        def admission(_cfg, _snap, _pending, _starting, kind, *_rest):
            return refuse.get(kind)

        with mock.patch.object(scheduler, "admission", side_effect=admission), \
                mock.patch.object(sched, "create", side_effect=lambda kind, *_args, **_kw: started.append(kind)):
            sched.plan(self.clock())
        return started, json.loads(json.dumps(sched.last_decision))

    async def test_a_codepress_small_refused_for_memory_gets_no_app_template_create(self):
        self.holding_floor()
        await self.queue((1, TEMPLATE), (2, TEMPLATE), (3, REPO), (4, TEMPLATE))
        logs = []
        with mock.patch.object(scheduler, "log", side_effect=lambda event, **fields: logs.append((event, fields))):
            started, decision = self.plan({"small": "available_memory"})
        self.assertEqual(started, [])
        self.assertEqual((decision["wanted"], decision["refused"]), ({"small": 4}, ["available_memory"]))
        held = [{"repository": TEMPLATE, "class": "small", "count": 3}]
        self.assertEqual(decision["priority_room_hold"], held)
        self.assertIn(("priority_room_hold", {"holds": held}), logs)

    async def test_a_codepress_medium_refused_starts_no_app_template_small_that_would_take_its_room(self):
        self.holding_floor()
        await self.queue((1, TEMPLATE), (2, TEMPLATE))
        await self.queue_medium(3)
        started, decision = self.plan({"medium": "available_memory"})
        self.assertEqual(started, [])
        self.assertEqual(decision["refused"], ["available_memory"])
        self.assertEqual(decision["priority_room_hold"], [{"repository": TEMPLATE, "class": "small", "count": 2}])
        # Before the priority room (and with the knob off), the smaller app-template VM fitted where codepress's did not.
        self.sched = self.make(repositories=self.repositories, priority_room=False, **self.policies)
        self.holding_floor()
        await self.queue((1, TEMPLATE), (2, TEMPLATE))
        await self.queue_medium(3)
        started, decision = self.plan({"medium": "available_memory"})
        self.assertEqual(started, ["small", "small"])
        self.assertNotIn("priority_room_hold", decision)

    async def test_the_hold_ends_once_the_codepress_job_is_served_or_admitted(self):
        self.holding_floor()
        await self.queue((1, TEMPLATE))
        await self.queue_medium(2)
        logs = []
        with mock.patch.object(scheduler, "log", side_effect=lambda event, **fields: logs.append((event, fields))):
            self.assertEqual(self.plan({"medium": "available_memory"})[0], [])
            started, decision = self.plan({})  # room again: codepress's medium first, then app-template's small
        self.assertEqual(started, ["medium", "small"])
        self.assertEqual(decision["priority_room_hold"], [])
        self.assertEqual([event for event, _ in logs if event.startswith("priority_room")],
                         ["priority_room_hold", "priority_room_hold_ended"])

    async def test_with_no_codepress_backlog_app_template_creates_exactly_as_before(self):
        self.holding_floor()
        await self.queue(*[(job_id, TEMPLATE) for job_id in range(1, 6)])
        for refuse in ({}, {"medium": "available_memory"}, {"small": "slice_growth"}):
            with self.subTest(refuse=refuse):
                started, decision = self.plan(refuse)
                off = self.make(repositories=self.repositories, priority_room=False, **self.policies)
                off.vms, off.jobs = self.sched.vms, self.sched.jobs
                off_started, off_decision = self.plan(refuse, off)
                self.assertEqual(started, off_started)
                self.assertEqual(decision.pop("priority_room_hold"), [])
                self.assertEqual(decision, off_decision)
        self.assertEqual(started, [])  # the last case: small itself refused
        self.assertEqual(self.plan({"medium": "available_memory"})[0], ["small"] * 5)

    async def test_app_template_still_gets_its_min_vms_floor_under_a_hold(self):
        await self.queue((1, TEMPLATE), (2, TEMPLATE), (3, TEMPLATE), (4, TEMPLATE))
        await self.queue_medium(5)
        started, decision = self.plan({"medium": "available_memory"})
        self.assertEqual(started, ["small", "small"])  # its two oldest jobs, the floor
        self.assertEqual(decision["priority_room_hold"], [{"repository": TEMPLATE, "class": "small", "count": 2}])

    async def test_admission_priority_room_false_decides_byte_identically_to_before(self):
        def scenario(sched):
            sched.vms += [scheduler.Vm(id=f"held{n}", kind="small", state="assigned", runner_name=f"held{n}",
                                       created_t=self.clock(), repository=TEMPLATE, job_id=900 + n) for n in (1, 2)]

        self.sched = self.make(repositories=self.repositories, priority_room=False, **self.policies)
        scenario(self.sched)
        await self.queue((1, TEMPLATE), (2, TEMPLATE), (3, REPO))
        await self.queue_medium(4)
        refuse = {"medium": "available_memory"}
        started, decision = self.plan(refuse)
        # The planner as before the priority room (no priority room), given the same inputs.
        sched = self.sched
        wanted = {kind: sched.missing_local(kind) for kind in ("small", "medium")}
        with mock.patch.object(scheduler, "admission", side_effect=lambda *args: refuse.get(args[4])):
            expected = scheduler.plan_creates(sched.cfg, sched.snapshot(), wanted, sched.oldest_unserved(wanted),
                                              sched.fleet(self.clock()), sched.booting(), sched.peaks,
                                              sched.scratch_classes, [], None)
        self.assertEqual((started, decision["creates"], decision["refused"]), (expected[0], *expected))
        self.assertEqual(json.dumps(decision, sort_keys=True), json.dumps(
            {"at": self.clock(), "wanted": wanted, "creates": expected[0], "refused": expected[1]}, sort_keys=True))
        self.assertEqual(started, ["small", "small", "small"])  # codepress's small, then app-template's two

    async def test_a_codepress_job_queued_past_the_window_no_longer_holds_app_template(self):
        self.holding_floor()
        await self.queue_medium(1)
        self.clock.advance(15 * 60)  # queued 16 minutes ago: the guard's hosted fallback applies by now
        await self.queue((2, TEMPLATE))
        started, decision = self.plan({"medium": "available_memory"})
        self.assertEqual(started, ["small"])
        self.assertEqual(decision["priority_room_hold"], [])
        # The window is a setting: a longer one holds it again.
        self.sched.cfg.priority_room_max_wait_s = 3600.0
        self.assertEqual(self.plan({"medium": "available_memory"})[0], [])

    async def test_a_warm_runner_codepress_waits_on_is_not_created_for_app_template_either(self):
        # Codepress's warm target sorts after app-template's queued jobs, so a create for it would go to app-template.
        self.sched = self.make(repositories=self.repositories, warm={"small": 1}, **self.policies)
        self.holding_floor()
        await self.queue((1, TEMPLATE))
        await self.queue_medium(2)
        started, decision = self.plan({"medium": "available_memory"})
        self.assertEqual(started, [])
        # The class is held at its next create, app-template's job; codepress's own warm entry is not counted as held.
        self.assertEqual(decision["priority_room_hold"], [{"repository": TEMPLATE, "class": "small", "count": 1}])


class PriorityRoomPlannerTests(unittest.TestCase):
    """#28519, plan_creates on its own: a lower-priority create waits for a higher-priority job's turn later in the
    same round, so it never takes the room that job is then refused for."""

    def setUp(self):
        self.cfg = scheduler_test.config(".")
        self.snap = {"mem_available_gib": 1000.0, "mem_psi": 0.0, "cpu_psi": 0.0, "slice_high": None,
                     "slice_max": None, "slice_current": None}

    def entries(self, *spec):
        return [scheduler.PriorityEntry(repository, rank, floor=floor, trigger=trigger)
                for repository, rank, floor, trigger in spec]

    def test_a_lower_priority_small_waits_for_codepresss_second_medium_and_is_held_when_it_is_refused(self):
        def admission(_cfg, _snap, _pending, _starting, kind, *_rest):
            return "available_memory" if kind == "medium" and _starting >= 2 else None  # room for one medium

        wanted = {"small": 2, "medium": 2}
        oldest = {"small": 100.0, "medium": 200.0}  # codepress's small job is the oldest
        priority = {"small": self.entries((REPO, 0, False, True), (TEMPLATE, 1, False, True)),
                    "medium": self.entries((REPO, 0, False, True), (REPO, 0, False, True))}
        with mock.patch.object(scheduler, "admission", side_effect=admission):
            before = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {})
            held = []
            after = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {}, priority=priority,
                                           held_out=held)
        self.assertEqual(before, (["small", "medium", "small"], ["available_memory"]))
        self.assertEqual(after, (["small", "medium"], ["available_memory"]))
        self.assertEqual(held, [{"repository": TEMPLATE, "class": "small", "count": 1}])

    def test_a_floor_entry_is_never_held_or_deferred_and_a_stale_job_holds_nothing(self):
        def admission(_cfg, _snap, _pending, _starting, kind, *_rest):
            return "slice_high" if kind == "medium" else None

        wanted, oldest = {"small": 2, "medium": 1}, {"medium": 50.0, "small": 1e12}
        for medium, expected, held in (
            ((REPO, 0, False, True), ["small"], [{"repository": TEMPLATE, "class": "small", "count": 1}]),
            ((REPO, 0, False, False), ["small", "small"], []),  # queued past the window
        ):
            with self.subTest(medium=medium):
                priority = {"small": self.entries((TEMPLATE, 1, True, True), (TEMPLATE, 1, False, True)),
                            "medium": self.entries(medium)}
                out = []
                with mock.patch.object(scheduler, "admission", side_effect=admission):
                    creates, refused = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {},
                                                              priority=priority, held_out=out)
                self.assertEqual((creates, refused, out), (expected, ["slice_high"], held))

    def test_a_codepress_fast_job_refused_in_the_fast_reserve_holds_app_template_too(self):
        # The fast reserve is planned before every other class; a refusal there is a refusal for room like any other,
        # and a fast reserve create that would go to a lower priority after one is held as well.
        def admission(_cfg, _snap, _pending, _starting, kind, *_rest):
            return "cpu_idle" if kind == "fast" else None

        self.cfg.fast_reserve_vms = 4
        wanted, oldest = {"fast": 1, "small": 1}, {"fast": 10.0, "small": 1e12}
        priority = {"fast": self.entries((REPO, 0, False, True)), "small": self.entries((TEMPLATE, 1, False, True))}
        with mock.patch.object(scheduler, "admission", side_effect=admission):
            before = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {})
            out = []
            after = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {}, priority=priority,
                                           held_out=out)
        self.assertEqual((before, after), ((["small"], ["cpu_idle"]), ([], ["cpu_idle"])))
        self.assertEqual(out, [{"repository": TEMPLATE, "class": "small", "count": 1}])
        # A fast reserve create moves the class on to its next entry: codepress's fast job is served first, then
        # app-template's is held because a codepress job was refused earlier in the round.
        def refuse_medium(_cfg, _snap, _pending, _starting, kind, *_rest):
            return "available_memory" if kind == "medium" else None

        wanted, oldest = {"fast": 2}, {"fast": 10.0}
        priority = {"fast": self.entries((REPO, 0, False, True), (TEMPLATE, 1, False, True))}
        room = scheduler.PriorityRoom(priority)
        room.refused_rank = 0  # as after a refused codepress job earlier in the round
        with mock.patch.object(scheduler, "admission", side_effect=refuse_medium), \
                mock.patch.object(scheduler, "PriorityRoom", side_effect=lambda queues: room):
            out = []
            creates = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {}, priority=priority,
                                             held_out=out)
        self.assertEqual(creates, (["fast"], []))
        self.assertEqual(out, [{"repository": TEMPLATE, "class": "fast", "count": 1}])

    def test_without_priority_entries_or_a_resource_refusal_the_planner_is_unchanged(self):
        def admission(_cfg, _snap, _pending, _starting, kind, *_rest):
            return "starting_limit" if kind == "medium" else None  # not room: the host start limit

        wanted, oldest = {"small": 2, "medium": 1}, {"medium": 50.0, "small": 1e12}
        priority = {"small": self.entries((TEMPLATE, 1, False, True), (TEMPLATE, 1, False, True)),
                    "medium": self.entries((REPO, 0, False, True))}
        with mock.patch.object(scheduler, "admission", side_effect=admission):
            plain = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {})
            out = []
            ranked = scheduler.plan_creates(self.cfg, self.snap, wanted, oldest, [], [], {}, priority=priority,
                                            held_out=out)
        self.assertEqual(ranked, plain)
        self.assertEqual((plain, out), ((["small", "small"], ["starting_limit"]), []))


class StateCompatibilityTests(RepositoriesCase):
    """state.json is read both ways across a deploy and a rollback. MAIN_STATE was saved by main's scheduler
    (before multi-repository serving): two runners minted for codepress (one with a job) and an unminted ready VM."""

    MAIN_ROW_KEYS = set(MAIN_STATE["vms"][0])

    def adopt_from(self, state):
        (self.tmp / "state.json").write_text(json.dumps(state))
        self.sched.state_path = self.tmp / "state.json"
        for row in state["vms"]:
            self.fcd.vms[row["id"]] = {"class": row["kind"], "state": "ready" if row["state"] == "ready" else "assigned"}
        return self.sched.adopt()

    async def test_mains_state_loads_and_its_runners_are_codepresss(self):
        await self.adopt_from(MAIN_STATE)
        self.assertEqual(sorted((vm.state, vm.kind, str(vm.job_id), str(vm.repository)) for vm in self.sched.vms),
                         [("assigned", "small", "1", REPO), ("assigned", "small", "None", REPO),
                          ("ready", "medium", "None", "None")])
        self.assertEqual(sorted(filter(None, (self.sched.vm_repository(vm) for vm in self.sched.vms))), [REPO, REPO])
        # A row saved before per-repository runner records names no repository at all: its runner was the primary's.
        old = {**MAIN_STATE, "vms": [{k: v for k, v in row.items() if k != "repository"} for row in MAIN_STATE["vms"]]}
        self.sched = self.make(repositories=self.repositories)
        await self.adopt_from(old)
        self.assertEqual(sorted(str(self.sched.vm_repository(vm)) for vm in self.sched.vms), ["None", REPO, REPO])
        # The ready VM, minted for nobody, can be minted for app-template.
        self.send(1, "queued", repository=TEMPLATE, run_id=70, labels=["self-hosted", "Linux", "X64", "ci-runners-medium"])
        await self.settle()
        [medium] = [vm for vm in self.sched.vms if vm.kind == "medium"]
        self.assertEqual((medium.state, medium.repository), ("assigned", TEMPLATE))

    async def test_the_new_state_keeps_mains_keys_so_mains_scheduler_reads_it(self):
        self.fcd.slot_ips = ["172.31.240.5", "172.31.240.6"]
        self.send(1, "queued", repository=TEMPLATE, run_id=70)
        self.send(2, "queued")
        await self.settle()
        self.sched.state_path = self.tmp / "state.json"
        self.sched.save()
        saved = json.loads(self.sched.state_path.read_text())
        self.assertLessEqual(set(MAIN_STATE), set(saved))  # nothing main reads is missing
        for row in saved["vms"]:
            # main's reader is Vm(**{k: row[k] for k in Vm.PERSISTED if k in row}): the same keys, the same types. It
            # drops the NUMA placement's, which only a job's record uses.
            self.assertEqual(set(row), self.MAIN_ROW_KEYS | {"placement", "boot", "memory_by_node"})
            self.assertEqual(self.MAIN_ROW_KEYS, set(MAIN_PERSISTED))  # every key main reads
            main_read = {key: row[key] for key in MAIN_PERSISTED if key in row}
            scheduler.Vm(**main_read)  # main's Vm takes these fields (its dataclass is this one's, field for field)
            for key, value in MAIN_STATE["vms"][0].items():
                if value is not None and row[key] is not None:
                    self.assertIs(type(row[key]), type(value), key)
        self.assertEqual(sorted(row["repository"] for row in saved["vms"]), sorted([REPO, TEMPLATE]))


if __name__ == "__main__":
    unittest.main()
