"""Opt-in admission against controlled host samples and actual planner calls."""

import asyncio
from copy import deepcopy
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import dynamic_admission
from dynamic_admission_test import SHAPE, snapshot, timeline
import scheduler
import route_guard
from scheduler_test import LINUX, SchedulerCase

GIB = scheduler.GIB


class DynamicConfigTests(unittest.TestCase):
    def test_only_root_admission_dynamic_classes_enables_known_classes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            raw = {"repositories": ["test/repo"], "github_app": {}, "webhook": {"secret_path": "unused"},
                   "scheduler": {"dynamic_admission": {"classes": ["medium"]}}}
            path.write_text(json.dumps(raw))
            self.assertEqual(scheduler.load_config(path, env={}).dynamic_classes, [])
            for classes in ([], ["medium"], list(LINUX)):
                raw["admission"] = {"dynamic": {"classes": classes}}
                path.write_text(json.dumps(raw))
                self.assertEqual(scheduler.load_config(path, env={}).dynamic_classes, classes)
            for classes in (None, "medium", {"medium": True}, ["unknown"], [None], [1]):
                raw["admission"] = {"dynamic": {"classes": classes}}
                path.write_text(json.dumps(raw))
                with self.assertRaisesRegex(ValueError, "admission.dynamic.classes"):
                    scheduler.load_config(path, env={})

    def test_round_cap_loads_from_scheduler_settings_and_validates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            raw = {"repositories": ["test/repo"], "github_app": {}, "webhook": {"secret_path": "unused"},
                   "scheduler": {"dynamic_admission": {}}}
            path.write_text(json.dumps(raw))
            self.assertEqual(scheduler.load_config(path, env={}).dynamic_admission["max_creates_per_round"], 4)
            for maximum in (1, 6, 0, 1.5, True):
                raw["scheduler"]["dynamic_admission"]["max_creates_per_round"] = maximum
                path.write_text(json.dumps(raw))
                if type(maximum) is int and maximum > 0:
                    self.assertEqual(scheduler.load_config(path, env={}).dynamic_admission["max_creates_per_round"], maximum)
                else:
                    with self.assertRaisesRegex(ValueError, "max_creates_per_round"):
                        scheduler.load_config(path, env={})

    def test_slice_high_basis_loads_defaults_and_validates_scheduler_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            raw = {"repositories": ["test/repo"], "github_app": {}, "webhook": {"secret_path": "unused"},
                   "scheduler": {"dynamic_admission": {}}}
            path.write_text(json.dumps(raw))
            self.assertEqual(scheduler.load_config(path, env={}).dynamic_admission["slice_high_basis"], "raw")
            for basis in ("raw", "working_set", "invalid", None, True, 1, [], {}):
                with self.subTest(basis=basis):
                    raw["scheduler"]["dynamic_admission"]["slice_high_basis"] = basis
                    path.write_text(json.dumps(raw))
                    if basis in ("raw", "working_set"):
                        self.assertEqual(scheduler.load_config(path, env={}).dynamic_admission["slice_high_basis"], basis)
                    else:
                        with self.assertRaisesRegex(ValueError, "slice_high_basis"):
                            scheduler.load_config(path, env={})

    def test_memory_start_budget_loads_and_rejects_invalid_values_even_when_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            raw = {"repositories": ["test/repo"], "github_app": {}, "webhook": {"secret_path": "unused"},
                   "scheduler": {"dynamic_admission": {}}}
            path.write_text(json.dumps(raw))
            settings = scheduler.load_config(path, env={}).dynamic_admission
            self.assertEqual((settings["memory_start_limit_gib"], settings["memory_start_window_s"]), (0, 60))
            for key, values in (("memory_start_limit_gib", (0, 12.5, -1, True, "12", None, float("nan"), float("inf"))),
                                ("memory_start_window_s", (0.5, 60, 0, -1, False, "60", None, float("nan"), float("inf")))):
                for value in values:
                    with self.subTest(key=key, value=value):
                        raw["scheduler"]["dynamic_admission"] = {key: value}
                        path.write_text(json.dumps(raw))
                        valid = type(value) in (int, float) and 0 <= value < float("inf") and (key.endswith("gib") or value > 0)
                        if valid:
                            self.assertEqual(scheduler.load_config(path, env={}).dynamic_admission[key], value)
                        else:
                            with self.assertRaisesRegex(ValueError, key):
                                scheduler.load_config(path, env={})


class DynamicEnforcementTests(SchedulerCase):
    def prepare(self, classes=("medium",), warm=None, registry=None, **settings):
        # registry: config.json `classes` as ci_classes.parse reads them, with the class's own charge and scratch
        # figures and the suite's 1 GiB peak default; None: the default registry.
        figures = {} if registry is None else {
            "classes": registry, "charge_gib": registry.defaults("charge_gib"),
            "scratch_default_gib": registry.defaults("scratch_default_gib"),
            "peak_default_gib": dict.fromkeys(registry.names, 1.0)}
        self.sched = self.make(dynamic_classes=list(classes), warm=warm if warm is not None else {"medium": 2},
                               dynamic_admission={**dynamic_admission.DEFAULTS, "min_samples": 1, **settings}, **figures)
        self.sched.shapes = {kind: dict(SHAPE) for kind in LINUX}
        for kind in LINUX:
            self.sched.forecasts.note(timeline(**{"class": kind}))
        self.host.snap = {**snapshot(self.clock()), "slice_current": 10 * GIB, "slice_raw_current": 10 * GIB}
        self.readings = {"cpu_idle_cores": 100, "disk_device": "259:0", "disk_write_bps": 100,
                         "resource_error": None}
        self.sched.resource_reader.read = lambda now: dict(self.readings)
        rules = self.sched.pressure_rules
        for policy in (self.sched.shadow_policy, self.sched.dynamic_policy, rules.host, rules.ci, rules.calm):
            for at in (self.clock() - 30, self.clock() - 15, self.clock()):
                policy.observe(snapshot(at, disk_write_bps=1000), at)
        self.sched.sample_host(self.clock())

    def queued(self, kind, at, name="tests", identifier=None):
        identifier = len(self.sched.jobs) + 1 if identifier is None else identifier
        job = scheduler.Job(identifier, kind, at, queued_at=at, trusted=True, name=name, workflow="CI")
        self.sched.jobs[identifier] = job
        return job

    def capture_creates(self):
        creates = []
        self.sched.create = lambda kind, scratch=True: creates.append((kind, scratch))
        return creates

    @asynccontextmanager
    async def pending_creates(self, count, omit_shape=False):
        """Hold real provision() calls inside FakeFcd until assertions finish."""
        entered, release = asyncio.Event(), asyncio.Event()
        original_call = self.fcd.call
        started = 0

        async def call(op, timeout, **fields):
            nonlocal started
            if op == "create":
                started += 1
                if started == count:
                    entered.set()
            reply = await original_call(op, timeout, **fields)
            if op == "create" and omit_shape:
                reply.pop("shape", None)
            return reply

        self.fcd.gates["create"] = release
        self.fcd.call = call
        try:
            yield entered
        finally:
            release.set()
            await self.sched.idle()
            self.fcd.call = original_call
            self.fcd.gates.pop("create", None)

    def assert_capacity(self, signal):
        cfg = route_guard.Config(repo="test/repo", app={}, root=self.tmp, status_url="unused")
        capacity = {}
        self.assertEqual(route_guard.judge(cfg, self.sched.status(), capacity), ([], []))
        self.assertTrue(capacity["blocked"]["medium"].endswith(":" + signal), capacity)

    async def test_pressure_samples_never_change_a_decision_or_a_refusal_reason(self):
        """The same inputs with no sampling, calm, high, missing and failing group pressure: the same decisions."""
        calm = dict.fromkeys(scheduler.NO_GROUP_PRESSURE, 0.0)

        def unreadable():
            raise OSError("pressure file gone")

        variants = {"calm": lambda: dict(calm), "high": lambda: dict.fromkeys(calm, 90.0),
                    "missing": lambda: dict(scheduler.NO_GROUP_PRESSURE), "failing": unreadable}
        hosts = ({}, {"mem_psi": 45}, {"mem_psi": 17}, {"cpu_psi": 60}, {"io_full_psi": 30}, {"io_full_psi": 7},
                 {"mem_psi": 45, "io_full_psi": 30, "mem_available_gib": 40}, {"mem_available_gib": 55},
                 {"mem_available_gib": None}, {"slice_current": 239 * GIB, "slice_raw_current": 239 * GIB})
        start, outcomes = self.clock(), set()

        def run(classes, groups, uncounted=False):
            """Every host in turn with a calm one after each (the recovery latches), on one scheduler."""
            self.clock.t = start
            self.host.group_pressure = variants["calm"]
            self.prepare(classes=classes, warm={"medium": 2, "small": 1})
            self.readings["disk_write_latency_ms"] = 1.0
            self.capture_creates()
            for kind in ("medium", "medium", "small"):
                self.queued(kind, start)
            if uncounted:
                self.sched.uncovered_jobs = Mock(side_effect=RuntimeError("count failed"))
            calm_snap, seen = dict(self.host.snap), []
            if groups is None:
                self.sched.sample_pressure = lambda now: None
                self.sched.pressure_record = {}
            else:
                self.host.group_pressure = groups
            for changes in hosts:
                for snap in ({**calm_snap, **changes}, calm_snap):
                    self.clock.t += 16
                    self.host.snap = snap
                    with patch.object(scheduler, "log"):
                        self.sched.sample_host(self.clock())
                        self.sched.plan(self.clock())
                        self.sched.record_host(self.clock())
                    seen.append(deepcopy((self.sched.last_decision, self.sched.shadow_view, self.sched.refusals,
                                          self.sched.last_capacity_refusal, self.sched.router_headroom())))
            return seen

        for classes in ((), tuple(LINUX)):
            expected = run(classes, None)
            self.assertEqual(self.sched.pressure_record, {})
            outcomes.update(reason for decision, *_ in expected for reason in decision["refused"])
            for name, groups in variants.items():
                with self.subTest(classes=classes, groups=name):
                    self.assertEqual(run(classes, groups), expected)
                    self.assertEqual(self.sched.pressure_record["pressure_rules"] is None, name == "failing")
                    self.assertEqual(self.sched.pressure_record["uncovered_jobs"],
                                     None if name == "failing" else {"medium": 2, "small": 1})
                    self.assertEqual(self.sched.counters["pressure_rules_failed"], len(expected) if name == "failing" else 0)
                    if name in ("missing", "failing"):
                        self.assertLessEqual(scheduler.NO_GROUP_PRESSURE.items(), self.sched.pressure_record.items())
            with self.subTest(classes=classes, groups="calm, queued jobs not counted"):
                self.assertEqual(run(classes, variants["calm"], uncounted=True), expected)
                self.assertIsNone(self.sched.pressure_record["uncovered_jobs"])
                self.assertIsNotNone(self.sched.pressure_record["pressure_rules"])
        # The fixtures do reach the refusals that matter here.
        self.assertLessEqual({"memory_pressure", "cpu_pressure", "io_pressure", "available_memory", "unknown_metrics"},
                             outcomes)

    async def test_router_headroom_matches_current_admission_without_changing_policy(self):
        self.prepare(warm={"medium": 12})
        self.sched.cfg.max_creating = 5
        before = deepcopy(self.sched.dynamic_policy.__dict__)
        room = self.sched.router_headroom()
        self.assertEqual(self.sched.dynamic_policy.__dict__, before)
        self.assertEqual(room["medium"], 5)
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual(sum(kind == "medium" for kind, _ in creates), 4)  # unchanged batch pacing
        self.assertEqual(self.sched.router_headroom()["medium"], 0)  # settle

    async def test_router_capacity_counts_resource_room_past_pacing_without_changing_policy(self):
        self.prepare(warm={"medium": 12})
        self.sched.cfg.max_creating = 5
        before = deepcopy(self.sched.dynamic_policy.__dict__)
        capacity = self.sched.router_capacity({})
        self.assertEqual(self.sched.dynamic_policy.__dict__, before)
        self.assertGreater(capacity["medium"], 5)  # the batch size paces admission, not capacity
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertTrue(creates)
        self.assertEqual(self.sched.router_headroom()["medium"], 0)  # settle
        settled = self.sched.router_capacity({})["medium"]
        self.assertGreater(settled, 0)  # settle paces the next start; the room is still there
        # Other classes' unserved jobs are admitted first, so they take their share of the room.
        self.assertLess(self.sched.router_capacity({"small": 3})["medium"], settled)

    async def test_router_capacity_is_zero_under_pressure_and_holds(self):
        self.prepare()
        self.sched.host_sample["mem_psi"] = 99
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)
        self.prepare()
        self.sched.host_sample["mem_available_gib"] = self.sched.dynamic_policy.cfg["reserve_gib"] + 1
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)
        self.prepare()
        self.sched.no_create_until["medium"] = self.clock() + 60
        self.assertEqual(self.sched.router_capacity({})["medium"], 0)
        self.prepare(classes=())
        self.assertEqual(self.sched.router_capacity({}), {})  # no dynamic view: paced headroom alone

    async def test_router_headroom_obeys_pressure_pending_and_starting_limit(self):
        self.prepare()
        self.sched.host_sample["mem_psi"] = 99
        self.assertEqual(self.sched.router_headroom()["medium"], 0)
        self.prepare()
        self.sched.host_sample["mem_available_gib"] = self.sched.dynamic_policy.cfg["reserve_gib"] + 15
        self.assertEqual(self.sched.router_headroom()["medium"], 1)
        self.sched.vms.append(scheduler.Vm("medium", self.clock(), state="assigned", shape=dict(SHAPE)))
        self.assertEqual(self.sched.router_headroom()["medium"], 0)
        self.prepare()
        self.sched.cfg.max_creating = 1
        self.sched.vms.append(scheduler.Vm("small", self.clock(), state="creating"))
        self.assertEqual(self.sched.router_headroom()["medium"], 0)

    async def test_empty_allowlist_keeps_legacy_creates_and_refusals_when_dynamic_fails(self):
        self.prepare(classes=(), warm={"medium": 2, "small": 2})
        creates = self.capture_creates()
        self.host.snap["mem_available_gib"] = 55
        self.host.snap["io_full_psi"] = 99
        self.sched.sample_host(self.clock() + 15)
        expected = scheduler.plan_creates(self.sched.cfg, self.host.snapshot(), {"medium": 2, "small": 2}, {}, [], [], self.sched.peaks)
        with patch.object(self.sched.dynamic_policy, "decide", side_effect=AssertionError("disabled")):
            self.sched.plan(self.clock())
        self.assertEqual(([kind for kind, _ in creates], self.sched.last_decision["refused"]), expected)
        self.assertEqual(self.sched.dynamic_policy.status()["last_start"], None)

    async def test_empty_allowlist_keeps_full_legacy_bursts_independent_of_dynamic_cap(self):
        for maximum in (1, 4):
            with self.subTest(maximum=maximum):
                wanted = {"medium": 6, "small": 2, "fast": 2}
                self.prepare(classes=(), warm=wanted, max_creates_per_round=maximum)
                creates = self.capture_creates()
                expected = scheduler.plan_creates(self.sched.cfg, self.host.snapshot(), wanted, {}, [], [], self.sched.peaks)
                with patch.object(self.sched.dynamic_policy, "decide", side_effect=AssertionError("disabled")):
                    self.sched.plan(self.clock())
                self.assertEqual(([kind for kind, _ in creates], self.sched.last_decision["refused"]), expected)
                self.assertEqual(len(creates), 10)
                self.assertEqual(self.sched.dynamic_policy.status()["last_start"], None)
                self.assertEqual(self.sched.shadow_view["selected"], "fast")

    async def test_dynamic_can_start_when_legacy_growth_refuses_and_grants_scratch_separately(self):
        self.prepare(warm={"medium": 1})
        now = self.clock()
        job = scheduler.Job(9, "medium", now - 100, first_step_at=now - 60, status="in_progress")
        self.sched.jobs[9] = job
        self.sched.vms = [scheduler.Vm("medium", now - 90, job_id=9, state="assigned", rss=30 * GIB, shape=dict(SHAPE))]
        self.sched.peaks["class"]["medium"] = 30
        self.host.snap.update(slice_current=210 * GIB, slice_raw_current=210 * GIB)
        self.sched.scratch_classes = frozenset(("medium",))
        self.sched.host_sampled_at -= 15
        self.sched.sample_host(now)
        creates = self.capture_creates()
        self.sched.plan(now)
        self.assertEqual(self.sched.last_decision["legacy"], {"creates": [], "refused": ["slice_growth"]})
        self.assertEqual(creates, [("medium", False)])
        self.assertEqual(self.sched.shadow_view["selected"], "medium")
        self.assertEqual(self.sched.dynamic_view["selected"], ["medium"])
        status = self.sched.status()["admission"]
        self.assertEqual(status["dynamic"]["classes"], ["medium"])
        self.assertEqual(status["decision"]["dynamic"]["per_class"]["medium"]["signal"], "headroom")

    async def test_pressure_rise_stops_new_medium_at_next_sample(self):
        for changes, signal in (({"io_full_psi": 30}, "io_pressure"),
                                ({"mem_psi": 25}, "memory_pressure"),
                                ({"cpu_psi": 60}, "cpu_pressure"),
                                ({"cpu_idle_cores": 1}, "cpu_idle")):
            with self.subTest(signal=signal):
                self.prepare()
                creates = self.capture_creates()
                now = self.clock()
                self.sched.plan(now)
                self.assertEqual(creates, [("medium", False)] * 2)
                self.clock.advance(15)
                if "cpu_idle_cores" in changes:
                    self.readings.update(changes)
                else:
                    self.host.snap.update(changes)
                self.sched.sample_host(self.clock())
                self.sched.plan(self.clock())
                self.assertEqual(len(creates), 2)
                self.assertEqual(self.sched.last_decision["refused"], [signal])

    async def test_slice_high_basis_controls_dynamic_enforcement_with_clean_cache(self):
        for settings, allowed in (({}, False), ({"slice_high_basis": "raw"}, False),
                                  ({"slice_high_basis": "working_set"}, True)):
            with self.subTest(settings=settings):
                self.prepare(warm={"medium": 1}, **settings)
                # The sampler has excluded 18 GiB of clean inactive file cache.
                self.host.snap.update(slice_current=213 * GIB, slice_raw_current=231 * GIB)
                self.sched.host_sampled_at -= 15
                self.sched.sample_host(self.clock())
                creates = self.capture_creates()
                self.sched.plan(self.clock())
                self.assertEqual(self.sched.last_decision["legacy"]["creates"], ["medium"])
                self.assertEqual(creates, [("medium", False)] if allowed else [])
                self.assertEqual(self.sched.last_decision["refused"], [] if allowed else ["slice_high"])
                decision = self.sched.dynamic_view["per_class"]["medium"]
                self.assertEqual((decision["allowed"], decision["signal"]),
                                 (allowed, "headroom" if allowed else "slice_high"))
                self.assertEqual(decision["headroom"]["slice_high_gib"], 17)
                self.assertEqual(decision["headroom"]["slice_raw_high_gib"], -1)

    async def test_batch_reserves_each_p90_until_the_next_candidate_exhausts_headroom(self):
        cases = (({"mem_available_gib": 83}, "available_memory"),
                 ({"cpu_idle_cores": 7}, "cpu_idle"),
                 ({"slice_current": 205 * GIB}, "slice_high"),
                 ({"slice_raw_current": 205 * GIB}, "slice_high"),
                 ({"slice_raw_current": 245 * GIB, "slice_high": 300 * GIB}, "slice_max"),
                 ({"disk_write_bps": 450}, "disk_write"))
        for changes, signal in cases:
            with self.subTest(changes=changes):
                self.prepare(warm={})
                for offset in range(6):
                    self.queued("medium", self.clock() - 120 + offset)
                self.host.snap.update(changes)
                self.readings.update({key: value for key, value in changes.items() if key in self.readings})
                self.sched.host_sampled_at -= 15
                self.sched.sample_host(self.clock())
                creates = self.capture_creates()
                self.sched.plan(self.clock())
                self.assertEqual(creates, [("medium", False)] * 3)
                self.assertEqual(self.sched.dynamic_view["selected"], ["medium"] * 3)
                self.assertEqual(self.sched.last_decision["refused"], [signal])
                decision = self.sched.dynamic_view["policy"]["decision"]
                self.assertEqual(decision["headroom"]["pending"],
                                 {"memory_gib": 24, "scratch_gib": 6, "cpu_cores": 6, "disk_write_bps": 300})
                self.assertEqual(decision["headroom"]["candidate"],
                                 {"memory_gib": 8, "scratch_gib": 2, "cpu_cores": 2, "disk_write_bps": 100})

    async def test_one_cap_spans_fast_reserve_and_all_dynamic_classes_in_oldest_order(self):
        order = ["fast", "fast", "large", "medium", "small", "large"]
        for maximum in (1, 2, 4, 6):
            with self.subTest(maximum=maximum):
                self.prepare(classes=LINUX,
                             warm={kind: 2 if kind == "fast" else 3 for kind in LINUX},
                             max_creates_per_round=maximum)
                now = self.clock()
                self.queued("large", now - 30)
                self.queued("medium", now - 20)
                self.queued("small", now - 10)
                creates = self.capture_creates()
                self.sched.plan(now)
                self.assertEqual([kind for kind, _ in creates], order[:maximum])
                self.assertEqual(self.sched.dynamic_view["selected"], order[:maximum])
                self.assertTrue(self.sched.last_decision["refused"])
                self.assertEqual(set(self.sched.last_decision["refused"]), {"settle"})
                self.assertEqual(self.sched.shadow_view["selected"], "fast")

    async def test_dynamic_cap_does_not_cap_or_fairness_hold_unlisted_legacy_creates(self):
        self.prepare(warm={"medium": 3, "small": 3}, max_creates_per_round=1)
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual([kind for kind, _ in creates], ["small", "medium", "small", "small"])
        self.assertEqual(self.sched.last_decision["refused"], ["settle"])
        self.assertEqual(self.sched.dynamic_view["selected"], ["medium"])

    async def test_batches_commit_between_rounds_and_keep_provisioning_reservations(self):
        for settle_s in (0, 15):
            with self.subTest(settle_s=settle_s):
                self.prepare(warm={}, settle_s=settle_s, max_creates_per_round=2)
                now = self.clock()
                for offset in range(8):
                    self.queued("medium", now - 120 + offset)
                async with self.pending_creates(2) as entered:
                    self.sched.step()
                    self.assertEqual(self.sched.last_decision["creates"], ["medium"] * 2)
                    await entered.wait()
                    self.sched.step()
                    self.assertEqual(self.sched.last_decision["creates"], [])
                    self.assertEqual(self.sched.last_decision["refused"], ["settle"])
                    if settle_s:
                        self.clock.advance(settle_s - 0.5)
                        self.sched.step()
                        self.assertEqual(self.sched.last_decision["creates"], [])
                        self.assertEqual(self.sched.last_decision["refused"], ["settle"])
                        self.clock.advance(0.5)
                    else:
                        self.clock.advance(0.5)
                    self.sched.step()
                    self.assertEqual(self.sched.last_decision["creates"], ["medium"] * 2)
                    self.assertEqual(self.sched.last_decision["refused"], ["settle"])
                    self.assertEqual(self.sched.dynamic_view["per_class"]["medium"]["headroom"]["pending"]["cpu_cores"], 4)
                    self.assertEqual([row["cpu_cores"] for row in self.sched.shadow_pending(self.clock())], [2] * 4)
                    self.assertTrue(all(vm.shape is None for vm in self.sched.vms))
                    self.assertEqual(self.sched.dynamic_policy.status()["last_start"], self.clock())
                self.assertEqual(len(self.fcd.ops("create")), 4)
                self.assertFalse(self.sched.tasks)
                self.fcd.calls.clear()

    async def test_pressure_latches_block_whole_batches_until_recovery(self):
        cases = (("io_full_psi", 10, 7, 4, "io_pressure"),
                 ("mem_psi", 20, 17, 14, "memory_pressure"),
                 ("cpu_psi", 50, 45, 39, "cpu_pressure"))
        for metric, high, between, recovered, signal in cases:
            with self.subTest(metric=metric):
                self.prepare(disk_capacity_rating_bps_by_device={"259:0": 1000})
                creates = self.capture_creates()
                for value in (high, between, recovered):
                    self.host.snap[metric] = value
                    self.clock.advance(15)
                    self.sched.sample_host(self.clock())
                    self.sched.plan(self.clock())
                    if value != recovered:
                        self.assertEqual(creates, [])
                        self.assertEqual(self.sched.last_decision["refused"], [signal])
                    else:
                        self.assertEqual(creates, [("medium", False)] * 2)
                        self.assertEqual(self.sched.last_decision["refused"], [])

    async def test_enabled_failure_and_unknowns_leave_unlisted_classes_on_legacy_policy(self):
        for failure, signal in (("probe", "unknown_metrics"), ("forecast", "dynamic_error"),
                                ("unknown_forecast", "unknown_forecast"), ("stale", "stale_metrics")):
            with self.subTest(failure=failure):
                self.prepare(warm={"medium": 1, "small": 1})
                if failure == "probe":
                    self.sched.host_sample = {"sample_at": self.clock(), "resource_error": "OSError"}
                elif failure == "forecast":
                    self.sched.forecasts.forecast = lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("bad forecast"))
                elif failure == "unknown_forecast":
                    self.sched.shapes.pop("medium")
                else:
                    self.clock.advance(46)
                creates = self.capture_creates()
                self.sched.plan(self.clock())
                self.assertEqual([kind for kind, _ in creates], ["small"])
                self.assertEqual(self.sched.last_decision["refused"], [signal])

    async def test_sampling_exception_fails_closed_only_for_enabled_medium(self):
        self.prepare(warm={"medium": 1, "small": 1})
        self.sched.resource_reader.read = lambda now: (_ for _ in ()).throw(OSError("device gone"))
        self.clock.advance(15)
        self.sched.sample_host(self.clock())
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual([kind for kind, _ in creates], ["small"])
        self.assertEqual(self.sched.last_decision["refused"], ["unknown_metrics"])
        self.assertEqual(self.sched.counters["host_probe_failed"], 1)

    async def test_pacing_commits_only_real_accepted_create_with_separate_shadow_state(self):
        self.prepare(classes=("small", "medium"), warm={"small": 3, "medium": 3})
        now = self.clock()
        self.sched.compare_shadow(now, {"medium": 1})
        self.assertEqual(self.sched.dynamic_policy.status()["last_start"], None)
        creates = self.capture_creates()
        self.sched.plan(now)
        self.assertEqual([kind for kind, _ in creates], ["small", "medium"] * 2)
        self.assertEqual(self.sched.dynamic_policy.status()["last_start"], now)
        self.assertIn("settle", self.sched.last_decision["refused"])
        self.sched.plan(now + 1)
        self.assertEqual(len(creates), 4)
        self.sched.plan(now + 15)
        self.assertEqual(len(creates), 8)
        self.sched.cfg.warm = {}
        self.sched.compare_shadow(now + 30, {})
        self.assertEqual(self.sched.shadow_policy.status()["last_start"], now + 15)
        self.assertEqual(self.sched.dynamic_policy.status()["last_start"], now + 15)

    async def test_create_rejection_does_not_commit_real_pacing(self):
        self.prepare(warm={"medium": 1}, memory_start_limit_gib=30)
        with patch.object(self.sched, "create", side_effect=RuntimeError("not accepted")):
            with self.assertRaisesRegex(RuntimeError, "not accepted"):
                self.sched.plan(self.clock())
        self.assertEqual(self.sched.dynamic_policy.status()["last_start"], None)
        self.assertEqual(self.sched.dynamic_policy.memory_starts(self.clock()), [])

    async def test_oldest_dynamic_resource_refusal_holds_younger_static_and_warm_but_not_fast_reserve(self):
        self.prepare(warm={"small": 1, "large": 1, "fast": 1})
        now = self.clock()
        self.queued("medium", now - 30)
        self.queued("small", now - 10)
        self.host.snap["io_full_psi"] = 30
        self.sched.host_sampled_at -= 15
        self.sched.sample_host(now)
        creates = self.capture_creates()
        self.sched.plan(now)
        self.assertEqual([kind for kind, _ in creates], ["fast"])
        self.assertEqual(self.sched.last_decision["refused"], ["io_pressure"] * 3)

    async def test_later_fifo_candidate_refusal_holds_younger_classes_after_partial_batch(self):
        self.prepare(classes=("medium", "small", "large"), warm={"large": 2})
        now = self.clock()
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        for kind, name, cpu in (("medium", "light", 1), ("medium", "heavy", 3),
                                ("small", "tests", 0.25), ("large", "tests", 0.25)):
            self.sched.forecasts.note(timeline(memory=1, cpu=cpu * 100, scratch=0,
                                               job_name=name, **{"class": kind}))
        self.queued("medium", now - 30, "light")
        self.queued("medium", now - 29, "heavy")
        self.queued("small", now - 10)
        self.queued("small", now - 9)
        self.readings["cpu_idle_cores"] = 2.5
        self.sched.host_sampled_at -= 15
        self.sched.sample_host(now)
        creates = self.capture_creates()
        self.sched.plan(now)
        self.assertEqual([kind for kind, _ in creates], ["medium", "small", "large"])
        self.assertEqual(self.sched.last_decision["refused"], ["cpu_idle"] * 3)
        # The next medium job needs three cores. Younger small/warm large would fit,
        # but inherit its refusal, without consuming their own next-candidate check.
        decision = self.sched.dynamic_view["policy"]["decision"]
        self.assertEqual(decision["headroom"]["pending"]["cpu_cores"], 1.5)
        self.assertEqual(decision["headroom"]["candidate"]["cpu_cores"], 3)

    async def test_prior_static_create_forecast_and_boot_charge_are_seen_by_dynamic_candidate(self):
        for metric, limit, signal in (("cpu_idle_cores", 3, "cpu_idle"), ("mem_available_gib", 51, "available_memory")):
            with self.subTest(metric=metric):
                self.prepare(warm={"medium": 1, "small": 1})
                now = self.clock()
                self.queued("small", now - 30)
                if metric == "cpu_idle_cores":
                    self.readings[metric] = limit
                else:
                    self.host.snap[metric] = limit
                self.sched.host_sampled_at -= 15
                self.sched.sample_host(now)
                creates = self.capture_creates()
                self.sched.plan(now)
                self.assertEqual([kind for kind, _ in creates], ["small", "small"] if metric == "cpu_idle_cores" else ["small"])
                self.assertIn(signal, self.sched.last_decision["refused"])
                if metric == "cpu_idle_cores":
                    self.assertEqual(self.sched.dynamic_view["per_class"]["medium"]["headroom"]["pending"]["cpu_cores"], 2)

    async def test_accepted_pending_vm_reserves_stale_sample_headroom_on_next_pass(self):
        for mixed, settle_s, idle, signal in ((False, 15, 100, "settle"),
                                              (False, 0, 3, "cpu_idle"),
                                              (True, 15, 100, "settle")):
            with self.subTest(mixed=mixed, signal=signal):
                self.prepare(warm={"fast": 1} if mixed else {}, settle_s=settle_s, max_creates_per_round=1)
                now = self.clock()
                if mixed:
                    self.queued("small", now - 130)
                self.queued("medium", now - 120)
                self.queued("medium", now - 119)
                self.readings["cpu_idle_cores"] = idle
                self.sched.host_sampled_at -= 15
                self.sched.sample_host(now)
                expected = ["fast", "small", "medium"] if mixed else ["medium"]
                try:
                    async with self.pending_creates(len(expected)) as entered:
                        self.sched.step()
                        self.assertEqual(self.sched.last_decision["creates"], expected)
                        await entered.wait()
                        self.assertTrue(all(vm.shape is None for vm in self.sched.vms))
                        self.assertEqual([row["cpu_cores"] for row in self.sched.shadow_pending(now)], [2] * len(expected))
                        self.clock.advance(1)
                        self.sched.step()
                        self.assertEqual(self.sched.last_decision["creates"], [])
                        self.assertEqual(self.sched.last_decision["refused"], [signal])
                        self.assertEqual(self.sched.dynamic_view["per_class"]["medium"]["headroom"]["pending"]["cpu_cores"], 2 * len(expected))
                        self.assertEqual(self.sched.host_sample["sample_at"], now)
                        if signal == "settle":
                            status = self.sched.status()
                            self.assertIsNone(status["admission"]["last_capacity_refusal"])
                            guard = route_guard.Config(repo="test/repo", app={}, root=self.tmp, status_url="unused")
                            capacity = {}
                            health = (["queued_unserved:small:131s"] if mixed else []) + ["queued_unserved:medium:121s"]
                            # Settle pacing is not a capacity refusal and not a sick host: the
                            # waits are paced, neither blocked nor health reasons.
                            self.assertEqual(route_guard.judge(guard, status, capacity), ([], []))
                            self.assertEqual(capacity["blocked"], {})
                            self.assertEqual(capacity["paced"], {reason.split(":")[1]: f"{reason}:settle" for reason in health})
                            # Pacing explains neither a refusal older than capacity_restore_s
                            # nor a wait past queued_unserved_s + capacity_restore_s.
                            stale = deepcopy(status)
                            stale["admission"]["last_refusal"] = ("settle", float(status["now"]) - guard.capacity_restore_s - 1)
                            capacity = {}
                            self.assertEqual(route_guard.judge(guard, stale, capacity), ([], health))
                            self.assertEqual(capacity["paced"], {})
                            capped = deepcopy(status)
                            capped["queue"]["medium"]["oldest_unserved_s"] = guard.queued_unserved_s + guard.capacity_restore_s + 1
                            capacity = {}
                            self.assertEqual(route_guard.judge(guard, capped, capacity), ([], ["queued_unserved:medium:211s"]))
                            self.assertEqual(sorted(capacity["paced"]), ["small"] if mixed else [])
                        else:
                            self.assert_capacity(signal)
                    self.assertEqual(len(self.fcd.ops("create")), len(expected))
                    self.assertFalse(self.sched.tasks)
                finally:
                    self.fcd.calls.clear()

    async def test_job_specific_reservation_survives_create_await_and_unbound_actual_shape(self):
        self.prepare(warm={}, settle_s=0)
        now = self.clock()
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        for _ in range(20):
            self.sched.forecasts.note(timeline(memory=1, cpu=100, scratch=0, job_name="light"))
        self.sched.forecasts.note(timeline(memory=12, cpu=600, scratch=0, job_name="heavy"))
        self.queued("medium", now - 120, "heavy")
        light = self.queued("medium", now - 119, "light")
        expected = self.sched.candidate_forecast("medium")["p90"]
        self.assertEqual(expected["memory_gib"], 12)
        self.assertEqual(self.sched.forecasts.forecast("medium", shape=SHAPE)["p90"]["memory_gib"], 1)
        self.readings["cpu_idle_cores"] = 7
        self.sched.host_sampled_at -= 15
        self.sched.sample_host(now)
        async with self.pending_creates(1) as entered:
            self.sched.step()
            self.assertEqual(self.sched.last_decision["creates"], ["medium"])
            await entered.wait()
            [vm] = self.sched.vms
            self.assertIsNone(vm.shape)
            self.assertEqual(self.sched.shadow_pending(now), [expected])
            restored = scheduler.Vm(**vm.dump())
            self.assertEqual(restored.admission_reservation["demand"], expected)
            self.clock.advance(1)
            self.sched.step()
            self.assertEqual(self.sched.last_decision["refused"], ["cpu_idle"])
            self.assertEqual(self.sched.dynamic_view["per_class"]["medium"]["headroom"]["pending"]["memory_gib"], 12)
            self.assert_capacity("cpu_idle")
        self.assertEqual(vm.shape, SHAPE)
        self.assertEqual(self.sched.shadow_pending(self.clock()), [expected])
        vm.job_id = light.id
        self.assertEqual(self.sched.shadow_pending(self.clock())[0]["memory_gib"], 1)
        self.assertFalse(self.sched.tasks)

    async def test_guest_in_use_pending_charges_guest_history_and_rss_for_a_silent_guest(self):
        """#27079: a bound VM is charged its job's guest in-use history; one whose guest sent nothing for
        guest_stale_s after its job started is charged exactly what "rss" charges it."""
        charges = {}
        for estimate in ("rss", "guest_in_use"):
            self.prepare(warm={}, settle_s=0)
            now = self.clock()
            self.sched.cfg.growth_estimate = estimate
            self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission, estimate)
            row = timeline(memory=10, cpu=100, scratch=0, job_name="light")
            row["resources"]["guest_available_min_bytes"] = (SHAPE["memory_gib"] - 3) * GIB
            self.sched.forecasts.note(row)
            job = self.queued("medium", now - 300, "light")
            job.status, job.first_step_at = "in_progress", now - 120
            vm = scheduler.Vm("medium", now - 300, id="vm1", state="assigned", job_id=job.id, rss=1 * GIB,
                              shape=dict(SHAPE))
            self.sched.vms.append(vm)
            for label, guest_at in (("reporting", now - 5), ("silent", None), ("stale", now - 100)):
                vm.guest_at = guest_at
                [charge] = self.sched.shadow_pending(now, update=False)
                charges[estimate, label] = charge["memory_gib"]
        self.assertEqual({charges["rss", label] for label in ("reporting", "silent", "stale")}, {9.0})  # 10 - 1
        self.assertEqual(charges["guest_in_use", "reporting"], 2.0)  # 3 - 1
        self.assertEqual(charges["guest_in_use", "silent"], 9.0)
        self.assertEqual(charges["guest_in_use", "stale"], 9.0)

    async def test_cancelled_light_reservation_follows_heavy_work_before_binding(self):
        for class_cpu, idle, expired in ((3, 4.5, False), (1, 3.5, True)):
            with self.subTest(class_cpu=class_cpu, expired=expired):
                self.prepare(warm={}, settle_s=0)
                now = self.clock()
                self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
                for _ in range(20):
                    self.sched.forecasts.note(timeline(memory=1, cpu=class_cpu * 100, scratch=0, job_name="baseline"))
                self.sched.forecasts.note(timeline(memory=1, cpu=100, scratch=0, job_name="light"))
                self.sched.forecasts.note(timeline(memory=12, cpu=600, scratch=0, job_name="heavy"))
                light = self.queued("medium", now - 120, "light")
                self.readings["cpu_idle_cores"] = idle
                self.sched.host_sampled_at -= 15
                self.sched.sample_host(now)
                try:
                    async with self.pending_creates(1) as entered:
                        self.sched.step()
                        self.assertEqual(self.sched.last_decision["creates"], ["medium"])
                        await entered.wait()
                        [vm] = self.sched.vms
                        self.assertEqual(vm.admission_reservation["work"], {"job_id": light.id})
                        self.assertEqual(vm.admission_reservation["demand"]["cpu_cores"], 1)
                        light.status, light.conclusion, light.completed_at = "completed", "cancelled", now
                        self.sched.job_completed(light)
                    self.sched.cfg.warm = {"medium": 1}
                    self.sched.step()
                    await self.sched.idle()
                    self.assertEqual(vm.state, "assigned")
                    self.assertIsNone(vm.job_id)
                    self.assertEqual(vm.shape, SHAPE)
                    if expired:
                        self.sched.cfg.completed_ttl_s = 0
                        self.sched.prune(self.clock())
                        self.assertNotIn(light.id, self.sched.jobs)
                    heavy = self.queued("medium", self.clock() - 120, "heavy", identifier=101)
                    self.queued("medium", self.clock() - 119, "light", identifier=102)
                    self.clock.advance(1)
                    self.sched.step()
                    self.assertEqual(self.sched.last_decision["creates"], [])
                    self.assertEqual(self.sched.last_decision["refused"], ["cpu_idle"])
                    decision = self.sched.dynamic_view["per_class"]["medium"]
                    self.assertEqual(decision["headroom"]["pending"]["cpu_cores"], 6)
                    self.assertEqual(decision["headroom"]["candidate"]["cpu_cores"], 1)
                    self.assertEqual(self.sched.forecasts.forecast("medium", shape=SHAPE)["p90"]["cpu_cores"], class_cpu)
                    self.assertEqual(vm.admission_reservation["work"], {"job_id": heavy.id})
                    self.assertIsNone(vm.job_id)
                    self.assert_capacity("cpu_idle")
                finally:
                    await self.sched.idle()
                self.assertEqual(len(self.sched.vms), 1)
                self.assertFalse(self.sched.tasks)
                self.fcd.calls.clear()

    async def test_fifo_supply_covers_each_job_once_and_refreshes_warm_class_demand(self):
        self.prepare(classes=(), warm={})
        now = self.clock()
        self.sched.forecasts = dynamic_admission.Forecasts({**self.sched.cfg.dynamic_admission, "window": 1})
        jobs = []
        for index, cpu in enumerate((1, 4, 9, 2)):
            name = f"work-{index}"
            self.sched.forecasts.note(timeline(memory=cpu, cpu=cpu * 100, scratch=0, job_name=name))
            jobs.append(self.queued("medium", now - 120 + index, name))
        self.sched.forecasts.note(timeline(memory=0.5, cpu=50, scratch=0, job_name="baseline"))
        async with self.pending_creates(2) as entered:
            self.sched.create("medium")
            self.sched.create("medium")
            await entered.wait()
            self.assertEqual([d["cpu_cores"] for d in self.sched.shadow_pending(now)], [1, 4])
            self.assertEqual(self.sched.candidate_forecast("medium")["p90"]["cpu_cores"], 9)
            self.assertEqual(sum(d["cpu_cores"] for d in self.sched.shadow_pending(now))
                             + self.sched.candidate_forecast("medium")["p90"]["cpu_cores"], 14)
            jobs[0].status = "completed"
            self.assertEqual([d["cpu_cores"] for d in self.sched.shadow_pending(now)], [4, 9])
            self.assertEqual(self.sched.candidate_forecast("medium")["p90"]["cpu_cores"], 2)
            self.assertEqual([vm.admission_reservation["work"] for vm in self.sched.vms],
                             [{"job_id": jobs[1].id}, {"job_id": jobs[2].id}])
            self.assertTrue(all(vm.job_id is None and vm.shape is None for vm in self.sched.vms))
            for job in jobs:
                job.status = "completed"
            self.assertEqual([d["cpu_cores"] for d in self.sched.shadow_pending(now)], [0.5, 0.5])
            self.assertTrue(all(vm.admission_reservation["work"] == {"class": "medium"} for vm in self.sched.vms))
            self.sched.forecasts.note(timeline(memory=7, cpu=700, scratch=0, job_name="baseline"))
            self.assertEqual([d["cpu_cores"] for d in self.sched.shadow_pending(now)], [7, 7])
        self.assertFalse(self.sched.tasks)

    async def test_legacy_create_with_unknown_or_failed_forecast_keeps_reservation_unknown(self):
        for failure in ("missing_shape", "forecast_error", "actual_shape_changed", "actual_shape_missing"):
            with self.subTest(failure=failure):
                self.prepare(classes=(), warm={"medium": 1})
                if failure == "missing_shape":
                    self.sched.shapes.pop("medium")
                elif failure == "forecast_error":
                    self.sched.forecasts.forecast = lambda *a, **k: (_ for _ in ()).throw(ValueError("bad forecast"))
                elif failure == "actual_shape_changed":
                    self.fcd.shapes["medium"] = {"vcpus": 8, "memory_gib": 32}
                async with self.pending_creates(1, omit_shape=failure == "actual_shape_missing") as entered:
                    self.sched.step()
                    self.assertEqual(self.sched.last_decision["creates"], ["medium"])
                    await entered.wait()
                    [vm] = self.sched.vms
                    if failure in ("missing_shape", "forecast_error"):
                        self.assertIsNone(vm.admission_reservation)
                        if failure == "missing_shape":
                            self.assertTrue(all(value is None for value in self.sched.shadow_pending(self.clock())[0].values()))
                    else:
                        self.assertEqual(vm.admission_reservation["shape"], SHAPE)
                if failure in ("actual_shape_changed", "actual_shape_missing"):
                    self.assertIsNone(vm.admission_reservation)
                    pending = self.sched.shadow_pending(self.clock())[0]
                    if failure == "actual_shape_missing":
                        # Without its own shape the VM is charged its class's configured shape ceiling.
                        self.assertEqual((pending["source"], pending["cpu_cores"]), ("shape_ceiling", SHAPE["vcpus"]))
                    else:
                        # A VM booted at a new shape is charged its class's scaled history there.
                        self.assertEqual(pending["cpu_cores"], 2 * 2)
                self.assertFalse(self.sched.tasks)

    async def test_hard_backstops_still_apply_to_enabled_and_unlisted_fast(self):
        cases = (({"mem_available_gib": 49}, "available_memory"),
                 ({"mem_psi": 20}, "memory_pressure"), ({"cpu_psi": 50}, "cpu_pressure"),
                 ({"slice_current": 239 * GIB}, "slice_high"),
                 ({"mem_available_gib": None}, "unknown_metrics"), ({}, "starting_limit"))
        for changes, signal in cases:
            with self.subTest(signal=signal):
                self.prepare(warm={"medium": 1, "fast": 1})
                self.host.snap.update(changes)
                if signal == "starting_limit":
                    self.sched.cfg.max_creating = 0
                self.sched.host_sampled_at -= 15
                self.sched.sample_host(self.clock())
                creates = self.capture_creates()
                self.sched.plan(self.clock())
                self.assertEqual(creates, [])
                self.assertEqual(self.sched.last_decision["refused"], [signal, signal])

    async def test_batch_keeps_each_prior_boot_charge_and_start_limit(self):
        for changes, signal in (({}, "starting_limit"),
                                ({"mem_available_gib": 58}, "available_memory"),
                                ({"slice_current": 230 * GIB}, "slice_high")):
            with self.subTest(signal=signal):
                self.prepare(warm={"medium": 5})
                self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
                self.sched.forecasts.note(timeline(memory=1, scratch=0))
                self.host.snap.update(changes)
                if signal == "starting_limit":
                    self.sched.cfg.max_creating = 2
                self.sched.host_sampled_at -= 15
                self.sched.sample_host(self.clock())
                creates = self.capture_creates()
                self.sched.plan(self.clock())
                self.assertEqual(creates, [("medium", False)] * 2)
                self.assertEqual(self.sched.last_decision["refused"], [signal])
                self.assertEqual(self.sched.dynamic_view["policy"]["decision"]["headroom"]["pending"]["memory_gib"], 2)

    async def test_dynamic_fast_keeps_reserve_order_and_all_planned_boot_charges(self):
        self.prepare(classes=("fast", "medium"), warm={"fast": 2, "medium": 1})
        self.queued("medium", self.clock() - 30)
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual([kind for kind, _ in creates], ["fast", "fast", "medium", "medium"])
        self.assertEqual(self.sched.dynamic_view["selected"], ["fast", "fast", "medium", "medium"])
        self.assertEqual(self.sched.last_decision["refused"], [])
        self.assertEqual(self.sched.dynamic_view["per_class"]["medium"]["headroom"]["pending"]["cpu_cores"], 4)
        shadow = self.sched.shadow_view
        self.assertEqual(shadow["selected"], "fast")
        self.assertEqual(shadow["per_class"]["medium"]["signal"], "settle")
        self.assertEqual(shadow["per_class"]["medium"]["headroom"]["pending"]["cpu_cores"], 2)

    async def test_next_job_forecast_skips_existing_supply_and_uses_planned_prefix(self):
        self.prepare()
        now = self.clock()
        for index, memory in enumerate((1, 4, 12)):
            name = f"job-{index}"
            self.queued("medium", now + index, name)
            self.sched.forecasts.note(timeline(memory=memory, job_name=name))
        self.sched.vms = [scheduler.Vm("medium", now, state="creating", shape=dict(SHAPE))]
        self.assertEqual(self.sched.candidate_forecast("medium")["p90"]["memory_gib"], 4)
        self.assertEqual(self.sched.candidate_forecast("medium", ["medium"])["p90"]["memory_gib"], 12)
        self.assertEqual(self.sched.candidate_forecast("medium", ["medium", "medium"])["source"], "class")
        self.sched.shapes["medium"] = {"vcpus": 8, "memory_gib": 32}
        resized = self.sched.candidate_forecast("medium")
        self.assertEqual((resized["source"], resized["from_shape"]), ("job_other_shape", SHAPE))
        self.assertEqual(resized["p90"]["memory_gib"], 4)
        self.sched.shapes["small"] = {"vcpus": 8, "memory_gib": 32}
        # No history anywhere, so no disk-write ceiling: still unknown.
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        self.assertEqual(self.sched.candidate_forecast("small")["source"], "insufficient_history")

    async def test_a_large_job_without_large_history_is_judged_on_its_shape_ceiling(self):
        # 2026-12-19 20:26Z: large had fallen out of the history window (medium had 339
        # samples), so every large create was refused as unknown_forecast until a large job completed.
        large = {"vcpus": 8, "memory_gib": 32}
        for available, signal in ((150.0, "headroom"), (32 + 48 - 1.0, "available_memory")):
            with self.subTest(available=available):
                self.prepare(classes=("medium", "large"), warm={})
                self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
                self.sched.forecasts.note(timeline())  # medium history only
                self.sched.shapes["large"] = dict(large)
                self.sched.scratch_classes = frozenset(("large",))
                scratch = self.sched.cfg.scratch_default_gib["large"]
                forecast = self.sched.candidate_forecast("large")
                self.assertEqual((forecast["source"], forecast["samples"]), ("shape_ceiling", 0))
                self.assertEqual(forecast["p90"], {"memory_gib": 32.0, "cpu_cores": 8.0, "scratch_gib": float(scratch),
                                                   "disk_write_bps": self.sched.forecasts.disk_write_ceiling()})
                self.sched.host_sample["mem_available_gib"] = available
                self.queued("large", self.clock(), "e2e")
                creates = self.capture_creates()
                self.sched.plan(self.clock())
                decision = self.sched.status()["admission"]["decision"]["dynamic"]["per_class"]["large"]
                self.assertEqual((decision["signal"], decision["forecast"]["source"]), (signal, "shape_ceiling"))
                self.assertNotIn("unknown_forecast", self.sched.last_decision["refused"])
                self.assertEqual({kind for kind, _ in creates}, {"large"} if signal == "headroom" else set())

    async def test_resized_class_with_only_previous_shape_history_is_admitted(self):
        # Once: FCD_CLASS_SHAPES moved medium 4x16 -> 6x16 and every medium create was
        # refused as unknown_forecast until the class was rolled back.
        self.prepare(warm={"medium": 1})
        self.sched.shapes["medium"] = {"vcpus": 6, "memory_gib": 16}
        self.queued("medium", self.clock())
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertTrue(creates)
        self.assertEqual({kind for kind, _ in creates}, {"medium"})
        self.assertNotIn("unknown_forecast", self.sched.last_decision["refused"])
        decision = self.sched.status()["admission"]["decision"]["dynamic"]["per_class"]["medium"]
        self.assertEqual((decision["signal"], decision["forecast"]["source"]), ("headroom", "job_other_shape"))
        self.assertAlmostEqual(decision["forecast"]["p90"]["cpu_cores"], 2 * 1.5)

    async def test_new_class_vm_charges_its_jobs_other_class_history_not_unknown_demand(self):
        # Once: each pipeline medium-lite VM (a class with no history yet) was
        # charged unknown demand, so every medium create was refused as unknown_forecast and
        # the route guard turned every route off. "large" stands in for the new class here.
        # A job with history in another class borrows it (job_other_class); a job with
        # none anywhere, or a VM no job is known for yet, is charged its shape ceiling.
        cases = (("build", "job_other_class", False), ("unseen", "shape_ceiling", False),
                 (None, "shape_ceiling", False), ("unseen", "shape_ceiling", True))
        for job_name, source, tight in cases:
            with self.subTest(job=job_name, tight=tight):
                self.prepare(warm={})
                if tight:
                    # The ceiling's 4 cores and the candidate's 2 exceed 5 idle cores.
                    self.sched.host_sample["cpu_idle_cores"] = 5
                self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
                self.sched.forecasts.note(timeline(job_name="build"))
                self.sched.shapes["large"] = {"vcpus": 4, "memory_gib": 8}
                if job_name is None:
                    vm = scheduler.Vm("large", self.clock(), state="creating", shape={"vcpus": 4, "memory_gib": 8})
                else:
                    job = self.queued("large", self.clock(), job_name)
                    job.status = "assigned"
                    vm = scheduler.Vm("large", self.clock(), state="assigned", job_id=job.id,
                                      shape={"vcpus": 4, "memory_gib": 8})
                self.sched.vms = [vm]
                [charge] = self.sched.shadow_pending(self.clock(), update=False)
                self.assertEqual(charge.get("source"), "shape_ceiling" if source == "shape_ceiling" else None)
                self.queued("medium", self.clock(), "build")
                creates = self.capture_creates()
                self.sched.plan(self.clock())
                decision = self.sched.status()["admission"]["decision"]["dynamic"]["per_class"]["medium"]
                self.assertEqual(decision["pending_shape_ceiling"], int(source == "shape_ceiling"))
                if tight:
                    # Refused on the resource the ceiling uses, not as unknown_forecast.
                    self.assertEqual(decision["signal"], "cpu_idle")
                    self.assertEqual(creates, [])
                else:
                    self.assertEqual(decision["signal"], "headroom")
                    self.assertEqual({kind for kind, _ in creates}, {"medium"})
                if source == "shape_ceiling":
                    self.assertEqual(decision["headroom"]["pending"]["cpu_cores"], 4)

    async def test_four_forecast_burst_stops_at_memory_budget_in_same_round(self):
        self.prepare(warm={"medium": 4}, memory_start_limit_gib=25)
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual(creates, [("medium", False)] * 2)
        self.assertEqual(self.sched.last_decision["refused"], ["memory_start_budget"])
        self.assertEqual(self.sched.dynamic_policy.memory_starts(self.clock()), [(self.clock(), 10)] * 2)
        self.assertEqual(self.sched.dynamic_policy.status()["decision"]["headroom"]["memory_start_gib"], -5)

    async def test_multiple_rounds_charge_pending_starts_once_until_exact_expiry(self):
        self.prepare(warm={}, memory_start_limit_gib=30, max_creates_per_round=2)
        for offset in range(4):
            self.queued("medium", self.clock() - 120 + offset)
        started = self.clock()
        async with self.pending_creates(2) as entered:
            self.sched.step()
            await entered.wait()
            self.assertEqual(self.sched.last_decision["creates"], ["medium"] * 2)
            self.clock.advance(15)
            self.sched.step()
            self.assertEqual(self.sched.last_decision["creates"], ["medium"])
            self.assertEqual(self.sched.last_decision["refused"], ["memory_start_budget"])
            self.assertEqual(self.sched.dynamic_policy.status()["memory_start_budget"]["used_gib"], 30)
            self.clock.advance(44.999)
            self.sched.step()
            self.assertEqual(self.sched.last_decision["creates"], [])
            self.assertEqual(self.sched.last_decision["refused"], ["memory_start_budget"])
            self.clock.t = started + 60
            self.sched.host_sampled_at -= 15
            self.sched.step()
            self.assertEqual(self.sched.last_decision["creates"], ["medium"])
            self.assertEqual(self.sched.dynamic_policy.memory_starts(self.clock()), [(started + 15, 10), (started + 60, 10)])

    async def test_accepted_failed_and_completed_creates_keep_their_memory_charge(self):
        for failure in (True, False):
            with self.subTest(failure=failure):
                self.prepare(warm={"medium": 1}, memory_start_limit_gib=10)
                if failure:
                    self.fcd.fail["create"] = [scheduler.FcdError("capacity")]
                self.sched.plan(self.clock())
                admitted_at = self.clock()
                await self.sched.idle()
                if not failure:
                    await self.sched.retire(self.sched.vms[0], "job_completed")
                self.assertFalse(self.sched.vms)
                self.assertEqual(self.sched.dynamic_policy.memory_starts(self.clock()), [(admitted_at, 10)])
                self.clock.advance(15)
                self.sched.sample_host(self.clock())
                self.sched.plan(self.clock())
                self.assertEqual(self.sched.last_decision["creates"], [])
                self.assertEqual(self.sched.last_decision["refused"], ["memory_start_budget"])

    async def test_legacy_starts_share_budget_without_consuming_dynamic_pacing(self):
        self.prepare(classes=(), warm={"small": 2}, memory_start_limit_gib=20)
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual(creates, [("small", False)] * 2)
        self.assertIsNone(self.sched.dynamic_policy.status()["last_start"])
        self.assertEqual(self.sched.dynamic_policy.status()["memory_start_budget"]["used_gib"], 20)
        self.sched.cfg.dynamic_classes = ["medium"]
        self.sched.cfg.warm = {"medium": 1}
        self.clock.advance(15)
        self.sched.sample_host(self.clock())
        self.sched.plan(self.clock())
        self.assertEqual(len(creates), 2)
        self.assertEqual(self.sched.last_decision["refused"], ["memory_start_budget"])

    async def test_unknown_legacy_forecast_conservatively_consumes_whole_budget(self):
        for broken in (False, True):
            with self.subTest(broken=broken):
                self.prepare(classes=(), warm={"small": 2}, memory_start_limit_gib=30)
                self.sched.shapes = {}
                creates = self.capture_creates()
                if broken:
                    self.sched.candidate_forecast = lambda *args: (_ for _ in ()).throw(ValueError("forecast failed"))
                self.sched.plan(self.clock())
                self.assertEqual(creates, [("small", False)] * 2)
                self.assertEqual(self.sched.dynamic_policy.status()["memory_start_budget"]["used_gib"], 60)
                self.assertIsNone(self.sched.dynamic_policy.status()["last_start"])

    async def test_mixed_class_prefix_budget_keeps_fairness_and_fast_reserve(self):
        self.prepare(warm={"small": 1, "large": 1, "fast": 1}, memory_start_limit_gib=15)
        self.queued("medium", self.clock() - 120)
        self.queued("small", self.clock() - 100)
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual(creates, [("fast", False)])
        self.assertEqual(self.sched.last_decision["refused"], ["memory_start_budget"] * 3)
        self.assertEqual(self.sched.last_capacity_refusal, ("memory_start_budget", self.clock()))
        # The reserve is planned first and charged, then the oldest held job
        # passes its resource refusal to younger legacy and warm candidates.
        self.assertEqual(self.sched.dynamic_policy.memory_starts(self.clock()), [(self.clock(), 10)])
        self.assertIsNone(self.sched.dynamic_policy.status()["last_start"])
        self.assert_capacity("memory_start_budget")

    async def test_shadow_memory_budget_is_independent_and_never_persisted(self):
        self.prepare(warm={"medium": 1}, memory_start_limit_gib=10)
        self.sched.state_path = self.tmp / "state.json"
        self.sched.compare_shadow(self.clock(), {"medium": 1})
        self.assertEqual(self.sched.shadow_policy.status()["memory_start_budget"]["used_gib"], 10)
        self.assertEqual(self.sched.dynamic_policy.memory_starts(self.clock()), [])
        self.sched.save()
        self.assertEqual(json.loads(self.sched.state_path.read_text())["memory_starts"], [])
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual(creates, [("medium", False)])
        self.assertEqual(self.sched.dynamic_policy.status()["memory_start_budget"]["used_gib"], 10)

    async def test_normal_step_persists_start_before_create_finishes_and_restart_enforces_it(self):
        self.prepare(warm={"medium": 1}, memory_start_limit_gib=10)
        path = self.sched.state_path = self.tmp / "state.json"
        admitted_at = self.clock()
        async with self.pending_creates(1) as entered:
            self.sched.step()
            state = json.loads(path.read_text())
            self.assertEqual(state["memory_starts"], [[admitted_at, 10]])
            self.assertEqual(state["vms"], [])  # no fcd identity yet
            await entered.wait()
        self.prepare(warm={"medium": 1}, memory_start_limit_gib=10)
        self.sched.state_path = path
        self.sched.restore_refusal()
        creates = self.capture_creates()
        self.sched.plan(self.clock())
        self.assertEqual(creates, [])
        self.assertEqual(self.sched.last_decision["refused"], ["memory_start_budget"])
        self.assertEqual(self.sched.dynamic_policy.memory_starts(self.clock()), [(admitted_at, 10)])

    async def test_max_active_vcpus_caps_round_holds_younger_and_fails_closed_on_unknown_shape(self):
        self.prepare(classes=("medium", "small", "fast"), max_active_vcpus=176, max_creates_per_round=4)
        now = self.clock()
        self.sched.shapes = {
            "small": {"vcpus": 2, "memory_gib": 8},
            "medium": {"vcpus": 6, "memory_gib": 16},
            "large": {"vcpus": 8, "memory_gib": 32},
            "fast": {"vcpus": 2, "memory_gib": 4},
        }
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        for kind in ("small", "medium", "large", "fast"):
            self.sched.forecasts.note(timeline(memory=1, cpu=100, scratch=0, shape=self.sched.shapes[kind], **{"class": kind}))
        # 164 active vCPUs (26 busy medium=156 + 4 busy small=8 including secondary repo, plus 1 destroying medium excluded):
        # two 6-vCPU mediums fit within one round (164 -> 170 -> 176), third medium refused as cpu_vcpu_cap.
        self.sched.vms = [
            *[scheduler.Vm("medium", now - 120, id=f"m{i}", state="assigned", job_id=1000 + i,
                           shape={"vcpus": 6, "memory_gib": 16}, rss=int(1 * GIB))
              for i in range(26)],
            *[scheduler.Vm("small", now - 120, id=f"s{i}", state="assigned", job_id=2000 + i,
                           shape={"vcpus": 2, "memory_gib": 8}, rss=int(1 * GIB), repository="acme/other")
              for i in range(4)],
            scheduler.Vm("medium", now - 120, id="d0", state="destroying", shape={"vcpus": 6, "memory_gib": 16}),
        ]
        for vm in self.sched.vms:
            if vm.job_id is not None:
                self.sched.jobs[vm.job_id] = scheduler.Job(
                    vm.job_id, vm.kind, now - 120, status="in_progress", first_step_at=now - 100, trusted=True
                )
        self.queued("medium", now - 120)
        self.queued("medium", now - 119)
        self.queued("medium", now - 118)
        creates = self.capture_creates()
        self.sched.plan(now)
        self.assertEqual([kind for kind, _ in creates], ["medium", "medium"])
        self.assertEqual(self.sched.last_decision["refused"], ["cpu_vcpu_cap"])
        self.assert_capacity("cpu_vcpu_cap")

        # Shared fairness hold: at 170 active vCPUs, fast reserve keeps its exemption (+2 -> 172),
        # older medium (+6 -> 178) refuses cpu_vcpu_cap and holds younger small (which would fit at 174).
        self.prepare(classes=("medium", "small", "fast"), max_active_vcpus=176, max_creates_per_round=4)
        now = self.clock()
        self.sched.shapes = {
            "small": {"vcpus": 2, "memory_gib": 8},
            "medium": {"vcpus": 6, "memory_gib": 16},
            "large": {"vcpus": 8, "memory_gib": 32},
            "fast": {"vcpus": 2, "memory_gib": 4},
        }
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        for kind in ("small", "medium", "large", "fast"):
            self.sched.forecasts.note(timeline(memory=1, cpu=100, scratch=0, shape=self.sched.shapes[kind], **{"class": kind}))
        self.sched.vms = [
            *[scheduler.Vm("medium", now - 120, id=f"m{i}", state="assigned", job_id=1000 + i,
                           shape={"vcpus": 6, "memory_gib": 16}, rss=int(1 * GIB))
              for i in range(27)],
            *[scheduler.Vm("small", now - 120, id=f"s{i}", state="assigned", job_id=2000 + i,
                           shape={"vcpus": 2, "memory_gib": 8}, rss=int(1 * GIB), repository="acme/other")
              for i in range(4)],
        ]
        for vm in self.sched.vms:
            self.sched.jobs[vm.job_id] = scheduler.Job(
                vm.job_id, vm.kind, now - 120, status="in_progress", first_step_at=now - 100, trusted=True
            )
        self.queued("medium", now - 120)
        self.queued("small", now - 10)
        self.queued("fast", now - 5)
        creates = self.capture_creates()
        self.sched.plan(now)
        self.assertEqual([kind for kind, _ in creates], ["fast"])
        self.assertEqual(self.sched.last_decision["refused"], ["cpu_vcpu_cap", "cpu_vcpu_cap"])
        self.assert_capacity("cpu_vcpu_cap")

        # Unknown candidate shape fails closed with unknown_forecast rather than treating candidate as 0 vCPUs.
        self.sched.shapes.pop("medium")
        self.sched.jobs.clear()
        self.sched.vms = []
        self.queued("medium", now - 30)
        creates = self.capture_creates()
        self.sched.plan(now + 20)
        self.assertEqual(creates, [])
        self.assertEqual(self.sched.last_decision["refused"], ["unknown_forecast"])


if __name__ == "__main__":
    unittest.main()
