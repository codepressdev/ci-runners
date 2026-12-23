"""Controller integration: observation cannot change the legacy create plan."""

import itertools
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import dynamic_admission
from dynamic_admission_test import SHAPE, forecast, snapshot, timeline, trained
import host_samples
import scheduler
from scheduler_test import LINUX, SchedulerCase, config

GIB = scheduler.GIB


def legacy_admission(cfg, snap, pending, creating, kind, fleet=(), peaks=None):
    """Frozen pre-headroom-admission oracle; independently retain the old decision arithmetic."""
    if any(snap.get(k) is None for k in ("mem_available_gib", "mem_psi", "cpu_psi")):
        return "unknown_metrics"
    charge = cfg.charge_gib[kind]
    if creating >= cfg.max_creating:
        return "starting_limit"
    if snap["mem_available_gib"] < cfg.mem_reserve_gib + pending + charge:
        return "available_memory"
    if snap["mem_psi"] >= cfg.mem_psi_max:
        return "memory_pressure"
    if snap["cpu_psi"] >= cfg.cpu_psi_max:
        return "cpu_pressure"
    limit = snap.get("slice_high") or (
        snap["slice_max"] * 0.9 if snap.get("slice_max") else None
    )
    current = snap.get("slice_current")
    if limit and current is not None and current + (pending + charge) * GIB >= limit:
        return "slice_high"
    if fleet and peaks and limit and current is not None:
        debt = sum(
            max(0, scheduler.peak_of(peaks, k, j) - (rss or 0) / GIB)
            + (
                max(0, scheduler.scratch_of(peaks, k, j) - scratch[0] / GIB)
                if scratch and scratch[0] is not None
                else 0
            )
            for k, j, rss, *scratch in fleet
        )
        if (
            current + (debt + max(peaks["class"][kind], charge)) * GIB
            > limit - cfg.growth_margin_gib * GIB
        ):
            return "slice_growth"
    return None


class LegacyParityTests(unittest.TestCase):
    def test_real_host_reader_uses_io_full_avg10_and_keeps_raw_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc, cgroup = root / "proc", root / "cgroup"
            (proc / "pressure").mkdir(parents=True)
            cfg = config(root)
            scope = cgroup / cfg.slice
            scope.mkdir(parents=True)
            (proc / "meminfo").write_text("MemAvailable: 104857600 kB\n")
            for name in ("memory", "cpu", "io"):
                (proc / "pressure" / name).write_text(
                    "some avg10=80.00 avg60=0.00 total=0\nfull avg10=3.00 avg60=99.00 total=0\n"
                )
            (scope / "memory.current").write_text(str(70 * GIB))
            (scope / "memory.stat").write_text(
                f"inactive_file {10 * GIB}\nfile_dirty {2 * GIB}\nfile_writeback 0\n"
            )
            snap = scheduler.Host(cfg, proc, cgroup).snapshot()
            self.assertEqual(snap["io_full_psi"], 3)
            self.assertEqual(snap["mem_psi"], 80)
            self.assertEqual(snap["mem_full_psi"], 3)
            self.assertEqual(snap["mem_available_gib"], 100)
            self.assertEqual(snap["slice_raw_current"], 70 * GIB)
            self.assertEqual(snap["slice_current"], 62 * GIB)

    def test_group_pressure_reads_ci_and_agent_slices_and_is_null_where_it_cannot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cgroup = root / "cgroup"

            def psi(scope, memory, io):
                scope.mkdir(parents=True, exist_ok=True)
                for name, (some, full) in (("memory", memory), ("io", io)):
                    (scope / f"{name}.pressure").write_text(
                        f"some avg10={some:.2f} avg60=99.00 total=0\nfull avg10={full:.2f} avg60=99.00 total=0\n")

            cfg = config(root)
            ci = cgroup / cfg.slice
            host = scheduler.Host(cfg, root / "proc", cgroup)
            self.assertEqual(host.group_pressure(), scheduler.NO_GROUP_PRESSURE)  # nothing there at all
            agents = [cgroup / f"user.slice/user-{uid}.slice/user@{uid}.service/app.slice" for uid in (1000, 1001)]
            psi(ci, (1.5, 0.5), (4, 2))
            psi(agents[0], (60, 40), (70, 0))
            psi(agents[1], (3, 2), (5, 1))
            expected = {"ci_mem_psi": 1.5, "ci_mem_full_psi": 0.5, "ci_io_full_psi": 2,
                        "app_mem_psi": 60, "app_mem_full_psi": 40, "app_io_full_psi": 1}
            self.assertEqual(host.group_pressure(), expected)
            self.assertFalse(set(expected) & host.snapshot().keys())  # what live admission reads is unchanged
            # A configured agent cgroup is the one that is read.
            named = config(root, agent_ceiling_cgroup=str(agents[1].relative_to(cgroup)))
            self.assertEqual(scheduler.Host(named, root / "proc", cgroup).group_pressure()["app_mem_psi"], 3)
            # Not text, not a pressure file, and not readable as a file: null for that file only.
            for broken in (b"\xff\xfe", b"some avg10=1.2.3 avg60=0\n", b"", None):
                with self.subTest(broken=broken):
                    path = ci / "memory.pressure"
                    path.unlink()
                    path.mkdir() if broken is None else path.write_bytes(broken)
                    self.assertEqual(host.group_pressure(),
                                     {**expected, "ci_mem_psi": None, "ci_mem_full_psi": None})

    def test_nested_operational_settings_merge_and_validate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "repositories": ["test/repo"],
                        "github_app": {},
                        "webhook": {"secret_path": "unused"},
                        "scheduler": {"dynamic_admission": {"settle_s": 2}},
                    }
                )
            )
            cfg = scheduler.load_config(path, env={})
            self.assertEqual(
                cfg.dynamic_admission, {**dynamic_admission.DEFAULTS, "settle_s": 2}
            )
            with self.assertRaisesRegex(ValueError, "cpu_psi_recover"):
                scheduler.load_config(
                    path, env={"SCHED_DYNAMIC_ADMISSION": '{"cpu_psi_recover": 70}'}
                )

    def test_identical_inputs_produce_identical_plans_with_shadow_observations(self):
        cfg = config(".")
        peaks = {"class": dict(zip(LINUX, (8, 12, 20, 2))), "job": {}}
        fleets = [
            [],
            [("medium", None, GIB)] * 15,
            [("small", None, GIB, 2 * GIB, {"vcpus": 2, "memory_gib": 8})] * 18,
        ]
        count = 0
        for available, memory_psi, cpu_psi, current, fleet in itertools.product(
            (None, 48, 60, 250),
            (None, 0, 20),
            (0, 50),
            (10, 210, 239),
            fleets,
        ):
            snap = snapshot(
                mem_available_gib=available,
                mem_psi=memory_psi,
                cpu_psi=cpu_psi,
                slice_current=current * GIB,
            )
            args = (
                cfg,
                snap,
                {"medium": 3, "small": 2, "fast": 5},
                {"medium": 1, "small": 2, "fast": 3},
                fleet,
                [],
                peaks,
            )
            actual = scheduler.plan_creates(*args)
            # Dynamic decisions use the same observations, but have no enforcement authority.
            policy = trained()
            policy.decide("medium", forecast(), snap, [], 30)
            with patch.object(scheduler, "admission", legacy_admission):
                expected = scheduler.plan_creates(*args)
            self.assertEqual(
                actual, expected, (available, memory_psi, cpu_psi, current)
            )
            count += 1
        self.assertEqual(count, 216)


class ShadowControllerTests(SchedulerCase):
    def prepare(self, memory=8, **host_changes):
        settings = {**dynamic_admission.DEFAULTS, "min_samples": 1}
        self.sched = self.make(warm={"medium": 2}, dynamic_admission=settings)
        self.sched.shapes = {"medium": dict(SHAPE)}
        self.sched.forecasts.note(timeline(memory=memory))
        self.host.snap.update(slice_raw_current=10 * GIB, io_full_psi=0, **host_changes)
        self.sched.resource_reader.read = lambda now: {
            "cpu_cores": 192,
            "cpu_idle_cores": 100,
            "cpu_idle_fraction": 100 / 192,
            "disk_device": "259:0",
            "disk_write_bps": 100,
            "disk_write_latency_ms": 2,
            "resource_error": None,
        }
        for now in (self.clock() - 30, self.clock() - 15, self.clock()):
            rules = self.sched.pressure_rules
            for policy in (self.sched.shadow_policy, rules.host, rules.ci, rules.calm):
                policy.observe(snapshot(now, disk_write_bps=1000), now)

    async def test_shadow_refusal_and_shadow_failure_leave_actual_creates_unchanged(
        self,
    ):
        for failure in (False, True):
            with self.subTest(failure=failure):
                self.fcd.calls.clear()
                self.prepare()
                self.host.snap["io_full_psi"] = 30
                logs = []
                with patch.object(
                    scheduler,
                    "log",
                    side_effect=lambda event, **fields: logs.append((event, fields)),
                ):
                    if failure:
                        with patch.object(
                            self.sched.shadow_policy,
                            "decide",
                            side_effect=RuntimeError("probe failed"),
                        ):
                            self.sched.step()
                    else:
                        self.sched.step()
                    await self.sched.idle()
                self.assertEqual(
                    self.sched.last_decision["creates"], ["medium", "medium"]
                )
                self.assertEqual(len(self.fcd.ops("create")), 2)
                self.assertEqual(self.sched.refusals, {})
                if failure:
                    self.assertEqual(self.sched.shadow_view["signal"], "shadow_error")
                    self.assertEqual(self.sched.counters["shadow_failed"], 1)
                else:
                    self.assertEqual(
                        self.sched.shadow_view["per_class"]["medium"]["signal"],
                        "io_pressure",
                    )
                    [entry] = [
                        fields for event, fields in logs if event == "admission_shadow"
                    ]
                    self.assertEqual(entry["enforced"]["creates"], ["medium", "medium"])
                    self.assertIsNone(entry["dynamic"]["selected"])

    async def test_one_shadow_selection_and_status_headroom_do_not_limit_legacy_burst(
        self,
    ):
        self.prepare()
        self.sched.step()
        await self.sched.idle()
        self.assertEqual(self.sched.last_decision["creates"], ["medium", "medium"])
        shadow = self.sched.status()["admission"]["shadow"]
        self.assertEqual((shadow["mode"], shadow["selected"]), ("shadow", "medium"))
        decision = shadow["per_class"]["medium"]
        self.assertEqual(decision["signal"], "headroom")
        self.assertGreater(decision["headroom"]["memory_gib"], 0)
        self.assertGreater(decision["headroom"]["cpu_cores"], 0)
        self.assertGreater(decision["headroom"]["disk_write_bps"], 0)
        self.assertEqual(shadow["policy"]["last_shadow_start"], shadow["at"])

    async def test_pending_ramp_requires_a_host_sample_after_ramp_and_actual_shape(
        self,
    ):
        self.prepare()
        now = self.clock()
        job = scheduler.Job(
            9, "medium", now, name="tests", workflow="CI", first_step_at=now
        )
        self.sched.jobs[9] = job
        self.sched.vms = [
            scheduler.Vm("medium", now, job_id=9, state="assigned", shape=SHAPE),
            scheduler.Vm("medium", now, state="creating", shape=SHAPE),
        ]
        full = {"memory_gib": 8, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2}
        self.sched.host_sampled_at = now + 29
        self.assertEqual(self.sched.shadow_pending(now + 100), [full, full])
        # Elapsed time alone does not ramp; a sample at first step + ramp_s does, and
        # then only CPU, disk and scratch leave. Unread RSS keeps the full memory charge.
        self.sched.host_sampled_at = now + 30
        ramped = {"memory_gib": 8, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}
        self.assertEqual(self.sched.shadow_pending(now + 30), [full, ramped])
        # A VM without a shape of its own is charged its class's configured shape ceiling ...
        self.sched.vms[1].shape = None
        [ceiling, still] = self.sched.shadow_pending(now + 30)
        self.assertEqual((ceiling["source"], ceiling["cpu_cores"]), ("shape_ceiling", SHAPE["vcpus"]))
        self.assertEqual(still, ramped)
        # ... and stays unknown only when the class has no configured shape either.
        self.sched.shapes = {}
        [unknown, still] = self.sched.shadow_pending(now + 30)
        self.assertTrue(all(value is None for value in unknown.values()))
        self.assertEqual(still, ramped)

    def running(self, rss_gib=None, memory=9.5, first_step_ago=0):
        """One medium VM running job 9 with a p90 of `memory`, sampled now."""
        self.prepare(memory=memory)
        now = self.clock()
        self.sched.jobs[9] = scheduler.Job(
            9, "medium", now - 100, name="tests", workflow="CI",
            first_step_at=now - first_step_ago,
        )
        vm = scheduler.Vm(
            "medium", now - 100, job_id=9, state="assigned", shape=dict(SHAPE),
            rss=None if rss_gib is None else int(rss_gib * GIB),
        )
        self.sched.vms = [vm]
        self.sched.host_sampled_at = now
        return vm

    async def test_bound_vm_is_charged_its_expected_growth_from_current_rss(self):
        # One 9.5 GiB run in the cohort: expected growth from 3 GiB is 9.5 - 3.
        self.running(rss_gib=3)
        self.assertEqual(
            self.sched.shadow_pending(self.clock()),
            [{"memory_gib": 6.5, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2}],
        )

    async def test_memory_charge_outlives_the_ramp_and_ends_when_the_vm_leaves_the_pipeline(self):
        vm = self.running(rss_gib=3, first_step_ago=60)
        # The old rule dropped this VM 30 s after its first step; now only its rates do.
        self.assertEqual(
            self.sched.shadow_pending(self.clock()),
            [{"memory_gib": 6.5, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}],
        )
        for state in ("destroying", "gone"):
            with self.subTest(state=state):
                vm.state = state
                self.assertEqual(self.sched.shadow_pending(self.clock()), [])

    async def test_unread_rss_charges_the_cohort_mean_and_rss_over_every_peak_a_small_allowance(self):
        # The cohort is every run at 9.5 GiB, so its mean is 9.5 and its p50 - p10 spread is 0:
        # a VM at or above every peak is charged the 0.5 GiB floor, never nothing.
        for ago, rss, expected in (
            (0, None, {"memory_gib": 9.5, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2}),
            (60, None, {"memory_gib": 9.5, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}),
            (0, 12, {"memory_gib": 0.5, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2}),
            (60, 12, {"memory_gib": 0.5, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}),
            (60, 9.5, {"memory_gib": 0.5, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}),
        ):
            with self.subTest(first_step_ago=ago, rss=rss):
                self.running(rss_gib=rss, first_step_ago=ago)
                pending = self.sched.shadow_pending(self.clock())
                self.assertEqual(pending, [] if expected is None else [expected])
                self.assertTrue(all(row["memory_gib"] >= 0 for row in pending))

    async def test_cpu_disk_and_scratch_drop_at_the_ramp_while_memory_persists(self):
        vm = self.running(rss_gib=4, first_step_ago=0)
        before = self.sched.shadow_pending(self.clock())
        self.sched.host_sampled_at = self.clock() + self.sched.cfg.dynamic_admission["ramp_s"]
        after = self.sched.shadow_pending(self.clock())
        self.assertEqual([row["memory_gib"] for row in before + after], [5.5, 5.5])
        self.assertEqual([(row["cpu_cores"], row["disk_write_bps"], row["scratch_gib"]) for row in before],
                         [(2, 100, 2)])
        self.assertEqual([(row["cpu_cores"], row["disk_write_bps"], row["scratch_gib"]) for row in after],
                         [(0, 0, 0)])
        vm.rss = 6 * GIB  # the job grew: the remaining charge shrinks with it
        self.assertEqual(self.sched.shadow_pending(self.clock())[0]["memory_gib"], 3.5)

    async def test_warm_vm_owes_its_fifo_jobs_expected_growth_from_its_rss(self):
        self.prepare(memory=9.5)
        now = self.clock()
        self.sched.vms = [scheduler.Vm("medium", now, state="assigned", shape=dict(SHAPE), rss=GIB)]
        self.sched.host_sampled_at = now + 600
        [row] = self.sched.shadow_pending(now + 600)
        # Unbound: never ramped, so its rates stay charged too.
        self.assertEqual(row, {"memory_gib": 8.5, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2})

    async def test_a_reservation_says_its_vm_is_charged_its_shape_ceiling_and_keeps_no_demand(self):
        # The reservation shows the source of the VM's charge. A shape ceiling is not history,
        # so it is never kept as the VM's accepted demand: a forecast takes over once one is known.
        self.prepare()
        now = self.clock()
        self.sched.jobs[9] = scheduler.Job(9, "medium", now, name="unseen", workflow="CI")
        vm = scheduler.Vm("medium", now, job_id=9, state="assigned", shape=dict(SHAPE))
        vm.admission_reservation = {"shape": dict(SHAPE), "work": {"job_id": 9}, "source": "insufficient_history",
                                    "demand": None}
        self.sched.vms = [vm]
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        [row] = self.sched.shadow_pending(now)
        self.assertEqual(row["source"], "shape_ceiling")
        self.assertEqual((vm.admission_reservation["source"], vm.admission_reservation["demand"]), ("shape_ceiling", None))
        # Once its job has history, the forecast replaces the ceiling and becomes the reservation.
        self.sched.forecasts.note(timeline(job_name="unseen"))
        [row] = self.sched.shadow_pending(now)
        self.assertNotIn("source", row)
        self.assertEqual(vm.admission_reservation["source"], "job")
        self.assertIsNotNone(vm.admission_reservation["demand"])

    async def test_reserved_vm_keeps_its_p90_reservation_but_is_charged_fresh_expected_growth(self):
        vm = self.running(rss_gib=9, first_step_ago=60)
        p90 = {"memory_gib": 13.2, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2}
        vm.admission_reservation = {"shape": dict(SHAPE), "work": {"job_id": 9}, "demand": dict(p90)}
        for memory in (6, 8, 10, 12, 14):
            self.sched.forecasts.note(timeline(memory=memory))
        # Cohort 9.5, 6, 8, 10, 12, 14 at rss 9: mean(0.5, 1, 3, 5) = 2.375, not 13.2 - 9 = 4.2.
        [row] = self.sched.shadow_pending(self.clock())
        self.assertAlmostEqual(row["memory_gib"], (0.5 + 1 + 3 + 5) / 4)
        self.assertEqual(vm.admission_reservation["demand"], p90)
        # A newer run moves the charge on the next sample; the reservation is never pinned.
        self.sched.forecasts.note(timeline(memory=20))
        [row] = self.sched.shadow_pending(self.clock())
        self.assertAlmostEqual(row["memory_gib"], (0.5 + 1 + 3 + 5 + 11) / 5)
        vm.rss = None  # a restart: the cohort mean, an expected full charge
        [row] = self.sched.shadow_pending(self.clock())
        self.assertAlmostEqual(row["memory_gib"], (9.5 + 6 + 8 + 10 + 12 + 14 + 20) / 7)

    def fleet(self, count, first_step_ago, done=1300, rss_gib=2):
        """`count` medium VMs running jobs of a cohort whose runs take `done - 100` s."""
        self.prepare()
        for _ in range(20):
            self.sched.forecasts.note(timeline(memory=8, t={"queued": 0, "first_step": 100, "done": done}))
        now = self.clock()
        self.sched.vms = []
        for index in range(count):
            self.sched.jobs[100 + index] = scheduler.Job(
                100 + index, "medium", now - 100, name="tests", workflow="CI", first_step_at=now - first_step_ago)
            self.sched.vms.append(scheduler.Vm("medium", now - 100, job_id=100 + index, state="assigned",
                                               shape=dict(SHAPE), rss=int(rss_gib * GIB)))
        self.sched.host_sampled_at = now
        return now

    async def test_a_burst_of_fresh_vms_keeps_its_whole_expected_growth(self):
        now = self.fleet(30, first_step_ago=5)
        rows = self.sched.shadow_pending(now)
        # Each owes 8 - 2 = 6 GiB and none can finish within the horizon: charged in full.
        self.assertEqual(len(rows), 30)
        self.assertAlmostEqual(sum(row["memory_gib"] for row in rows), 30 * 6.0)

    async def test_vms_about_to_finish_discount_the_fleet_charge(self):
        now = self.fleet(30, first_step_ago=1190)
        rows = self.sched.shadow_pending(now)
        # 10 s from the end of their 1200 s runs, they hand back their 2 GiB before the first
        # 15 s step of the horizon: the expected-growth sum (6 GiB each) is not charged.
        # The floor still charges 80% of it: a job that outruns its history never banks a release.
        total = sum(row["memory_gib"] for row in rows)
        self.assertAlmostEqual(total, 0.8 * 30 * 6.0)
        # A restart (RSS unknown) gets no release credit: the whole sum again.
        for vm in self.sched.vms:
            vm.rss = None
        rows = self.sched.shadow_pending(now)
        self.assertAlmostEqual(sum(row["memory_gib"] for row in rows), 30 * self.sched.forecasts.expected_remaining(
            "medium", ("CI", "tests"), SHAPE, None))

    async def test_unknown_forecast_is_charged_the_shape_ceiling_less_rss(self):
        # A VM with no history anywhere is charged its shape, not unknown demand. Memory is
        # what the shape leaves above its RSS (remaining_growth: no cohort to say more), unscaled;
        # ramped, it owes no CPU, disk or scratch.
        self.running(rss_gib=3, first_step_ago=60)
        self.sched.forecasts = dynamic_admission.Forecasts(self.sched.cfg.dynamic_admission)
        [row] = self.sched.shadow_pending(self.clock())
        self.assertEqual(row, {"memory_gib": SHAPE["memory_gib"] - 3, "cpu_cores": 0.0, "disk_write_bps": 0.0,
                               "scratch_gib": 0.0, "source": "shape_ceiling"})

    async def test_captured_shape_survives_persistence_timeline_and_retraining(self):
        self.prepare()
        now = self.clock()
        vm = scheduler.Vm(
            "medium",
            now - 50,
            id="captured",
            state="assigned",
            shape=dict(SHAPE),
            peak_rss=8 * GIB,
            cpu_usec=20_000_000,
            disk_written=1000,
            peak_scratch=2 * GIB,
        )
        self.sched.vms = [vm]
        self.sched.state_path = self.tmp / "state.json"
        self.sched.save()
        [saved] = json.loads(self.sched.state_path.read_text())["vms"]
        self.assertEqual(scheduler.Vm(**saved).shape, SHAPE)
        # Current class configuration can change after a VM was provisioned.
        self.sched.shapes["medium"] = {"vcpus": 8, "memory_gib": 32}
        job = scheduler.Job(
            99,
            "medium",
            now - 50,
            name="tests",
            workflow="CI",
            vm=vm,
            queued_at=now - 50,
            first_step_at=now - 40,
            completed_at=now,
        )
        self.sched.record(job)
        row = json.loads(self.rows[-1])
        self.assertEqual(row["shape"], SHAPE)
        fresh = self.make(
            dynamic_admission={**dynamic_admission.DEFAULTS, "min_samples": 1}
        )
        fresh.seed_peaks([row])
        old = fresh.forecasts.forecast("medium", ("CI", "tests"), SHAPE)
        new = fresh.forecasts.forecast(
            "medium", ("CI", "tests"), self.sched.shapes["medium"]
        )
        self.assertEqual(old["p90"]["memory_gib"], 8)
        self.assertEqual(old["p90"]["scratch_gib"], 2)
        # Trained at the captured shape only: the configured shape borrows it, never owns it.
        self.assertEqual((new["source"], new["from_shape"]), ("job_other_shape", SHAPE))

    async def test_full_host_sample_schema_cadence_and_restart(self):
        self.prepare()
        self.sched.cfg.warm = {}
        self.sched.host_sink = host_samples.HostSamples(self.tmp)
        start = self.clock()
        with patch.object(scheduler, "log"):
            self.sched.step()
            self.clock.t = start + 14
            self.sched.step()
            self.sched.host_sink = host_samples.HostSamples(self.tmp)
            self.sched.host_sampled_at = -float("inf")
            self.sched.step()
            self.clock.t = start + 29
            self.sched.step()
        paths = list((self.tmp / "sched" / "host-samples").glob("*.jsonl"))
        self.assertEqual(len(paths), 1)
        rows = [json.loads(line) for line in paths[0].read_text().splitlines()]
        self.assertEqual([row["at"] for row in rows], [start, start + 29])
        self.assertEqual(rows[-1]["shadow"]["mode"], "shadow")
        required = {
            "slice_current",
            "slice_raw_current",
            "slice_high",
            "slice_max",
            "mem_available_gib",
            "mem_psi",
            "cpu_psi",
            "io_full_psi",
            "cpu_idle_cores",
            "cpu_idle_fraction",
            "disk_device",
            "disk_write_bps",
            "disk_write_latency_ms",
            "vms",
            "decision",
            "shadow",
        }
        self.assertLessEqual(required, rows[-1].keys())
        self.assertEqual(rows[-1]["vms"], dict.fromkeys(LINUX, 0))
        # The normal complete row allows a full default day below the hard byte cap.
        self.assertLess(
            paths[0].stat().st_size // 2 * (86400 // 15), host_samples.MAX_FILE_BYTES
        )

    async def test_group_pressure_and_the_four_rules_are_recorded_on_the_host_sample(self):
        # Another group stalls the host: memory and I/O pressure are high host-wide while CI's slice is calm, there is
        # memory to spare and the VM disk is fast.
        self.prepare(mem_psi=45.0)
        self.host.snap["io_full_psi"] = 30
        self.host.groups.update(app_mem_psi=60.0)
        rows = []
        self.sched.host_sink = SimpleNamespace(write=lambda row: rows.append(json.loads(json.dumps(row))) or True)
        self.sched.step()
        await self.sched.idle()
        self.assertEqual(self.sched.last_decision["refused"], ["memory_pressure"])
        self.assertEqual((rows[0]["ci_mem_psi"], rows[0]["app_mem_psi"]), (0, 60))
        rules = rows[0]["pressure_rules"]
        self.assertIn("medium", rules["today"]["memory_pressure"])
        for rule in ("ci", "ci_host_check", "ci_floor"):
            self.assertNotIn("medium", [kind for kinds in rules[rule].values() for kind in kinds], rule)
        self.assertEqual(rows[0]["uncovered_jobs"], {})
        # The added keys are under 1 KiB a row even when every rule refuses every class for its own reason.
        worst = {**scheduler.NO_GROUP_PRESSURE, "pressure_rules": {
            rule: {"disk_capacity_unknown": list(LINUX)} for rule in dynamic_admission.PRESSURE_RULES},
            "uncovered_jobs": dict.fromkeys(LINUX, 999)}
        worst.update(dict.fromkeys(scheduler.NO_GROUP_PRESSURE, 100.25))
        self.assertLess(len(json.dumps(worst, separators=(",", ":"))), 1024)

    async def test_only_a_queued_job_with_no_vm_coming_is_recorded_as_uncovered(self):
        # The class is wanted in every case, for its two warm VMs at least; pressure refuses it each time.
        def queue(count, repository=None):
            for number in range(count):
                at = self.clock() - 5
                self.sched.jobs[number] = scheduler.Job(number, "medium", at, queued_at=at, trusted=True, repository=repository)

        def coming(count, state="creating"):
            self.sched.vms = [scheduler.Vm("medium", id=f"vm-{number}", state=state, created_t=self.clock())
                              for number in range(count)]

        def held():
            other = "test/other"
            self.sched.repositories = [self.sched.cfg.repo, other]
            self.sched.repository_backoff[other] = (self.clock() + 600, 1)
            queue(3, other)

        cases = {"only the warm target is short": (lambda: None, {}),
                 "jobs queued, no VM": (lambda: queue(3), {"medium": 3}),
                 "every job has a VM coming, the warm target does not": (lambda: (queue(1), coming(1)), {}),
                 "one job more than the VMs coming": (lambda: (queue(3), coming(2)), {"medium": 1}),
                 "the queue is another repository's, held by its backoff": (held, {})}
        for name, (arrange, expected) in cases.items():
            with self.subTest(name):
                self.prepare(mem_psi=45.0)
                rows = []
                self.sched.host_sink = SimpleNamespace(write=lambda row: rows.append(json.loads(json.dumps(row))) or True)
                arrange()
                self.sched.step()
                await self.sched.idle()
                self.assertEqual(rows[0]["decision"]["refused"], ["memory_pressure"])
                self.assertGreater(rows[0]["decision"]["wanted"]["medium"], 0)
                self.assertEqual(rows[0]["uncovered_jobs"], expected)

    async def test_sample_fleet_identity_and_counts_are_captured_before_legacy_creates(
        self,
    ):
        self.prepare()
        self.sched.vms = [
            scheduler.Vm(
                "medium",
                self.clock(),
                id="warm",
                state="assigned",
                shape=dict(SHAPE),
                assigned_t=self.clock(),
            )
        ]
        self.sched.host_sink = host_samples.HostSamples(self.tmp)
        self.sched.step()
        await self.sched.idle()
        [path] = (self.tmp / "sched" / "host-samples").glob("*.jsonl")
        row = json.loads(path.read_text())
        self.assertEqual(row["vms"]["medium"], 1)
        self.assertEqual(
            row["pipeline_vms"],
            [
                {
                    "vm": "warm",
                    "class": "medium",
                    "state": "assigned",
                    "shape": SHAPE,
                    "job_id": None,
                    "first_step": None,
                }
            ],
        )
        self.assertEqual(row["decision"]["creates"], ["medium"])
        self.assertEqual(self.sched.count("medium", scheduler.PIPELINE), 2)

    async def test_probe_exception_cannot_stop_provisioning(self):
        self.prepare()
        self.sched.resource_reader.read = lambda now: (_ for _ in ()).throw(
            OSError("disk gone")
        )
        self.sched.step()
        await self.sched.idle()
        self.assertEqual(self.sched.last_decision["creates"], ["medium", "medium"])
        self.assertEqual(self.sched.counters["host_probe_failed"], 1)
        self.assertEqual(
            self.sched.shadow_view["per_class"]["medium"]["signal"], "unknown_metrics"
        )

    async def test_old_fcd_replies_preserve_creates_and_leave_shape_forecasts_unknown(
        self,
    ):
        self.prepare()
        modern_call = self.fcd.call

        async def old_call(op, timeout, **fields):
            reply = await modern_call(op, timeout, **fields)
            reply.pop("shape", None)
            reply.pop("shapes", None)
            for vm in reply.get("vms", []):
                vm.pop("shape", None)
            return reply

        self.fcd.call = old_call
        self.sched.step()
        await self.sched.idle()
        self.assertEqual(self.sched.last_decision["creates"], ["medium", "medium"])
        self.assertTrue(all(vm.shape is None for vm in self.sched.vms))
        await self.sched.sample()
        self.assertTrue(all(shape is None for shape in self.sched.shapes.values()))
        self.sched.compare_shadow(self.clock(), {"medium": 1})
        self.assertEqual(
            self.sched.shadow_view["per_class"]["medium"]["signal"], "unknown_forecast"
        )


if __name__ == "__main__":
    unittest.main()
