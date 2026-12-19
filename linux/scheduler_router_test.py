"""Exercise the placement contract through scheduler auth, state and HTTP."""

import asyncio
import concurrent.futures
import contextlib
from copy import deepcopy
import io
import json
import threading
import urllib.error
import urllib.request
import unittest
from unittest.mock import patch

import github_app
import ci_classes
import dynamic_admission
from dynamic_admission_test import SHAPE, snapshot, timeline
import router_oidc
from router_oidc_test import AUDIENCE, OWNER_ID, REPOSITORY_ID, FakeResponse, signed_token, signing_key
import scheduler
from scheduler_test import LINUX, SchedulerCase

GIB = scheduler.GIB


def request(run_id="100", run_attempt="1", **counts):
    return {"run_id": run_id, "run_attempt": run_attempt, "workflow": "CI", "counts": counts or {"medium": 10}}


def json_events(text):
    """The JSON objects among captured stderr lines; any other line is not one of the scheduler's events."""
    events = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


class RouterViewTests(unittest.TestCase):
    def test_remote_decisions_join_remote_timelines_and_count_unmarked_hosted_remainder(self):
        now = scheduler.parse_time("2026-11-03T12:00:00Z")
        registry = ci_classes.parse([{"name": "medium", "spill": "linux-arm64"},
                                     {"name": "linux-arm64", "provider": "remote", "placement_class": "linux-arm64",
                                      "labels": ["self-hosted", "Linux", "ARM64", "pool-linux-arm64"]}], {"remote"})
        # A `held_s` mark leaves only a server row's wait: a spilled row read as remote keeps all 8 s.
        timeline = {"job_id": 10, "run_id": 1, "run_attempt": 1, "class": "linux-arm64",
                    "t": {"queued": now - 30, "first_step": now - 22, "held_s": 7.0}}
        hosted = {"job_id": 11, "run_id": 1, "run_attempt": 1, "class": "medium",
                  "queued_at": now - 30, "first_step_at": now - 20}
        for generic, tools in ((2, 0), (0, 2), (1, 1)):
            with self.subTest(generic=generic, tools=tools):
                body = {**request("1", medium=3), "spill_counts": {"medium": generic},
                        "spill_tool_counts": {"medium": tools}}
                answer = {"routes": {"medium": {"route": "hosted", "expected_wait_s": None}},
                          **({"spills": {"medium": "remote"}} if generic else {}),
                          **({"tool_spills": {"medium": "remote"}} if tools else {})}
                entry = {"request": body, "created_at": now - 60, "utc_date": "2026-11-03", "answer": answer,
                         "inputs": {"medium": {"spill_class": "linux-arm64"}}}
                view = scheduler.router_view({"1:1": entry}, [timeline], now, None, [hosted], registry=registry)
                row = view["classes"]["medium"]
                self.assertEqual(row["decisions"], {"server": 0, "hosted": 1, "remote": 1})
                self.assertEqual(row["waits"]["remote"]["actual"], {"n": 1, "p50": 8, "p90": 8})
                self.assertEqual(row["waits"]["hosted"]["actual"], {"n": 1, "p50": 10, "p90": 10})
                self.assertEqual(view["hosted_today"]["jobs"], 1)
                self.assertNotIn("remote", view["classes"]["linux-arm64"]["decisions"])

    def test_decisions_join_timelines_by_run_attempt_and_class_once(self):
        now = scheduler.parse_time("2026-11-03T12:00:00Z")

        def decision(run, attempt, at, route="server", expected=12, count=2):
            return {"request": request(str(run), str(attempt), medium=count), "created_at": at,
                    "utc_date": "2026-11-03", "answer": {"routes": {
                        "medium": {"route": route, "expected_wait_s": expected}}}}

        decisions = {"1:1": decision(1, 1, now - 500), "1:2": decision(1, 2, now - 200, expected=40),
                     "2:1": decision(2, 1, now - 300, "hosted", None, 7),
                     "3:1": decision(3, 1, now - 4000, "hosted", 50, 4)}

        def timeline(job, run=1, queued=None, wait=20, **over):
            queued = now - 400 if queued is None else queued
            return {"job_id": job, "run_id": run, "class": "medium",
                    "t": {"queued": queued, "first_step": queued + wait}, **over}

        rows = [timeline(10), timeline(10), timeline(11, queued=now - 100, wait=60, run_attempt=2),
                timeline(12, run=99), timeline(13, queued=now - 600),
                timeline(14, run_attempt=3), timeline(15, **{"class": "small"}),
                timeline(16, run=3), timeline(17, run=2)]
        hosted = [{"job_id": 20, "run_id": "2", "run_attempt": 1, "class": "medium",
                   "queued_at": now - 200, "first_step_at": now - 192}]
        view = scheduler.router_view(decisions, rows, now, 20, hosted, now - 60)
        medium = view["classes"]["medium"]
        self.assertEqual(medium["decisions"], {"server": 2, "hosted": 1})
        self.assertEqual(medium["waits"]["server"], {
            "predicted": {"n": 2, "p50": 12, "p90": 40}, "actual": {"n": 2, "p50": 20, "p90": 60}})
        self.assertEqual(medium["waits"]["hosted"], {
            "predicted": {"n": 0, "p50": None, "p90": None}, "actual": {"n": 1, "p50": 8, "p90": 8}})
        self.assertEqual(view["hosted_today"], {"utc_date": "2026-11-03", "jobs": 11, "cap": 20})
        self.assertEqual(view["classes"]["small"]["waits"]["server"]["actual"]["n"], 0)
        self.assertNotIn("run_id", json.dumps(view))

    def test_utc_budget_resets_and_missing_timings_stay_unknown(self):
        now = scheduler.parse_time("2026-11-04T00:00:00Z")
        old = {"request": request("1", medium=3), "created_at": now - 60,
               "utc_date": "2026-11-03", "answer": {"routes": {
                   "medium": {"route": "hosted", "expected_wait_s": None}}}}
        view = scheduler.router_view({"1:1": old}, [], now, None)
        self.assertEqual(view["hosted_today"], {"utc_date": "2026-11-04", "jobs": 0, "cap": None})
        self.assertEqual(view["classes"]["medium"]["decisions"]["hosted"], 1)
        self.assertEqual(view["classes"]["large"]["waits"]["server"]["actual"],
                         {"n": 0, "p50": None, "p90": None})

    def test_fast_server_jobs_use_the_small_placement_answer(self):
        now = scheduler.parse_time("2026-11-03T12:00:00Z")
        decisions = {"1:1": {"request": request("1", small=2), "created_at": now - 50,
                     "utc_date": "2026-11-03", "answer": {"routes": {
                         "small": {"route": "server", "expected_wait_s": 5}}}}}
        timeline = {"job_id": 10, "run_id": 1, "run_attempt": 1, "class": "fast",
                    "t": {"queued": now - 30, "first_step": now - 22}}
        view = scheduler.router_view(decisions, [timeline], now, None)
        self.assertEqual(view["classes"]["small"]["waits"]["server"], {
            "predicted": {"n": 1, "p50": 5, "p90": 5}, "actual": {"n": 1, "p50": 8, "p90": 8}})

    def test_a_server_wait_leaves_out_the_time_github_held_the_job_beside_an_idle_runner(self):
        # A `max-parallel` shard queued 1,100 s before its first step, 1,050 s of it beside an idle runner.
        now = scheduler.parse_time("2026-11-20T09:40:00Z")
        decisions = {"1:1": {"request": request("1", medium=2), "created_at": now - 1200,
                     "utc_date": "2026-11-20", "answer": {"routes": {
                         "medium": {"route": "server", "expected_wait_s": 0}}}}}
        held = {"job_id": 10, "run_id": 1, "run_attempt": 1, "class": "medium",
                "t": {"queued": now - 1150, "first_step": now - 50, "held_s": 1050.0}}
        short = {"job_id": 11, "run_id": 1, "run_attempt": 1, "class": "medium",
                 "t": {"queued": now - 1150, "first_step": now - 1030}}
        view = scheduler.router_view(decisions, [held, short], now, None)
        self.assertEqual(view["classes"]["medium"]["waits"]["server"]["actual"], {"n": 2, "p50": 50.0, "p90": 120})

    def test_hosted_cross_size_jobs_join_only_an_unambiguous_placement_class(self):
        now = scheduler.parse_time("2026-11-03T12:00:00Z")
        decision = {"request": request("1", medium=2, large=2), "created_at": now - 50,
                    "utc_date": "2026-11-03", "answer": {"routes": {
                        "medium": {"route": "server", "expected_wait_s": 5},
                        "large": {"route": "hosted", "expected_wait_s": 500}}}}
        job = {"job_id": 10, "run_id": 1, "run_attempt": 1, "class": "medium", "classes": ["medium", "large"],
               "queued_at": now - 30, "first_step_at": now - 22}
        view = scheduler.router_view({"1:1": decision}, [], now, None, [job])
        self.assertEqual(view["classes"]["large"]["waits"]["hosted"]["actual"]["n"], 1)
        self.assertEqual(view["classes"]["medium"]["waits"]["hosted"]["actual"]["n"], 0)
        decision["answer"]["routes"]["medium"]["route"] = "hosted"
        view = scheduler.router_view({"1:1": decision}, [], now, None, [job])
        self.assertTrue(all(row["waits"]["hosted"]["actual"]["n"] == 0 for row in view["classes"].values()))


class SchedulerRouterTests(SchedulerCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sched.state_path = self.tmp / "state.json"
        self.sched.oidc = router_oidc.GitHubOIDC(
            opener=lambda *_args, **_kwargs: FakeResponse(json.dumps({"keys": [signing_key()]}).encode()),
            now=self.clock, repositories=self.sched.repositories, audience=AUDIENCE,
        )
        self.addAsyncCleanup(asyncio.to_thread, self.sched.oidc_executor.shutdown,
                             wait=True, cancel_futures=True)

    def configured(self, **overrides):
        """A scheduler whose /place verifier is the one its config builds; only GitHub's key document is faked."""
        sched = self.make(**overrides)
        sched.state_path = self.tmp / "configured-state.json"
        sched.oidc.opener = lambda *_args, **_kwargs: FakeResponse(json.dumps({"keys": [signing_key()]}).encode())
        self.addAsyncCleanup(asyncio.to_thread, sched.oidc_executor.shutdown, wait=True, cancel_futures=True)
        return sched

    async def test_place_refuses_another_deployments_audience_and_every_token_without_a_configured_one(self):
        # The audience comes from config.json `router_oidc.audience`, with no built-in default.
        sched = self.configured(router_audience=AUDIENCE)
        for audience in ("ci-runners-router", ["ci-runners-router"], "other-ci"):
            with self.subTest(audience=audience):
                self.assertEqual(await sched.place(request(), self.bearer(aud=audience)), (401, {"error": "unauthorized"}))
                self.assertEqual(sched.router.decisions, {})
                self.assertFalse(sched.state_path.exists())
        unset = self.configured()
        for audience in (AUDIENCE, "ci-runners-router"):
            with self.subTest(unset=audience):
                self.assertEqual((await unset.place(request(), self.bearer(aud=audience)))[0], 401)
        self.assertEqual(unset.router.decisions, {})
        self.assertEqual((await sched.place(request(), self.bearer()))[0], 200)

    async def test_place_refuses_a_matching_name_whose_repository_or_owner_id_differs(self):
        # The name alone no longer identifies the repository once its ids are configured.
        sched = self.configured(router_audience=AUDIENCE, repository_identities={
            "acme/widgets": {"repository_id": REPOSITORY_ID, "repository_owner_id": OWNER_ID}})
        for claims in ({"repository_id": "9999"}, {"repository_owner_id": "9999"}, {"repository_id": None}):
            with self.subTest(claims=claims):
                self.assertEqual(await sched.place(request(), self.bearer(**claims)), (401, {"error": "unauthorized"}))
                self.assertEqual(sched.router.decisions, {})
                self.assertFalse(sched.state_path.exists())
        self.assertEqual((await sched.place(request(), self.bearer()))[0], 200)

    async def test_place_accepts_a_config_without_repository_id_by_name_with_one_warning(self):
        # Configs from before repository ids were checked list names only. Kept for the switchover: the name is checked, said once.
        sched = self.configured(router_audience=AUDIENCE)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            first = await sched.place(request("100"), self.bearer(run_id="100", repository_id="1"))
            second = await sched.place(request("101"), self.bearer(run_id="101", repository_id="2"))
            refused = await sched.place(request("102"), self.bearer(run_id="102", repository="attacker/widgets"))
        self.assertEqual((first[0], second[0], refused[0]), (200, 200, 401))
        warnings = [event for event in json_events(stderr.getvalue()) if event["event"] == "router_oidc_name_only"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["repository"], "acme/widgets")

    def bearer(self, **claims):
        return "Bearer " + signed_token({"nbf": self.clock() - 1, "exp": self.clock() + 300, **claims})

    async def test_save_serializes_the_ledger_without_deep_copying_it(self):
        self.sched.router.place(request(), {})
        with patch.object(scheduler.placement, "deepcopy", side_effect=AssertionError("deep copy in save")):
            self.sched.save()
        saved = json.loads(self.sched.state_path.read_text())
        self.assertEqual(saved["router"], self.sched.router.dump())
        self.assertEqual(list(saved)[:5], ["v", "vms", "last_refusal", "last_capacity_refusal", "router"])

    async def test_step_prunes_retired_decisions_and_saves_the_smaller_ledger(self):
        self.sched.router.place(request("100"), {})
        self.clock.advance(self.sched.router.config["decision_retention_s"] - 60)
        self.sched.router.place(request("101"), {})
        self.sched.save()
        self.clock.advance(120)  # 100 is now past retention and from an earlier UTC day
        self.sched.step()
        saved = json.loads(self.sched.state_path.read_text())["router"]
        self.assertEqual(set(saved["decisions"]), {"101:1"})
        self.assertEqual(set(self.sched.router.decisions), {"101:1"})

    async def test_router_what_if_and_capacity_use_the_admission_pending_list(self):
        self.sched = self.make(dynamic_classes=["medium"], warm={},
                               dynamic_admission={**dynamic_admission.DEFAULTS, "min_samples": 1})
        self.sched.shapes = {kind: dict(SHAPE) for kind in LINUX}
        for kind in LINUX:
            for memory in (9.5, 5.5):
                self.sched.forecasts.note(timeline(memory=memory, **{"class": kind}))
        self.host.snap = {**snapshot(self.clock()), "slice_current": 10 * GIB, "slice_raw_current": 10 * GIB}
        self.sched.resource_reader.read = lambda now: {"cpu_idle_cores": 100, "disk_device": "259:0",
                                                       "disk_write_bps": 100, "resource_error": None}
        for at in (self.clock() - 30, self.clock() - 15, self.clock()):
            self.sched.dynamic_policy.observe(snapshot(at, disk_write_bps=1000), at)
        self.sched.sample_host(self.clock())
        now = self.clock()
        # Ramped 30 s ago: the ramp-window rule left it out of every estimate, and the p90 rule
        # charged p90 9.1 - 3 = 6.1 GiB. Now it owes its expected growth, mean(9.5 - 3, 5.5 - 3).
        self.sched.jobs[9] = scheduler.Job(9, "medium", now - 100, name="tests", workflow="CI", first_step_at=now - 60)
        self.sched.vms = [scheduler.Vm("medium", now - 100, job_id=9, state="assigned", shape=dict(SHAPE), rss=3 * GIB)]
        expected = self.sched.shadow_pending(now, update=False)
        self.assertEqual(expected, [{"memory_gib": 4.5, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}])
        seen = []
        decide = dynamic_admission.Policy.decide

        def spy(policy, kind, forecast, snap, pending, *args, **kwargs):
            seen.append(list(pending))
            return decide(policy, kind, forecast, snap, pending, *args, **kwargs)

        with patch.object(dynamic_admission.Policy, "decide", spy):
            self.sched.router_headroom()
            what_if = len(seen)
            self.sched.router_capacity({})
        self.assertGreater(what_if, 0)
        self.assertGreater(len(seen), what_if)
        for pending in seen:
            self.assertEqual(pending[:1], expected)

    async def test_status_excludes_a_job_already_queued_in_the_placement_second(self):
        await self.preexisting_job_status(0.5)

    async def test_status_excludes_known_preexisting_jobs_with_identical_timestamp(self):
        await self.preexisting_job_status(0)

    async def preexisting_job_status(self, placement_offset):
        queued = self.clock()
        self.sched.observe({"id": 1, "run_id": 100, "run_attempt": 1, "labels": scheduler.labels("medium"),
                            "status": "queued", "queued_at": queued, "head_repo": "acme/widgets"})
        for job_id in range(50, 60):
            self.sched.router.note_completion(job_id, "medium", queued - 10)
        self.clock.advance(placement_offset)
        status, answer = await self.sched.place(request(medium=1), self.bearer())
        self.assertEqual((status, answer["routes"]["medium"]["route"]), (200, "server"))
        self.assertIn("1", self.sched.router.decisions["100:1"]["seen_job_ids"])
        self.assertEqual(self.sched.router.decisions["100:1"]["preexisting_job_ids"], ["1"])

        def complete(job):
            job.vm = scheduler.Vm("medium", queued, id=f"vm-{job.id}")
            job.first_step_at = job.queued_at + 4
            job.completed_at = self.clock()
            self.sched.record(job)

        self.clock.advance(10)
        complete(self.sched.jobs[1])
        view = self.sched.status()["router"]["classes"]["medium"]
        self.assertEqual(view["decisions"]["server"], 1)
        self.assertEqual(view["waits"]["server"]["actual"]["n"], 0)
        self.assertEqual(view["waits"]["server"]["predicted"]["n"], 0)

        self.sched.observe({"id": 2, "run_id": 100, "run_attempt": 1, "labels": scheduler.labels("medium"),
                            "status": "queued", "queued_at": queued + 1, "head_repo": "acme/widgets"})
        complete(self.sched.jobs[2])
        waits = self.sched.status()["router"]["classes"]["medium"]["waits"]["server"]
        self.assertEqual(waits["actual"], {"n": 1, "p50": 4, "p90": 4})
        self.assertEqual(waits["predicted"]["n"], 1)
        self.assertEqual(self.sched.status()["router"]["server_timeline_records"], 2)
        self.clock.advance(3601)
        self.assertEqual(self.sched.status()["router"]["server_timeline_records"], 0)

    async def test_empty_queue_saves_before_answer_and_logs_without_token(self):
        output = io.StringIO()
        token = self.bearer()
        with contextlib.redirect_stderr(output):
            status, answer = await self.sched.place(request(), token)
        self.assertEqual(status, 200)
        self.assertEqual(answer["routes"], {"medium": {"route": "server", "expected_wait_s": 0, "reason": "empty_queue"}})
        self.assertEqual(answer["pool_speed"], self.sched.pool_speed())
        self.assertEqual((answer["pool_speed"]["degraded"], answer["pool_speed"]["basis"]), (True, "no_samples"))
        saved = json.loads(self.sched.state_path.read_text())["router"]
        self.assertEqual(saved, self.sched.router.dump())
        [event] = [logged for logged in json_events(output.getvalue()) if logged.get("event") == "router_decision"]
        self.assertEqual(event["event"], "router_decision")
        self.assertEqual(event["counts"]["medium"], 10)
        self.assertEqual(event["answer"], answer)
        inputs = event["inputs"]["medium"]
        self.assertGreaterEqual(inputs["headroom"], 10)
        self.assertEqual((inputs["running"], inputs["service_rate"]), (0, 0))
        self.assertNotIn(token, output.getvalue())

    async def test_signed_auth_negatives_leave_ledger_and_state_untouched(self):
        original = self.sched.router.dump()
        for token in (
            None,
            "Bearer invalid",
            self.bearer().rsplit(".", 1)[0] + "." + "A" * 342,
            self.bearer(aud="other"),
            self.bearer(repository="other/repo"),
            self.bearer(iss="https://attacker.invalid"),
            self.bearer(exp=self.clock()),
            self.bearer(nbf=self.clock() + 1),
        ):
            with self.subTest(token=token):
                self.assertEqual((await self.sched.place(request(), token))[0], 401)
                self.assertEqual(self.sched.router.dump(), original)
                self.assertFalse(self.sched.state_path.exists())
        for claims in ({"run_id": "101"}, {"run_attempt": "2"}):
            with self.subTest(claims=claims):
                self.assertEqual((await self.sched.place(request(), self.bearer(**claims)))[0], 403)
                self.assertEqual(self.sched.router.dump(), original)
                self.assertFalse(self.sched.state_path.exists())

    async def test_bad_body_is_400_and_valid_integer_ids_bind_to_string_claims(self):
        for body in ([], {}, request(medium=-1), request(medium=True), request(fast=1), {**request(), "workflow": ""}):
            with self.subTest(body=body):
                self.assertEqual((await self.sched.place(body, self.bearer()))[0], 400)
                self.assertFalse(self.sched.state_path.exists())
        self.assertEqual((await self.sched.place(request(run_id=100, run_attempt=1), self.bearer()))[0], 200)

    async def test_unknown_remote_class_keys_are_400_with_nothing_recorded_so_the_linux_resend_is_answered(self):
        # ci-route-run.mjs sends remote counts in the same body, and resends the
        # Linux-only body on a 400. Today's registry has no remote class: the 400 must leave
        # no decision, so the resend for the same run attempt is decided fresh, not replayed.
        remote = {"run_id": "100", "run_attempt": "1", "workflow": "CI",
                  "counts": {"small": 1, "medium": 2, "large": 0, "macos-arm64": 1}}
        self.assertEqual(await self.sched.place(remote, self.bearer()), (400, {"error": "invalid_request"}))
        self.assertEqual(self.sched.router.decisions, {})
        self.assertFalse(self.sched.state_path.exists())
        linux = {**remote, "counts": {"small": 1, "medium": 2, "large": 0}}
        status, answer = await self.sched.place(linux, self.bearer())
        self.assertEqual(status, 200)
        self.assertEqual(set(answer["routes"]), {"small", "medium"})
        self.assertEqual(list(self.sched.router.decisions), ["100:1"])

    async def test_state_restores_same_answer_and_queued_arrivals_deduplicate(self):
        _, answer = await self.sched.place(request(), self.bearer())
        rec = {"id": 1, "run_id": 100, "run_attempt": 1, "labels": scheduler.labels("medium"),
               "status": "queued", "queued_at": self.clock(), "head_repo": "acme/widgets"}
        self.sched.observe(rec)
        self.assertEqual(self.sched.router.promised("medium"), 9)
        after_arrival = self.sched.router.dump()
        self.sched.observe(rec)
        self.assertEqual(self.sched.router.dump(), after_arrival)
        self.sched.save()
        restarted = self.make()
        restarted.state_path = self.sched.state_path
        restarted.restore_refusal()
        self.assertEqual(restarted.router.dump(), after_arrival)
        restarted.observe(rec)
        self.assertEqual(restarted.router.dump(), after_arrival)
        self.assertEqual(restarted.router.place(request(), {"medium": 100}), {"routes": answer["routes"]})
        self.assertEqual(restarted.router.dump(), after_arrival)

    async def test_staged_second_place_keeps_entry_promises_journals_its_stage_and_survives_restart(self):
        # Web E2E's two calls: `scope` places its lanes, then `e2e-route` the planned shards.
        def job(job_id, kind="medium"):
            return {"id": job_id, "run_id": 100, "run_attempt": 1, "labels": scheduler.labels(kind),
                    "status": "queued", "queued_at": self.clock(), "head_repo": "acme/widgets"}

        status, entry = await self.sched.place({**request(medium=4, small=1), "workflow": "Web E2E"}, self.bearer())
        self.assertEqual(status, 200)
        self.sched.observe(job(1))
        self.assertEqual(self.sched.router.promised("medium"), 3)
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            status, staged = await self.sched.place(
                {**request(medium=3), "workflow": "Web E2E", "stage": "e2e-route"}, self.bearer())
        self.assertEqual((status, staged["routes"]["medium"]["route"]), (200, "server"))
        # Only this call's decision event: a task another test left behind can print to the same stderr
        # (asyncio reports a pending task it destroys on garbage collection), and that text is not JSON.
        [event] = [logged for logged in json_events(output.getvalue()) if logged.get("event") == "router_decision"]
        self.assertEqual((event["event"], event["stage"], event["counts"]["medium"]),
                         ("router_decision", "e2e-route", 3))
        self.assertEqual(event["inputs"]["medium"]["promised_not_arrived"], 3)
        decisions = self.sched.router.decisions
        self.assertEqual(set(decisions), {"100:1", "100:1:e2e-route"})
        self.assertEqual(decisions["100:1:e2e-route"]["preexisting_job_ids"], ["1"])
        self.assertEqual(self.sched.router.promised("medium"), 6)
        for job_id in (2, 3, 4, 5):
            self.sched.observe(job(job_id))
            self.sched.observe(job(job_id))
        self.assertEqual(decisions["100:1:e2e-route"]["remaining"]["medium"], 0)
        self.assertEqual(decisions["100:1"]["remaining"]["medium"], 2)
        self.sched.save()
        restarted = self.make()
        restarted.state_path = self.sched.state_path
        restarted.restore_refusal()
        self.assertEqual(restarted.router.dump(), self.sched.router.dump())
        self.assertEqual(restarted.router.promised("medium"), 2)
        # A retried late call replays its stored answer and changes nothing.
        before = restarted.router.dump()
        self.assertEqual(restarted.router.place({**request(medium=9), "stage": "e2e-route"}, {"medium": 50}),
                         {"routes": staged["routes"]})
        self.assertEqual(restarted.router.place(request(medium=9), {"medium": 50}), {"routes": entry["routes"]})
        self.assertEqual(restarted.router.dump(), before)

    async def test_health_hold_forces_hosted_but_capacity_full_does_not(self):
        guard_dir = self.tmp / "guard"
        guard_dir.mkdir()
        for desired, route in (("off", "hosted"), ("on", "server")):
            run_id = "100" if desired == "off" else "101"
            (guard_dir / "state.json").write_text(json.dumps({"desired": desired, "healthy": True, "full": {"medium": "slice_growth"}}))
            status, answer = await self.sched.place(request(run_id=run_id), self.bearer(run_id=run_id))
            self.assertEqual((status, answer["routes"]["medium"]["route"]), (200, route))

    async def test_disabled_empty_routes_and_unavailable_adoption_does_not_acknowledge(self):
        self.sched.router.config["enabled"] = False
        self.sched.adoption_pending = True
        self.assertEqual(await self.sched.place(request(), self.bearer()), (200, {"routes": {}}))
        self.sched.router.config["enabled"] = True
        self.sched.adoption_pending = True
        self.assertEqual((await self.sched.place(request(), self.bearer()))[0], 503)
        self.assertFalse(self.sched.state_path.exists())

    async def test_persisted_repeat_can_be_read_while_adopting_vms(self):
        _, answer = await self.sched.place(request(), self.bearer())
        before = self.sched.router.dump()
        self.sched.adoption_pending = True
        self.assertEqual(await self.sched.place(request(), self.bearer()), (200, answer))
        self.assertEqual(self.sched.router.dump(), before)

    async def test_real_completion_record_supplies_per_class_finish_rate(self):
        vm = scheduler.Vm("medium", self.clock() - 10, id="vm", runner_name="fc-ci-vm")
        job = scheduler.Job(1, "medium", self.clock() - 10, run_id=50, completed_at=self.clock(), vm=vm)
        self.sched.record(job)
        self.sched.record(job)
        self.sched.jobs[2] = scheduler.Job(2, "medium", self.clock() - 5, run_id=50,
                                           queued_at=self.clock() - 5, trusted=True)
        _, answer = await self.sched.place(request(medium=1), self.bearer())
        self.assertEqual(answer["routes"]["medium"], {"route": "server", "expected_wait_s": 0, "reason": "capacity_available"})
        self.assertEqual(self.sched.router.decisions["100:1"]["inputs"]["medium"]["completions_15m"], 1)

    async def test_real_running_vm_and_recorded_runtime_supply_the_rate_floor(self):
        now = self.clock()
        completed = scheduler.Job(1, "medium", now - 1500, run_id=50, first_step_at=now - 1400,
                                  completed_at=now - 1100, vm=scheduler.Vm("medium", now - 1500, id="old"))
        self.sched.record(completed)
        vm = scheduler.Vm("medium", now - 100, id="running", state="assigned", job_id=2)
        self.sched.vms.append(vm)
        self.sched.jobs[2] = scheduler.Job(2, "medium", now - 100, run_id=50, status="in_progress",
                                         first_step_at=now - 50, trusted=True, vm=vm)
        self.sched.jobs[3] = scheduler.Job(3, "medium", now - 10, queued_at=now - 10, trusted=True)
        self.host.snap["mem_psi"] = 99  # real admission refuses every create
        _, answer = await self.sched.place(request(medium=1), self.bearer())
        self.assertEqual(answer["routes"]["medium"]["expected_wait_s"], 600)
        inputs = self.sched.router.decisions["100:1"]["inputs"]["medium"]
        self.assertEqual((inputs["headroom"], inputs["running"], inputs["p50_runtime_s"], inputs["service_rate"]),
                         (0, 1, 300, 0.2))

    async def test_oidc_request_through_tunnel_listener(self):
        server = github_app.serve(github_app.WebhookJobs("acme/widgets"), b"webhook-secret", port=0,
                                  place=self.sched.place_from_http)
        url = f"http://127.0.0.1:{server.server_address[1]}/place"

        def post(token):
            headers = {"Content-Type": "application/json", "Cf-Ray": "test-tunnel"}
            if token:
                headers["Authorization"] = token
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(request()).encode(), headers=headers), timeout=10) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read())

        try:
            self.assertEqual((await asyncio.to_thread(post, None))[0], 401)
            self.assertFalse(self.sched.state_path.exists())
            status, answer = await asyncio.to_thread(post, self.bearer())
            self.assertEqual((status, answer["routes"]["medium"]["route"]), (200, "server"))
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()

    async def test_http_committed_answer_survives_broken_journal_stream(self):
        class BrokenJournal(io.StringIO):
            def write(self, _value):
                raise BrokenPipeError("journal stream closed")

        server = github_app.serve(github_app.WebhookJobs("acme/widgets"), b"webhook-secret", port=0,
                                  place=self.sched.place_from_http)
        url = f"http://127.0.0.1:{server.server_address[1]}/place"
        token = self.bearer()

        def post():
            try:
                with urllib.request.urlopen(urllib.request.Request(
                    url, data=json.dumps(request()).encode(),
                    headers={"Authorization": token, "Content-Type": "application/json"}), timeout=10) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read())

        try:
            with contextlib.redirect_stderr(BrokenJournal()):
                status, answer = await asyncio.to_thread(post)
            saved = json.loads(self.sched.state_path.read_text())["router"]
            self.assertEqual(status, 200)
            self.assertEqual(answer["routes"], saved["decisions"]["100:1"]["answer"]["routes"])
            self.assertIn("pool_speed", answer)
            self.assertEqual(saved, self.sched.router.dump())
            self.assertEqual(self.sched.router.promised("medium"), 10)
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()

    async def test_http_timeout_aborts_pending_executor_auth_before_it_can_persist(self):
        entered, release, auth_finished = threading.Event(), threading.Event(), threading.Event()
        settled = asyncio.Event()

        def opener(*_args, **_kwargs):
            entered.set()
            try:
                if not release.wait(30):
                    raise AssertionError("test did not release authentication")
                return FakeResponse(json.dumps({"keys": [signing_key()]}).encode())
            finally:
                auth_finished.set()

        self.sched.oidc.opener = opener
        original_place = self.sched.place

        async def track_settlement(*args):
            try:
                return await original_place(*args)
            finally:
                settled.set()

        self.sched.place = track_settlement
        original_result = concurrent.futures.Future.result

        def expire_wait(future, timeout=None):
            if timeout == 10:
                # Force the real future-wait deadline only after authentication
                # is suspended inside the real scheduler executor.
                if not entered.wait(30):
                    raise AssertionError("authentication did not enter the executor")
                return original_result(future, timeout=0)
            return original_result(future, timeout=timeout)

        server = github_app.serve(github_app.WebhookJobs("acme/widgets"), b"secret", port=0,
                                  place=self.sched.place_from_http)
        url = f"http://127.0.0.1:{server.server_address[1]}/place"

        def post(token, body):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(body).encode(),
                    headers={"Authorization": token, "Content-Type": "application/json"}), timeout=30) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read())

        try:
            with patch.object(concurrent.futures.Future, "result", expire_wait):
                code, _ = await asyncio.to_thread(post, self.bearer(), request())
            self.assertEqual(code, 500)
            release.set()
            await asyncio.wait_for(settled.wait(), 30)
            self.assertTrue(await asyncio.to_thread(auth_finished.wait, 30))
            self.assertEqual(self.sched.router.promised("medium"), 0)
            self.assertEqual(self.sched.router.dump(), {"decisions": {}})
            self.assertFalse(self.sched.state_path.exists())
            code, answer = await asyncio.to_thread(post, self.bearer(run_id="101"), request(run_id="101", medium=1))
            self.assertEqual((code, answer["routes"]["medium"]["reason"]), (200, "empty_queue"))
        finally:
            release.set()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            await asyncio.to_thread(self.sched.oidc_executor.shutdown, wait=True, cancel_futures=True)

    async def test_router_config_loaded_from_root_not_scheduler_env(self):
        path = self.tmp / "config.json"
        path.write_text(json.dumps({"repositories": ["acme/widgets"], "github_app": {},
                                    "webhook": {"secret_path": "unused"},
                                    "router": {"enabled": False, "max_wait_s": 100}}))
        loaded = scheduler.load_config(path, env={"SCHED_ROUTER": "invalid"}, root=self.tmp)
        self.assertFalse(loaded.router["enabled"])
        self.assertEqual(loaded.router["max_wait_s"], 100)
        self.assertEqual(loaded.router["promise_ttl_s"], 300)

    async def test_forged_kid_burst_keeps_cached_identity_and_shared_executor_available(self):
        await asyncio.to_thread(self.sched.oidc.verify, self.bearer())  # warm cache
        entered, release = threading.Event(), threading.Event()
        fetched = []

        def held_refresh(*_args, **_kwargs):
            fetched.append(self.clock())
            entered.set()
            if not release.wait(30):
                raise AssertionError("refresh was not released")
            return FakeResponse(json.dumps({"keys": [signing_key()]}).encode())

        self.sched.oidc.opener = held_refresh
        tokens = ["Bearer " + signed_token(
            {"nbf": self.clock() - 1, "exp": self.clock() + 300},
            {"kid": f"forged-{index}"}) for index in range(25)]
        first = None
        with patch.object(self.sched.executor, "submit", wraps=self.sched.executor.submit) as shared:
            try:
                first = asyncio.create_task(self.sched.place(request(), tokens[0]))
                self.assertTrue(await asyncio.to_thread(entered.wait, 30))
                burst = await asyncio.wait_for(asyncio.gather(*(
                    self.sched.place(request(), token) for token in tokens[1:])), 30)
                self.assertTrue(all(code in (401, 503) for code, _ in burst))
                self.assertEqual(len(fetched), 1)
                self.assertEqual(self.sched.router.dump(), {"decisions": {}})
                # A fresh known key authenticates even while unknown-key I/O is held.
                code, answer = await asyncio.wait_for(self.sched.place(
                    request(run_id="200", medium=1), self.bearer(run_id="200")), 30)
                self.assertEqual((code, answer["routes"]["medium"]["route"]), (200, "server"))
                shared.assert_not_called()
            finally:
                release.set()
                if first is not None:
                    self.assertEqual((await asyncio.wait_for(first, 30))[0], 401)
            # Further forged kids reuse the cooldown; a later window permits one fetch.
            for offset, expected_fetches in ((0, 1), (60, 2)):
                self.clock.advance(offset)
                burst = await asyncio.gather(*(
                    self.sched.place(request(), token) for token in tokens))
                self.assertTrue(all(code in (401, 503) for code, _ in burst))
                self.assertEqual(len(fetched), expected_fetches)
            shared.assert_not_called()
        self.assertEqual(set(self.sched.router.dump()["decisions"]), {"200:1"})

    async def test_auth_capacity_refuses_without_queue_and_cancellation_keeps_running_slot(self):
        started, finished, release = threading.Event(), threading.Event(), threading.Event()
        guard = threading.Lock()
        workers, completed = [], []
        verify = self.sched.oidc.verify

        def held_verify(authorization):
            with guard:
                workers.append(threading.current_thread().name)
                if len(workers) == 4:
                    started.set()
            try:
                if not release.wait(30):
                    raise AssertionError("verification was not released")
                return verify(authorization)
            finally:
                with guard:
                    completed.append(authorization)
                    if len(completed) == 4:
                        finished.set()

        pending = []
        with patch.object(self.sched.oidc, "verify", held_verify), patch.object(
            self.sched.executor, "submit", wraps=self.sched.executor.submit
        ) as shared:
            try:
                pending = [asyncio.create_task(self.sched.place(
                    request(run_id=str(run_id), medium=1), self.bearer(run_id=str(run_id))))
                    for run_id in range(100, 104)]
                self.assertTrue(await asyncio.to_thread(started.wait, 30))
                for cancel_first in (False, True):
                    if cancel_first:
                        pending[0].cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await pending[0]
                    code, answer = await asyncio.wait_for(self.sched.place(
                        request(run_id="200"), self.bearer(run_id="200")), 30)
                    self.assertEqual((code, answer), (503, {"error": "authentication_busy"}))
                    self.assertEqual(len(workers), 4)
                    self.assertEqual(self.sched.router.dump(), {"decisions": {}})
                self.assertTrue(all(name.startswith("oidc") for name in workers))
                shared.assert_not_called()
            finally:
                release.set()
                await asyncio.gather(*pending, return_exceptions=True)
            self.assertTrue(await asyncio.to_thread(finished.wait, 30))
            shared.assert_not_called()
        self.assertNotIn("100:1", self.sched.router.dump()["decisions"])
        self.assertEqual((await self.sched.place(
            request(run_id="200", medium=1), self.bearer(run_id="200")))[0], 200)

    async def test_place_and_status_expose_live_pool_speed_without_altering_routes_or_replay(self):
        # Cold start fails closed on both /place and /status.json while preserving normal routing.
        status, cold = await self.sched.place(request(run_id="501", medium=6), self.bearer(run_id="501"))
        self.assertEqual(status, 200)
        self.assertEqual(cold["routes"]["medium"], {"route": "server", "expected_wait_s": 0, "reason": "empty_queue"})
        self.assertEqual((cold["pool_speed"]["degraded"], cold["pool_speed"]["basis"]), (True, "no_samples"))
        self.assertEqual(self.sched.status()["pool_speed"], cold["pool_speed"])

        # Feed a fresh quiet host sample with active local VMs (12 active vCPUs).
        self.sched.shapes = {"medium": {"vcpus": 6, "memory_gib": 16}}
        self.sched.vms = [
            scheduler.Vm("medium", self.clock(), id="v1", state="assigned", shape={"vcpus": 6, "memory_gib": 16}),
            scheduler.Vm("medium", self.clock(), id="v2", state="assigned", shape={"vcpus": 6, "memory_gib": 16}),
        ]
        self.host.snap["cpu_psi"] = 0.12
        self.sched.resource_reader.read = lambda _now: {
            "cpu_cores": 192,
            "cpu_idle_cores": 137.8,
            "disk_device": "259:0",
            "disk_write_bps": 0.0,
            "io_full_psi": 0.0,
        }
        self.sched.sample_host(self.clock())
        self.clock.advance(6.4)
        status, normal = await self.sched.place(request(run_id="502", medium=6), self.bearer(run_id="502"))
        self.assertEqual(status, 200)
        self.assertEqual(normal["routes"]["medium"]["route"], "server")
        self.assertEqual(normal["pool_speed"], {
            "degraded": False,
            "slowdown_ratio": None,
            "busy_cores_5m": 54.2,
            "cpu_cores": 192,
            "active_vcpus": 12,
            "cpu_psi": 0.12,
            "basis": "busy_cores_5m",
            "window_s": 300,
            "sample_age_s": 6.4,
        })
        self.assertEqual(self.sched.status()["pool_speed"], normal["pool_speed"])

        # Transition to high busy load (>0.42) after window ages out: /place reports degraded=True,
        # while replaying run 501 preserves its exact recorded routes and attaches fresh valid pool_speed JSON.
        self.clock.advance(320.0)
        self.sched.resource_reader.read = lambda _now: {
            "cpu_cores": 192,
            "cpu_idle_cores": 100.0,  # 92/192 = 0.479 >= 0.42
            "disk_device": "259:0",
            "disk_write_bps": 0.0,
            "io_full_psi": 0.0,
        }
        self.sched.sample_host(self.clock())
        self.clock.advance(5.0)
        status, replay = await self.sched.place(request(run_id="501", medium=6), self.bearer(run_id="501"))
        self.assertEqual(status, 200)
        self.assertEqual(replay["routes"], cold["routes"])
        self.assertIs(replay["pool_speed"]["degraded"], True)
        self.assertEqual(replay["pool_speed"]["basis"], "busy_cores_5m")
        self.assertEqual(replay["pool_speed"]["busy_cores_5m"], 92.0)
        self.assertEqual(json.loads(json.dumps(replay["pool_speed"])), replay["pool_speed"])
        self.assertEqual(self.sched.status()["pool_speed"], replay["pool_speed"])


class RouterCapacityTests(SchedulerCase):
    PRIMARY = "acme/widgets"
    SECONDARY = "acme/gadgets"

    def prepare_dynamic(self, *, max_creating=10, repositories=None, repository_priority=None,
                        dynamic_overrides=None, mem_available_gib=111.2, cpu_idle_cores=19.3,
                        slice_current_gib=10.0, slice_high_gib=400.0, slice_max_gib=400.0,
                        disk_write_bps=100.0, disk_capacity_bps=10000.0):
        """Seed bimodal small/large and steady medium histories on a controlled host sample.

        Forecasts (duration=100 s):
          small:  p50 = (2.5 GiB, 0.7 cores), p90 = (8.0 GiB, 2.1 cores)
          medium: p50 = p90 = (10.0 GiB, 3.0 cores)
          large:  p50 = (12.0 GiB, 3.0 cores), p90 = (18.0 GiB, 5.0 cores)
          fast:   p50 = p90 = (1.5 GiB, 0.5 cores)
        Default host sample with reserve_gib=48.0 gives medium +53.2 GiB mem and +16.3 CPU cores
        headroom (6 candidate-sized medium shares) when pending is empty.
        """
        overrides = {
            "dynamic_classes": ["small", "medium", "large"],
            "warm": {},
            "max_creating": max_creating,
            "dynamic_admission": {**dynamic_admission.DEFAULTS, "min_samples": 1, **(dynamic_overrides or {})},
        }
        if repositories is not None:
            overrides["repositories"] = list(repositories)
        if repository_priority is not None:
            overrides["repository_priority"] = dict(repository_priority)
        self.sched = self.make(**overrides)
        self.sched.state_path = self.tmp / "state.json"
        self.sched.shapes = {kind: dict(SHAPE) for kind in LINUX}
        for _ in range(8):
            self.sched.forecasts.note(timeline(memory=2.5, cpu=70, disk=1000, scratch=0, **{"class": "small"}))
            self.sched.forecasts.note(timeline(memory=12.0, cpu=300, disk=1000, scratch=0, **{"class": "large"}))
        for _ in range(2):
            self.sched.forecasts.note(timeline(memory=8.0, cpu=210, disk=1000, scratch=0, **{"class": "small"}))
            self.sched.forecasts.note(timeline(memory=18.0, cpu=500, disk=1000, scratch=0, **{"class": "large"}))
        for _ in range(10):
            self.sched.forecasts.note(timeline(memory=10.0, cpu=300, disk=1000, scratch=0, **{"class": "medium"}))
            self.sched.forecasts.note(timeline(memory=1.5, cpu=50, disk=500, scratch=0, **{"class": "fast"}))
        self.set_host(mem_available_gib=mem_available_gib, cpu_idle_cores=cpu_idle_cores,
                      slice_current_gib=slice_current_gib, slice_high_gib=slice_high_gib,
                      slice_max_gib=slice_max_gib, disk_write_bps=disk_write_bps,
                      disk_capacity_bps=disk_capacity_bps)

    def set_host(self, *, mem_available_gib=111.2, cpu_idle_cores=19.3, slice_current_gib=10.0,
                 slice_high_gib=400.0, slice_max_gib=400.0, mem_psi=0.0, cpu_psi=0.0, io_full_psi=0.0,
                 disk_write_bps=100.0, disk_capacity_bps=10000.0):
        now = self.clock()
        self.host.snap = {
            **snapshot(now, mem_available_gib=mem_available_gib, mem_psi=mem_psi, cpu_psi=cpu_psi,
                       io_full_psi=io_full_psi, slice_current=int(slice_current_gib * GIB),
                       slice_raw_current=int(slice_current_gib * GIB),
                       slice_high=int(slice_high_gib * GIB), slice_max=int(slice_max_gib * GIB)),
        }
        self.sched.resource_reader.read = lambda _now: {
            "cpu_idle_cores": cpu_idle_cores, "disk_device": "259:0",
            "disk_write_bps": disk_write_bps, "resource_error": None,
        }
        for at in (now - 30, now - 15, now):
            self.sched.dynamic_policy.observe(snapshot(at, disk_write_bps=disk_capacity_bps), at)
        self.sched.host_sampled_at = now - self.sched.cfg.dynamic_admission["sample_s"] - 1
        self.sched.sample_host(now)

    def add_queued(self, kind, count, at, repository=None):
        start_id = max(self.sched.jobs, default=0) + 1
        for offset in range(count):
            job_id = start_id + offset
            self.sched.jobs[job_id] = scheduler.Job(
                job_id, kind, at, queued_at=at, trusted=True,
                name="tests", workflow="CI", repository=repository or self.PRIMARY,
            )

    async def test_newer_small_burst_does_not_zero_medium_capacity(self):
        self.prepare_dynamic()
        now = self.clock()
        baseline = self.sched.router_capacity({})["medium"]
        self.assertEqual(baseline, 6)  # +53.2 GiB / 10 GiB and +16.3 cores / 3.0 cores -> 1 + 5
        # Medium already has an unserved job from 60 s ago; 20 newer small jobs arrive 10 s ago.
        self.add_queued("medium", 1, now - 60)
        self.add_queued("small", 20, now - 10)
        capacity = self.sched.router_capacity({"small": 20, "medium": 1})
        self.assertEqual(capacity["medium"], 6)
        # Same-timestamp small burst when medium has no unserved jobs yet also never blocks medium.
        self.sched.jobs.clear()
        self.add_queued("small", 20, now)
        self.assertEqual(self.sched.router_capacity({"small": 20})["medium"], 6)

    async def test_older_competing_jobs_deduct_fifo_bounded_by_max_creating_at_p50(self):
        self.prepare_dynamic(max_creating=10)
        now = self.clock()
        # 20 older small jobs queued ahead of a new medium run: bounded by max_creating=10 at p50
        # (10 * 2.5 GiB = 25 GiB, 10 * 0.7 = 7.0 cores), leaving +28.2 GiB (3 shares) and +9.3 cores (4 shares).
        self.add_queued("small", 20, now - 30)
        self.assertEqual(self.sched.router_capacity({"small": 20})["medium"], 3)
        # Adding 30 more older small jobs does not exceed the max_creating bound.
        self.add_queued("small", 30, now - 40)
        self.assertEqual(self.sched.router_capacity({"small": 50})["medium"], 3)
        # Lowering max_creating tightens the competing bound (4 * 2.5 = 10 GiB -> +43.2 GiB -> 5 shares).
        self.sched.cfg.max_creating = 4
        self.assertEqual(self.sched.router_capacity({"small": 50})["medium"], 5)

        # Older equal-priority large jobs ahead of medium deduct their p50 shares (12 GiB, 3 cores each).
        self.sched.jobs.clear()
        self.sched.cfg.max_creating = 10
        self.add_queued("medium", 1, now - 60)
        self.add_queued("large", 3, now - 120)
        # 3 * 12 = 36 GiB -> +17.2 GiB (2 shares); 3 * 3 = 9 cores -> +7.3 cores (3 shares).
        self.assertEqual(self.sched.router_capacity({"large": 3, "medium": 1})["medium"], 2)
        # 5 older large jobs (60 GiB > +53.2 GiB) genuinely exhaust medium's remaining headroom.
        self.add_queued("large", 2, now - 120)
        self.assertEqual(self.sched.router_capacity({"large": 5, "medium": 1})["medium"], 0)

        # Mixed older classes with a tight max_creating cap select oldest FIFO entries first:
        # 2 large at now-120 (24 GiB) + 2 small at now-90 (5 GiB) = 29 GiB -> +24.2 GiB -> 3 shares.
        self.sched.jobs.clear()
        self.sched.cfg.max_creating = 4
        self.add_queued("large", 2, now - 120)
        self.add_queued("small", 6, now - 90)
        self.assertEqual(self.sched.router_capacity({"large": 2, "small": 6})["medium"], 3)

    async def test_multi_repository_priority_isolates_primary_and_respects_higher_priority_for_secondary(self):
        self.prepare_dynamic(
            max_creating=10,
            repositories=[self.PRIMARY, self.SECONDARY],
            repository_priority={self.PRIMARY: 10, self.SECONDARY: 0},
        )
        now = self.clock()
        # 50 old low-priority app-template small jobs must never reduce primary medium capacity.
        self.add_queued("small", 50, now - 600, repository=self.SECONDARY)
        self.assertEqual(self.sched.router_capacity({"small": 50}, repository=self.PRIMARY)["medium"], 6)
        # Higher-priority primary small jobs (even queued at `now`) still rank ahead of secondary medium.
        self.sched.jobs.clear()
        self.add_queued("small", 5, now, repository=self.PRIMARY)
        # 5 * 2.5 GiB = 12.5 GiB -> +40.7 GiB (5 shares), 5 * 0.7 = 3.5 cores -> +12.8 cores (5 shares).
        self.assertEqual(self.sched.router_capacity({"small": 5}, repository=self.SECONDARY)["medium"], 5)
        self.assertEqual(self.sched.router_capacity({"small": 5}, repository=self.PRIMARY)["medium"], 6)
        # Primary medium unserved jobs do not shift secondary's own_rank_time ahead of primary small jobs.
        self.add_queued("medium", 1, now - 60, repository=self.PRIMARY)
        self.assertEqual(self.sched.router_capacity({"small": 5, "medium": 1}, repository=self.SECONDARY)["medium"], 5)

    async def test_negative_cases_real_host_saturation_pressure_and_holds_return_zero(self):
        # Memory shortage at reserve_gib (48 + 5 = 53 GiB < 48 + 10 GiB medium candidate).
        self.prepare_dynamic(mem_available_gib=53.0, cpu_idle_cores=40.0)
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)

        # CPU shortage with cpu_reserve_cores=0 (2.0 idle < 3.0 core medium candidate).
        self.prepare_dynamic(mem_available_gib=200.0, cpu_idle_cores=2.0,
                             dynamic_overrides={"cpu_reserve_cores": 0.0})
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)

        # CPU shortage with cpu_reserve_cores=24 (26.0 - 24.0 = 2.0 < 3.0 core medium candidate).
        self.prepare_dynamic(mem_available_gib=200.0, cpu_idle_cores=26.0,
                             dynamic_overrides={"cpu_reserve_cores": 24.0})
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)

        # All four PRESSURE_SIGNALS force capacity=0.
        for label, host_kwargs in (
            ("memory_pressure", {"mem_psi": 25.0}),
            ("cpu_pressure", {"cpu_psi": 55.0}),
            ("io_pressure", {"io_full_psi": 15.0}),
            ("disk_write", {"disk_write_bps": 9000.0, "disk_capacity_bps": 10000.0}),
        ):
            with self.subTest(signal=label):
                self.prepare_dynamic()
                self.set_host(**host_kwargs)
                self.assertEqual(self.sched.router_capacity({})["medium"], 0)

        # Active class holds (blocked/held, no_create_until, never_online_until) force capacity=0.
        for hold_attr in ("blocked_until", "no_create_until", "never_online_until"):
            with self.subTest(hold=hold_attr):
                self.prepare_dynamic()
                getattr(self.sched, hold_attr)["medium"] = self.clock() + 60
                self.assertEqual(self.sched.router_capacity({})["medium"], 0)

        # Empty/missing host_sample or unknown forecast returns {} without raising.
        self.prepare_dynamic()
        self.sched.host_sample = {}
        self.assertEqual(self.sched.router_capacity({}), {})
        self.prepare_dynamic()
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        self.assertEqual(self.sched.router_capacity({}), {})

    async def test_router_capacity_does_not_mutate_live_policy_and_recovers_past_stale_room_latch(self):
        self.prepare_dynamic(mem_available_gib=50.0, cpu_idle_cores=1.0)
        now = self.clock()
        # Trigger real available_memory and cpu_idle latches on live dynamic_policy.
        refused = self.sched.dynamic_policy.decide("medium", self.sched.candidate_forecast("medium"),
                                                   self.sched.host_sample, [], now)
        self.assertFalse(refused["allowed"])
        self.assertIn("available_memory", refused["blocked"])
        self.assertIn("cpu_idle", refused["blocked"])

        # Host recovers to +2.0 GiB mem and +0.2 cores (positive, yet still inside recover hysteresis).
        self.set_host(mem_available_gib=60.0, cpu_idle_cores=3.2)
        self.add_queued("medium", 1, now - 60)
        self.add_queued("small", 10, now - 10)
        before = deepcopy(self.sched.dynamic_policy.__dict__)
        # router_capacity sees positive room (1 share) without being zeroed by stale room latches
        # or newer small jobs, and leaves live dynamic_policy untouched (so live admission still
        # enforces hysteresis).
        self.assertEqual(self.sched.router_capacity({"small": 10, "medium": 1})["medium"], 1)
        self.assertEqual(self.sched.dynamic_policy.__dict__, before)
        live_after = self.sched.dynamic_policy.decide("medium", self.sched.candidate_forecast("medium"),
                                                      self.sched.host_sample, [], now)
        self.assertFalse(live_after["allowed"])
        self.assertIn("available_memory", live_after["blocked"])

        # A real pressure latch in the recovery band (15 <= mem_psi=17 < 20) still zeroes capacity
        # without mutating live dynamic_policy.
        self.prepare_dynamic()
        self.set_host(mem_psi=25.0)
        self.sched.dynamic_policy.decide("medium", self.sched.candidate_forecast("medium"),
                                         self.sched.host_sample, [], self.clock())
        self.set_host(mem_psi=17.0)
        before_pressure = deepcopy(self.sched.dynamic_policy.__dict__)
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)
        self.assertEqual(self.sched.dynamic_policy.__dict__, before_pressure)

    async def test_dec4_false_spill_and_saturated_host_end_to_end_place_replay(self):
        def setup_backlog(*, mem_available_gib, cpu_idle_cores, dynamic_overrides=None,
                          small_count=0, small_offset_s=-10):
            self.prepare_dynamic(max_creating=10, mem_available_gib=mem_available_gib,
                                 cpu_idle_cores=cpu_idle_cores, dynamic_overrides=dynamic_overrides)
            now = self.clock()
            # 34 concurrent medium timelines (p50=400 s) seed peak_running=34.
            self.sched.router.seed([
                {"job_id": f"hist-{i}", "class": "medium",
                 "t": {"first_step": now - 3600, "done": now - 3200}}
                for i in range(34)
            ])
            # 18 running medium VMs already ramped (at peak RSS -> 0 remaining growth so host headroom is exact).
            for i in range(18):
                job_id = 1000 + i
                self.sched.jobs[job_id] = scheduler.Job(
                    job_id, "medium", now - 200, status="in_progress",
                    first_step_at=now - 100, trusted=True, name="tests", workflow="CI",
                )
                self.sched.vms.append(scheduler.Vm(
                    "medium", now - 200, id=f"run-{i}", state="assigned",
                    job_id=job_id, shape=dict(SHAPE), rss=10 * GIB,
                ))
            # 15 unserved medium jobs queued 60 s ago; settle pacing makes paced headroom 0.
            self.add_queued("medium", 15, now - 60)
            if small_count:
                self.add_queued("small", small_count, now + small_offset_s)
            self.sched.dynamic_policy.commit_start(now)

        # False-spill replay #1 (recorded headroom: +53.2 GiB mem, +16.3 CPU cores after
        # 18 ramped VMs' 7.2 GiB fleet_growth floor) with 20 newer unserved small jobs -> capacity=6,
        # peak=34 active, routes to server.
        setup_backlog(mem_available_gib=118.4, cpu_idle_cores=19.3, small_count=20, small_offset_s=-10)
        (code, answer), _ = self.sched._place_authenticated(request(run_id="501", medium=20))
        self.assertEqual(code, 200)
        route = answer["routes"]["medium"]
        inputs = self.sched.router.decisions["501:1"]["inputs"]["medium"]
        self.assertEqual((route["route"], route["reason"]), ("server", "within_max_wait"))
        self.assertEqual((inputs["headroom"], inputs["capacity"], inputs["peak_running"]), (0, 6, 34))
        self.assertLessEqual(route["expected_wait_s"], 480)

        # False-spill replay #2: 20 older unserved small jobs ahead of medium (bounded by max_creating=10 at p50)
        # -> capacity=3 (> 0), peak=34 stays active, routes to server.
        setup_backlog(mem_available_gib=118.4, cpu_idle_cores=19.3, small_count=20, small_offset_s=-90)
        (code, answer), _ = self.sched._place_authenticated(request(run_id="502", medium=20))
        self.assertEqual(code, 200)
        route = answer["routes"]["medium"]
        inputs = self.sched.router.decisions["502:1"]["inputs"]["medium"]
        self.assertEqual((route["route"], route["reason"]), ("server", "within_max_wait"))
        self.assertEqual((inputs["capacity"], inputs["peak_running"]), (3, 34))

        # Genuinely saturated replay #1: memory at reserve_gib (only +5 GiB free < 10 GiB medium candidate)
        # -> capacity=0, peak disabled, overflows to hosted.
        setup_backlog(mem_available_gib=53.0, cpu_idle_cores=45.9)
        (code, answer), _ = self.sched._place_authenticated(request(run_id="503", medium=20))
        self.assertEqual(code, 200)
        route = answer["routes"]["medium"]
        inputs = self.sched.router.decisions["503:1"]["inputs"]["medium"]
        self.assertEqual((route["route"], route["reason"]), ("hosted", "max_wait_exceeded"))
        self.assertEqual((inputs["capacity"], inputs["peak_running"]), (0, None))
        self.assertGreater(route["expected_wait_s"], 480)

        # Genuinely saturated replay #2: CPU shortage at cpu_reserve_cores=0 -> capacity=0, overflows to hosted.
        setup_backlog(mem_available_gib=172.3, cpu_idle_cores=2.0,
                      dynamic_overrides={"cpu_reserve_cores": 0.0})
        (code, answer), _ = self.sched._place_authenticated(request(run_id="504", medium=20))
        self.assertEqual(code, 200)
        route = answer["routes"]["medium"]
        inputs = self.sched.router.decisions["504:1"]["inputs"]["medium"]
        self.assertEqual((route["route"], route["reason"]), ("hosted", "max_wait_exceeded"))
        self.assertEqual((inputs["capacity"], inputs["peak_running"]), (0, None))

        # Genuinely saturated replay #3: CPU shortage at cpu_reserve_cores=24 (a recorded rollout)
        # with ample RAM (172.3 GiB) -> capacity=0, peak disabled, overflows to hosted.
        setup_backlog(mem_available_gib=172.3, cpu_idle_cores=26.0,
                      dynamic_overrides={"cpu_reserve_cores": 24.0})
        (code, answer), _ = self.sched._place_authenticated(request(run_id="505", medium=20))
        self.assertEqual(code, 200)
        route = answer["routes"]["medium"]
        inputs = self.sched.router.decisions["505:1"]["inputs"]["medium"]
        self.assertEqual((route["route"], route["reason"]), ("hosted", "max_wait_exceeded"))
        self.assertEqual((inputs["capacity"], inputs["peak_running"]), (0, None))

    async def test_router_capacity_accounts_for_max_active_vcpus_without_latch_false_zero(self):
        # max_active_vcpus=176 with 6-vCPU medium and ample memory/idle CPU.
        self.prepare_dynamic(mem_available_gib=300.0, cpu_idle_cores=120.0,
                             dynamic_overrides={"max_active_vcpus": 176, "vcpu_recover_margin": 6.0})
        self.sched.shapes = {
            "small": {"vcpus": 2, "memory_gib": 8},
            "medium": {"vcpus": 6, "memory_gib": 16},
            "large": {"vcpus": 8, "memory_gib": 32},
            "fast": {"vcpus": 2, "memory_gib": 4},
        }
        now = self.clock()
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        for kind, mem, cpu in (("small", 2.0, 1.0), ("medium", 4.0, 2.0), ("large", 6.0, 3.0), ("fast", 1.0, 0.5)):
            for idx in range(20):
                self.sched.forecasts.note({
                    "class": kind, "shape": self.sched.shapes[kind],
                    "t": {"first_step": 0, "done": 100},
                    "resources": {"peak_rss_bytes": int(mem * GIB), "cpu_seconds": cpu * 100,
                                  "disk_written_bytes": 1000, "scratch_bytes": 0},
                })
        # 26 busy medium (156) + 2 busy small (4) = 160 active vCPUs (+ 1 destroying medium excluded).
        # Mark them ramped (first_step_at < now - ramp_s) with full RSS so active_vcpus is the binding cap.
        self.sched.vms = [
            *[scheduler.Vm("medium", now - 120, id=f"m{i}", state="assigned", job_id=1000 + i,
                           shape={"vcpus": 6, "memory_gib": 16}, rss=int(4 * GIB))
              for i in range(26)],
            *[scheduler.Vm("small", now - 120, id=f"s{i}", state="assigned", job_id=2000 + i,
                           shape={"vcpus": 2, "memory_gib": 8}, rss=int(2 * GIB))
              for i in range(2)],
            scheduler.Vm("medium", now - 120, id="d0", state="destroying", shape={"vcpus": 6, "memory_gib": 16}),
        ]
        for vm in self.sched.vms:
            if vm.job_id is not None:
                self.sched.jobs[vm.job_id] = scheduler.Job(
                    vm.job_id, vm.kind, now - 120, status="in_progress", first_step_at=now - 100, trusted=True
                )
        # room = 176 - 160 - 6 = 10 -> 1 + floor(10/6) = 2 slots.
        self.assertEqual(self.sched.router_capacity({})["medium"], 2)
        # 3 older unserved small jobs ahead consume 6 vCPUs -> room = 176 - 166 - 6 = 4 -> 1 slot.
        self.add_queued("small", 3, now - 60)
        self.assertEqual(self.sched.router_capacity({"small": 3})["medium"], 1)
        self.sched.jobs = {jid: job for jid, job in self.sched.jobs.items() if job.status != "queued"}
        # Add 2 more busy medium VMs -> 172 active vCPUs -> room = -2 -> 0 slots.
        for i in range(2):
            jid = 3000 + i
            self.sched.jobs[jid] = scheduler.Job(
                jid, "medium", now - 120, status="in_progress", first_step_at=now - 100, trusted=True
            )
            self.sched.vms.append(
                scheduler.Vm("medium", now - 120, id=f"m_extra_{i}", state="assigned", job_id=jid,
                             shape={"vcpus": 6, "memory_gib": 16}, rss=int(4 * GIB))
            )
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)
        # Trigger live cpu_vcpu_cap latch, then free 1 medium (166 active -> room=4, inside margin=6):
        # router_capacity must still see 1 slot (not zeroed by stale latch) without mutating live policy.
        refused = self.sched.dynamic_policy.decide(
            "medium", self.sched.candidate_forecast("medium"), self.sched.host_sample, [], now,
            active_vcpus=172, candidate_vcpus=6,
        )
        self.assertEqual((refused["allowed"], refused["signal"]), (False, "cpu_vcpu_cap"))
        self.sched.vms.pop()  # 166 active vCPUs
        before = deepcopy(self.sched.dynamic_policy.__dict__)
        self.assertEqual(self.sched.router_capacity({})["medium"], 1)
        self.assertEqual(self.sched.dynamic_policy.__dict__, before)
