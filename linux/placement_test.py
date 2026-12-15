"""Pure placement and durable-ledger behavior with injected time and no services."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import math
from pathlib import Path
import threading
import time
import unittest

import dynamic_admission
from dynamic_admission import GIB

from placement import (CLASSES, DEFAULTS, POOL_SPEED_DEFAULTS, PRESSURE_SIGNALS, PlacementRouter,
                       PoolSpeedTracker, capacity_slots, estimate_wait, job_position, start_wait,
                       validate_config, validate_pool_speed_config, validate_request)

# One recorded /place decision per (class, route, reason) seen on a live server over two days,
# with the inputs the scheduler fed the router (state.json router.decisions, run ids kept, job ids dropped).
RECORDED = Path(__file__).with_name("placement.recorded-decisions.json")


def _key_of(entry):
    return f"{entry['request']['run_id']}:{entry['request']['run_attempt']}"


def request(run="123", attempt="1", **counts):
    return {"run_id": run, "run_attempt": attempt, "workflow": "CI", "counts": counts}


class Clock:
    def __init__(self, now=1800000000):
        self.now = now

    def __call__(self):
        return self.now


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.router = PlacementRouter(now=self.clock)

    def finish(self, count, kind="medium", done_at=None):
        done_at = self.clock() if done_at is None else done_at
        for job_id in range(count):
            self.assertTrue(self.router.note_completion(job_id, kind, done_at))

    def test_empty_class_accepts_whole_request_and_omits_zero_classes(self):
        result = self.router.place(request(medium=10), {}, headroom={"medium": 0})
        self.assertEqual(result, {"routes": {"medium": {
            "route": "server", "expected_wait_s": 0, "reason": "empty_queue"}}})
        self.assertEqual(self.router.promised("medium"), 10)
        self.assertEqual(self.router.promised("small"), 0)
        huge = self.router.place(request(run="456", large=10 ** 400), {}, headroom={"large": 10 ** 400})
        self.assertEqual(huge["routes"]["large"]["expected_wait_s"], 0)

    def test_rate_uses_completions_over_fifteen_minutes_and_the_runs_median_job(self):
        self.finish(45)
        result = self.router.place(request(medium=8), {"medium": 40})
        # The median of 8 jobs is the 4th, at queue position 44; 3 finishes a minute start it in 880 s.
        self.assertEqual(result["routes"]["medium"], {
            "route": "hosted", "expected_wait_s": 880, "reason": "max_wait_exceeded"})
        self.assertEqual(self.router.promised("medium"), 0)

    def test_1419_idle_decision_uses_capacity_despite_two_recent_completions(self):
        # A recorded decision: medium unserved=0, promised=3, n=11,
        # completions=2. The old estimate was 6300 seconds.
        self.router.place(request(run="122", medium=3), {}, headroom={"medium": 3})
        self.finish(2)
        answer = self.router.place(request(medium=11), {}, headroom={"medium": 14})
        self.assertEqual(answer["routes"]["medium"], {
            "route": "server", "expected_wait_s": 0, "reason": "capacity_available"})

    def test_1031_backlog_remains_hosted_with_no_admission_room(self):
        self.finish(36)
        for queued in (250, 300):
            # 10:31:33 recorded 250 unserved, 20 requested, 36 completions.
            with self.subTest(queued=queued):
                answer = self.router.place(request(run=str(queued), medium=20), {"medium": queued},
                                           headroom={"medium": 0}, running={"medium": 20})
                self.assertEqual(answer["routes"]["medium"]["route"], "hosted")
                self.assertEqual(answer["routes"]["medium"]["expected_wait_s"], (queued + 10) * 25)

    def test_1419_capacity_joins_running_in_the_runtime_floor(self):
        now = self.clock()
        self.router.place(request(run="122", medium=3), {}, headroom={"medium": 0})
        self.router.seed([{"job_id": 90, "class": "medium",
                           "t": {"first_step": now - 2000, "done": now - 1622}}])
        self.finish(2)
        answer = self.router.place(request(medium=11), {}, headroom={"medium": 8}, running={"medium": 1})
        # The 6th of 11 jobs sits at position 3 + 6 = 9; 8 start now, the 9th waits one finish at
        # concurrency 9 / (378 s / 60) = 10/7 per minute: 42 s.
        self.assertEqual(answer["routes"]["medium"], {
            "route": "server", "expected_wait_s": 42, "reason": "within_max_wait"})
        self.assertAlmostEqual(self.router.decisions["123:1"]["inputs"]["medium"]["service_rate"], 10 / 7)

    def test_partial_headroom_uses_running_over_timeline_p50_floor(self):
        now = self.clock()
        self.router.seed([{"job_id": 90, "class": "medium", "t": {"first_step": now - 2000, "done": now - 1460}},
                          {"job_id": 91, "class": "small", "t": {"first_step": now - 2000, "done": now - 1990}}])
        self.finish(2)
        answer = self.router.place(request(medium=12), {"medium": 1}, headroom={"medium": 5}, running={"medium": 4})
        # Median job at position 1 + 6 = 7, two past the 5 free slots, at (4 + 5) / 9 min = 1 per minute.
        self.assertEqual(answer["routes"]["medium"], {
            "route": "server", "expected_wait_s": 120, "reason": "within_max_wait"})
        inputs = self.router.dump()["decisions"]["123:1"]["inputs"]["medium"]
        self.assertEqual((inputs["headroom"], inputs["running"], inputs["p50_runtime_s"], inputs["service_rate"]),
                         (5, 4, 540, 1))

    def test_runtime_survives_completion_window_and_seed_deduplicates(self):
        now = self.clock()
        rows = [{"job_id": 1, "class": "medium", "t": {"first_step": now - 2000, "done": now - 1880}},
                {"job_id": 2, "class": "medium", "t": {"first_step": now - 2000, "done": now - 1640}},
                {"job_id": 3, "class": "medium", "t": {"first_step": now, "done": now + 120}},
                {"job_id": 4, "class": "medium", "t": {"first_step": now, "done": now}}]
        self.router.seed(rows + rows)
        answer = self.router.place(request(medium=1), {"medium": 1}, running={"medium": 2})
        self.assertEqual(answer["routes"]["medium"]["expected_wait_s"], 240)
        self.assertEqual(self.router.decisions["123:1"]["inputs"]["medium"]["p50_runtime_s"], 240)
        # Known runtime with no running work supplies no throughput; this is
        # capacity exhaustion rather than the truly unknown no_finish_rate case.
        answer = self.router.place(request(run="124", medium=1), {})
        self.assertEqual(answer["routes"]["medium"]["reason"], "max_wait_exceeded")

    def test_promise_ttl_is_per_decision_across_restart_and_renewed_arrivals(self):
        self.router = PlacementRouter({"promise_ttl_s": 10}, now=self.clock)
        self.router.place(request(medium=3), {}, headroom={"medium": 3})
        self.assertTrue(self.router.observe(123, 1, 90, "medium"))
        self.clock.now += 9
        self.router.place(request(run="124", medium=3), {}, headroom={"medium": 5})
        restored = PlacementRouter({"promise_ttl_s": 10}, now=self.clock)
        restored.load(self.router.dump())
        self.assertEqual(restored.promised("medium"), 5)
        self.clock.now += 1
        self.assertEqual(restored.promised("medium"), 3)
        self.assertTrue(restored.expire())
        self.assertFalse(restored.observe(123, 1, 91, "medium"))
        self.assertTrue(restored.observe(124, 1, 92, "medium"))
        self.assertFalse(restored.observe(124, 1, 92, "medium"))
        self.assertEqual(restored.promised("medium"), 2)
        self.clock.now += 9
        self.assertEqual(restored.promised("medium"), 0)

    def test_positive_backlog_without_finish_rate_is_hosted_with_json_null(self):
        result = self.router.place(request(medium=1), {"medium": 1})
        self.assertEqual(result["routes"]["medium"], {
            "route": "hosted", "expected_wait_s": None, "reason": "no_finish_rate"})
        self.assertIn('"expected_wait_s": null', json.dumps(result, allow_nan=False))

    def test_boundary_wait_is_server_and_classes_have_independent_rates(self):
        self.finish(45)
        # Median job at position 20 + 4 = 24, at 3 finishes a minute: exactly max_wait_s.
        result = self.router.place(request(small=1, medium=8, large=1), {"medium": 20, "large": 1}, headroom={"small": 1})
        self.assertEqual(result["routes"]["medium"], {
            "route": "server", "expected_wait_s": 480, "reason": "within_max_wait"})
        self.assertEqual(result["routes"]["small"]["reason"], "empty_queue")
        self.assertEqual(result["routes"]["large"]["reason"], "no_finish_rate")

    def test_promise_is_included_in_next_request_and_excluded_after_expiry(self):
        self.router.place(request(medium=10), {}, headroom={"medium": 10})
        second = self.router.place(request(run="124", medium=1), {})
        self.assertEqual(second["routes"]["medium"]["reason"], "no_finish_rate")
        self.clock.now += DEFAULTS["promise_ttl_s"]
        self.assertEqual(self.router.promised("medium"), 0)
        third = self.router.place(request(run="125", medium=1), {}, headroom={"medium": 1})
        self.assertEqual(third["routes"]["medium"]["reason"], "empty_queue")
        self.assertEqual(self.router.dump()["decisions"]["123:1"]["remaining"]["medium"], 0)

    def test_repeat_preserves_exact_state_after_ttl_and_changed_inputs(self):
        answer = self.router.place(request(medium=10), {}, headroom={"medium": 10})
        before = self.router.dump()
        self.clock.now += 10000
        repeat = self.router.place(request(medium=100), {"medium": 999}, health_off=True,
                                   persist=lambda: self.fail("repeat must not persist"))
        self.assertEqual(repeat, answer)
        self.assertEqual(self.router.dump(), before)
        repeat["routes"]["medium"]["route"] = "changed"
        self.assertEqual(self.router.dump(), before)

    def test_normalized_run_attempt_identity_is_idempotent_and_attempts_are_separate(self):
        first = self.router.place(request(run=123, attempt="001", medium=2), {}, headroom={"medium": 2})
        self.assertEqual(self.router.place(request(medium=99), {}, headroom={"medium": 99}), first)
        self.router.place(request(attempt=2, small=3), {}, headroom={"small": 3})
        self.assertEqual(len(self.router.dump()["decisions"]), 2)
        self.assertEqual(self.router.promised("medium"), 2)
        self.assertEqual(self.router.promised("small"), 3)

    def test_simultaneous_decisions_include_first_request_promises(self):
        # Repeat this event-ordered thread case without relying on either winner.
        with ThreadPoolExecutor(max_workers=2) as executor:
            for _ in range(25):
                router = PlacementRouter({"max_wait_s": 1000}, now=self.clock)
                router.note_completion("complete", "medium", self.clock())
                start = threading.Barrier(2)

                def place(run):
                    start.wait()
                    return router.place(request(run=run, medium=1), {})

                results = [executor.submit(place, run) for run in ("1", "2")]
                routes = [result.result()["routes"]["medium"] for result in results]
                self.assertEqual(sorted(route["route"] for route in routes), ["hosted", "server"])
                self.assertEqual(sorted(route["expected_wait_s"] for route in routes), [0, 1800])
                self.assertEqual(router.promised("medium"), 1)

    def test_persistence_can_snapshot_under_lock_before_answer(self):
        snapshots = []

        def persist():
            self.assertTrue(self.router.lock._is_owned())
            snapshots.append(self.router.dump())

        answer = self.router.place(request(medium=2), {}, headroom={"medium": 2}, persist=persist)
        self.assertEqual(snapshots[0]["decisions"]["123:1"]["answer"], answer)
        self.assertEqual(snapshots[0]["decisions"]["123:1"]["remaining"]["medium"], 2)

    def test_failed_persistence_rolls_back_answer_promises_and_hosted_charge(self):
        self.router = PlacementRouter({"hosted_daily_job_cap": 1}, now=self.clock)

        def failed_write():
            raise OSError("disk full")

        with self.assertRaises(OSError):
            self.router.place(request(medium=1), {"medium": 1}, persist=failed_write,
                              observed_job_ids=["entry"])
        self.assertEqual(self.router.dump(), {"decisions": {}})
        result = self.router.place(request(medium=1), {"medium": 1})
        self.assertEqual(result["routes"]["medium"]["route"], "hosted")
        self.assertEqual(self.router.promised("medium"), 0)

    def test_arrivals_drain_once_including_redelivery_after_restart(self):
        self.router.place(request(medium=3), {}, headroom={"medium": 3})
        self.assertTrue(self.router.observe(123, 1, 90, "medium"))
        self.assertFalse(self.router.observe("123", "1", "90", "medium"))
        self.assertEqual(self.router.promised("medium"), 2)
        restored = PlacementRouter(now=self.clock)
        restored.load(json.loads(json.dumps(self.router.dump())))
        self.assertFalse(restored.observe(123, 1, 90, "medium"))
        self.assertTrue(restored.observe(123, 1, 91, "medium"))
        self.assertEqual(restored.promised("medium"), 1)
        self.assertFalse(restored.observe(123, 1, 92, "large"))
        self.assertFalse(restored.observe(999, 1, 92, "medium"))
        self.assertFalse(restored.observe(123, 999, 92, "medium"))

    def test_failed_persistence_preserves_older_baseline_job_deduplication(self):
        self.router = PlacementRouter({"hosted_daily_job_cap": 0}, now=self.clock)
        self.router.place(request(medium=2), {}, headroom={"medium": 2}, observed_job_ids=[10])

        def failed_write():
            raise OSError("disk full")

        with self.assertRaises(OSError):
            self.router.place(request(attempt=2, medium=2), {}, persist=failed_write,
                              observed_job_ids=[10, 11])
        self.assertFalse(self.router.observe(123, 1, 10, "medium"))
        self.assertTrue(self.router.observe(123, 1, 11, "medium"))
        self.assertEqual(self.router.promised("medium"), 1)

    def test_existing_jobs_are_baselined_without_consuming_future_promises(self):
        self.router.place(request(medium=2), {}, headroom={"medium": 2}, observed_job_ids=[10, "10", 11])
        self.assertEqual(self.router.promised("medium"), 2)
        self.assertFalse(self.router.observe(123, 1, 10, "medium"))
        restored = PlacementRouter(now=self.clock)
        restored.load(self.router.dump())
        self.assertFalse(restored.observe(123, None, 11, "medium"))
        self.assertEqual(restored.promised("medium"), 2)
        self.assertTrue(restored.observe(123, 1, 12, "medium"))
        self.assertEqual(restored.promised("medium"), 1)

    def test_a_staged_second_call_keeps_the_entry_promises_and_drains_each_arrival_once(self):
        # Web E2E: `scope` places its lanes, then `e2e-route` places the planned shards.
        entry = self.router.place(request(medium=4, small=2), {}, headroom={"medium": 10, "small": 10},
                                  observed_job_ids=["scope"])
        self.assertTrue(self.router.observe(123, 1, "build", "medium"))
        self.clock.now += 60
        staged = self.router.place({**request(medium=3), "stage": "e2e-route"}, {}, headroom={"medium": 10},
                                   observed_job_ids=["scope", "build"])
        state = self.router.dump()["decisions"]
        self.assertEqual(set(state), {"123:1", "123:1:e2e-route"})
        # The second call neither replays nor wipes the first: the entry's three
        # unarrived medium promises queue ahead of the shards and still count.
        self.assertEqual(state["123:1"]["remaining"]["medium"], 3)
        self.assertEqual(state["123:1:e2e-route"]["remaining"]["medium"], 3)
        self.assertEqual(state["123:1:e2e-route"]["inputs"]["medium"]["promised_not_arrived"], 3)
        self.assertEqual(state["123:1:e2e-route"]["request"]["stage"], "e2e-route")
        self.assertEqual(self.router.promised("medium"), 6)
        # Repeats of either call return their own stored answer and add nothing.
        self.assertEqual(self.router.place(request(medium=99), {}, health_off=True), entry)
        self.assertEqual(self.router.place({**request(medium=99), "stage": "e2e-route"}, {}, health_off=True), staged)
        self.assertEqual(self.router.promised("medium"), 6)
        # Each arrival drains one promise once, the newest decision first.
        for job_id in ("shard-1", "shard-2", "shard-3"):
            self.assertTrue(self.router.observe(123, 1, job_id, "medium"))
            self.assertEqual(self.router.observed_decision(job_id), "123:1:e2e-route")
        self.assertFalse(self.router.observe(123, 1, "shard-1", "medium"))
        self.assertFalse(self.router.observe(123, 1, "build", "medium"))
        self.assertFalse(self.router.observe(123, 1, "scope", "small"))
        self.assertTrue(self.router.observe(123, 1, "webkit", "medium"))
        self.assertEqual(self.router.observed_decision("webkit"), "123:1")
        self.assertEqual(self.router.promised("medium"), 2)
        self.assertEqual(self.router.promised("small"), 2)
        restored = PlacementRouter(now=self.clock)
        restored.load(json.loads(json.dumps(self.router.dump())))
        self.assertEqual(restored.promised("medium"), 2)
        self.assertFalse(restored.observe(123, None, "shard-2", "medium"))
        self.assertTrue(restored.observe(123, None, "area", "medium"))
        self.assertEqual(restored.promised("medium"), 1)
        # Each decision keeps its own expiry: the entry's leftover goes first.
        self.clock.now += DEFAULTS["promise_ttl_s"] - 60
        self.assertEqual(restored.promised("medium"), 0)

    def test_a_staged_hosted_answer_is_charged_once_and_unchanged_by_the_entry_call(self):
        self.router = PlacementRouter({"hosted_daily_job_cap": 5}, now=self.clock)
        self.router.place(request(medium=2), {}, health_off=True)
        self.router.place({**request(medium=3), "stage": "e2e-route"}, {}, health_off=True)
        self.router.place({**request(medium=3), "stage": "e2e-route"}, {}, health_off=True)
        # Two plus three hosted jobs, the repeat uncharged, reach the cap: another run is held on the server.
        held = self.router.place(request(run="456", medium=1), {"medium": 1})
        self.assertEqual(held["routes"]["medium"], {
            "route": "server", "expected_wait_s": None, "reason": "hosted_daily_job_cap"})
        self.assertEqual(self.router.promised("medium"), 1)

    def test_failed_staged_persistence_rolls_back_only_the_staged_decision(self):
        self.router.place(request(medium=2), {}, headroom={"medium": 2}, observed_job_ids=["scope"])

        def failed_write():
            raise OSError("disk full")

        with self.assertRaises(OSError):
            self.router.place({**request(medium=3), "stage": "e2e-route"}, {}, headroom={"medium": 3},
                              persist=failed_write, observed_job_ids=["scope", "build"])
        self.assertEqual(set(self.router.dump()["decisions"]), {"123:1"})
        self.assertEqual(self.router.promised("medium"), 2)
        self.assertTrue(self.router.observe(123, 1, "build", "medium"))
        self.assertEqual(self.router.observed_decision("build"), "123:1")
        self.assertEqual(self.router.promised("medium"), 1)

    def test_missing_attempt_selects_newest_promise_without_cross_attempt_redrain(self):
        self.router.place(request(attempt=9, medium=2), {}, headroom={"medium": 2})
        self.router.place(request(attempt=10, medium=2), {}, health_off=False)
        # No finish rate normally hosts the second attempt; a zero cap forces
        # that attempt to retain its own server promises.
        self.router.config["hosted_daily_job_cap"] = 0
        self.router.place(request(attempt=11, medium=2), {})
        self.assertTrue(self.router.observe(123, None, 90, "medium"))
        self.assertEqual(self.router.observed_decision(90), "123:11")
        self.assertIsNone(self.router.observed_decision("unknown"))
        state = self.router.dump()["decisions"]
        self.assertEqual(state["123:11"]["remaining"]["medium"], 1)
        self.assertEqual(state["123:9"]["remaining"]["medium"], 2)
        self.assertFalse(self.router.observe(123, 9, 90, "medium"))
        self.assertTrue(self.router.observe(123, 9, 91, "medium"))
        restored = PlacementRouter(now=self.clock)
        restored.load(json.loads(json.dumps(self.router.dump())))
        self.assertEqual(restored.observed_decision("90"), "123:11")
        self.assertEqual(restored.observed_decision(91), "123:9")

    def test_expiry_preserves_answer_and_late_arrivals_do_not_drain(self):
        answer = self.router.place(request(medium=2), {}, headroom={"medium": 2})
        self.clock.now += DEFAULTS["promise_ttl_s"]
        self.assertFalse(self.router.observe(123, 1, 90, "medium"))
        self.assertTrue(self.router.expire())
        self.assertFalse(self.router.expire())
        before = self.router.dump()
        self.assertEqual(self.router.place(request(medium=999), {}, headroom={"medium": 999}, health_off=True), answer)
        self.assertEqual(self.router.dump(), before)
        self.assertEqual(self.router.promised("medium"), 0)

    def test_health_off_including_hold_takes_precedence_over_daily_cap(self):
        self.router = PlacementRouter({"hosted_daily_job_cap": 0}, now=self.clock)
        result = self.router.place(request(small=2, medium=2, large=2), {}, health_off=True)
        self.assertEqual([route["reason"] for route in result["routes"].values()], ["health_off"] * 3)
        self.assertEqual([route["route"] for route in result["routes"].values()], ["hosted"] * 3)
        self.assertEqual(self.router.promised("medium"), 0)
        # The scheduler passes False for capacity-only full/spilled states.
        healthy = self.router.place(request(run="124", medium=1), {}, health_off=False, headroom={"medium": 1})
        self.assertEqual(healthy["routes"]["medium"]["reason"], "empty_queue")

    def test_a_repository_with_hosted_off_always_gets_server(self):
        # config.json `"hosted": false` (app-template): /place never answers hosted for it, past max_wait_s and
        # with health off too. Without it, the same backlog still goes hosted.
        self.router = PlacementRouter({"max_wait_s": 60}, now=self.clock)
        backlog = {"small": 500, "medium": 500, "large": 500}
        for health_off in (False, True):
            with self.subTest(health_off=health_off):
                run = "200" if health_off else "201"
                off = self.router.place(request(run=run, small=2, medium=1, large=1), backlog, health_off=health_off,
                                        hosted_off=True, running={"small": 1})
                self.assertEqual({kind: (r["route"], r["reason"]) for kind, r in off["routes"].items()},
                                 dict.fromkeys(("small", "medium", "large"), ("server", "repository_hosted_off")))
                on = self.router.place(request(run=str(int(run) + 10), small=2), backlog, health_off=health_off,
                                       running={"small": 1})
                self.assertEqual(on["routes"]["small"]["route"], "hosted")
                self.assertEqual(on["routes"]["small"]["reason"], "health_off" if health_off else "max_wait_exceeded")

    def test_disabled_validates_request_but_adds_no_decisions_or_promises(self):
        self.router.config["enabled"] = False
        self.assertEqual(self.router.place(request(medium=10), {}, headroom={"medium": 10}, health_off=True), {"routes": {}})
        self.assertEqual(self.router.dump(), {"decisions": {}})
        with self.assertRaises(ValueError):
            self.router.place(request(medium=True), {})
        self.router.config["enabled"] = True
        self.router.place(request(medium=10), {}, headroom={"medium": 10})
        self.router.config["enabled"] = False
        before = self.router.dump()
        self.assertEqual(self.router.place(request(medium=10), {}, headroom={"medium": 10}), {"routes": {}})
        self.assertEqual(self.router.dump(), before)

    def test_daily_cap_uses_class_order_and_counts_only_hosted_answers(self):
        self.router = PlacementRouter({"hosted_daily_job_cap": 3}, now=self.clock)
        answer = self.router.place(request(small=2, medium=2, large=1), dict.fromkeys(("small", "medium", "large"), 1))
        self.assertEqual(list(answer["routes"]), ["small", "medium", "large"])
        self.assertEqual([route["reason"] for route in answer["routes"].values()],
                         ["no_finish_rate", "hosted_daily_job_cap", "no_finish_rate"])
        self.assertEqual(self.router.promised("medium"), 2)
        before = self.router.dump()
        self.router.place(request(small=999), {})
        self.assertEqual(self.router.dump(), before)

    def test_daily_cap_survives_restart_and_resets_at_utc_midnight(self):
        self.clock.now = 172800 - 1
        self.router = PlacementRouter({"hosted_daily_job_cap": 2}, now=self.clock)
        first = self.router.place(request(medium=2), {"medium": 1})
        restored = PlacementRouter({"hosted_daily_job_cap": 2}, now=self.clock)
        restored.load(self.router.dump())
        limited = restored.place(request(run="124", medium=1), {"medium": 1})
        self.assertEqual(limited["routes"]["medium"]["reason"], "hosted_daily_job_cap")
        self.clock.now = 172800
        next_day = restored.place(request(run="125", medium=2), {"medium": 1})
        self.assertEqual(next_day["routes"]["medium"]["route"], "hosted")
        self.assertEqual(restored.place(request(medium=99), {}, health_off=True), first)

    def test_seed_deduplicates_and_excludes_missing_future_and_old_completions(self):
        rows = [{"job_id": 1, "class": "medium", "t": {"done": self.clock() - 899}},
                {"job_id": 2, "class": "medium", "t": {"done": self.clock() - 901}},
                {"job_id": 3, "class": "medium", "t": {"done": self.clock() + 1}},
                {"job_id": 4, "class": "medium", "t": {}},
                {"job_id": 5, "class": "fast", "t": {"done": self.clock()}}]
        self.router.seed(rows + rows)
        answer = self.router.place(request(medium=1), {"medium": 1})
        self.assertEqual(answer["routes"]["medium"]["expected_wait_s"], 1800)
        self.clock.now += 2
        expired = self.router.place(request(run="124", medium=1), {"medium": 1})
        self.assertEqual(expired["routes"]["medium"]["reason"], "no_finish_rate")

    def test_legacy_empty_load_and_dump_are_independent_snapshots(self):
        self.router.load(None)
        self.assertEqual(self.router.dump(), {"decisions": {}})
        self.router.place(request(medium=2), {}, headroom={"medium": 2})
        state = self.router.dump()
        restored = PlacementRouter(now=self.clock)
        restored.load(state)
        state["decisions"]["123:1"]["remaining"]["medium"] = 999
        self.assertEqual(restored.promised("medium"), 2)

    def test_enormous_estimate_stays_json_serializable_without_infinity(self):
        self.finish(1)
        answer = self.router.place(request(medium=10 ** 400), {"medium": 1})
        self.assertEqual(answer["routes"]["medium"]["reason"], "max_wait_exceeded")
        json.dumps(answer, allow_nan=False)


def admission_view(signal="headroom", blocked=(), memory_gib=40.0, slice_high_gib=40.0, slice_max_gib=40.0,
                   cpu_cores=100.0, candidate_gib=10.0, candidate_cores=2.0):
    """A dynamic_admission Policy.decide result: rooms already net of the candidate and pending."""
    return {"allowed": signal == "headroom", "signal": signal, "blocked": list(blocked),
            "headroom": {"memory_gib": memory_gib, "cpu_cores": cpu_cores, "slice_high_gib": slice_high_gib,
                         "slice_raw_high_gib": -8.0, "slice_max_gib": slice_max_gib,
                         "candidate": {"memory_gib": candidate_gib, "scratch_gib": 0.0, "cpu_cores": candidate_cores}}}


class StartTimeTests(unittest.TestCase):
    """The estimate is when this run's chosen job starts, from free slots and the finish rate."""

    def setUp(self):
        self.clock = Clock()

    def test_job_k_waits_k_minus_free_slots_over_the_rate(self):
        rate = 2.0  # jobs per minute
        for k in range(1, 11):
            self.assertEqual(start_wait(k, 3, rate), 60 * max(0, k - 3) / rate)
        for percentile, k in ((0.5, 5), (0.75, 8), (0.1, 1), (1, 10)):
            with self.subTest(percentile=percentile):
                self.assertEqual(job_position(10, percentile), k)
                # 10 jobs, nothing ahead, 3 free slots, 2 running at a 60 s p50: rate (2 + 3) / min.
                wait, service = estimate_wait(0, 1, 10, 3, 0, 2, 60, percentile=percentile)
                self.assertEqual(service, 5)
                self.assertEqual(wait, start_wait(1 + k, 3, 5))
        self.assertEqual(job_position(10 ** 400, 0.5), 10 ** 400 // 2)

    def test_router_uses_configured_percentile_and_records_the_position(self):
        for percentile, expected in ((0.5, 60 * (4 + 5 - 3) / 5), (0.75, 60 * (4 + 8 - 3) / 5)):
            with self.subTest(percentile=percentile):
                router = PlacementRouter({"wait_percentile": percentile}, now=self.clock)
                router.seed([{"job_id": 1, "class": "medium", "t": {"first_step": 1, "done": 61}}])
                answer = router.place(request(medium=10), {"medium": 4}, headroom={"medium": 3},
                                      running={"medium": 2})
                self.assertEqual(answer["routes"]["medium"]["expected_wait_s"], expected)
                inputs = router.decisions["123:1"]["inputs"]["medium"]
                self.assertEqual(inputs["start_position"], 4 + job_position(10, percentile))
        for invalid in (0, 1.5, -0.5, True, "0.5", float("nan")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_config({"wait_percentile": invalid})

    def test_capacity_slots_count_candidate_shares_and_ignore_pacing(self):
        # The candidate is already charged in each room: a nonnegative room fits one, then one per share.
        self.assertEqual(capacity_slots(admission_view(memory_gib=67.1, slice_high_gib=47.7, slice_max_gib=41.6,
                                                       candidate_gib=10.1)), 5)
        self.assertEqual(capacity_slots(admission_view(memory_gib=0.0)), 1)
        self.assertEqual(capacity_slots(admission_view(cpu_cores=3.9, candidate_cores=2.0)), 2)
        # Settle pacing, the start budget and the raw (page-cache) slice basis are pacing, not room.
        for signal in ("settle", "memory_start_budget", "slice_high"):
            self.assertEqual(capacity_slots(admission_view(signal=signal, blocked=[signal])), 5)
        # A short room or contention means none; no usable view means the paced headroom alone.
        self.assertEqual(capacity_slots(admission_view(memory_gib=-0.5)), 0)
        for signal in ("memory_pressure", "cpu_pressure", "io_pressure", "disk_write"):
            self.assertEqual(capacity_slots(admission_view(signal=signal, blocked=[signal])), 0)
        for signal in ("unknown_metrics", "stale_metrics", "unknown_forecast", "dynamic_error"):
            self.assertIsNone(capacity_slots(admission_view(signal=signal)))
        self.assertIsNone(capacity_slots(None))

    def test_cpu_reserve_flows_through_policy_into_fewer_capacity_slots(self):
        # The router reads Policy.decide's cpu_cores room, so cpu_reserve_cores reaches it unchanged.
        def decide(**settings):
            policy = dynamic_admission.Policy(settings)
            snap = {"sample_at": 30, "mem_available_gib": 400.0, "mem_psi": 0.0, "cpu_psi": 0.0,
                    "cpu_idle_cores": 64.0, "io_full_psi": 0.0, "disk_device": "259:0", "disk_write_bps": 100.0,
                    "slice_current": 0, "slice_raw_current": 0, "slice_high": 400 * GIB, "slice_max": 400 * GIB}
            for now in (0, 15, 30):
                policy.observe({**snap, "sample_at": now, "disk_write_bps": 1000.0}, now)
            demand = {"memory_gib": 1.0, "cpu_cores": 4.0, "disk_write_bps": 0.0, "scratch_gib": 0.0}
            return policy.decide("medium", {"p90": demand}, snap, [], 30)

        absent, reserved = decide(), decide(cpu_reserve_cores=24)
        # CPU binds: 64 idle - 4 for the candidate = 60, one plus 15 more shares; 24 kept idle is 6 shares fewer.
        self.assertEqual((absent["headroom"]["cpu_cores"], capacity_slots(absent)), (60, 16))
        self.assertEqual((reserved["headroom"]["cpu_cores"], capacity_slots(reserved)), (36, 10))
        self.assertEqual(capacity_slots(decide(cpu_reserve_cores=0)), capacity_slots(absent))
        # A reserve above the idle threads leaves no room at all.
        self.assertEqual(capacity_slots(decide(cpu_reserve_cores=64)), 0)
        # When cpu_reserve_cores=24 exhausts idle CPU on a busy host, capacity=0 disables peak_running
        # and overflows to hosted instead of admitting on the server.
        router = self.seeded(peak=34, runtime_s=400)
        tight_policy = dynamic_admission.Policy({"cpu_reserve_cores": 24})
        tight_snap = {"sample_at": 30, "mem_available_gib": 200.0, "mem_psi": 0.0, "cpu_psi": 0.0,
                      "cpu_idle_cores": 26.0, "io_full_psi": 0.0, "disk_device": "259:0", "disk_write_bps": 100.0,
                      "slice_current": 0, "slice_raw_current": 0, "slice_high": 400 * GIB, "slice_max": 400 * GIB}
        for now in (0, 15, 30):
            tight_policy.observe({**tight_snap, "sample_at": now, "disk_write_bps": 1000.0}, now)
        tight_demand = {"memory_gib": 10.0, "cpu_cores": 3.0, "disk_write_bps": 0.0, "scratch_gib": 0.0}
        tight_view = tight_policy.decide("medium", {"p90": tight_demand}, tight_snap, [], 30)
        self.assertEqual(capacity_slots(tight_view), 0)
        answer = router.place(request(run="200", medium=20), {"medium": 15}, headroom={"medium": 0},
                              running={"medium": 18}, capacity={"medium": capacity_slots(tight_view)})
        self.assertEqual((answer["routes"]["medium"]["route"], answer["routes"]["medium"]["reason"]),
                         ("hosted", "max_wait_exceeded"))
        self.assertIsNone(router.decisions["200:1"]["inputs"]["medium"]["peak_running"])

    def test_max_active_vcpus_bounds_capacity_slots_without_pressure_signal(self):
        self.assertNotIn("cpu_vcpu_cap", PRESSURE_SIGNALS)

        def decide(active_vcpus=0, candidate_vcpus=6, **settings):
            policy = dynamic_admission.Policy(settings)
            snap = {"sample_at": 30, "mem_available_gib": 400.0, "mem_psi": 0.0, "cpu_psi": 0.0,
                    "cpu_idle_cores": 120.0, "io_full_psi": 0.0, "disk_device": "259:0", "disk_write_bps": 100.0,
                    "slice_current": 0, "slice_raw_current": 0, "slice_high": 400 * GIB, "slice_max": 400 * GIB}
            for now in (0, 15, 30):
                policy.observe({**snap, "sample_at": now, "disk_write_bps": 1000.0}, now)
            demand = {"memory_gib": 1.0, "cpu_cores": 2.0, "disk_write_bps": 0.0, "scratch_gib": 0.0}
            return policy.decide("medium", {"p90": demand}, snap, [], 30,
                                 active_vcpus=active_vcpus, candidate_vcpus=candidate_vcpus)

        # Disabled cap (omitted or 0) produces byte-identical capacity_slots.
        self.assertEqual(capacity_slots(decide(active_vcpus=172)), capacity_slots(decide(active_vcpus=172, max_active_vcpus=0)))
        # max_active_vcpus=176, active_vcpus=160, 6-vCPU medium -> room=10 -> 1 + floor(10/6) = 2 slots.
        self.assertEqual(capacity_slots(decide(active_vcpus=160, candidate_vcpus=6, max_active_vcpus=176)), 2)
        # Exactly at cap (room=0) fits 1 slot; over cap (room=-2) returns 0 slots without error.
        self.assertEqual(capacity_slots(decide(active_vcpus=170, candidate_vcpus=6, max_active_vcpus=176)), 1)
        self.assertEqual(capacity_slots(decide(active_vcpus=172, candidate_vcpus=6, max_active_vcpus=176)), 0)
        # Latch in recovery band (blocked=["cpu_vcpu_cap"], room >= 0) is not in PRESSURE_SIGNALS, so room stays positive.
        latched = admission_view(signal="cpu_vcpu_cap", blocked=["cpu_vcpu_cap"])
        latched["headroom"]["active_vcpus"] = 2
        latched["headroom"]["candidate_vcpus"] = 6
        self.assertEqual(capacity_slots(latched), 1)
        # candidate["vcpus"] fallback works if candidate_vcpus is omitted from headroom.
        fallback = admission_view()
        fallback["headroom"]["active_vcpus"] = 10
        fallback["headroom"]["candidate"]["vcpus"] = 6
        self.assertEqual(capacity_slots(fallback), 2)

    def seeded(self, peak, runtime_s=408):
        """A router whose 1,000-timeline history ran `peak` medium jobs at once, then went quiet."""
        router = PlacementRouter(now=self.clock)
        now = self.clock()
        start = now - 3600
        router.seed([{"job_id": index, "class": "medium", "t": {"first_step": start, "done": start + runtime_s}}
                     for index in range(peak)])
        self.assertEqual(router.peak("medium"), peak)
        return router

    def test_a_recorded_post_restart_decision_stays_on_the_server(self):
        # A recorded router_decision for a Web E2E run, after an fcd restart:
        # medium counts 20, unserved 19, promised 12, running 7, completions_15m 2, headroom 0, p50 408 s.
        # It answered hosted with 2,972.6 s. The admission view 28 s earlier refused medium on the raw slice
        # basis only: memory 67.1 GiB, slice_high 47.7, slice_max 41.6, 113 idle cores, a 10.1 GiB
        # candidate. The latest 1,000 medium timelines then had run 32 at once.
        router = self.seeded(peak=32)
        router.decisions["1:1"] = {"request": request(run="1"), "answer": {"routes": {}},
                                   "created_at": self.clock() - 60, "utc_date": "2026-11-11",
                                   "expires_at": self.clock() + 60, "remaining": {"medium": 12},
                                   "seen_job_ids": []}
        for index in range(2):
            router.note_completion(f"done-{index}", "medium", self.clock())
        view = admission_view(signal="slice_high", blocked=["slice_high"], memory_gib=67.1, slice_high_gib=47.7,
                              slice_max_gib=41.6, cpu_cores=113.2, candidate_gib=10.1, candidate_cores=1.6)
        capacity = capacity_slots(view)
        self.assertEqual(capacity, 5)
        body = {**request(run="42963727497", medium=20), "workflow": "Web E2E"}
        answer = router.place(body, {"medium": 19}, headroom={"medium": 0}, running={"medium": 7},
                              capacity={"medium": capacity})
        route = answer["routes"]["medium"]
        self.assertEqual((route["route"], route["reason"]), ("server", "within_max_wait"))
        self.assertLessEqual(route["expected_wait_s"], DEFAULTS["max_wait_s"])
        # The median (10th) job at position 19 + 12 + 10 = 41 waits for 36 finishes past the 5 free slots at
        # the class's 32-job concurrency over 408 s.
        self.assertAlmostEqual(route["expected_wait_s"], 60 * 36 / (32 * 60 / 408))
        inputs = router.decisions["42963727497:1"]["inputs"]["medium"]
        self.assertEqual((inputs["capacity"], inputs["peak_running"], inputs["start_position"]), (5, 32, 41))
        # Without the capacity view the same inputs still overflow: the view, not the formula, keeps it.
        wait, _ = estimate_wait(19, 12, 20, 0, 2, 7, 408)
        self.assertGreater(wait, DEFAULTS["max_wait_s"])

    def test_saturated_server_still_overflows_to_hosted(self):
        # Admission refuses (no memory room, pressure), headroom 0, the class runs at its observed max
        # and a long queue waits: the overflow goes hosted.
        router = self.seeded(peak=32)
        for index in range(70):
            router.note_completion(f"done-{index}", "medium", self.clock())
        for view in (admission_view(memory_gib=-4.0), admission_view(signal="memory_pressure",
                                                                     blocked=["memory_pressure"])):
            capacity = capacity_slots(view)
            self.assertEqual(capacity, 0)
            run = str(1000 + len(router.decisions))
            answer = router.place(request(run=run, medium=20), {"medium": 60}, headroom={"medium": 0},
                                  running={"medium": 32}, capacity={"medium": capacity})
            route = answer["routes"]["medium"]
            self.assertEqual((route["route"], route["reason"]), ("hosted", "max_wait_exceeded"))
            # No room, so no peak floor: 32 running over 408 s, position 60 + 10.
            self.assertAlmostEqual(route["expected_wait_s"], 60 * 70 / max(70 / 15, 32 * 60 / 408))

    def test_peak_floor_needs_room_and_never_applies_to_remote_classes(self):
        router = self.seeded(peak=32)
        router.note_completion("done", "medium", self.clock())
        quiet = router.place(request(run="1", medium=4), {"medium": 8}, headroom={"medium": 0},
                             running={"medium": 2})
        self.assertIsNone(router.decisions["1:1"]["inputs"]["medium"]["peak_running"])
        roomy = router.place(request(run="2", medium=4), {"medium": 8}, headroom={"medium": 0},
                             running={"medium": 2}, capacity={"medium": 1})
        self.assertLess(roomy["routes"]["medium"]["expected_wait_s"], quiet["routes"]["medium"]["expected_wait_s"])
        remote = PlacementRouter(now=self.clock, classes=(*CLASSES, "linux-arm64"))
        answer = remote.place(request(**{"linux-arm64": 2}), {"linux-arm64": 3}, headroom={"linux-arm64": 1},
                              remote={"linux-arm64": True}, capacity={"linux-arm64": 50})
        self.assertIsNone(remote.decisions["123:1"]["inputs"]["linux-arm64"]["capacity"])
        self.assertEqual(answer["routes"]["linux-arm64"]["reason"], "no_finish_rate")
        # A remote class times its last job: 2 jobs and 1 free slot is a backlog past its slots.
        remote.place(request(run="124", **{"linux-arm64": 2}), {}, headroom={"linux-arm64": 1},
                     remote={"linux-arm64": True})
        self.assertEqual(remote.decisions["124:1"]["inputs"]["linux-arm64"]["start_position"], 2)


class ValidationTests(unittest.TestCase):
    def test_tools_cohorts_are_disjoint_bounded_and_require_supported_tools(self):
        body = {**request(small=2), "spill_counts": {"small": 1},
                "spill_tool_counts": {"small": 1}, "spill_tools": {"small": ["jq"]}}
        self.assertEqual(validate_request(body)["spill_tool_counts"], {"small": 1})
        for invalid in ({"spill_tool_counts": {"small": 2}}, {"spill_tool_counts": {"small": True}},
                        {"spill_tool_counts": {"large": 1}}, {"spill_tools": {}}, {"spill_tools": {"small": []}},
                        {"spill_tools": {"small": ["unknown"]}}, {"spill_tools": {"medium": ["jq"]}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_request({**body, **invalid})

    def test_spill_counts_are_bounded_cohorts_of_requested_classes(self):
        payload = {**request(small=3, medium=2), "spill_counts": {"small": 1, "medium": 2}}
        self.assertEqual(validate_request(payload)["spill_counts"], payload["spill_counts"])
        # Any /place class may carry a cohort (the router spills only a class with a configured target), but never
        # more than it asks for, and never a class the registry does not place.
        self.assertEqual(validate_request({**request(large=1), "spill_counts": {"large": 1}})["spill_counts"],
                         {"large": 1})
        for spill in (None, [], {"large": 1}, {"medium": True}, {"medium": -1},
                      {"medium": 3}, {"small": 1.0}, {"linux-arm64": 1}):
            with self.subTest(spill=spill), self.assertRaises(ValueError):
                validate_request({**payload, "spill_counts": spill})

    def test_request_normalizes_ids_and_omitted_class_counts(self):
        self.assertEqual(validate_request(request(run="000123", attempt=2, medium=3)), {
            "run_id": "123", "run_attempt": "2", "workflow": "CI",
            "counts": {"small": 0, "medium": 3, "large": 0}})
        self.assertEqual(validate_request({**request(medium=3), "stage": "e2e-route"})["stage"], "e2e-route")
        self.assertNotIn("stage", validate_request(request(medium=3)))

    def test_requests_with_and_without_v_get_the_same_answer(self):
        body = {**request(small=2, medium=1), "stage": "e2e-route"}
        self.assertEqual(validate_request({**body, "v": 1}), validate_request(body))
        answers = []
        for payload in (body, {**body, "v": 1}):
            router = PlacementRouter(now=lambda: 1_000_000.0)
            answers.append(router.place(validate_request(payload), {}, headroom={"small": 1, "medium": 0}))
        self.assertEqual(answers[0], answers[1])
        for v in (0, 2, "1", 1.0, True, None):
            with self.subTest(v=v), self.assertRaises(ValueError):
                validate_request({**body, "v": v})

    def test_invalid_request_fields(self):
        cases = [None, [], {}, request(run=0), request(run=True), request(run=1.0),
                 request(run="+1"), request(run="١"), request(run=" 1"), request(attempt="0"),
                 request(attempt=False), request(medium=-1), request(medium=1.0), request(medium=True),
                 request(fast=1), {**request(), "counts": []}, {**request(), "counts": None},
                 {**request(), "workflow": " "}, {**request(), "workflow": 1},
                 {**request(), "stage": ""}, {**request(), "stage": None}, {**request(), "stage": "E2E"},
                 {**request(), "stage": "e2e route"}, {**request(), "stage": "-e2e"}, {**request(), "stage": 1},
                 {**request(), "stage": "a" * 65}]
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_request(payload)

    def test_valid_config_defaults_and_overrides_do_not_mutate_input(self):
        self.assertEqual(validate_config(), DEFAULTS)
        configured = {"max_wait_s": 0, "promise_ttl_s": 0.5, "hosted_daily_job_cap": 0}
        before = deepcopy(configured)
        self.assertEqual(validate_config(configured), {**DEFAULTS, **configured})
        self.assertEqual(configured, before)

    def test_invalid_config_types_nonfinite_numbers_and_unknown_keys(self):
        cases = [False, [], {"unknown": 1}, {"enabled": 1}, {"enabled": "false"},
                 {"max_wait_s": True}, {"max_wait_s": -1}, {"max_wait_s": "480"},
                 {"hosted_daily_job_cap": True}, {"hosted_daily_job_cap": -1},
                 {"hosted_daily_job_cap": 1.5}, {"promise_ttl_s": 0}, {"promise_ttl_s": False}]
        cases += [{key: value} for key in ("max_wait_s", "promise_ttl_s", "hosted_daily_job_cap")
                  for value in (float("nan"), float("inf"), float("-inf"))]
        for config in cases:
            with self.subTest(config=config), self.assertRaises(ValueError):
                validate_config(config)


DAY = 86400
MIDNIGHT = 1799971200  # 2027-01-15T00:00:00Z, the UTC midnight before Clock's default now


def _ledger(router, rows, template=None):
    """Durable decisions shaped exactly as place() writes them, one per (run, created_at, ttl) row,
    without placing each one (place scans the ledger, so 10,000 placements would be quadratic)."""
    if template is None:
        scratch = PlacementRouter(now=Clock(0))
        scratch.place(request(run="1", medium=2), {"medium": 0}, observed_job_ids=["0"])
        template = scratch.dump()["decisions"]["1:1"]
    decisions = {}
    for run, created_at, ttl in rows:
        entry = deepcopy(template)
        entry["request"]["run_id"] = str(run)
        entry["created_at"], entry["expires_at"] = created_at, created_at + ttl
        entry["utc_date"] = time.strftime("%Y-%m-%d", time.gmtime(created_at))
        entry["remaining"] = {kind: (2 if kind == "medium" and created_at + ttl > router.now() else 0)
                              for kind in router.classes}
        entry["seen_job_ids"] = entry["preexisting_job_ids"] = [f"job-{run}"]
        decisions[f"{run}:1"] = entry
    return {"decisions": decisions}


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.router = PlacementRouter(now=self.clock)
        now, ttl = self.clock(), DEFAULTS["promise_ttl_s"]
        # 10,000 expired decisions made 3 to 3.1 days ago, 5 still promising, 3 expired earlier today.
        self.old = [(run, now - 3 * DAY - run, ttl) for run in range(1, 10001)]
        self.live = [(run, now - 10 * (run - 20000), ttl) for run in range(20001, 20006)]
        self.today = [(run, MIDNIGHT + 60 * (run - 30000), ttl) for run in range(30001, 30004)]

    def assert_indexes_match_a_fresh_load(self):
        fresh = PlacementRouter(now=self.clock)
        fresh.load(self.router.dump())
        self.assertEqual(self.router._by_run, fresh._by_run)
        self.assertEqual(self.router._observed_jobs, fresh._observed_jobs)
        self.assertEqual(self.router._hosted_by_day, fresh._hosted_by_day)

    def test_one_prune_keeps_only_live_and_todays_decisions_and_their_indexes(self):
        state = _ledger(self.router, self.old + self.live + self.today)
        self.clock.now -= 3 * DAY  # loaded while all of them were within retention
        self.router.load(state)
        self.assertEqual(len(self.router.decisions), 10008)
        self.clock.now += 3 * DAY
        self.assertTrue(self.router.expire())
        kept = {f"{run}:1" for run, *_ in self.live + self.today}
        self.assertEqual(set(self.router.decisions), kept)
        self.assertNotIn(1, self.router._by_run)
        self.assertIsNone(self.router.observed_decision("job-1"))
        self.assertEqual(self.router.observed_decision("job-20001"), "20001:1")
        self.assertEqual(self.router.promised("medium"), 10)
        self.assert_indexes_match_a_fresh_load()
        self.assertFalse(self.router.expire())  # nothing more to drop or clear

    def test_expired_decision_within_retention_keeps_its_answer_for_a_rerun(self):
        body = request(run="77", attempt="2", medium=3)
        answer = self.router.place(body, {"medium": 0})
        created = self.router.decisions["77:2"]["created_at"]
        self.clock.now += DEFAULTS["decision_retention_s"] - 60  # 47 h 59 m: long expired, not today
        self.router.expire()
        self.assertIn("77:2", self.router.decisions)
        self.assertEqual(self.router.place(body, {"medium": 50}, headroom={"medium": 0}), answer)
        self.assertEqual(len(self.router.decisions), 1)
        self.assertEqual(self.router.decisions["77:2"]["created_at"], created)
        self.clock.now += 120
        self.assertTrue(self.router.expire())
        self.assertEqual(self.router.decisions, {})
        self.assertEqual(self.router._by_run, {})
        self.assertEqual(self.router._hosted_by_day, {})

    def test_pruning_a_stage_hands_its_baselined_jobs_to_the_surviving_stage(self):
        ttl = DEFAULTS["promise_ttl_s"]
        self.router = PlacementRouter({"decision_retention_s": ttl}, now=self.clock)
        self.clock.now = MIDNIGHT - 100
        self.router.place(request(run="5", medium=1), {}, observed_job_ids=["X"])  # the entry stage
        self.clock.now = MIDNIGHT + ttl + 1  # entry expired, past retention, from yesterday
        self.router.place({**request(run="5", medium=1), "stage": "shards"}, {}, observed_job_ids=["X"])
        self.router.place({**request(run="5"), "stage": "e2e"}, {}, observed_job_ids=["X"])  # no promise
        self.assertEqual(self.router.observed_decision("X"), "5:1")
        self.assertTrue(self.router.expire())
        self.assertEqual(list(self.router.decisions), ["5:1:shards", "5:1:e2e"])  # the earlier survivor owns X
        self.assertEqual(self.router.observed_decision("X"), "5:1:shards")
        self.assert_indexes_match_a_fresh_load()
        # A replayed webhook for the entry job still cannot drain the shard stage's promise.
        self.assertFalse(self.router.observe("5", "1", "X", "medium"))
        self.assertEqual(self.router.promised("medium"), 1)
        self.assertTrue(self.router.observe("5", "1", "Y", "medium"))
        self.assertEqual(self.router.promised("medium"), 0)

    def test_place_never_prunes(self):
        self.router.place(request(run="1", medium=1), {})
        self.clock.now += 3 * DAY
        self.router.place(request(run="2", medium=1), {})
        self.assertEqual(set(self.router.decisions), {"1:1", "2:1"})

    def test_hosted_daily_cap_tally_survives_pruning_across_utc_midnight(self):
        ttl = DEFAULTS["promise_ttl_s"]
        self.router = PlacementRouter({"hosted_daily_job_cap": 6, "decision_retention_s": ttl}, now=self.clock)
        self.clock.now = MIDNIGHT - 100
        self.router.place(request(run="1", medium=4), {}, health_off=True)  # yesterday's 4 hosted
        self.clock.now = MIDNIGHT
        self.router.place(request(run="2", medium=3), {}, health_off=True)  # exactly midnight: today's
        self.clock.now = MIDNIGHT + 50
        self.router.place(request(run="3", medium=2), {}, health_off=True)
        today = time.strftime("%Y-%m-%d", time.gmtime(MIDNIGHT))
        self.assertEqual(self.router._hosted_by_day[today], 5)
        self.clock.now = MIDNIGHT + 10 * ttl  # all expired and older than retention
        self.assertTrue(self.router.expire())
        self.assertEqual(set(self.router.decisions), {"2:1", "3:1"})
        self.assertEqual(self.router._hosted_by_day, {today: 5})
        self.assertEqual(scheduler_router_view_hosted(self.router, self.clock()), 5)
        # The cap still counts today's 5: 2 more would exceed 6, so they stay on the server.
        capped = self.router.place(request(run="4", medium=2), {"medium": 10 ** 6}, headroom={"medium": 0})
        self.assertEqual(capped["routes"]["medium"]["reason"], "hosted_daily_job_cap")
        self.clock.now = MIDNIGHT + DAY + 10 * ttl  # the next day: yesterday's tally finally goes
        self.router.expire()
        self.assertEqual(self.router.decisions, {})
        self.assertEqual(self.router._hosted_by_day, {})

    def test_load_prunes_a_legacy_ledger_and_dump_keeps_the_saved_shape(self):
        legacy = json.loads(json.dumps(_ledger(self.router, self.old + self.live + self.today)))
        self.router.load(legacy)
        kept = {f"{run}:1" for run, *_ in self.live + self.today}
        self.assertEqual(set(self.router.decisions), kept)
        self.assert_indexes_match_a_fresh_load()
        saved = json.loads(json.dumps(self.router.dump()))
        self.assertEqual(set(saved), {"decisions"})
        for key in kept:
            self.assertEqual(saved["decisions"][key], legacy["decisions"][key])  # entries pass through as written
        restored = PlacementRouter(now=self.clock)
        restored.load(saved)
        self.assertEqual(restored.dump(), self.router.dump())

    def test_dump_view_serializes_like_dump_without_copying_entries(self):
        self.router.load(_ledger(self.router, self.live + self.today))
        view = self.router.dump_view()
        self.assertEqual(json.dumps(view), json.dumps(self.router.dump()))
        self.assertTrue(all(view["decisions"][key] is entry for key, entry in self.router.decisions.items()))
        self.router.place(request(run="9", medium=1), {})
        self.assertNotIn("9:1", view["decisions"])  # the key set is a snapshot

    def test_retention_must_be_finite_and_at_least_the_promise_ttl(self):
        for config in ({"decision_retention_s": float("nan")}, {"decision_retention_s": float("inf")},
                       {"decision_retention_s": float("-inf")}, {"decision_retention_s": "172800"},
                       {"decision_retention_s": True}, {"decision_retention_s": None},
                       {"decision_retention_s": DEFAULTS["promise_ttl_s"] - 1},
                       {"promise_ttl_s": 600, "decision_retention_s": 599.5}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                validate_config(config)
        self.assertEqual(validate_config({"promise_ttl_s": 600, "decision_retention_s": 600})["decision_retention_s"], 600)
        self.assertEqual(validate_config()["decision_retention_s"], 172800)


def scheduler_router_view_hosted(router, now):
    """Today's hosted jobs as the status page counts them, from the ledger itself."""
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    return sum(router.hosted_count(entry["request"], entry["answer"]["routes"], entry["answer"].get("spills"),
                                   entry["answer"].get("tool_spills"))
               for entry in router.decisions.values() if entry["utc_date"] == day)

# The registry's spill mapping (ci_classes.Registry.spills) the scheduler gives its router.
SPILLS = {"small": "linux-arm64", "medium": "linux-arm64"}


class SpillTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.classes = (*CLASSES, "macos-arm64", "linux-arm64")
        self.router = PlacementRouter(now=self.clock, classes=self.classes, spills=SPILLS)

    def place(self, run="123", counts=None, eligible=None, unserved=None, **over):
        body = {**request(run=run, **(counts or {"medium": 2})),
                "spill_counts": eligible if eligible is not None else {"medium": 2}}
        options = {"spill": {"small": "linux-arm64", "medium": "linux-arm64"},
                   "trusted": True, "remote": {"linux-arm64": True},
                   "spill_headroom": {"linux-arm64": 2}, "headroom": {"medium": 0}, **over}
        return self.router.place(body, unserved or {}, **options)

    def test_generic_spill_survives_tools_cohort_on_old_host_and_both_share_promises_on_new_host(self):
        body = {**request(small=2), "spill_counts": {"small": 1}, "spill_tool_counts": {"small": 1},
                "spill_tools": {"small": ["jq"]}}
        options = {"spill": {"small": "linux-arm64"}, "trusted": True, "remote": {"linux-arm64": True},
                   "headroom": {"small": 0}, "spill_headroom": {"linux-arm64": 2}}
        for qualified in (0, 1, 2):
            with self.subTest(qualified=qualified):
                self.router.load(None)
                baseline = self.router.place({**body, "spill_counts": {}, "spill_tool_counts": {}, "spill_tools": {}}, {},
                                             **options)
                self.router.load(None)
                answer = self.router.place(body, {}, **options, spill_tools_headroom={"linux-arm64": qualified})
                self.assertEqual(answer["routes"], baseline["routes"])
                self.assertEqual(answer["spills"], {"small": "remote"})
                self.assertEqual(answer.get("tool_spills", {}), {"small": "remote"} if qualified == 2 else {})
                self.assertEqual(answer.get("spill_tools", {}), {"small": ["jq"]} if qualified == 2 else {})
                admitted = 2 if qualified == 2 else 1
                self.assertEqual(self.router.promised("linux-arm64"), admitted)
                self.assertEqual(self.router.promised("small"), 2 - admitted)
                self.router.load(json.loads(json.dumps(self.router.dump())))
                self.assertEqual(self.router.place(body, {}, **options), answer)
                for job_id in range(admitted):
                    self.assertTrue(self.router.observe(123, 1, job_id, "linux-arm64"))
                    self.assertEqual(self.router.promised("linux-arm64"), admitted - job_id - 1)
                    self.assertFalse(self.router.observe(123, 1, job_id, "linux-arm64"))
                self.assertEqual(self.router.promised("small"), 2 - admitted)

    def test_hosted_charge_and_arrival_ownership_include_both_disjoint_cohorts(self):
        body = {**request(small=3), "spill_counts": {"small": 1}, "spill_tool_counts": {"small": 1},
                "spill_tools": {"small": ["jq"]}}
        answer = self.router.place(body, {"small": 1}, spill={"small": "linux-arm64"}, trusted=True,
                                   remote={"linux-arm64": True}, spill_headroom={"linux-arm64": 2},
                                   spill_tools_headroom={"linux-arm64": 2})
        self.assertEqual(answer["routes"]["small"]["route"], "hosted")
        self.assertEqual(self.router.hosted_count(body, answer["routes"], answer["spills"], answer["tool_spills"]), 1)
        self.assertEqual(sum(self.router._hosted_by_day.values()), 1)
        self.router.load(json.loads(json.dumps(self.router.dump())))
        self.assertEqual(sum(self.router._hosted_by_day.values()), 1)
        self.assertFalse(self.router.observe(123, None, 99, "small"))
        for job_id in (100, 101):
            self.assertTrue(self.router.observe(123, None, job_id, "linux-arm64"))
        self.assertEqual(self.router.promised("linux-arm64"), 0)
        self.clock.now += DEFAULTS["promise_ttl_s"]
        self.assertFalse(self.router.observe(123, None, 102, "linux-arm64"))
        self.assertEqual(self.router.observed_decision(102), "123:1")

    def test_arrival_ownership_is_independent_of_expiry_exhaustion_and_attempt_presence(self):
        for spilled in (False, True):
            for expired in (False, True):
                for exhausted in (False, True):
                    for attempt in (None, 1):
                        with self.subTest(spilled=spilled, expired=expired, exhausted=exhausted, attempt=attempt):
                            self.clock = Clock()
                            self.router = PlacementRouter(now=self.clock, classes=self.classes, spills=SPILLS)
                            answer = self.place(headroom={"medium": 0 if spilled else 2})
                            self.assertEqual(answer.get("spills", {}), {"medium": "remote"} if spilled else {})
                            kind = "linux-arm64" if spilled else "medium"
                            if exhausted:
                                for job_id in (10, 11):
                                    self.assertTrue(self.router.observe(123, 1, job_id, kind))
                            if expired:
                                self.clock.now += DEFAULTS["promise_ttl_s"]
                            remaining = dict(self.router.decisions["123:1"]["remaining"])
                            drained = self.router.observe(123, attempt, 99, kind)
                            self.assertEqual(drained, not expired and not exhausted)
                            self.assertEqual(self.router.observed_decision(99), "123:1")
                            remaining[kind] -= int(drained)
                            self.assertEqual(self.router.decisions["123:1"]["remaining"], remaining)
                            before = self.router.dump()
                            self.assertFalse(self.router.observe(123, attempt, 99, kind))
                            self.assertEqual(self.router.dump(), before)
                            restored = PlacementRouter(now=self.clock, classes=self.classes, spills=SPILLS)
                            restored.load(json.loads(json.dumps(before)))
                            self.assertEqual(restored.observed_decision(99), "123:1")
                            self.assertFalse(restored.observe(123, attempt, 99, kind))
                            self.assertEqual(restored.dump(), before)

    def test_uncommitted_hosted_classes_do_not_claim_arrival_ownership(self):
        self.place(health_off=True)
        for attempt in (None, 1):
            self.assertFalse(self.router.observe(123, attempt, 99, "medium"))
            self.assertIsNone(self.router.observed_decision(99))
        self.router.load(None)
        self.place()  # the entire source cohort moved to the remote class
        self.assertFalse(self.router.observe(123, None, 99, "medium"))
        self.assertIsNone(self.router.observed_decision(99))

    def test_missing_attempt_prefers_live_promises_before_newest_committed_ownership(self):
        self.place(run="123", headroom={"medium": 2})
        self.router.config["hosted_daily_job_cap"] = 0
        self.router.place(request(attempt=2, medium=2), {})
        self.router.decisions["123:2"]["expires_at"] = self.clock()
        for job_id in (10, 11):
            self.assertTrue(self.router.observe(123, None, job_id, "medium"))
            self.assertEqual(self.router.observed_decision(job_id), "123:1")
        self.assertFalse(self.router.observe(123, None, 99, "medium"))
        self.assertEqual(self.router.observed_decision(99), "123:2")

    def test_local_capacity_wins_and_spill_moves_only_remote_arrivals(self):
        first = self.place(headroom={"medium": 2})
        self.assertEqual(first["routes"]["medium"]["route"], "server")
        self.assertNotIn("spills", first)
        second = self.place(run="124")
        self.assertEqual(second["spills"], {"medium": "remote"})
        self.assertEqual(self.router.promised("medium"), 2)
        self.assertEqual(self.router.promised("linux-arm64"), 2)
        self.assertTrue(self.router.observe("124", "1", 100, "linux-arm64"))
        self.assertFalse(self.router.observe("124", "1", 100, "linux-arm64"))
        self.assertEqual(self.router.promised("linux-arm64"), 1)

    def test_both_source_classes_share_one_remote_budget_without_route_changes(self):
        answer = self.place(counts={"small": 2, "medium": 2}, eligible={"small": 2, "medium": 2})
        self.assertEqual(answer["spills"], {"small": "remote"})
        self.assertEqual([answer["routes"][k]["route"] for k in ("small", "medium")], ["server", "server"])
        self.assertEqual(self.router.promised("linux-arm64"), 2)
        self.assertEqual(self.router.promised("medium"), 2)

    def test_mixed_cohort_routes_are_invariant_in_every_remote_state(self):
        for queued in (0, 1):
            for state in ("room", "full", "absent", "health_off"):
                with self.subTest(queued=queued, state=state):
                    self.router.load(None)
                    kwargs = {"unserved": {"medium": queued}, "health_off": state == "health_off",
                              "remote": {"linux-arm64": state != "absent"},
                              "spill_headroom": {"linux-arm64": 2 if state == "room" else 0}}
                    baseline = self.place(counts={"medium": 5}, spill={}, **kwargs)
                    self.router.load(None)
                    answer = self.place(counts={"medium": 5}, **kwargs)
                    self.assertEqual(answer["routes"], baseline["routes"])
                    spilled = state == "room"
                    self.assertEqual(answer.get("spills", {}), {"medium": "remote"} if spilled else {})
                    moved = 2 if spilled else 0
                    if answer["routes"]["medium"]["route"] == "server":
                        self.assertEqual(self.router.promised("medium"), 5 - moved)
                        self.assertEqual(sum(self.router._hosted_by_day.values()), 0)
                    else:
                        self.assertEqual(self.router.promised("medium"), 0)
                        self.assertEqual(sum(self.router._hosted_by_day.values()), 5 - moved)
                    self.assertEqual(self.router.promised("linux-arm64"), moved)

    def test_a_cohort_spills_only_to_its_class_configured_target_whatever_the_names(self):
        router = PlacementRouter(now=self.clock, classes=("tiny", "edge-pool", "other-pool"),
                                 spills={"tiny": "edge-pool"})
        options = {"trusted": True, "remote": {"edge-pool": True, "other-pool": True}, "headroom": {"tiny": 0},
                   "spill_headroom": {"edge-pool": 2, "other-pool": 2}}
        answer = router.place({**request(tiny=2), "spill_counts": {"tiny": 2}}, {}, spill={"tiny": "edge-pool"},
                              **options)
        self.assertEqual(answer["spills"], {"tiny": "remote"})
        self.assertEqual(router.promised("edge-pool"), 2)
        # A target the registry does not configure for the class never takes its cohort.
        other = router.place({**request(run="124", tiny=2), "spill_counts": {"tiny": 2}}, {},
                             spill={"tiny": "other-pool"}, **options)
        self.assertNotIn("spills", other)
        self.assertEqual(router.promised("other-pool"), 0)

    def test_untrusted_reruns_health_off_and_no_eligibility_never_spill(self):
        for index, options in enumerate(({"trusted": False}, {"health_off": True},
                                         {"eligible": {}}, {"spill": {}},
                                         {"spill": {"medium": "macos-arm64"}})):
            with self.subTest(options=options):
                self.assertNotIn("spills", self.place(run=str(index + 1), **options))
        body = {**request(attempt="2", medium=2), "spill_counts": {"medium": 2}}
        self.assertNotIn("spills", self.router.place(body, {}, spill={"medium": "linux-arm64"}, trusted=True,
                                                     remote={"linux-arm64": True},
                                                     spill_headroom={"linux-arm64": 2}))

    def test_repeats_restart_and_expiry_preserve_the_answer_without_new_promises(self):
        answer = self.place()
        restored = PlacementRouter(now=self.clock, classes=self.classes, spills=SPILLS)
        restored.load(self.router.dump())
        self.router = restored
        self.assertEqual(self.place(spill={}), answer)
        self.assertEqual(restored.promised("linux-arm64"), 2)
        self.clock.now += 600
        restored.expire()
        self.assertEqual(restored.promised("linux-arm64"), 0)
        self.assertEqual(self.place(spill={}), answer)
        legacy = PlacementRouter(now=self.clock)
        legacy.load(restored.dump())
        self.assertEqual(legacy.promised("medium"), 0)
        self.assertEqual(legacy.decisions["123:1"]["answer"]["spills"], {})

    def test_hosted_cohort_counts_only_the_unspilled_remainder(self):
        answer = self.place(counts={"medium": 5}, unserved={"medium": 1})
        self.assertEqual(answer["routes"]["medium"]["route"], "hosted")
        self.assertEqual(answer["spills"], {"medium": "remote"})
        self.assertEqual(self.router.promised("medium"), 0)
        self.assertEqual(self.router.promised("linux-arm64"), 2)
        self.assertEqual(sum(self.router._hosted_by_day.values()), 3)
        restored = PlacementRouter(now=self.clock, classes=self.classes, spills=SPILLS)
        restored.load(self.router.dump())
        self.assertEqual(sum(restored._hosted_by_day.values()), 3)

    def test_hosted_cap_class_answer_is_unchanged_while_only_spilled_promises_move(self):
        self.router.config["hosted_daily_job_cap"] = 0
        answer = self.place(counts={"medium": 5}, unserved={"medium": 1})
        self.assertEqual(answer["routes"]["medium"]["reason"], "hosted_daily_job_cap")
        self.assertEqual(answer["spills"], {"medium": "remote"})
        self.assertEqual(self.router.promised("linux-arm64"), 2)
        self.assertEqual(self.router.promised("medium"), 3)
        self.assertEqual(sum(self.router._hosted_by_day.values()), 0)

    def test_spill_savings_cannot_change_another_class_budget_answer(self):
        self.router.config["hosted_daily_job_cap"] = 8
        options = {"counts": {"small": 5, "medium": 5}, "eligible": {"small": 2, "medium": 2},
                   "unserved": {"small": 1, "medium": 1}, "spill_headroom": {"linux-arm64": 4}}
        baseline = self.place(spill={}, **options)
        self.router.load(None)
        answer = self.place(**options)
        self.assertEqual(answer["routes"], baseline["routes"])
        self.assertEqual(answer["routes"]["small"]["route"], "hosted")
        self.assertEqual(answer["routes"]["medium"]["reason"], "hosted_daily_job_cap")
        self.assertEqual(answer["spills"], {"small": "remote", "medium": "remote"})
        self.assertEqual(self.router.promised("medium"), 3)
        self.assertEqual(self.router.promised("linux-arm64"), 4)
        self.assertEqual(sum(self.router._hosted_by_day.values()), 3)

    def test_failed_persistence_rolls_back_remote_promises_and_hosted_charge(self):
        def fail():
            raise OSError("fixture write failed")
        with self.assertRaises(OSError):
            self.place(counts={"medium": 5}, unserved={"medium": 1}, persist=fail)
        self.assertEqual(self.router.decisions, {})
        self.assertEqual(self.router.promised("linux-arm64"), 0)
        self.assertEqual(sum(self.router._hosted_by_day.values()), 0)

    def test_direct_remote_count_does_not_overwrite_a_spill_promise(self):
        answer = self.place(counts={"medium": 2, "linux-arm64": 1}, headroom={"linux-arm64": 3})
        self.assertEqual(answer["spills"], {"medium": "remote"})
        self.assertEqual(answer["routes"]["linux-arm64"]["route"], "server")
        self.assertEqual(self.router.promised("linux-arm64"), 3)

    def test_idle_local_capacity_changes_only_spill_not_the_estimator_answer(self):
        answer = self.place(spill_local_headroom={"medium": 2})
        self.assertNotIn("spills", answer)
        self.assertEqual(self.router.decisions["123:1"]["inputs"]["medium"]["headroom"], 0)


class RecordedDecisionTests(unittest.TestCase):
    """The router answers recorded requests exactly as the live server did, from the same inputs."""

    def replay(self, entry, with_spill=False, mac_state="room"):
        now = entry["created_at"]
        router = PlacementRouter({"max_wait_s": 480}, now=lambda: now,
                                 classes=(*CLASSES, "linux-arm64") if with_spill else CLASSES,
                                 spills=SPILLS if with_spill else None)
        inputs = entry["inputs"]
        promised = {kind: inputs.get(kind, {}).get("promised_not_arrived", 0) for kind in CLASSES}
        if any(promised.values()):  # an earlier run's unarrived promise
            router.decisions["1:1"] = {"request": request(run="1", **dict.fromkeys(CLASSES, 0)),
                                       "answer": {"routes": {}}, "created_at": now - 1, "utc_date": entry["utc_date"],
                                       "expires_at": now + 600, "remaining": promised, "seen_job_ids": []}
        for kind, seen in inputs.items():
            for index in range(seen["completions_15m"]):
                router._completions[f"{kind}-{index}"] = (kind, now)
            if seen["p50_runtime_s"] is not None:
                router._runtimes[kind]["recorded"] = seen["p50_runtime_s"]
        health_off = mac_state == "health_off" or any(
            route["reason"] == "health_off" for route in entry["answer"]["routes"].values())
        body = entry["request"]
        if with_spill:
            body = {**body, "spill_counts": {
                kind: max(0, seen["counts"] - 1) for kind, seen in inputs.items()
                if kind in ("small", "medium")}}
        self.last_router = router
        return router.place(body, {kind: seen["unserved"] for kind, seen in inputs.items()},
                            health_off=health_off,
                            headroom={kind: seen["headroom"] for kind, seen in inputs.items()},
                            running={kind: seen["running"] for kind, seen in inputs.items()},
                            spill={"small": "linux-arm64", "medium": "linux-arm64"},
                            trusted=True, remote={"linux-arm64": mac_state != "absent"},
                            spill_headroom={"linux-arm64": 100 if mac_state == "room" else 0})

    def test_recorded_mixed_cohorts_keep_all_routes_and_unmarked_counts_in_every_mac_state(self):
        entries = json.loads(RECORDED.read_text())
        spill_decisions = 0
        for entry in entries:
            for state in ("room", "full", "absent", "health_off"):
                with self.subTest(run=entry["request"]["run_id"], state=state):
                    baseline = self.replay(entry, mac_state=state)
                    answer = self.replay(entry, with_spill=True, mac_state=state)
                    self.assertEqual(answer["routes"], baseline["routes"])
                    saved = self.last_router.decisions[entry["request"]["run_id"] + ":" + entry["request"]["run_attempt"]]
                    remote_count = hosted_count = 0
                    for kind, result in baseline["routes"].items():
                        count = entry["request"]["counts"][kind]
                        eligible = saved["request"]["spill_counts"].get(kind, 0)
                        moved = eligible if answer.get("spills", {}).get(kind) == "remote" else 0
                        if kind in ("small", "medium"):
                            self.assertGreaterEqual(count - eligible, 1)  # an unmarked job in each cohort
                        self.assertEqual(saved["remaining"][kind], count - moved if result["route"] == "server" else 0)
                        remote_count += moved
                        hosted_count += count - moved if result["route"] == "hosted" else 0
                    self.assertEqual(saved["remaining"]["linux-arm64"], remote_count)
                    self.assertEqual(sum(self.last_router._hosted_by_day.values()), hosted_count)
                    spill_decisions += bool(answer.get("spills"))
        self.assertGreater(spill_decisions, 0)

    def test_recorded_requests_keep_server_answers_and_never_wait_longer(self):
        """The recorded answers timed the whole drain; the router now times the run's median job.
        From the same inputs (no capacity view recorded then), each wait is that job's start
        and no larger than the recorded one, so no server answer turns hosted."""
        entries = json.loads(RECORDED.read_text())
        reasons = {(kind, route["reason"]) for entry in entries for kind, route in entry["answer"]["routes"].items()}
        self.assertEqual(len(reasons), 14)  # every class with each reason the live server gave it
        retained = 0
        for entry in entries:
            with self.subTest(run=entry["request"]["run_id"]):
                answer = self.replay(entry)
                self.assertEqual(answer["routes"].keys(), entry["answer"]["routes"].keys())
                for kind, recorded in entry["answer"]["routes"].items():
                    seen, result = entry["inputs"][kind], answer["routes"][kind]
                    rate = self.last_router.decisions[_key_of(entry)]["inputs"][kind]["service_rate"]
                    position = seen["unserved"] + seen["promised_not_arrived"] + math.ceil(seen["counts"] / 2)
                    expected = start_wait(position, seen["headroom"], rate)
                    if recorded["reason"] in ("empty_queue", "health_off"):
                        self.assertEqual(result, recorded)
                        continue
                    self.assertEqual(result["expected_wait_s"], expected)
                    if recorded["expected_wait_s"] is not None:
                        self.assertLessEqual(expected, recorded["expected_wait_s"])
                    if recorded["route"] == "server":
                        self.assertEqual(result["route"], "server")
                    retained += recorded["route"] == "hosted" and result["route"] == "server"
        self.assertGreater(retained, 0)


class PoolSpeedTrackerTests(unittest.TestCase):
    @staticmethod
    def host(at, busy, cpu_cores=192, cpu_psi=0.1, active_vcpus=78):
        return {
            "sample_at": at,
            "cpu_cores": cpu_cores,
            "cpu_idle_cores": cpu_cores - busy,
            "cpu_psi": cpu_psi,
            "active_vcpus": active_vcpus,
        }

    @staticmethod
    def medium_row(job_id, first_step, done, workflow="CI", job_name="Backend Test (1/8)", kind="medium"):
        return {
            "job_id": job_id,
            "workflow": workflow,
            "job_name": job_name,
            "class": kind,
            "t": {"first_step": first_step, "done": done},
        }

    def test_cold_start_missing_metrics_stale_and_clock_jitter_fail_closed(self):
        tracker = PoolSpeedTracker()
        # Cold start (zero host samples): fail closed with basis "no_samples".
        cold = tracker.evaluate(1000.0)
        self.assertEqual(cold, {
            "degraded": True,
            "slowdown_ratio": None,
            "busy_cores_5m": None,
            "cpu_cores": None,
            "active_vcpus": None,
            "cpu_psi": None,
            "basis": "no_samples",
            "window_s": 300,
            "sample_age_s": None,
        })

        # Missing cpu_cores / cpu_idle_cores / cpu_psi / sample_at fail closed.
        for bad_sample in (
            None,
            {"sample_at": 1000.0, "cpu_cores": None, "cpu_idle_cores": 100.0, "cpu_psi": 0.1},
            {"sample_at": 1000.0, "cpu_cores": 192, "cpu_idle_cores": None, "cpu_psi": 0.1},
            {"sample_at": 1000.0, "cpu_cores": 0, "cpu_idle_cores": 0.0, "cpu_psi": 0.1},
            {"sample_at": 1000.0, "cpu_cores": 192, "cpu_idle_cores": 150.0, "cpu_psi": None},
            {"sample_at": 1000.0, "cpu_cores": True, "cpu_idle_cores": 150.0, "cpu_psi": 0.1},
            {"cpu_cores": 192, "cpu_idle_cores": 150.0, "cpu_psi": 0.1},
        ):
            with self.subTest(bad_sample=bad_sample):
                probe = PoolSpeedTracker()
                probe.observe_host(bad_sample)
                out = probe.evaluate(1005.0)
                self.assertIs(out["degraded"], True)
                self.assertEqual(out["basis"], "missing_metrics")

        # Fresh quiet sample recovers; exact stale_s boundary stays fresh; > stale_s fails closed.
        tracker.observe_host(self.host(1000.0, busy=50.0, cpu_psi=0.12, active_vcpus=78))
        fresh = tracker.evaluate(1045.0)
        self.assertIs(fresh["degraded"], False)
        self.assertEqual(fresh["basis"], "busy_cores_5m")
        self.assertEqual(fresh["sample_age_s"], 45.0)

        stale = tracker.evaluate(1045.1)
        self.assertIs(stale["degraded"], True)
        self.assertEqual(stale["basis"], "stale_metrics")
        self.assertEqual(stale["sample_age_s"], 45.1)

        # Clock jitter (sample_at > now) and non-finite now fail closed as stale_metrics.
        tracker.observe_host(self.host(1100.0, busy=40.0, cpu_psi=0.1))
        jitter = tracker.evaluate(1095.0)
        self.assertIs(jitter["degraded"], True)
        self.assertEqual(jitter["basis"], "stale_metrics")
        self.assertEqual(jitter["sample_age_s"], -5.0)
        self.assertEqual(tracker.evaluate(float("nan"))["basis"], "stale_metrics")

        # A valid sample recovers, then a subsequent missing-metrics probe fails closed immediately.
        self.assertIs(tracker.evaluate(1105.0)["degraded"], False)
        tracker.observe_host({"sample_at": 1110.0, "resource_error": "OSError"})
        broken = tracker.evaluate(1112.0)
        self.assertIs(broken["degraded"], True)
        self.assertEqual(broken["basis"], "missing_metrics")

    def test_busy_cores_rolling_window_and_hysteresis_without_flapping(self):
        tracker = PoolSpeedTracker()
        # First sample inside hysteresis band (75/192 = 0.391) stays degraded from cold start.
        tracker.observe_host(self.host(1000.0, busy=75.0))
        first = tracker.evaluate(1005.0)
        self.assertIs(first["degraded"], True)
        self.assertEqual(first["basis"], "hysteresis")

        # Drop below recover_busy_fraction (<= 0.365, ~70/192) after window ages out -> normal.
        tracker.observe_host(self.host(1350.0, busy=54.2, cpu_psi=0.12, active_vcpus=78))
        normal = tracker.evaluate(1356.4)
        self.assertEqual(normal, {
            "degraded": False,
            "slowdown_ratio": None,
            "busy_cores_5m": 54.2,
            "cpu_cores": 192,
            "active_vcpus": 78,
            "cpu_psi": 0.12,
            "basis": "busy_cores_5m",
            "window_s": 300,
            "sample_age_s": 6.4,
        })

        # Entering the hysteresis band from normal (75/192 = 0.391) stays normal.
        tracker.observe_host(self.host(1700.0, busy=75.0))
        mid_normal = tracker.evaluate(1705.0)
        self.assertIs(mid_normal["degraded"], False)
        self.assertEqual(mid_normal["basis"], "busy_cores_5m")

        # Crossing >= 0.42 (81/192 = 0.4219) enters degraded.
        tracker.observe_host(self.host(2100.0, busy=81.0))
        degraded = tracker.evaluate(2105.0)
        self.assertIs(degraded["degraded"], True)
        self.assertEqual(degraded["basis"], "busy_cores_5m")

        # Dropping back into the hysteresis band (75/192) stays degraded (no flapping).
        tracker.observe_host(self.host(2500.0, busy=75.0))
        mid_degraded = tracker.evaluate(2505.0)
        self.assertIs(mid_degraded["degraded"], True)
        self.assertEqual(mid_degraded["basis"], "hysteresis")

        # Dropping to <= 0.365 (70/192 = 0.3646) recovers normal.
        tracker.observe_host(self.host(2900.0, busy=70.0))
        recovered = tracker.evaluate(2905.0)
        self.assertIs(recovered["degraded"], False)
        self.assertEqual(recovered["basis"], "busy_cores_5m")

        # Rolling average uses only samples within [now - window_s, now].
        tracker.observe_host(self.host(3000.0, busy=40.0))
        tracker.observe_host(self.host(3100.0, busy=100.0))
        # Window [2810, 3110] holds t=2900 (70), t=3000 (40), t=3100 (100) -> mean 70.0.
        rolling = tracker.evaluate(3110.0)
        self.assertEqual(rolling["busy_cores_5m"], 70.0)
        self.assertIs(rolling["degraded"], False)

    def test_medium_slowdown_ratio_trigger_hysteresis_and_insufficient_samples(self):
        tracker = PoolSpeedTracker()
        tracker.observe_host(self.host(1000.0, busy=40.0, cpu_psi=0.1))
        self.assertIs(tracker.evaluate(1005.0)["degraded"], False)

        # Non-medium jobs and < 5 quiet completions do not emit slowdown_ratio or block recovery.
        self.assertFalse(tracker.note_timeline(self.medium_row(1, 900.0, 1000.0, kind="small")))
        for idx in range(4):
            self.assertTrue(tracker.note_timeline(self.medium_row(10 + idx, 900.0, 1000.0), busy_fraction=0.20))
        self.assertIsNone(tracker.evaluate(1005.0)["slowdown_ratio"])

        # Duplicate job_id does not count as the 5th quiet sample.
        self.assertFalse(tracker.note_timeline(self.medium_row(10, 900.0, 1000.0), busy_fraction=0.20))
        self.assertIsNone(tracker.evaluate(1005.0)["slowdown_ratio"])

        # 5th quiet completion establishes the quiet baseline (p50 = 100s) and ratio = 1.0.
        self.assertTrue(tracker.note_timeline(self.medium_row(14, 900.0, 1000.0), busy_fraction=0.20))
        self.assertEqual(tracker.evaluate(1005.0)["slowdown_ratio"], 1.0)
        self.assertIs(tracker.evaluate(1005.0)["degraded"], False)

        # Advance past 900s so old quiet completions expire; feed 5 slow completions (125s -> 1.25x)
        # while busy_cores stays below degrade_busy_fraction (75/192 = 0.391 >= 0.35 so quiet baseline is preserved).
        t = 2200.0
        tracker.observe_host(self.host(t, busy=75.0, cpu_psi=0.2))
        for idx in range(5):
            tracker.note_timeline(self.medium_row(100 + idx, t - 125.0, t))
        degraded = tracker.evaluate(t + 5.0)
        self.assertIs(degraded["degraded"], True)
        self.assertEqual(degraded["basis"], "slowdown_ratio")
        self.assertEqual(degraded["slowdown_ratio"], 1.25)

        # Advance past 900s and feed 5 completions at 1.15x (in hysteresis band (1.12, 1.20)) while host is quiet.
        t2 = 3400.0
        tracker.observe_host(self.host(t2, busy=40.0, cpu_psi=0.1))
        for idx in range(5):
            tracker.note_timeline(self.medium_row(200 + idx, t2 - 115.0, t2), busy_fraction=0.40)
        held = tracker.evaluate(t2 + 5.0)
        self.assertIs(held["degraded"], True)
        self.assertEqual(held["basis"], "hysteresis")
        self.assertEqual(held["slowdown_ratio"], 1.15)

        # Advance past 900s and feed 5 completions at 1.10x (<= 1.12) while host is quiet -> recovers normal.
        t3 = 4600.0
        tracker.observe_host(self.host(t3, busy=40.0, cpu_psi=0.1))
        for idx in range(5):
            tracker.note_timeline(self.medium_row(300 + idx, t3 - 110.0, t3), busy_fraction=0.36)
        recovered = tracker.evaluate(t3 + 5.0)
        self.assertIs(recovered["degraded"], False)
        self.assertEqual(recovered["basis"], "busy_cores_5m")
        self.assertEqual(recovered["slowdown_ratio"], 1.1)

        # If degraded by slowdown and completions age out (>900s so slowdown_ratio becomes None),
        # None does not block recovery when busy and cpu_psi are quiet.
        t4 = 5800.0
        tracker.observe_host(self.host(t4, busy=40.0, cpu_psi=0.1))
        for idx in range(5):
            tracker.note_timeline(self.medium_row(400 + idx, t4 - 130.0, t4), busy_fraction=0.40)
        self.assertIs(tracker.evaluate(t4 + 5.0)["degraded"], True)
        t5 = t4 + 950.0
        tracker.observe_host(self.host(t5, busy=40.0, cpu_psi=0.1))
        after_expiry = tracker.evaluate(t5 + 5.0)
        self.assertIsNone(after_expiry["slowdown_ratio"])
        self.assertIs(after_expiry["degraded"], False)

    def test_cpu_psi_trigger_and_hysteresis(self):
        tracker = PoolSpeedTracker()
        tracker.observe_host(self.host(1000.0, busy=40.0, cpu_psi=0.2))
        self.assertIs(tracker.evaluate(1005.0)["degraded"], False)

        # PSI >= 3.0 triggers degraded even when busy_cores_5m is quiet.
        tracker.observe_host(self.host(1020.0, busy=40.0, cpu_psi=3.0))
        degraded = tracker.evaluate(1025.0)
        self.assertIs(degraded["degraded"], True)
        self.assertEqual(degraded["basis"], "cpu_psi")

        # PSI at 1.5 (strictly < 1.5 required to recover) stays degraded in hysteresis band.
        tracker.observe_host(self.host(1040.0, busy=40.0, cpu_psi=1.5))
        held = tracker.evaluate(1045.0)
        self.assertIs(held["degraded"], True)
        self.assertEqual(held["basis"], "hysteresis")

        # PSI < 1.5 recovers normal.
        tracker.observe_host(self.host(1060.0, busy=40.0, cpu_psi=1.49))
        recovered = tracker.evaluate(1065.0)
        self.assertIs(recovered["degraded"], False)
        self.assertEqual(recovered["basis"], "busy_cores_5m")

    def test_config_validation_rejects_invalid_thresholds_and_preserves_defaults(self):
        self.assertEqual(validate_pool_speed_config(), POOL_SPEED_DEFAULTS)
        overrides = {"window_s": 180.0, "degrade_busy_fraction": 0.5, "recover_busy_fraction": 0.4}
        before = deepcopy(overrides)
        validated = validate_config({"pool_speed": overrides})
        self.assertEqual(overrides, before)
        self.assertEqual(validated["pool_speed"], {**POOL_SPEED_DEFAULTS, **overrides})
        self.assertEqual(DEFAULTS["pool_speed"], POOL_SPEED_DEFAULTS)

        # recover >= degrade rejected for every threshold pair.
        invalid = [
            {"degrade_busy_fraction": 0.40, "recover_busy_fraction": 0.40},
            {"degrade_busy_fraction": 0.40, "recover_busy_fraction": 0.45},
            {"degrade_slowdown_ratio": 1.15, "recover_slowdown_ratio": 1.15},
            {"degrade_slowdown_ratio": 1.15, "recover_slowdown_ratio": 1.25},
            {"degrade_cpu_psi": 2.0, "recover_cpu_psi": 2.0},
            {"degrade_cpu_psi": 2.0, "recover_cpu_psi": 2.5},
            {"unknown": 1},
            {"window_s": 0},
            {"stale_s": -1},
            {"slowdown_window_s": float("inf")},
            {"quiet_min_samples": 0},
            {"slowdown_min_samples": True},
            {"degrade_busy_fraction": 1.5},
            {"recover_cpu_psi": -0.1},
        ]
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_config({"pool_speed": bad})
        for bad_container in (None, [], "fast", 1):
            with self.subTest(bad_container=bad_container), self.assertRaises(ValueError):
                validate_config({"pool_speed": bad_container})


if __name__ == "__main__":
    unittest.main()
