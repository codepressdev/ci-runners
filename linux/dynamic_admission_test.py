"""Pure unit coverage: caller-supplied observations and time, no host or network."""

import json
import unittest

from dynamic_admission import (DEFAULTS, FORECAST_SOURCES, Forecasts, GIB, PENDING_BASIS, Policy, device_identity, device_rating,
                               expected_remaining_gib, fleet_growth_gib, pending_demand, shape_ceiling_demand, stable_device,
                               validate_settings)

SHAPE = {"vcpus": 4, "memory_gib": 16}
MIB = 1024 ** 2


def timeline(memory=8, cpu=200, disk=10000, scratch=2, **changes):
    row = {
        "class": "medium", "shape": dict(SHAPE), "workflow": "CI", "job_name": "tests",
        "t": {"queued": 0, "first_step": 100, "done": 200},
        "resources": {"peak_rss_bytes": memory * GIB, "cpu_seconds": cpu,
                      "disk_written_bytes": disk, "scratch_bytes": scratch * GIB},
    }
    return {**row, **changes}


def forecast(memory=8, cpu=2, disk=100, scratch=2):
    demand = {"memory_gib": memory, "cpu_cores": cpu, "disk_write_bps": disk, "scratch_gib": scratch}
    return {"p50": dict(demand), "p90": dict(demand), "samples": 20, "source": "class"}


def snapshot(now=30, **changes):
    return {
        "sample_at": now, "mem_available_gib": 150.0, "mem_psi": 0.0,
        "cpu_psi": 0.0, "cpu_idle_cores": 16.0, "io_full_psi": 0.0,
        "disk_device": "259:0", "disk_write_bps": 100.0,
        "slice_current": 60 * GIB, "slice_raw_current": 70 * GIB,
        "slice_high": 240 * GIB, "slice_max": 280 * GIB, **changes,
    }


def trained(**settings):
    policy = Policy(settings)
    for now in (0, 15, 30):
        policy.observe(snapshot(now, disk_write_bps=1000), now)
    return policy


class MemoryStartBudgetTests(unittest.TestCase):
    def test_default_off_preserves_exact_decisions_and_status(self):
        default = trained()
        disabled = trained(memory_start_limit_gib=0, memory_start_window_s=1)
        for now in (30, 45, 90):
            snap = snapshot(now)
            for policy in (default, disabled):
                policy.observe(snap, now)
            self.assertEqual(default.decide("medium", forecast(), snap, [], now),
                             disabled.decide("medium", forecast(), snap, [], now, planned_start_gib=10000))
            default.commit_start(now)
            disabled.commit_start(now, 10000)
            self.assertEqual(default.status(now), disabled.status(now))
        self.assertNotIn("memory_start_budget", disabled.status())

    def test_budget_counts_history_prefix_and_candidate_but_not_pending_again(self):
        policy = trained(memory_start_limit_gib=30, settle_s=0)
        policy.commit_start(29, 10)
        pending = [forecast()["p90"]]
        allowed = policy.decide("medium", forecast(), snapshot(), pending, 30, planned_start_gib=10)
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["headroom"]["memory_start_gib"], 0)
        blocked = policy.decide("medium", forecast(), snapshot(), pending, 30, planned_start_gib=10.5)
        self.assertEqual((blocked["signal"], blocked["blocked"]), ("memory_start_budget", ["memory_start_budget"]))
        self.assertEqual(blocked["headroom"]["pending"]["memory_gib"], 8)
        self.assertEqual(policy.status()["memory_start_budget"]["used_gib"], 10)

    def test_window_expiry_is_exact_and_has_no_recovery_latch(self):
        policy = trained(memory_start_limit_gib=10, memory_start_window_s=60, settle_s=0)
        policy.commit_start(30, 10)
        blocked = policy.decide("medium", forecast(), snapshot(89.999), [], 89.999)
        self.assertEqual(blocked["signal"], "memory_start_budget")
        self.assertTrue(policy.decide("medium", forecast(), snapshot(90), [], 90)["allowed"])
        self.assertEqual(policy.memory_starts(90), [])

    def test_nov1_recorded_burst_at_64_gib_refuses_batch_tail_until_exact_expiry(self):
        # One minute of memory-start-replay.json burst_starts:
        # reconstructed per-job RSS/scratch p90 and recorded first-candidate
        # proxies below. This conditional fixed-fleet replay is neither an
        # observed memory trace nor a reconstruction of the full host policy.
        starts = (
            (1793498587.180494, "medium", 8.974777221679688, 1.03372802734375),
            (1793498587.219366, "small", 7.6885231018066404, 0),
            (1793498587.219992, "medium", 8.829388046264649, 0.5697933197021484),
            (1793498633.919594, "medium", 8.829388046264649, 0.5697933197021484),
            (1793498633.953933, "large", 12.803977966308594, 0.8713737487792969),
            (1793498633.954487, "small", 6.239554214477539, 0),
            (1793498633.979362, "medium", 5.508087921142578, 0.2079132080078125),
            (1793498637.687962, "medium", 9.261936569213868, 0.5867809295654297),
            (1793498637.718835, "medium", 7.67557373046875, 0.2625560760498047),
            (1793498637.719407, "medium", 9.397040939331054, 0.5397285461425781),
        )
        policy = Policy({"memory_start_limit_gib": 64, "memory_start_window_s": 60, "settle_s": 0})
        first = starts[0][0]
        for at in (first - 30, first - 15, first):
            policy.observe(snapshot(at, disk_write_bps=1000), at)
        accepted = []
        for at, kind, rss, scratch in starts:
            decision = policy.decide(kind, forecast(memory=rss, scratch=scratch), snapshot(at), [], at)
            accepted.append(decision["allowed"])
            if decision["allowed"]:
                policy.commit_start(at, rss + scratch)
        self.assertEqual(accepted, [True] * 7 + [False] * 3)

        at = 1793498679.657524  # recorded 02:04:39 planning round
        batch = (
            ("medium", 10.212530899047852, 0.8955257415771485),
            ("large", 11.499145126342773, 0.22958869934082032),
            ("small", 7.676426696777344, 0),
            ("medium", 10.212530899047852, 0.8955257415771485),
        )
        prefix, signals = [], []
        for kind, rss, scratch in batch:
            decision = policy.decide(kind, forecast(memory=rss, scratch=scratch), snapshot(at), [], at,
                                     planned_start_gib=sum(prefix))
            signals.append(decision["signal"])
            if decision["allowed"]:
                prefix.append(rss + scratch)
        self.assertEqual(signals, ["headroom", "headroom", "memory_start_budget", "memory_start_budget"])
        self.assertEqual(prefix, [11.108056640625001, 11.728733825683593])
        for charge in prefix:
            policy.commit_start(at, charge)

        expires_at = starts[3][0] + 60
        small = forecast(memory=batch[2][1], scratch=0)
        self.assertEqual(policy.decide("small", small, snapshot(expires_at - 0.001), [], expires_at - 0.001)["signal"],
                         "memory_start_budget")
        self.assertTrue(policy.decide("small", small, snapshot(expires_at), [], expires_at)["allowed"])

    def test_steady_starts_below_budget_continue_as_old_charges_expire(self):
        policy = trained(memory_start_limit_gib=30, memory_start_window_s=60, settle_s=0)
        for now in range(30, 301, 20):
            snap = snapshot(now, disk_write_bps=1000)
            policy.observe(snap, now)
            self.assertTrue(policy.decide("medium", forecast(), snapshot(now), [], now)["allowed"])
            policy.commit_start(now, 10)
            self.assertLessEqual(policy.status(now)["memory_start_budget"]["used_gib"], 30)

    def test_restore_keeps_only_valid_unexpired_charges(self):
        policy = trained(memory_start_limit_gib=30)
        rows = [[30, 100], [31, 10], [80, 5], [91, 10], [True, 1], [89, -1],
                [89, float("nan")], "bad", [89], [89, 1, 2]]
        policy.restore_memory_starts(rows, 90)
        self.assertEqual(policy.memory_starts(90), [(31, 10), (80, 5)])
        self.assertEqual(policy.status(90)["memory_start_budget"]["headroom_gib"], 15)
        disabled = trained()
        disabled.restore_memory_starts(rows, 90)
        self.assertEqual(disabled.memory_starts(90), [])


class ForecastTests(unittest.TestCase):
    def test_distributions_and_runtime_rates_are_not_cohort_maxima_or_queue_rates(self):
        history = Forecasts({"min_samples": 3})
        for memory, cpu, disk, scratch in ((1, 100, 1000, 1), (2, 200, 2000, 2), (100, 300, 3000, 100)):
            self.assertTrue(history.note(timeline(memory, cpu, disk, scratch)))
        result = history.forecast("medium", ("CI", "tests"), SHAPE)
        self.assertEqual(result["source"], "job")
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["p50"], {"memory_gib": 2, "cpu_cores": 2,
                                        "disk_write_bps": 20, "scratch_gib": 2})
        self.assertAlmostEqual(result["p90"]["memory_gib"], 80.4)
        self.assertAlmostEqual(result["p90"]["cpu_cores"], 2.8)
        self.assertAlmostEqual(result["p90"]["disk_write_bps"], 28)
        self.assertAlmostEqual(result["p90"]["scratch_gib"], 80.4)

    def test_job_falls_back_only_to_its_class_and_actual_shape(self):
        history = Forecasts({"min_samples": 2})
        for name, memory in (("tests", 1), ("other", 9), ("other", 9)):
            history.note(timeline(memory=memory, job_name=name))
        result = history.forecast("medium", ("CI", "tests"), SHAPE)
        self.assertEqual((result["source"], result["p90"]["memory_gib"]), ("class", 9))
        history.note(timeline(memory=1))
        self.assertEqual(history.forecast("medium", ("CI", "tests"), SHAPE)["p90"]["memory_gib"], 1)
        resized = {"vcpus": 8, "memory_gib": 32}
        # Another class's class history never stands in, at any shape: the shape's ceiling does
        # (see ShapeCeilingTests); a missing shape is unknown.
        for kind, job, shape in (("large", ("CI", "unseen"), SHAPE), ("large", None, resized)):
            result = history.forecast(kind, job, shape)
            self.assertEqual(result["source"], "shape_ceiling")
            self.assertEqual((result["p90"]["cpu_cores"], result["p90"]["memory_gib"]),
                             (shape["vcpus"], shape["memory_gib"]))
        result = history.forecast("medium", ("CI", "tests"), None)
        self.assertEqual(result["source"], "unknown_shape")
        self.assertTrue(all(value is None for value in result["p90"].values()))
        # Only the same job's own history at min_samples does, for a class with none of its own
        # (see ShapeChangeFallbackTests.test_new_class_uses_the_same_jobs_history_from_another_class).
        for shape in (SHAPE, resized):
            self.assertEqual(history.forecast("large", ("CI", "tests"), shape)["source"], "job_other_class")
        # A resized medium borrows its own class's other-shape history (see ShapeChangeFallbackTests).
        for shape in (resized, {"vcpus": 8, "memory_gib": 16}, {"vcpus": 4, "memory_gib": 32}):
            self.assertEqual(history.forecast("medium", ("CI", "tests"), shape)["source"], "job_other_shape")
        history.note(timeline(memory=20, shape=resized, **{"class": "large"}))
        history.note(timeline(memory=20, shape=resized, **{"class": "large"}))
        self.assertEqual(history.forecast("large", ("CI", "tests"), resized)["p90"]["memory_gib"], 20)

    def test_untagged_or_incomplete_history_stays_unknown(self):
        history = Forecasts({"min_samples": 1})
        for row in (
            timeline(shape=None), timeline(shape={"vcpus": True, "memory_gib": 16}),
            timeline(t={"first_step": 200, "done": 100}),
            timeline(t={"first_step": 100, "done": 100}),
            timeline(resources={"peak_rss_bytes": GIB}),
            timeline(resources={"peak_rss_bytes": GIB, "cpu_seconds": None, "disk_written_bytes": 0}),
            timeline(resources={"peak_rss_bytes": GIB, "cpu_seconds": 0, "disk_written_bytes": float("nan")}),
            timeline(t={"first_step": 0, "done": 1e-300},
                     resources={"peak_rss_bytes": GIB, "cpu_seconds": 1e308, "disk_written_bytes": 1}),
        ):
            self.assertFalse(history.note(row))
        self.assertEqual(history.status(), {"rows": 0, "job_histories": 0, "skipped": 8})
        result = history.forecast("medium", shape=SHAPE)
        self.assertEqual(result["source"], "insufficient_history")
        self.assertIsNone(result["p90"]["cpu_cores"])
        # Old complete rows may have only the named runtime span. Zero measured
        # CPU/disk and no scratch are real observations, not missing metrics.
        self.assertTrue(history.note(timeline(t={"done": 200}, span_s={"first_step_to_done": 100},
                                             resources={"peak_rss_bytes": GIB, "cpu_seconds": 0,
                                                        "disk_written_bytes": 0})))
        self.assertEqual(history.forecast("medium", shape=SHAPE)["p90"],
                         {"memory_gib": 1, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0})

    def test_history_job_and_run_counts_are_bounded(self):
        history = Forecasts({"window": 3, "history_jobs": 2, "job_runs": 2, "min_samples": 2})
        for name in ("old", "a", "b", "b", "b", "b"):
            history.note(timeline(job_name=name))
        self.assertEqual(history.status(), {"rows": 3, "job_histories": 2, "skipped": 0})
        self.assertEqual(history.forecast("medium", ("CI", "b"), SHAPE)["samples"], 2)
        # Dropping the old job's history still allows the bounded class fallback.
        self.assertEqual(history.forecast("medium", ("CI", "old"), SHAPE)["source"], "class")


def guest_timeline(memory, in_use=None, **changes):
    """A finished run with peak RSS `memory` GiB and, unless None, a guest in-use peak of `in_use` GiB."""
    row = timeline(memory=memory, **changes)
    if in_use is not None:
        row["resources"] = {**row["resources"], "guest_available_min_bytes": int((SHAPE["memory_gib"] - in_use) * GIB)}
    return row


class GuestInUseForecastTests(unittest.TestCase):
    """Forecasts' growth_estimate: the pending charge from guest in-use peaks, else exactly peak RSS."""

    def histories(self, rows):
        made = {}
        for estimate in ("rss", "guest_in_use"):
            history = Forecasts({"min_samples": 4}, estimate)
            for row in rows:
                history.note(row)
            made[estimate] = history
        return made["rss"], made["guest_in_use"]

    def test_an_unknown_estimate_is_refused(self):
        for bad in ("guest", "RSS", None):
            with self.assertRaisesRegex(ValueError, "growth_estimate"):
                Forecasts({}, bad)

    def test_rss_ignores_guest_reports_and_guest_in_use_charges_from_them(self):
        rows = [guest_timeline(10, 3 + i) for i in range(4)]  # RSS 10, in use 3..6
        rss, guest = self.histories(rows)
        plain = Forecasts({"min_samples": 4})
        for row in rows:
            plain.note({**row, "resources": {k: v for k, v in row["resources"].items() if k != "guest_available_min_bytes"}})
        self.assertEqual(rss.memory_cohort("medium", ("CI", "tests"), SHAPE), [10.0] * 4)
        self.assertEqual(rss.expected_remaining("medium", ("CI", "tests"), SHAPE, 2.0),
                         plain.expected_remaining("medium", ("CI", "tests"), SHAPE, 2.0))
        self.assertEqual(rss.forecast("medium", ("CI", "tests"), SHAPE), plain.forecast("medium", ("CI", "tests"), SHAPE))
        self.assertEqual(guest.memory_cohort("medium", ("CI", "tests"), SHAPE), [3.0, 4.0, 5.0, 6.0])
        self.assertEqual(guest.expected_remaining("medium", ("CI", "tests"), SHAPE, 2.0), 2.5)  # mean of 1..4
        # the candidate's own p90 stays peak RSS under both
        self.assertEqual(guest.forecast("medium", ("CI", "tests"), SHAPE), rss.forecast("medium", ("CI", "tests"), SHAPE))

    def test_too_few_guest_reports_old_rows_or_a_distrusted_vm_charge_exactly_rss(self):
        rows = [guest_timeline(10, 3, job_name="few") for _ in range(3)] + [guest_timeline(10, None, job_name="few")]
        rows += [guest_timeline(12, None, job_name="old") for _ in range(4)]
        rows += [guest_timeline(8, 2, job_name="reporting") for _ in range(4)]
        rss, guest = self.histories(rows)
        for job, guest_ok in ((("CI", "few"), True), (("CI", "old"), True), (("CI", "reporting"), False)):
            with self.subTest(job=job, guest_ok=guest_ok):
                self.assertEqual(guest.memory_cohort("medium", job, SHAPE, guest_ok), rss.memory_cohort("medium", job, SHAPE))
                self.assertEqual(guest.expected_remaining("medium", job, SHAPE, 1.0, guest_ok),
                                 rss.expected_remaining("medium", job, SHAPE, 1.0))
        # a job too new for its own history takes its class's: 7 of the class's 12 runs reported, enough
        self.assertEqual(sorted(guest.memory_cohort("medium", ("CI", "new"), SHAPE)), [2.0] * 4 + [3.0] * 3)

    def test_guest_in_use_is_size_less_the_least_available_within_the_vm(self):
        from dynamic_admission import guest_in_use_gib
        self.assertEqual(guest_in_use_gib(guest_timeline(10, 3)), 3.0)
        self.assertEqual(guest_in_use_gib(guest_timeline(10, None)), None)
        self.assertIsNone(guest_in_use_gib({**guest_timeline(10, 3), "shape": None}))
        over = guest_timeline(10, 3)
        over["resources"]["guest_available_min_bytes"] = 20 * GIB  # more than the VM: in use 0, never negative
        self.assertEqual(guest_in_use_gib(over), 0.0)


class ShapeChangeFallbackTests(unittest.TestCase):
    """Once medium went 4x16 -> 6x16 and every create was refused as unknown_forecast."""

    NEW = {"vcpus": 6, "memory_gib": 16}

    def history(self, rows, shape=SHAPE, kind="medium"):
        history = Forecasts({"min_samples": 20})
        for index in range(rows):
            # Distinct jobs so no single job reaches min_samples: the class fallback answers.
            history.note(timeline(memory=4 + index % 5, cpu=100 + 10 * (index % 5), job_name=f"job-{index}",
                                  shape=dict(shape), **{"class": kind}))
        return history

    def test_new_shape_uses_scaled_class_history_from_previous_shape(self):
        history = self.history(20)
        before = history.forecast("medium", ("CI", "job-0"), SHAPE)
        result = history.forecast("medium", ("CI", "job-0"), self.NEW)
        self.assertEqual(before["source"], "class")
        self.assertEqual(result["source"], "class_other_shape")
        self.assertEqual(result["from_shape"], SHAPE)
        self.assertEqual(result["samples"], 20)
        for percentile in ("p50", "p90"):
            self.assertAlmostEqual(result[percentile]["cpu_cores"], before[percentile]["cpu_cores"] * 1.5)
            for resource in ("memory_gib", "disk_write_bps", "scratch_gib"):
                self.assertEqual(result[percentile][resource], before[percentile][resource])

    def test_memory_is_capped_at_a_smaller_new_shape(self):
        history = self.history(20, shape={"vcpus": 8, "memory_gib": 32})
        result = history.forecast("medium", None, {"vcpus": 4, "memory_gib": 6})
        self.assertEqual(result["source"], "class_other_shape")
        self.assertEqual(result["p90"]["memory_gib"], 6)
        self.assertAlmostEqual(result["p50"]["cpu_cores"], 1.2 * 0.5)

    def test_same_job_at_most_recent_shape_is_preferred(self):
        history = Forecasts({"min_samples": 2})
        older, recent = {"vcpus": 2, "memory_gib": 8}, SHAPE
        for shape, memory in ((older, 1), (older, 1), (recent, 3), (recent, 5)):
            history.note(timeline(memory=memory, job_name="other", shape=dict(shape)))
        for _ in range(2):
            history.note(timeline(memory=7, job_name="tests", shape=dict(older)))
        # "tests" only ran at the older shape, which is now the most recent overall.
        result = history.forecast("medium", ("CI", "tests"), self.NEW)
        self.assertEqual((result["source"], result["from_shape"], result["p90"]["memory_gib"]),
                         ("job_other_shape", older, 7))
        self.assertAlmostEqual(result["p90"]["cpu_cores"], 2 * 3)
        # Without the job, the most recently observed shape's class rows answer.
        history.note(timeline(memory=9, job_name="other", shape=dict(recent)))
        result = history.forecast("medium", ("CI", "unseen"), self.NEW)
        self.assertEqual((result["source"], result["from_shape"]), ("class_other_shape", recent))

    def test_class_with_no_history_at_any_shape_is_charged_its_shape_ceiling(self):
        history = self.history(20, kind="large")
        for shape in (self.NEW, SHAPE):
            result = history.forecast("medium", ("CI", "job-0"), shape)
            self.assertEqual((result["source"], result["samples"]), ("shape_ceiling", 0))
            self.assertNotIn(result["source"], FORECAST_SOURCES)
            self.assertEqual(result["p90"]["memory_gib"], shape["memory_gib"])
        # Too little history at the old shape is no history either; with no cohort at min_samples
        # anywhere there is no disk-write ceiling, so the forecast stays unknown and refused.
        result = self.history(19).forecast("medium", ("CI", "job-0"), self.NEW)
        self.assertEqual((result["source"], result["samples"]), ("insufficient_history", 0))
        self.assertTrue(all(value is None for value in result["p90"].values()))
        self.assertEqual(trained().decide("medium", result, snapshot(), [], 30)["signal"], "unknown_forecast")

    def test_new_class_uses_the_same_jobs_history_from_another_class(self):
        # Once: medium-lite (4x8) went live with five Web E2E jobs that had only medium
        # (6x16) history; its unknown pending demand refused every other class's create.
        lite = {"vcpus": 4, "memory_gib": 8}
        history = Forecasts({"min_samples": 3})
        for memory in (6, 10, 12):
            history.note(timeline(memory=memory, cpu=600, job_name="build", shape=dict(self.NEW)))
        result = history.forecast("medium-lite", ("CI", "build"), lite)
        self.assertEqual((result["source"], result["from_shape"], result["samples"]),
                         ("job_other_class", self.NEW, 3))
        self.assertIn(result["source"], FORECAST_SOURCES)
        self.assertEqual(result["p90"]["memory_gib"], 8)  # capped at the new shape
        before = history.forecast("medium", ("CI", "build"), self.NEW)
        self.assertAlmostEqual(result["p90"]["cpu_cores"], before["p90"]["cpu_cores"] * 4 / 6)
        for resource in ("disk_write_bps", "scratch_gib"):
            self.assertEqual(result["p90"][resource], before["p90"][resource])
        self.assertIsNotNone(history.expected_remaining("medium-lite", ("CI", "build"), lite, 2.0))
        # Only the same job's history: another job or no job is charged the shape's ceiling instead,
        # and too few runs (so no disk-write ceiling either) stay unknown.
        for job in (("CI", "webkit"), None):
            self.assertEqual(history.forecast("medium-lite", job, lite)["source"], "shape_ceiling")
        short = Forecasts({"min_samples": 4})
        for memory in (6, 10, 12):
            short.note(timeline(memory=memory, job_name="build", shape=dict(self.NEW)))
        self.assertEqual(short.forecast("medium-lite", ("CI", "build"), lite)["source"], "insufficient_history")
        # The class's own history takes over once it has min_samples.
        for memory in (1, 1, 1):
            history.note(timeline(memory=memory, job_name="build", shape=dict(lite), **{"class": "medium-lite"}))
        own = history.forecast("medium-lite", ("CI", "build"), lite)
        self.assertEqual((own["source"], own["p90"]["memory_gib"]), ("job", 1))

    def test_medium_4c_borrows_its_jobs_medium_history_at_its_own_shape(self):
        # medium-4c (4x16) goes live, as medium-lite did, for a job (a bundle build) with only medium
        # (6x16) history. It borrows that history: CPU scaled to its 4 vCPUs, memory as measured (the same 16 GiB guest).
        four = {"vcpus": 4, "memory_gib": 16}
        job = ("CI", "bundle")
        history = Forecasts({"min_samples": 3})
        for memory in (5, 5.3, 5.5):
            history.note(timeline(memory=memory, cpu=600, job_name="bundle", shape=dict(self.NEW)))
        result = history.forecast("medium-4c", job, four)
        self.assertEqual((result["source"], result["from_shape"], result["samples"]), ("job_other_class", self.NEW, 3))
        before = history.forecast("medium", job, self.NEW)
        self.assertEqual(result["p90"]["memory_gib"], before["p90"]["memory_gib"])
        self.assertLess(result["p90"]["memory_gib"], 16)
        self.assertAlmostEqual(result["p90"]["cpu_cores"], before["p90"]["cpu_cores"] * 4 / 6)
        decision = trained().decide("medium-4c", result, snapshot(), [], 30)
        self.assertEqual((decision["signal"], decision["allowed"]), ("headroom", True))

    def test_new_shape_own_history_takes_over_at_min_samples(self):
        history = self.history(20)
        for index in range(19):
            history.note(timeline(memory=1, cpu=600, job_name=f"new-{index}", shape=dict(self.NEW)))
        self.assertEqual(history.forecast("medium", None, self.NEW)["source"], "class_other_shape")
        history.note(timeline(memory=1, cpu=600, job_name="new-19", shape=dict(self.NEW)))
        result = history.forecast("medium", None, self.NEW)
        self.assertEqual((result["source"], result["samples"]), ("class", 20))
        self.assertNotIn("from_shape", result)
        self.assertEqual(result["p90"]["memory_gib"], 1)
        self.assertEqual(result["p90"]["cpu_cores"], 6)

    def test_admission_allows_resized_class_with_headroom(self):
        history = self.history(20)
        forecast = history.forecast("medium", ("CI", "job-0"), self.NEW)
        decision = trained().decide("medium", forecast, snapshot(), [], 30)
        self.assertEqual((decision["allowed"], decision["signal"]), (True, "headroom"))
        self.assertEqual(decision["forecast"]["source"], "class_other_shape")



class ShapeCeilingTests(unittest.TestCase):
    """#26217: a pending VM with no history anywhere is charged its shape's ceiling, not unknown demand.

    Once the new medium-lite class's VMs were charged all-None demand while pending, so every
    small, medium and large create was refused as unknown_forecast and the route guard turned the
    routes off. A job with no history in any class (or a VM with no job yet) still had none to borrow.
    """
    LITE = {"vcpus": 4, "memory_gib": 8}

    def ceiling(self, rss_gib=None, scratch=1.0, disk=500.0, ramped=False):
        demand = shape_ceiling_demand(self.LITE, scratch, disk)
        return pending_demand(demand, rss_gib * GIB if rss_gib is not None else None, ramped)

    def test_ceiling_is_the_shape_configured_scratch_and_disk_bound(self):
        self.assertEqual(shape_ceiling_demand(self.LITE, 1.5, 300),
                         {"memory_gib": 8.0, "cpu_cores": 4.0, "disk_write_bps": 300.0, "scratch_gib": 1.5,
                          "source": "shape_ceiling"})
        self.assertEqual(shape_ceiling_demand(self.LITE, None, 300)["scratch_gib"], 0.0)
        self.assertIsNone(shape_ceiling_demand(None, 1, 300))
        self.assertIsNone(shape_ceiling_demand({"vcpus": 4}, 1, 300))
        self.assertNotIn("shape_ceiling", FORECAST_SOURCES)
        # Through pending_demand: memory is what the shape leaves above RSS; ramped keeps only memory
        # and still says where the charge came from.
        self.assertEqual(self.ceiling(rss_gib=3)["memory_gib"], 5.0)
        self.assertEqual(self.ceiling(rss_gib=3, ramped=True),
                         {"memory_gib": 5.0, "cpu_cores": 0.0, "disk_write_bps": 0.0, "scratch_gib": 0.0,
                          "source": "shape_ceiling"})
        self.assertIsNone(self.ceiling(rss_gib=8, ramped=True))

    def test_disk_write_ceiling_is_the_highest_p90_of_any_cohort(self):
        history = Forecasts({"min_samples": 2})
        self.assertIsNone(history.disk_write_ceiling())
        for disk in (1000, 2000):
            history.note(timeline(disk=disk))  # medium/tests: 10, 20 B/s over 100 s
        for disk in (5000, 9000):
            history.note(timeline(disk=disk, job_name="build", **{"class": "large"}))
        history.note(timeline(disk=10 ** 9, **{"class": "small"}))  # below min_samples: ignored
        self.assertAlmostEqual(history.disk_write_ceiling(), 86.0)

    def test_unknown_pending_vm_at_its_ceiling_no_longer_blocks_other_classes(self):
        policy = trained()
        unknown = Forecasts({}).forecast("medium-lite", ("CI", "unseen"), self.LITE)
        self.assertEqual(unknown["source"], "insufficient_history")
        # Before: the unknown p90 itself was charged, which refused every candidate.
        self.assertEqual(policy.decide("medium", forecast(), snapshot(), [pending_demand(unknown["p90"])], 30)["signal"],
                         "unknown_forecast")
        decision = policy.decide("medium", forecast(), snapshot(), [self.ceiling()], 30)
        self.assertEqual((decision["signal"], decision["allowed"]), ("headroom", True))
        self.assertEqual(decision["pending_shape_ceiling"], 1)
        self.assertEqual(decision["headroom"]["pending"],
                         {"memory_gib": 8.0, "cpu_cores": 4.0, "disk_write_bps": 500.0, "scratch_gib": 1.0})
        self.assertEqual(trained().decide("medium", forecast(), snapshot(), [forecast()["p90"]], 30)["pending_shape_ceiling"], 0)

    def test_ceiling_larger_than_the_host_room_refuses_on_the_resource(self):
        # Candidate 8 + 2 GiB and the ceiling 8 + 1 GiB with 48 GiB reserved: 60 GiB available
        # holds the candidate alone (2 GiB to spare) but not the ceiling too.
        tight = snapshot(mem_available_gib=60.0)
        self.assertEqual(trained().decide("medium", forecast(), tight, [], 30)["signal"], "headroom")
        self.assertEqual(trained().decide("medium", forecast(), tight, [self.ceiling()], 30)["signal"], "available_memory")
        # CPU: 2 cores for the candidate and the ceiling's 4 do not fit in 5 idle cores.
        cpu = snapshot(cpu_idle_cores=5.0)
        self.assertEqual(trained().decide("medium", forecast(), cpu, [], 30)["signal"], "headroom")
        self.assertEqual(trained().decide("medium", forecast(), cpu, [self.ceiling()], 30)["signal"], "cpu_idle")

    def test_an_unknown_medium_4c_vm_is_charged_its_4x16_ceiling_and_the_other_classes_still_start(self):
        # The medium-lite failure for medium-4c: a pending medium-4c VM with no history in any class is charged
        # its 4 vCPU / 16 GiB ceiling, so small, medium and large creates are judged on room, never unknown_forecast.
        four = {"vcpus": 4, "memory_gib": 16}
        unknown = Forecasts({}).forecast("medium-4c", ("CI", "unseen"), four)
        self.assertEqual(unknown["source"], "insufficient_history")
        ceiling = pending_demand(shape_ceiling_demand(four, 5.0, 500.0))
        for kind in ("small", "medium", "large"):
            with self.subTest(kind=kind):
                decision = trained().decide(kind, forecast(), snapshot(), [ceiling], 30)
                self.assertEqual((decision["signal"], decision["allowed"], decision["pending_shape_ceiling"]),
                                 ("headroom", True, 1))
                self.assertEqual(decision["headroom"]["pending"],
                                 {"memory_gib": 16.0, "cpu_cores": 4.0, "disk_write_bps": 500.0, "scratch_gib": 5.0})
        # Charging the unknown demand itself is what turned the routes off.
        self.assertEqual(trained().decide("medium", forecast(), snapshot(), [pending_demand(unknown["p90"])], 30)["signal"],
                         "unknown_forecast")

    def test_a_candidates_own_unknown_forecast_still_refuses_it(self):
        # No history anywhere, so no disk-write ceiling: the candidate's forecast stays unknown.
        unknown = Forecasts({}).forecast("medium-lite", ("CI", "unseen"), self.LITE)
        self.assertEqual(trained().decide("medium-lite", unknown, snapshot(), [self.ceiling()], 30)["signal"],
                         "unknown_forecast")

    # 2026-12-19 20:26Z: large had fallen out of the 2000-row window (medium had 339
    # samples), so large was refused as unknown_forecast until a large job completed, which it never could.
    LARGE = {"vcpus": 8, "memory_gib": 32}

    def busy_medium(self):
        history = Forecasts({"min_samples": 2})
        for disk in (1000, 2000, 3000):
            history.note(timeline(disk=disk))  # medium/tests: 10, 20, 30 B/s over 100 s
        return history

    def test_a_candidate_class_without_history_is_charged_its_shape_ceiling(self):
        history = self.busy_medium()
        result = history.forecast("large", ("CI", "e2e"), self.LARGE, 6.0)
        ceiling = shape_ceiling_demand(self.LARGE, 6.0, history.disk_write_ceiling())
        expected = {resource: ceiling[resource] for resource in ceiling if resource != "source"}
        self.assertEqual((result["source"], result["samples"]), ("shape_ceiling", 0))
        self.assertEqual(result["p90"], expected)
        self.assertEqual(result["p50"], expected)
        self.assertEqual(result["p90"], {"memory_gib": 32.0, "cpu_cores": 8.0, "disk_write_bps": 28.0, "scratch_gib": 6.0})
        # Without the class's scratch (the three-argument form) its ceiling has no scratch.
        self.assertEqual(history.forecast("large", ("CI", "e2e"), self.LARGE)["p90"]["scratch_gib"], 0.0)
        decision = trained().decide("large", result, snapshot(), [], 30)
        self.assertEqual((decision["signal"], decision["allowed"]), ("headroom", True))
        self.assertEqual(decision["forecast"]["source"], "shape_ceiling")
        # Charged in full: 32 + 6 GiB and the 48 GiB reserve need 86 GiB available.
        self.assertEqual(decision["headroom"]["memory_gib"], 150 - 32 - 6 - 48)

    def test_a_ceiling_candidate_without_the_memory_is_refused_on_memory(self):
        result = self.busy_medium().forecast("large", ("CI", "e2e"), self.LARGE)
        short = snapshot(mem_available_gib=32 + 48 - 0.5)
        decision = trained().decide("large", result, short, [], 30)
        self.assertEqual((decision["signal"], decision["allowed"]), ("available_memory", False))
        self.assertEqual(decision["headroom"]["memory_gib"], -0.5)
        self.assertEqual(trained().decide("large", result, snapshot(mem_available_gib=80.5), [], 30)["signal"],
                         "headroom")

    def test_a_candidate_without_a_shape_still_refuses_as_unknown_forecast(self):
        result = self.busy_medium().forecast("large", ("CI", "e2e"), None, 6.0)
        self.assertEqual(result["source"], "unknown_shape")
        self.assertTrue(all(value is None for value in result["p90"].values()))
        self.assertEqual(trained().decide("large", result, snapshot(), [], 30)["signal"], "unknown_forecast")

    def test_a_class_with_min_samples_forecasts_exactly_as_before(self):
        # The fixture of ForecastTests.test_distributions_and_runtime_rates_are_not_cohort_maxima_or_queue_rates:
        # history answers, whatever scratch the caller passes for a ceiling.
        history = Forecasts({"min_samples": 3})
        for memory, cpu, disk, scratch in ((1, 100, 1000, 1), (2, 200, 2000, 2), (100, 300, 3000, 100)):
            history.note(timeline(memory, cpu, disk, scratch))
        for scratch in (None, 6.0):
            for job, source in ((("CI", "tests"), "job"), (("CI", "unseen"), "class"), (None, "class")):
                result = history.forecast("medium", job, SHAPE, scratch)
                self.assertEqual((result["source"], result["samples"]), (source, 3))
                self.assertEqual(result["p50"], {"memory_gib": 2, "cpu_cores": 2, "disk_write_bps": 20, "scratch_gib": 2})
                self.assertAlmostEqual(result["p90"]["memory_gib"], 80.4)
                self.assertAlmostEqual(result["p90"]["cpu_cores"], 2.8)
                self.assertAlmostEqual(result["p90"]["disk_write_bps"], 28)
                self.assertAlmostEqual(result["p90"]["scratch_gib"], 80.4)


class PolicyTests(unittest.TestCase):
    def test_all_resource_headroom_and_status_are_serializable(self):
        policy = trained()
        result = policy.decide("medium", forecast(), snapshot(), [], 30)
        self.assertEqual((result["allowed"], result["signal"]), (True, "headroom"))
        self.assertEqual(result["headroom"]["memory_gib"], 92)
        self.assertEqual(result["headroom"]["cpu_cores"], 14)
        self.assertEqual(result["headroom"]["disk_write_bps"], 600)
        self.assertEqual(result["headroom"]["slice_high_gib"], 170)
        self.assertEqual(result["headroom"]["slice_raw_high_gib"], 160)
        self.assertEqual(result["headroom"]["slice_max_gib"], 200)
        self.assertEqual((result["device"], result["capacity_bps"]), ("259:0", 1000))
        self.assertEqual(json.loads(json.dumps(policy.status()))["decision"], result)
        result["forecast"]["p90"]["memory_gib"] = 999
        self.assertEqual(policy.status()["decision"]["forecast"]["p90"]["memory_gib"], 8)

    def test_each_signal_alone_refuses_at_threshold_and_recovers_hysteretically(self):
        cases = (
            ("mem_psi", 20, 17, 14, "memory_pressure"),
            ("cpu_psi", 50, 45, 39, "cpu_pressure"),
            ("io_full_psi", 10, 7, 4, "io_pressure"),
            ("mem_available_gib", 58, 60, 63, "available_memory"),
            ("cpu_idle_cores", 2, 2.3, 2.6, "cpu_idle"),
            ("slice_current", 230 * GIB, 228 * GIB, 225 * GIB, "slice_high"),
            ("slice_raw_current", 270 * GIB, 268 * GIB, 265 * GIB, "slice_max"),
            ("disk_write_bps", 700, 650, 590, "disk_write"),
        )
        for basis in ("raw", "working_set"):
            for key, high, between, recovered, signal in cases:
                with self.subTest(basis=basis, signal=signal):
                    policy = trained(slice_high_basis=basis)
                    self.assertTrue(policy.decide("medium", forecast(), snapshot(), [], 30)["allowed"])
                    # On the working_set basis slice_max is measured against the working set.
                    keys = ((key, "slice_current") if signal == "slice_max" and basis == "working_set"
                            else (key,))
                    for value in (high, between):
                        changes = dict.fromkeys(keys, value)
                        if signal == "slice_max":
                            changes["slice_high"] = 300 * GIB
                        result = policy.decide("medium", forecast(), snapshot(**changes), [], 30)
                        self.assertEqual((result["allowed"], result["signal"], result["blocked"]),
                                         (False, signal, [signal]))
                    changes = dict.fromkeys(keys, recovered)
                    if signal == "slice_max":
                        changes["slice_high"] = 300 * GIB
                    self.assertTrue(policy.decide("medium", forecast(), snapshot(**changes), [], 30)["allowed"])

    def test_default_and_explicit_raw_keep_minimum_room_even_with_inconsistent_readings(self):
        default, explicit = trained(), trained(slice_high_basis="raw")
        # Keep the existing threshold and recovery behavior for either reading,
        # including the inconsistent working-set > raw ordering.
        for working, raw, allowed in ((210, 220, True), (210, 230, False),
                                      (210, 226, False), (210, 225, True),
                                      (230, 210, False), (226, 210, False), (225, 210, True)):
            with self.subTest(working=working, raw=raw):
                snap = snapshot(slice_current=working * GIB, slice_raw_current=raw * GIB)
                result = default.decide("medium", forecast(), snap, [], 30)
                self.assertEqual(result, explicit.decide("medium", forecast(), snap, [], 30))
                self.assertEqual((result["allowed"], result["signal"], result["blocked"]),
                                 (allowed, "headroom" if allowed else "slice_high",
                                  [] if allowed else ["slice_high"]))

    def test_working_set_basis_uses_room_after_clean_inactive_cache_without_changing_diagnostics(self):
        # slice_current has already excluded 18 GiB of clean inactive file cache.
        snap = snapshot(slice_current=213 * GIB, slice_raw_current=231 * GIB)
        results = {basis: trained(slice_high_basis=basis).decide("medium", forecast(), snap, [], 30)
                   for basis in ("raw", "working_set")}
        self.assertEqual((results["raw"]["allowed"], results["raw"]["blocked"]), (False, ["slice_high"]))
        self.assertEqual((results["working_set"]["allowed"], results["working_set"]["signal"]), (True, "headroom"))
        # Only the gated slice_max room follows the basis; every diagnostic matches.
        raw, working = (dict(results[basis]["headroom"]) for basis in ("raw", "working_set"))
        self.assertEqual((raw.pop("slice_max_gib"), working.pop("slice_max_gib")), (39, 57))
        self.assertEqual(raw, working)
        self.assertEqual(working["slice_high_gib"], 17)
        self.assertEqual(working["slice_raw_high_gib"], -1)
        self.assertEqual(working["slice_raw_max_gib"], 39)

    def test_raw_basis_maximum_refuses_on_raw_usage_and_preserves_high_first_order(self):
        for high in (240, 300):
            with self.subTest(high=high):
                result = trained(slice_high_basis="raw").decide(
                    "medium", forecast(), snapshot(slice_current=220 * GIB, slice_raw_current=270 * GIB,
                                                   slice_high=high * GIB), [], 30)
                # When both fail, high remains primary and max stays visible.
                blocked = ["slice_high", "slice_max"] if high == 240 else ["slice_max"]
                self.assertEqual((result["allowed"], result["signal"], result["blocked"]),
                                 (False, blocked[0], blocked))
                self.assertEqual(result["headroom"]["slice_max_gib"], 0)
                self.assertEqual(result["headroom"]["slice_raw_max_gib"], 0)

    def test_working_set_basis_maximum_admits_when_the_cache_gap_is_reclaimable(self):
        # Raw 270 + 10 reaches the 280 GiB maximum, but 50 GiB of it is clean inactive cache.
        snap = snapshot(slice_current=220 * GIB, slice_raw_current=270 * GIB, slice_high=300 * GIB)
        result = trained(slice_high_basis="working_set").decide("medium", forecast(), snap, [], 30)
        self.assertEqual((result["allowed"], result["signal"], result["blocked"]), (True, "headroom", []))
        self.assertEqual(result["headroom"]["slice_max_gib"], 50)
        self.assertEqual(result["headroom"]["slice_raw_max_gib"], 0)

    def test_working_set_basis_maximum_refuses_when_the_working_set_itself_crosses(self):
        # The 4 GiB cache gap cannot cover a working set of 272 + 10 against 280.
        snap = snapshot(slice_current=272 * GIB, slice_raw_current=276 * GIB, slice_high=300 * GIB)
        result = trained(slice_high_basis="working_set").decide("medium", forecast(), snap, [], 30)
        self.assertEqual((result["allowed"], result["signal"], result["blocked"]), (False, "slice_max", ["slice_max"]))
        self.assertEqual(result["headroom"]["slice_max_gib"], -2)
        self.assertEqual(result["headroom"]["slice_raw_max_gib"], -6)

    def test_working_set_basis_maximum_falls_back_to_raw_without_a_working_set(self):
        policy = trained(slice_high_basis="working_set")
        # Sampler.working_set returns memory.current when memory.stat has no inactive_file.
        snap = snapshot(slice_current=270 * GIB, slice_raw_current=270 * GIB, slice_high=300 * GIB)
        self.assertEqual(policy.decide("medium", forecast(), snap, [], 30),
                         trained(slice_high_basis="raw").decide("medium", forecast(), snap, [], 30))
        # An absent working set charges raw usage and still never admits.
        snap = snapshot(slice_raw_current=250 * GIB, slice_high=300 * GIB)
        del snap["slice_current"]
        result = policy.decide("medium", forecast(), snap, [], 30)
        self.assertEqual(result["headroom"]["slice_max_gib"], 20)
        self.assertEqual((result["allowed"], result["signal"]), (False, "unknown_metrics"))

    def test_pending_vms_fully_charge_every_resource_including_scratch(self):
        cases = (
            ([forecast(memory=12, cpu=1, disk=100, scratch=3)["p90"]] * 2,
             snapshot(mem_available_gib=80), "available_memory"),
            ([forecast(memory=1, cpu=7, disk=100, scratch=0)["p90"]] * 2,
             snapshot(), "cpu_idle"),
            ([forecast(memory=1, cpu=1, disk=300, scratch=0)["p90"]] * 2,
             snapshot(), "disk_write"),
        )
        for pending, snap, signal in cases:
            with self.subTest(signal=signal):
                policy = trained()
                self.assertTrue(policy.decide("medium", forecast(), snap, [], 30)["allowed"])
                result = policy.decide("medium", forecast(), snap, pending, 30)
                self.assertEqual(result["signal"], signal)
                self.assertFalse(result["allowed"])
                self.assertEqual(result["headroom"]["pending"]["scratch_gib"], sum(row["scratch_gib"] for row in pending))

    def test_large_class_room_failure_does_not_latch_small_class(self):
        policy = trained()
        self.assertEqual(policy.decide("large", forecast(cpu=16), snapshot(), [], 30)["signal"], "cpu_idle")
        # This fits, but its 0.25 spare core would not recover a latched class.
        self.assertTrue(policy.decide("small", forecast(cpu=15.75), snapshot(), [], 30)["allowed"])

    def test_hard_backstop_always_wins_even_with_unknown_inputs(self):
        for reason in ("slice_high", "available_memory", "memory_pressure", "starting_limit", "fast_reserve"):
            with self.subTest(reason=reason):
                policy = Policy({})
                result = policy.decide("medium", {}, {}, [None], 30, hard_reason=reason)
                self.assertEqual((result["allowed"], result["signal"]), (False, reason))

    def test_unknown_stale_future_or_invalid_inputs_never_admit(self):
        for key in snapshot():
            with self.subTest(missing=key):
                snap = snapshot()
                del snap[key]
                self.assertEqual(trained().decide("medium", forecast(), snap, [], 30)["signal"], "unknown_metrics")
        policy = trained()
        for snap in (snapshot(now=0), snapshot(now=100)):
            self.assertEqual(policy.decide("medium", forecast(), snap, [], 60)["signal"], "stale_metrics")
        self.assertEqual(policy.decide("medium", forecast(), snapshot(resource_error="diskstats"), [], 30)["signal"], "unknown_metrics")
        for unknown in ({}, Forecasts({}).forecast("medium", shape=SHAPE)):
            self.assertEqual(policy.decide("medium", unknown, snapshot(), [], 30)["signal"], "unknown_forecast")
        for pending in ([None], [{}], [{**forecast()["p90"], "memory_gib": None}]):
            self.assertEqual(policy.decide("medium", forecast(), snapshot(), pending, 30)["signal"], "unknown_forecast")
        huge = forecast(memory=1e308)
        self.assertEqual(policy.decide("medium", huge, snapshot(), [huge["p90"]], 30)["signal"], "unknown_forecast")
        self.assertEqual(Policy({}).decide("medium", forecast(), snapshot(), [], 30)["signal"], "disk_capacity_unknown")

    def test_settle_applies_only_after_explicit_shadow_selection(self):
        policy = trained()
        for kind in ("small", "medium", "large", "fast"):
            self.assertTrue(policy.decide(kind, forecast(), snapshot(), [], 30)["allowed"])
        policy.commit_start(30)
        for now in (30, 44.999):
            self.assertEqual(policy.decide("small", forecast(), snapshot(now), [], now)["signal"], "settle")
        self.assertTrue(policy.decide("small", forecast(), snapshot(45), [], 45)["allowed"])
        policy = trained(settle_s=0)
        policy.commit_start(30)
        self.assertEqual(policy.decide("small", forecast(), snapshot(), [], 30)["signal"], "settle")

    def test_device_replacement_immediately_resets_capacity_and_disk_hysteresis(self):
        policy = trained()
        self.assertEqual(policy.decide("medium", forecast(), snapshot(io_full_psi=10), [], 30)["signal"], "io_pressure")
        replacement = snapshot(31, disk_device="259:1", io_full_psi=7)
        result = policy.decide("medium", forecast(), replacement, [], 31)
        self.assertEqual(result["signal"], "disk_capacity_unknown")
        self.assertIsNone(result["capacity_bps"])
        self.assertNotIn("io_pressure", policy.status()["blocked"]["medium"])
        for now in (31, 46, 61):
            policy.observe(snapshot(now, disk_device="259:1", disk_write_bps=2000), now)
        self.assertEqual(policy.status()["capacity_bps"], 2000)
        self.assertTrue(policy.decide("medium", forecast(), snapshot(61, disk_device="259:1", io_full_psi=7), [], 61)["allowed"])

    def test_cache_exhaustion_downshifts_then_adapts_without_retaining_burst_peak(self):
        policy = trained()
        policy.observe(snapshot(45, io_full_psi=30, disk_write_bps=200), 45)
        self.assertEqual(policy.status()["capacity_bps"], 160)
        self.assertEqual(policy.status()["capacity_samples"], 0)
        for now in (60, 75, 90):
            policy.observe(snapshot(now, disk_write_bps=100), now)
        self.assertEqual(policy.status()["capacity_bps"], 100)
        # Upward movement is gradual, while a falling estimate follows promptly.
        for now in (105, 120, 135):
            policy.observe(snapshot(now, disk_write_bps=1000), now)
        self.assertLess(policy.status()["capacity_bps"], 1000)
        self.assertGreater(policy.status()["capacity_bps"], 100)

    def test_learning_needs_actual_low_pressure_throughput_and_is_bounded(self):
        policy = Policy({"disk_window_samples": 3, "disk_window_s": 60, "sample_s": 10})
        for now in (0, 10, 20):
            policy.observe(snapshot(now, disk_write_bps=1000, io_full_psi=10), now)
        self.assertIsNone(policy.status()["capacity_bps"])
        for now in (30, 40, 50):
            policy.observe(snapshot(now, disk_write_bps=0), now)
        self.assertIsNone(policy.status()["capacity_bps"])
        for now in (60, 70, 80, 90):
            policy.observe(snapshot(now, disk_write_bps=1000), now)
        self.assertEqual(policy.status()["capacity_samples"], 3)
        self.assertEqual(policy.status()["capacity_bps"], 1000)
        policy.observe(snapshot(91, disk_write_bps=1), 91)
        self.assertEqual(policy.status()["capacity_samples"], 3)
        policy.observe(snapshot(151, disk_write_bps=0), 151)
        self.assertIsNone(policy.status()["capacity_bps"])
        self.assertEqual(policy.status()["capacity_samples"], 0)

    def test_capacity_expires_between_observations_even_when_host_sample_is_fresh(self):
        policy = trained()
        fresh = snapshot(330, disk_write_bps=0)
        policy.observe(fresh, 330)
        self.assertEqual(policy.status()["capacity_bps"], 1000)
        result = policy.decide("medium", forecast(), fresh, [], 331)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["signal"], "disk_capacity_unknown")
        self.assertIsNone(result["capacity_bps"])
        self.assertEqual(policy.status()["capacity_samples"], 0)

    def test_repeating_low_io_series_learns_ceiling_for_same_sample_decisions(self):
        policy = Policy({})
        rates = (100, 110, 120, 200, 130, 110, 120, 180) * 8
        ordinary = []
        for index, rate in enumerate(rates):
            now = index * 15
            snap = snapshot(now, disk_write_bps=rate * MIB)
            policy.observe(snap, now)
            result = policy.decide("medium", forecast(disk=10 * MIB), snap, [], now)
            if index >= len(rates) - 16 and rate in (110, 120):
                ordinary.append(result)
        self.assertEqual(len(ordinary), 8)
        self.assertTrue(all(result["allowed"] for result in ordinary), ordinary)
        self.assertGreater(policy.status()["capacity_bps"], 180 * MIB)

    def test_flat_unseeded_load_does_not_prove_spare_write_capacity(self):
        policy = Policy({})
        for index in range(10):
            now = index * 15
            snap = snapshot(now, disk_write_bps=100 * MIB)
            policy.observe(snap, now)
            result = policy.decide("medium", forecast(disk=10 * MIB), snap, [], now)
            self.assertFalse(result["allowed"])
            if index >= 2:
                self.assertEqual(result["signal"], "disk_write")
                self.assertEqual(result["capacity_bps"], 100 * MIB)

    def test_exact_device_rating_floors_flat_low_load_and_idle_beyond_learning_window(self):
        policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
        for now in range(0, 901, 15):
            snap = snapshot(now, disk_write_bps=100 * MIB)
            policy.observe(snap, now)
            result = policy.decide("medium", forecast(disk=10 * MIB), snap, [], now)
            self.assertTrue(result["allowed"])
            self.assertEqual(result["capacity_source"], "rating_floor")
            self.assertEqual(result["capacity_bps"], 500 * MIB)
            self.assertEqual(result["capacity_floor_state"], "active")
            self.assertEqual(result["capacity_floor_reason"], "io_full_psi_below_recover")
            self.assertEqual(result["capacity_rating_bps"], 500 * MIB)
            self.assertIsNone(result["capacity_expires_at"])
            self.assertEqual(result["capacity_estimate_bps"], 100 * MIB if now >= 30 else None)
        # Idle samples and between-observation expiry discard the learned
        # estimate without expiring the configured floor.
        for now in (915, 1200):
            snap = snapshot(now, disk_write_bps=0)
            policy.observe(snap, now)
        status = policy.status(1201)
        self.assertIsNone(status["capacity_estimate_bps"])
        self.assertEqual(status["capacity_samples"], 0)
        self.assertEqual(status["capacity_bps"], 500 * MIB)
        self.assertEqual(status["capacity_floor_state"], "active")
        self.assertIsNone(status["capacity_expires_at"])
        result = policy.decide("medium", forecast(disk=10 * MIB), snap, [], 1201)
        self.assertTrue(result["allowed"])
        self.assertEqual(result["capacity_source"], "rating_floor")

    def test_sustained_pressure_past_the_capacity_window_reports_the_pressure_not_unknown_capacity(self):
        # Seen on the server: IO pressure held past disk_window_s, the suspended
        # floor and expired estimate left no ceiling, and admission named that instead of
        # io_pressure, so the route guard took a full server for a sick one.
        policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
        for now in range(0, 451, 15):
            snap = snapshot(now, io_full_psi=12, disk_write_bps=200 * MIB)
            policy.observe(snap, now)
            result = policy.decide("medium", forecast(disk=10 * MIB), snap, [], now)
            self.assertFalse(result["allowed"])
            self.assertEqual((result["signal"], result["blocked"]), ("io_pressure", ["io_pressure"]))
        self.assertIsNone(result["capacity_bps"])
        self.assertEqual(result["capacity_floor_state"], "suspended")
        # Pressure in the recovery band keeps the latch and still names it.
        snap = snapshot(465, io_full_psi=7, disk_write_bps=200 * MIB)
        policy.observe(snap, 465)
        self.assertEqual(policy.decide("medium", forecast(disk=10 * MIB), snap, [], 465)["signal"], "io_pressure")
        # Once pressure clears, the restored floor admits again.
        snap = snapshot(480, disk_write_bps=200 * MIB)
        policy.observe(snap, 480)
        self.assertTrue(policy.decide("medium", forecast(disk=10 * MIB), snap, [], 480)["allowed"])

    def test_class_first_asked_for_in_the_recovery_band_reports_the_pressure_not_unknown_capacity(self):
        # Seen on the server: a short IO spike suspended the rating floor while small
        # jobs ran on warm runners, so small had no io_pressure latch. Its first creates came
        # in the recovery band after the downshift estimate expired and were named
        # disk_capacity_unknown, which the route guard reads as ill health.
        policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
        policy.observe(snapshot(0, disk_write_bps=100 * MIB), 0)
        policy.observe(snapshot(15, io_full_psi=12, disk_write_bps=50 * MIB), 15)
        for now in range(30, 361, 15):
            snap = snapshot(now, io_full_psi=7, disk_write_bps=50 * MIB)
            policy.observe(snap, now)
        result = policy.decide("small", forecast(disk=10 * MIB), snap, [], 360)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["signal"], "io_pressure")
        self.assertIsNone(result["capacity_bps"])
        self.assertEqual(result["capacity_floor_state"], "suspended")
        # Exactly at the recovery threshold is still the band; the floor stays suspended.
        snap = snapshot(375, io_full_psi=5, disk_write_bps=50 * MIB)
        policy.observe(snap, 375)
        self.assertEqual(policy.decide("small", forecast(disk=10 * MIB), snap, [], 375)["signal"], "io_pressure")
        # A suspension that is not from pressure (fresh device, no low-IO sample yet) is unchanged.
        fresh = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
        self.assertEqual(fresh.decide("small", forecast(), snapshot(io_full_psi=7), [], 30)["signal"],
                         "disk_capacity_unknown")
        # Once pressure clears, the restored floor admits the same class.
        snap = snapshot(390, disk_write_bps=50 * MIB)
        policy.observe(snap, 390)
        self.assertTrue(policy.decide("small", forecast(disk=10 * MIB), snap, [], 390)["allowed"])

    def test_learning_above_rating_remains_the_effective_capacity(self):
        policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
        for now in (0, 15, 30):
            snap = snapshot(now, disk_write_bps=1000 * MIB)
            policy.observe(snap, now)
        result = policy.decide("medium", forecast(disk=10 * MIB), snapshot(30, disk_write_bps=100 * MIB), [], 30)
        self.assertTrue(result["allowed"])
        self.assertEqual(result["capacity_bps"], 1000 * MIB)
        self.assertEqual(result["capacity_estimate_bps"], 1000 * MIB)
        self.assertEqual(result["capacity_rating_bps"], 500 * MIB)
        self.assertEqual(result["capacity_source"], "learned")
        self.assertEqual(result["capacity_floor_state"], "active")
        self.assertIsNone(result["capacity_expires_at"])

    def test_pressure_suspends_floor_through_recovery_band_then_fresh_low_io_restores_it(self):
        for pressure, rate, error, expected in ((10, 50, None, 40), (30, 1000, None, 400),
                                                (30, 50, "cpu:no_ticks", 40)):
            with self.subTest(pressure=pressure, rate=rate, error=error):
                policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
                policy.observe(snapshot(0, disk_write_bps=100 * MIB), 0)
                stressed = snapshot(15, disk_write_bps=rate * MIB, io_full_psi=pressure, resource_error=error)
                policy.observe(stressed, 15)
                result = policy.decide("medium", forecast(disk=10 * MIB), stressed, [], 15)
                self.assertEqual(result["signal"], "unknown_metrics" if error else "io_pressure")
                self.assertFalse(result["allowed"])
                self.assertEqual(result["capacity_bps"], expected * MIB)
                self.assertEqual(result["capacity_estimate_bps"], expected * MIB)
                self.assertEqual(result["capacity_source"], "pressure_downshift")
                self.assertEqual(result["capacity_floor_state"], "suspended")
                self.assertEqual(result["capacity_floor_reason"], "io_full_psi_at_or_above_max")
                self.assertEqual(result["capacity_expires_at"], 315)
                for now, recovery_band in ((30, 5), (45, 7)):
                    snap = snapshot(now, disk_write_bps=50 * MIB, io_full_psi=recovery_band)
                    policy.observe(snap, now)
                    result = policy.decide("medium", forecast(disk=10 * MIB), snap, [], now)
                    self.assertEqual(result["signal"], "io_pressure")
                    self.assertEqual(result["capacity_bps"], expected * MIB)
                    self.assertEqual(result["capacity_floor_state"], "suspended")
                    self.assertEqual(result["capacity_floor_reason"], "io_full_psi_at_or_above_max")
                recovered = snapshot(60, disk_write_bps=50 * MIB, io_full_psi=4.999)
                policy.observe(recovered, 60)
                result = policy.decide("medium", forecast(disk=10 * MIB), recovered, [], 60)
                self.assertTrue(result["allowed"])
                self.assertEqual(result["capacity_bps"], 500 * MIB)
                self.assertEqual(result["capacity_estimate_bps"], expected * MIB)
                self.assertEqual(result["capacity_source"], "rating_floor")
                self.assertEqual(result["capacity_floor_state"], "active")
                self.assertEqual(result["capacity_floor_reason"], "io_full_psi_below_recover")
                self.assertIsNone(result["capacity_expires_at"])
                self.assertEqual(policy.status()["capacity_floor_state"], "active")

    def test_pressure_downshift_preserves_raw_learned_estimate_below_floor(self):
        policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
        for now in (0, 15, 30):
            policy.observe(snapshot(now, disk_write_bps=100 * MIB), now)
        self.assertEqual(policy.status()["capacity_estimate_bps"], 100 * MIB)
        self.assertEqual(policy.status()["capacity_bps"], 500 * MIB)
        policy.observe(snapshot(45, disk_write_bps=200 * MIB, io_full_psi=10), 45)
        self.assertEqual(policy.status()["capacity_bps"], 80 * MIB)
        self.assertEqual(policy.status()["capacity_source"], "pressure_downshift")
        self.assertEqual(policy.status()["capacity_floor_state"], "suspended")

    def test_rating_never_transfers_devices_and_returning_identity_starts_fresh(self):
        policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB, "259:1": 900 * MIB}})
        for now, identity, expected in ((0, "259:0", 500 * MIB), (15, "259:1", 900 * MIB),
                                       (30, "259:0:suffix", None), (45, None, None), (60, "259:0", 500 * MIB)):
            snap = snapshot(now, disk_device=identity, disk_write_bps=100 * MIB)
            before = policy.decide("medium", forecast(), snap, [], now)
            self.assertIsNone(before["capacity_bps"])
            if expected is not None:
                self.assertEqual(before["capacity_floor_state"], "suspended")
                self.assertEqual(before["capacity_floor_reason"], "awaiting_fresh_low_io_sample")
            else:
                self.assertNotIn("capacity_floor_state", before)
            policy.observe(snap, now)
            self.assertEqual(policy.status()["capacity_bps"], expected)
            if expected is None:
                result = policy.decide("medium", forecast(), snap, [], now)
                self.assertEqual(result["signal"], "unknown_metrics" if identity is None else "disk_capacity_unknown")
                self.assertNotIn("capacity_rating_bps", policy.status())
        policy.observe(snapshot(75, disk_write_bps=50 * MIB, io_full_psi=10), 75)
        self.assertEqual(policy.status()["capacity_bps"], 40 * MIB)
        policy.observe(snapshot(90, disk_device="259:1", disk_write_bps=50 * MIB, io_full_psi=7), 90)
        self.assertIsNone(policy.status()["capacity_bps"])
        self.assertEqual(policy.status()["capacity_floor_reason"], "awaiting_fresh_low_io_sample")
        policy.observe(snapshot(105, disk_write_bps=0), 105)
        self.assertEqual(policy.status()["capacity_bps"], 500 * MIB)
        self.assertIsNone(policy.status()["capacity_estimate_bps"])

    def test_initial_high_pressure_cannot_establish_capacity_and_recovery_activates_floor(self):
        policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
        for now, pressure in ((0, 30), (15, 7), (30, 5)):
            policy.observe(snapshot(now, disk_write_bps=50 * MIB, io_full_psi=pressure), now)
            self.assertIsNone(policy.status()["capacity_bps"])
            self.assertEqual(policy.status()["capacity_floor_state"], "suspended")
            self.assertEqual(policy.status()["capacity_floor_reason"], "io_full_psi_at_or_above_max")
        policy.observe(snapshot(45, disk_write_bps=0, io_full_psi=4), 45)
        self.assertEqual(policy.status()["capacity_source"], "rating_floor")
        self.assertEqual(policy.status()["capacity_bps"], 500 * MIB)
        self.assertEqual(policy.status()["capacity_floor_state"], "active")

    def test_invalid_stale_and_future_samples_cannot_activate_a_rating_floor(self):
        for snap, now in ((snapshot(0), 46), (snapshot(100), 0),
                          (snapshot(0, resource_error="diskstats"), 0), (snapshot(0, disk_device=None), 0)):
            with self.subTest(snapshot=snap, now=now):
                policy = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
                policy.observe(snap, now)
                self.assertIsNone(policy.status()["capacity_bps"])
                policy.observe(snapshot(60, disk_write_bps=0), 60)
                self.assertEqual(policy.status()["capacity_bps"], 500 * MIB)
                policy.observe(snapshot(75, disk_write_bps=0), 75)
                self.assertEqual(policy.status()["capacity_floor_state"], "active")
                self.assertIsNone(policy.status()["capacity_estimate_bps"])
                self.assertIsNone(policy.status()["capacity_expires_at"])

    def test_only_fresh_valid_new_low_io_sample_can_restore_suspended_floor(self):
        for snap, now in ((snapshot(45), 91), (snapshot(100), 60),
                          (snapshot(45, resource_error="cpu:no_ticks"), 45),
                          (snapshot(45, disk_write_bps=None), 45),
                          (snapshot(45, io_full_psi=float("nan")), 45),
                          (snapshot(30), 30), (snapshot(15), 45)):
            with self.subTest(snapshot=snap, now=now):
                policy = Policy({"sample_s": 0, "disk_capacity_rating_bps_by_device": {"259:0": 500 * MIB}})
                policy.observe(snapshot(0, disk_write_bps=100 * MIB), 0)
                policy.observe(snapshot(30, disk_write_bps=50 * MIB, io_full_psi=10), 30)
                policy.observe(snap, now)
                status = policy.status()
                self.assertEqual(status["capacity_bps"], 40 * MIB)
                self.assertEqual(status["capacity_floor_state"], "suspended")
                self.assertEqual(status["capacity_floor_reason"], "io_full_psi_at_or_above_max")
                fresh = snapshot(120, disk_write_bps=0)
                # A decision reads the current state; recovery requires observe.
                self.assertEqual(policy.decide("medium", forecast(), fresh, [], 120)["capacity_floor_state"], "suspended")
                policy.observe(fresh, 120)
                self.assertEqual(policy.status()["capacity_floor_state"], "active")
                self.assertEqual(policy.status()["capacity_bps"], 500 * MIB)

    # The production key from before diskseq left the identity (ci_classes.live-config.json).
    LEGACY = ("mount=8:1:/@/var/lib/fcd -> 8:1@devices/pci0000:c0/0000:c0:08.2/0000:c3:00.0/ata12/host11/"
              "target11:0:0/11:0:0:0/block/sda/sda1 -> 8:0@devices/pci0000:c0/0000:c0:08.2/0000:c3:00.0/"
              "ata12/host11/target11:0:0/11:0:0:0/block/sda;diskseq=10;device/wwid=naa.5ace42e02545f22d")

    def test_legacy_diskseq_keys_match_the_identity_without_it(self):
        live = self.LEGACY.replace(";diskseq=10", "")
        self.assertEqual(device_identity(self.LEGACY), live)
        self.assertEqual(device_identity(live), live)
        self.assertEqual(device_rating({self.LEGACY: 200_000_000}, live), 200_000_000)
        self.assertEqual(device_rating({"8:0@x;diskseq=7": 5}, "8:0@x"), 5)  # last segment too
        # A different wwid, or a different set of drive identifiers, is another drive.
        for other in (live.replace("naa.5ace42e02545f22d", "naa.5ace42e02545f22e"),
                      live + ";device/serial=X"):
            with self.subTest(other=other):
                self.assertIsNone(device_rating({self.LEGACY: 200_000_000}, other))
        self.assertIsNone(device_rating({self.LEGACY: 200_000_000}, None))
        # A current key wins over a legacy one for the same drive; two legacy keys take the lower.
        self.assertEqual(device_rating({self.LEGACY: 200_000_000, live: 300_000_000}, live), 300_000_000)
        self.assertEqual(device_rating({self.LEGACY: 200_000_000,
                                        self.LEGACY.replace("=10", "=11"): 150_000_000}, live), 150_000_000)

    # The NVMe production key's shape on one boot before 04:14 UTC: the fcd
    # partition was 259:5 under drive 259:3. The middle of the sysfs path and wwid are
    # representative; the shape and every renumbered field are as recorded.
    NVME_PATH = "devices/pci0000:00/0000:00:01.2/0000:02:00.0/nvme/nvme1/nvme1n1"
    NVME_WWID = "eui.14000000000000000000000000c606dc"
    NVME = (f"mount=259:5:/@/var/lib/fcd -> 259:5@{NVME_PATH}/nvme1n1p1 -> "
            f"259:3@{NVME_PATH};diskseq=10;wwid={NVME_WWID};device/serial=A083F716")

    def nvme_live(self, partition="259:4", drive="259:3", path=None, wwid=None, serial="A083F716"):
        """The same drive's identity after a reboot, as live_resources spells it (no diskseq)."""
        path = path or self.NVME_PATH
        return (f"mount={partition}:/@/var/lib/fcd -> {partition}@{path}/nvme1n1p1 -> "
                f"{drive}@{path};wwid={wwid or self.NVME_WWID};device/serial={serial}")

    def test_a_renumbered_nvme_partition_keeps_the_drive_and_its_rating(self):
        ratings = {self.NVME: 200_000_000}
        live = self.nvme_live()
        self.assertEqual(stable_device(live), f"drive;wwid={self.NVME_WWID};device/serial=A083F716")
        self.assertEqual(stable_device(live), stable_device(self.NVME))
        self.assertEqual(stable_device(stable_device(live)), stable_device(live))  # idempotent
        self.assertEqual(device_rating(ratings, live), 200_000_000)
        # Every number renumbered, and the drive moved to another PCIe slot: still that drive.
        moved = self.nvme_live(partition="259:1", drive="259:0",
                               path="devices/pci0000:40/0000:40:03.1/0000:41:00.0/nvme/nvme0/nvme0n1")
        self.assertEqual(device_rating(ratings, moved), 200_000_000)
        # The stable form copied from status is itself a valid key.
        self.assertEqual(device_rating({stable_device(live): 180_000_000}, moved), 180_000_000)
        # Two keys naming the drive take the lower; an exact key wins outright.
        self.assertEqual(device_rating({self.NVME: 200_000_000, moved: 150_000_000}, live), 150_000_000)
        self.assertEqual(device_rating({self.NVME: 200_000_000, live: 250_000_000}, live), 250_000_000)

    def test_a_different_nvme_drive_on_the_same_numbers_and_path_is_unrated(self):
        ratings = {self.NVME: 200_000_000}
        for other in (self.nvme_live(partition="259:5", serial="B0000001"),
                      self.nvme_live(partition="259:5", wwid="eui.ffffffffffffffffffffffffffffffff"),
                      self.NVME.replace(";device/serial=A083F716", ""),
                      self.NVME.replace(f";wwid={self.NVME_WWID}", "")):
            with self.subTest(other=other):
                self.assertIsNone(device_rating(ratings, other))
                policy = Policy({"disk_capacity_rating_bps_by_device": ratings})
                policy.observe(snapshot(0, disk_device=other), 0)
                result = policy.decide("medium", forecast(), snapshot(0, disk_device=other), [], 0)
                self.assertEqual(result["signal"], "disk_capacity_unknown")
                self.assertNotIn("capacity_rating_bps", result)

    def test_an_identity_without_wwid_or_serial_matches_only_its_exact_key(self):
        bare = "mount=259:5:/@/var/lib/fcd -> 259:5@devices/virtual/block/vdb/vdb1 -> 259:3@devices/virtual/block/vdb"
        self.assertEqual(stable_device(bare), bare)
        self.assertEqual(device_rating({bare: 5}, bare), 5)
        for other in (bare.replace("259:5", "259:4"), bare.replace("259:3", "259:0"),
                      bare.replace("virtual", "pci0000:00"), bare + ";wwid=eui.1",
                      bare.replace("block/vdb/vdb1", "block/vdb/vdb2")):
            with self.subTest(other=other):
                self.assertIsNone(device_rating({bare: 5}, other))
                self.assertIsNone(device_rating({other: 5}, bare))
        # Identifiers on a partition or mount element never stand in for the drive's own.
        partition_only = bare.replace("vdb/vdb1", "vdb/vdb1;wwid=eui.1")
        self.assertEqual(stable_device(partition_only), partition_only)
        self.assertIsNone(device_rating({partition_only: 5}, partition_only.replace("259:5", "259:4")))
        # Contradictory duplicate identifiers name no drive.
        self.assertEqual(stable_device("8:0@x;wwid=a;wwid=b"), "8:0@x;wwid=a;wwid=b")
        self.assertIsNone(device_rating({"8:0@x;wwid=a;wwid=b": 5}, "8:1@y;wwid=a;wwid=b"))

    def test_a_policy_rates_and_keeps_a_drive_across_a_diskseq_renumbering(self):
        live = self.LEGACY.replace(";diskseq=10", "")
        policy = Policy({"disk_capacity_rating_bps_by_device": {self.LEGACY: 500 * MIB}})
        # A replayed sample recorded with the old diskseq, then the live one after a reboot.
        for now, device in ((0, self.LEGACY.replace("=10", "=11")), (15, live), (30, live)):
            policy.observe(snapshot(now, disk_device=device, disk_write_bps=100 * MIB), now)
        result = policy.decide("medium", forecast(disk=10 * MIB), snapshot(30, disk_device=live), [], 30)
        self.assertTrue(result["allowed"])
        self.assertEqual((result["device"], result["device_chain"], result["capacity_rating_bps"],
                          result["capacity_source"]),
                         ("drive;device/wwid=naa.5ace42e02545f22d", live, 500 * MIB, "rating_floor"))
        self.assertEqual(policy.status()["capacity_samples"], 3)  # no device change reset learning
        unrated = Policy({"disk_capacity_rating_bps_by_device": {
            self.LEGACY.replace("naa.5ace42e02545f22d", "naa.0000000000000000"): 500 * MIB}})
        unrated.observe(snapshot(0, disk_device=live), 0)
        self.assertEqual(unrated.decide("medium", forecast(), snapshot(0, disk_device=live), [], 0)["signal"],
                         "disk_capacity_unknown")

    def test_a_policy_keeps_an_nvme_drive_across_a_reboot_that_renumbers_its_partition(self):
        policy = Policy({"disk_capacity_rating_bps_by_device": {self.NVME: 200_000_000}})
        before, after = self.NVME.replace(";diskseq=10", ""), self.nvme_live()
        # Replayed samples from before the reboot, then the live ones after it.
        for now, device in ((0, self.NVME), (15, before), (30, after), (45, after)):
            policy.observe(snapshot(now, disk_device=device, disk_write_bps=20 * MIB), now)
        result = policy.decide("medium", forecast(disk=10 * MIB), snapshot(45, disk_device=after), [], 45)
        self.assertTrue(result["allowed"])
        self.assertEqual((result["signal"], result["capacity_source"], result["capacity_rating_bps"]),
                         ("headroom", "rating_floor", 200_000_000))
        status = policy.status()
        self.assertEqual(status["device"], f"drive;wwid={self.NVME_WWID};device/serial=A083F716")
        self.assertEqual(status["device_chain"], after)  # the human-readable chain for debugging
        self.assertEqual(status["capacity_samples"], 4)  # one drive: the reboot reset nothing
        # A different drive is a device change: learning and the floor reset.
        policy.observe(snapshot(60, disk_device=self.nvme_live(serial="B0000001")), 60)
        self.assertEqual(policy.status()["capacity_samples"], 1)  # only the new drive's own sample
        self.assertNotIn("capacity_rating_bps", policy.status())

    def test_unrated_unmatched_and_unknown_device_outputs_remain_byte_identical(self):
        for identity in ("259:0", "259:0:suffix", None, ""):
            with self.subTest(identity=identity):
                policies = [Policy(settings) for settings in (
                    {}, {"disk_capacity_rating_bps_by_device": {}},
                    {"disk_capacity_rating_bps_by_device": {"other-device": 500 * MIB}},
                )]
                trajectory = ((0, 1000, 0, None), (15, 1000, 0, None), (30, 1000, 0, None),
                              (45, 200, 10, "cpu:no_ticks"), (60, 100, 7, None),
                              (75, 100, 4, None), (90, 100, 0, None), (105, 100, 0, None),
                              (405, 0, 0, None), (406, 0, 0, None), (450, 1000, 0, None))
                for now, rate, pressure, error in trajectory:
                    snap = snapshot(now, disk_device=identity, disk_write_bps=rate,
                                    io_full_psi=pressure, resource_error=error)
                    decisions, statuses = [], []
                    for policy in policies:
                        policy.observe(snap, now)
                        decisions.append(policy.decide("medium", forecast(), snap, [], now))
                        statuses.append(policy.status(now))
                    for outputs in (decisions, statuses):
                        baseline = json.dumps(outputs[0])
                        self.assertTrue(all(json.dumps(output) == baseline for output in outputs[1:]))
                        for output in outputs:
                            self.assertIsNone(output["capacity_seed_at"])
                            self.assertFalse(output["capacity_seed_used"])
                            for key in ("capacity_floor_state", "capacity_floor_reason", "capacity_rating_bps",
                                        "capacity_estimate_bps"):
                                self.assertNotIn(key, output)

    def test_known_zero_capacity_refuses_disk_writes_and_is_not_unknown(self):
        policy = trained()
        stressed = snapshot(45, disk_write_bps=0, io_full_psi=30)
        policy.observe(stressed, 45)
        fresh = snapshot(60, disk_write_bps=0)
        policy.observe(fresh, 60)
        result = policy.decide("medium", forecast(), fresh, [], 60)
        self.assertEqual(result["capacity_bps"], 0)
        self.assertEqual(result["signal"], "disk_write")
        self.assertEqual(result["headroom"]["disk_write_bps"], -100)
        self.assertEqual(result["capacity_source"], "pressure_downshift")
        rated_zero = Policy({"disk_capacity_rating_bps_by_device": {"259:0": 0}})
        rated_zero.observe(snapshot(0, disk_write_bps=0), 0)
        result = rated_zero.decide("medium", forecast(disk=0), snapshot(0, disk_write_bps=0), [], 0)
        self.assertEqual(result["signal"], "disk_write")
        self.assertEqual(result["headroom"]["disk_write_bps"], 0)
        self.assertEqual(result["capacity_source"], "rating_floor")
        self.assertEqual(result["capacity_floor_state"], "active")
        self.assertEqual(result["capacity_rating_bps"], 0)
        rated_zero.observe(snapshot(15, disk_write_bps=0, io_full_psi=10), 15)
        self.assertEqual(rated_zero.status()["capacity_bps"], 0)
        self.assertEqual(rated_zero.status()["capacity_floor_state"], "suspended")
        for now in (30, 345):
            fresh = snapshot(now, disk_write_bps=0)
            rated_zero.observe(fresh, now)
            result = rated_zero.decide("medium", forecast(disk=0), fresh, [], now)
            self.assertEqual(result["capacity_bps"], 0)
            self.assertEqual(result["signal"], "disk_write")
            self.assertEqual(result["capacity_source"], "rating_floor")
            self.assertEqual(result["capacity_floor_state"], "active")


class RemainingGrowthTests(unittest.TestCase):
    P90 = {"memory_gib": 9.5, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2}

    def test_memory_is_p90_less_rss_and_rates_stop_at_ramp(self):
        for rss, ramped, expected in (
            (3 * GIB, False, {**self.P90, "memory_gib": 6.5}),
            (3 * GIB, True, {"memory_gib": 6.5, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}),
            (None, False, self.P90),
            (None, True, {"memory_gib": 9.5, "cpu_cores": 0, "disk_write_bps": 0, "scratch_gib": 0}),
            (12 * GIB, False, {**self.P90, "memory_gib": 0}),
            (12 * GIB, True, None),
            (int(9.5 * GIB), True, None),
            # Unusable readings charge the full p90, never less.
            (-GIB, False, self.P90), (float("nan"), False, self.P90), (True, False, self.P90), ("3", False, self.P90),
        ):
            with self.subTest(rss=rss, ramped=ramped):
                self.assertEqual(pending_demand(self.P90, rss, ramped), expected)
        self.assertEqual(self.P90["memory_gib"], 9.5)  # the reservation itself is not changed

    def test_unknown_demand_stays_unknown_after_ramp(self):
        unknown = dict.fromkeys(self.P90)
        for demand in (unknown, None, {**self.P90, "memory_gib": None}):
            for ramped in (False, True):
                with self.subTest(demand=demand, ramped=ramped):
                    self.assertIs(pending_demand(demand, 3 * GIB, ramped), demand)
        result = trained().decide("medium", forecast(), snapshot(), [pending_demand(unknown, None, True)], 30)
        self.assertEqual(result["signal"], "unknown_forecast")

    def test_memory_and_slice_headroom_subtract_the_same_remaining_growth_sum(self):
        pending = [pending_demand(self.P90, 3 * GIB, True), pending_demand(self.P90, 8 * GIB, False)]
        result = trained().decide("medium", forecast(), snapshot(), pending, 30)
        headroom = result["headroom"]
        # Candidate 8 + 2 scratch; pending 6.5 (ramped) + 1.5 and 2 scratch (not ramped).
        self.assertEqual(headroom["pending"], {"memory_gib": 8.0, "cpu_cores": 2, "disk_write_bps": 100, "scratch_gib": 2})
        self.assertEqual(headroom["memory_gib"], 150 - 48 - 10 - 10)
        self.assertEqual(headroom["slice_high_gib"], 240 - 20 - 60)
        self.assertEqual(headroom["slice_raw_high_gib"], 240 - 20 - 70)
        self.assertEqual(headroom["slice_max_gib"], 280 - 20 - 70)
        self.assertEqual(headroom["cpu_cores"], 16 - 2 - 2)
        self.assertEqual(result["pending_basis"], PENDING_BASIS)


class ExpectedGrowthTests(unittest.TestCase):
    JOB = ("CI", "tests")

    def forecasts(self, peaks=(6, 8, 10, 12, 14)):
        forecasts = Forecasts({"min_samples": 5})
        for peak in peaks:
            forecasts.note(timeline(memory=peak))
        return forecasts

    def test_medium_cohort_at_rss_9_is_charged_its_expected_remaining_growth_not_p90_less_rss(self):
        forecasts = self.forecasts()
        p90 = forecasts.forecast("medium", self.JOB, SHAPE)["p90"]
        self.assertAlmostEqual(p90["memory_gib"], 13.2)
        expected = forecasts.expected_remaining("medium", self.JOB, SHAPE, 9.0)
        self.assertAlmostEqual(expected, (10 - 9 + 12 - 9 + 14 - 9) / 3)  # 3.0
        charge = pending_demand(p90, 9 * GIB, True, expected)
        self.assertAlmostEqual(charge["memory_gib"], 3.0)
        # Negative case: not the remaining_growth charge, p90 - rss = 13.2 - 9 = 4.2.
        self.assertNotAlmostEqual(charge["memory_gib"], 13.2 - 9)
        self.assertAlmostEqual(pending_demand(p90, 9 * GIB, True)["memory_gib"], 13.2 - 9)
        self.assertAlmostEqual(p90["memory_gib"], 13.2)  # the reservation itself is not changed
        # Before ramp, CPU, disk and scratch are still charged in full.
        early = pending_demand(p90, 9 * GIB, False, expected)
        self.assertEqual({key: early[key] for key in ("cpu_cores", "disk_write_bps", "scratch_gib")},
                         {key: p90[key] for key in ("cpu_cores", "disk_write_bps", "scratch_gib")})

    def test_rss_above_every_sample_is_charged_a_positive_allowance_never_zero(self):
        forecasts = self.forecasts()
        # p50 10 - p10 6.8 = 3.2 for the spread cohort; at or above the top peak alike.
        for rss in (14.0, 20.0, 1000.0):
            with self.subTest(rss=rss):
                self.assertAlmostEqual(forecasts.expected_remaining("medium", self.JOB, SHAPE, rss), 3.2)
        # A cohort without spread is still charged the 0.5 GiB floor.
        flat = self.forecasts(peaks=(8, 8, 8, 8, 8))
        self.assertEqual(flat.expected_remaining("medium", self.JOB, SHAPE, 9.0), 0.5)
        self.assertEqual(expected_remaining_gib([8.0], 8.0), 0.5)
        charge = pending_demand(forecasts.forecast("medium", self.JOB, SHAPE)["p90"], 20 * GIB, True, 0.5)
        self.assertEqual(charge["memory_gib"], 0.5)

    def test_unknown_rss_is_charged_the_cohort_mean(self):
        forecasts = self.forecasts()
        for rss in (None, 0, -1.0, float("nan"), True, "9"):
            with self.subTest(rss=rss):
                self.assertAlmostEqual(forecasts.expected_remaining("medium", self.JOB, SHAPE, rss), 10.0)

    def test_cohort_below_min_samples_at_every_fallback_stays_unknown(self):
        forecasts = self.forecasts(peaks=(6, 8, 10, 12))
        self.assertIsNone(forecasts.expected_remaining("medium", self.JOB, SHAPE, 9.0))
        self.assertIsNone(forecasts.expected_remaining("medium", self.JOB, None, 9.0))
        self.assertIsNone(expected_remaining_gib([], 9.0))
        demand = forecasts.forecast("medium", self.JOB, SHAPE)["p90"]
        self.assertIs(pending_demand(demand, 9 * GIB, True, None), demand)
        result = trained().decide("medium", forecast(), snapshot(), [demand], 30)
        self.assertEqual(result["signal"], "unknown_forecast")

    def test_cohort_follows_forecast_fallbacks(self):
        forecasts = Forecasts({"min_samples": 5})
        for peak in (6, 8, 10, 12, 14):
            forecasts.note(timeline(memory=peak, job_name="other"))
        # Job history too short: the class cohort, as forecast() uses.
        self.assertEqual(forecasts.forecast("medium", self.JOB, SHAPE)["source"], "class")
        self.assertAlmostEqual(forecasts.expected_remaining("medium", self.JOB, SHAPE, 9.0), 3.0)
        # A new shape uses the old shape's history, memory capped at the new shape's size.
        new_shape = {"vcpus": 6, "memory_gib": 12}
        self.assertEqual(forecasts.forecast("medium", self.JOB, new_shape)["source"], "class_other_shape")
        self.assertEqual(forecasts.memory_cohort("medium", self.JOB, new_shape), [6, 8, 10, 12, 12])

    def test_candidate_keeps_its_p90_and_only_pending_uses_the_expected_value(self):
        forecasts = self.forecasts()
        candidate = forecasts.forecast("medium", self.JOB, SHAPE)
        expected = forecasts.expected_remaining("medium", self.JOB, SHAPE, 9.0)
        pending = [pending_demand(candidate["p90"], 9 * GIB, True, expected)]
        result = trained().decide("medium", candidate, snapshot(), pending, 30)
        headroom = result["headroom"]
        self.assertEqual(headroom["candidate"], candidate["p90"])
        self.assertAlmostEqual(headroom["pending"]["memory_gib"], 3.0)
        # 150 available - 48 reserve - (13.2 p90 + 2 scratch p90 for the candidate) - 3.0 pending.
        self.assertAlmostEqual(headroom["memory_gib"], 150 - 48 - 13.2 - 2 - 3.0)
        self.assertAlmostEqual(headroom["slice_high_gib"], 240 - 60 - 13.2 - 2 - 3.0)
        self.assertEqual(result["pending_basis"], "fleet_growth")


class FleetGrowthTests(unittest.TestCase):
    """fleet_growth_gib: the fleet's expected growth over the horizon, net of VMs finishing."""

    LONG = [1200.0] * 20  # a cohort whose runs take 20 minutes

    def vm(self, expected=3.0, elapsed=0.0, durations=LONG, rss=2.0):
        return {"expected_gib": expected, "elapsed_s": elapsed, "durations": durations, "rss_gib": rss}

    def test_a_burst_of_fresh_vms_is_charged_its_whole_expected_growth(self):
        # 30 VMs that all just started: none finishes within the horizon and each reaches its
        # expected growth by a quarter of its 1200 s median run, so nothing is discounted.
        fleet = [self.vm(expected=3.0, elapsed=0.0) for _ in range(30)]
        self.assertAlmostEqual(fleet_growth_gib(fleet), 90.0)

    def test_vms_not_started_or_without_run_lengths_are_charged_in_full(self):
        fleet = [self.vm(elapsed=None), self.vm(durations=None), self.vm(durations=[])]
        self.assertAlmostEqual(fleet_growth_gib(fleet), 9.0)

    def test_vms_expected_to_finish_hand_back_their_memory(self):
        # Ten VMs near the end of 300 s runs, each with 4 GiB and 1 GiB still expected, release
        # 4 GiB each within the horizon; ten fresh VMs of 1200 s runs grow 3 GiB each.
        ending = [self.vm(expected=1.0, elapsed=280.0, durations=[300.0] * 20, rss=4.0) for _ in range(10)]
        fresh = [self.vm(expected=3.0, elapsed=0.0) for _ in range(10)]
        charged = fleet_growth_gib(ending + fresh)
        # The ending VMs' growth counts until they finish (20 s), with the fresh VMs' growth so far.
        self.assertAlmostEqual(charged, 10 * 1.0 + 10 * 3.0 * 15 / 300)
        self.assertLess(charged, 10 * 1.0 + 10 * 3.0)
        # Later the fresh VMs' whole growth less the released memory: 30 - 40 < 0, never negative.
        self.assertGreaterEqual(fleet_growth_gib(ending), 0.0)

    def test_unknown_rss_is_never_released(self):
        ending = [self.vm(expected=1.0, elapsed=280.0, durations=[300.0] * 20, rss=None) for _ in range(10)]
        fresh = [self.vm(expected=3.0, elapsed=0.0) for _ in range(10)]
        self.assertAlmostEqual(fleet_growth_gib(ending + fresh), 10 * 1.0 + 10 * 3.0)

    def test_a_vm_past_every_observed_run_is_never_released(self):
        overrun = self.vm(expected=0.5, elapsed=5000.0, rss=8.0)
        self.assertAlmostEqual(fleet_growth_gib([overrun]), 0.5)

    def test_growth_slower_than_the_horizon_is_charged_for_the_horizon(self):
        # A 4000 s median run reaches its growth at 1000 s; by the 600 s horizon it has 60%.
        slow = self.vm(expected=10.0, elapsed=0.0, durations=[4000.0] * 20)
        self.assertAlmostEqual(fleet_growth_gib([slow]), 6.0)
        self.assertAlmostEqual(fleet_growth_gib([slow], {"growth_horizon_s": 1200.0}), 10.0)

    def test_forecasts_keep_cohort_run_lengths(self):
        forecasts = Forecasts({"min_samples": 2})
        for done in (400, 200, 300):
            forecasts.note(timeline(t={"queued": 0, "first_step": 100, "done": done}))
        self.assertEqual(forecasts.cohort_durations("medium", ("CI", "tests"), SHAPE), [100.0, 200.0, 300.0])
        self.assertIsNone(forecasts.cohort_durations("large", None, SHAPE))
        self.assertIsNone(forecasts.cohort_durations("medium", None, None))
        # Run lengths never enter a forecast's percentiles.
        self.assertEqual(set(forecasts.forecast("medium", None, SHAPE)["p90"]), set(DEFAULTS and
                         ("memory_gib", "cpu_cores", "disk_write_bps", "scratch_gib")))

    def test_settings_are_validated(self):
        with self.assertRaises(ValueError):
            validate_settings({"growth_step_s": 0})
        with self.assertRaises(ValueError):
            validate_settings({"release_quantile": 101})
        with self.assertRaises(ValueError):
            validate_settings({"growth_fraction": -1})
        with self.assertRaises(ValueError):
            validate_settings({"growth_floor": 1.5})


class SettingsTests(unittest.TestCase):
    def test_slice_high_basis_defaults_to_raw_and_accepts_only_named_bases(self):
        self.assertEqual(DEFAULTS["slice_high_basis"], "raw")
        for basis in ("raw", "working_set"):
            self.assertEqual(validate_settings({"slice_high_basis": basis})["slice_high_basis"], basis)
        for basis in (None, True, False, 0, 1.5, [], {}, "", "working-set", "RAW", "other"):
            with self.subTest(basis=basis):
                with self.assertRaisesRegex(ValueError, "slice_high_basis"):
                    validate_settings({"slice_high_basis": basis})

    def test_round_cap_is_a_positive_integer_with_default_four(self):
        self.assertEqual(DEFAULTS["max_creates_per_round"], 4)
        for maximum in (1, 2, 8):
            self.assertEqual(validate_settings({"max_creates_per_round": maximum})["max_creates_per_round"], maximum)
        for maximum in (0, -1, 1.5, True, None, "4", float("nan"), float("inf")):
            with self.subTest(maximum=maximum):
                with self.assertRaisesRegex(ValueError, "max_creates_per_round"):
                    validate_settings({"max_creates_per_round": maximum})

    def test_ratings_validate_exact_identity_finite_nonnegative_values_and_copy_map(self):
        for ratings in (None, [], "device", {"": 1}, {1: 1}, {"device": -1}, {"device": True},
                        {"device": None}, {"device": float("nan")}, {"device": float("inf")}):
            with self.subTest(ratings=ratings):
                with self.assertRaisesRegex(ValueError, "disk_capacity_rating_bps_by_device"):
                    validate_settings({"disk_capacity_rating_bps_by_device": ratings})
        ratings = {"259:0": 0}
        cfg = validate_settings({"disk_capacity_rating_bps_by_device": ratings})
        cfg["disk_capacity_rating_bps_by_device"]["259:0"] = 100
        self.assertEqual(ratings, {"259:0": 0})
        self.assertEqual(DEFAULTS["disk_capacity_rating_bps_by_device"], {})

    def test_defaults_merge_and_invalid_settings_fail_with_key(self):
        self.assertEqual(validate_settings({}), DEFAULTS)
        self.assertEqual(validate_settings({"ramp_s": 0})["ramp_s"], 0)
        for key, value in (("stale_s", -1), ("reserve_gib", float("inf")),
                           ("sample_s", True), ("window", 0), ("history_jobs", 1.5),
                           ("disk_margin", 1), ("disk_downshift_factor", 0),
                           ("disk_recovery_alpha", 2), ("disk_capacity_quantile", 101),
                           ("memory_psi_recover", 20), ("cpu_psi_recover", 50),
                           ("io_full_recover", 10), ("disk_recover_margin", 0.8)):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    validate_settings({key: value})


class CpuReserveTests(unittest.TestCase):
    """cpu_reserve_cores: idle host threads the cpu_cores room keeps back, as reserve_gib does for memory."""

    SNAPSHOTS = (snapshot(), snapshot(cpu_idle_cores=40.0), snapshot(cpu_idle_cores=3.0), snapshot(cpu_psi=60.0))

    def test_reserve_lowers_cpu_room_by_exactly_n_for_the_same_snapshot_and_demand(self):
        pending = [forecast(cpu=3)["p90"]]
        for snap in self.SNAPSHOTS:
            with self.subTest(idle=snap["cpu_idle_cores"]):
                absent = trained().decide("medium", forecast(), snap, pending, 30)["headroom"]
                reserved = trained(cpu_reserve_cores=24).decide("medium", forecast(), snap, pending, 30)["headroom"]
                self.assertEqual(absent["cpu_cores"] - reserved["cpu_cores"], 24)
                # Only the CPU room moves.
                self.assertEqual({**absent, "cpu_cores": None}, {**reserved, "cpu_cores": None})

    def test_absent_or_zero_reserve_decides_exactly_as_before(self):
        self.assertEqual(DEFAULTS["cpu_reserve_cores"], 0)
        for snap in self.SNAPSHOTS:
            with self.subTest(idle=snap["cpu_idle_cores"], psi=snap["cpu_psi"]):
                absent = trained().decide("medium", forecast(), snap, [], 30)
                self.assertEqual(absent, trained(cpu_reserve_cores=0).decide("medium", forecast(), snap, [], 30))
                self.assertEqual(absent["headroom"]["cpu_cores"], snap["cpu_idle_cores"] - 2)

    def test_reserve_above_idle_threads_refuses_on_cpu_idle(self):
        result = trained(cpu_reserve_cores=24).decide("medium", forecast(), snapshot(cpu_idle_cores=20.0), [], 30)
        self.assertEqual(result["headroom"]["cpu_cores"], -6)
        self.assertEqual((result["allowed"], result["signal"], result["blocked"]), (False, "cpu_idle", ["cpu_idle"]))
        # The same snapshot admits without the reserve.
        self.assertTrue(trained().decide("medium", forecast(), snapshot(cpu_idle_cores=20.0), [], 30)["allowed"])

    def test_reserve_never_turns_an_unknown_room_into_a_number(self):
        policy = trained(cpu_reserve_cores=24)
        missing = snapshot()
        del missing["cpu_idle_cores"]
        result = policy.decide("medium", forecast(), missing, [], 30)
        self.assertIsNone(result["headroom"]["cpu_cores"])
        self.assertEqual(result["signal"], "unknown_metrics")
        # No known demand (total is None): the room stays None.
        unknown = policy.decide("medium", {"p90": {"memory_gib": 8}}, snapshot(), [], 30)
        self.assertIsNone(unknown["headroom"]["cpu_cores"])
        self.assertEqual(unknown["signal"], "unknown_forecast")

    def test_invalid_reserve_is_rejected(self):
        self.assertEqual(validate_settings({"cpu_reserve_cores": 24})["cpu_reserve_cores"], 24)
        for value in (-1, float("nan"), float("inf"), "24", None, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "cpu_reserve_cores"):
                    validate_settings({"cpu_reserve_cores": value})


class MaxActiveVcpusTests(unittest.TestCase):
    """max_active_vcpus: instantaneous ceiling on allocated local pipeline VM vCPUs."""

    SNAPSHOTS = (snapshot(), snapshot(cpu_idle_cores=40.0), snapshot(cpu_idle_cores=3.0), snapshot(cpu_psi=60.0))

    def test_absent_or_zero_cap_matches_default_byte_for_byte(self):
        self.assertEqual(DEFAULTS["max_active_vcpus"], 0)
        self.assertEqual(DEFAULTS["vcpu_recover_margin"], 0.0)
        for snap in self.SNAPSHOTS:
            with self.subTest(idle=snap["cpu_idle_cores"], psi=snap["cpu_psi"]):
                absent = trained().decide("medium", forecast(), snap, [], 30)
                zero = trained(max_active_vcpus=0).decide("medium", forecast(), snap, [], 30)
                with_args = trained(max_active_vcpus=0).decide(
                    "medium", forecast(), snap, [], 30, active_vcpus=240, candidate_vcpus=6
                )
                self.assertEqual(absent, zero)
                self.assertEqual(absent, with_args)
                self.assertNotIn("active_vcpus", absent["headroom"])
                self.assertNotIn("candidate_vcpus", absent["headroom"])

    def test_cap_boundary_admits_at_zero_room_and_refuses_above_cap(self):
        policy = trained(max_active_vcpus=176)
        snap = snapshot(cpu_idle_cores=100.0)
        at_cap = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=170, candidate_vcpus=6)
        self.assertEqual((at_cap["allowed"], at_cap["signal"], at_cap["blocked"]), (True, "headroom", []))
        self.assertEqual(at_cap["headroom"]["active_vcpus"], 0)
        self.assertEqual(at_cap["headroom"]["candidate_vcpus"], 6)

        over_cap = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=172, candidate_vcpus=6)
        self.assertEqual((over_cap["allowed"], over_cap["signal"], over_cap["blocked"]),
                         (False, "cpu_vcpu_cap", ["cpu_vcpu_cap"]))
        self.assertEqual(over_cap["headroom"]["active_vcpus"], -2)
        self.assertEqual(over_cap["headroom"]["candidate_vcpus"], 6)

        # With default vcpu_recover_margin=0.0, dropping back to room=0 recovers immediately.
        recovered = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=170, candidate_vcpus=6)
        self.assertEqual((recovered["allowed"], recovered["signal"], recovered["blocked"]), (True, "headroom", []))

    def test_hysteresis_with_vcpu_recover_margin_and_per_class_latches(self):
        policy = trained(max_active_vcpus=176, vcpu_recover_margin=6.0)
        snap = snapshot(cpu_idle_cores=100.0)

        # Before latching, room=0 admits.
        self.assertTrue(policy.decide("medium", forecast(), snap, [], 30, active_vcpus=170, candidate_vcpus=6)["allowed"])
        # Crossing the cap latches medium.
        refused = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=172, candidate_vcpus=6)
        self.assertEqual((refused["allowed"], refused["signal"]), (False, "cpu_vcpu_cap"))
        # Inside the recovery band (0 <= room < 6), medium stays refused.
        for active in (170, 166):
            with self.subTest(active=active):
                held = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=active, candidate_vcpus=6)
                self.assertEqual((held["allowed"], held["signal"], held["blocked"]),
                                 (False, "cpu_vcpu_cap", ["cpu_vcpu_cap"]))
        # Small has its own latch and is not poisoned by medium's latch.
        small = policy.decide("small", forecast(), snap, [], 30, active_vcpus=166, candidate_vcpus=2)
        self.assertEqual((small["allowed"], small["signal"]), (True, "headroom"))
        # Once medium's room reaches vcpu_recover_margin (6), medium recovers.
        recovered = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=164, candidate_vcpus=6)
        self.assertEqual((recovered["allowed"], recovered["signal"], recovered["blocked"]), (True, "headroom", []))

    def test_missing_or_invalid_vcpu_inputs_fail_closed(self):
        policy = trained(max_active_vcpus=176)
        snap = snapshot(cpu_idle_cores=100.0)
        for bad_active in (None, -1, float("nan"), float("inf"), "100", True):
            with self.subTest(active_vcpus=bad_active):
                res = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=bad_active, candidate_vcpus=6)
                self.assertEqual((res["allowed"], res["signal"]), (False, "unknown_metrics"))
                self.assertIn("active_vcpus", res["missing"])
                self.assertIsNone(res["headroom"]["active_vcpus"])
        for bad_candidate in (None, 0, -2, float("nan"), float("inf"), "6", True):
            with self.subTest(candidate_vcpus=bad_candidate):
                res = policy.decide("medium", forecast(), snap, [], 30, active_vcpus=100, candidate_vcpus=bad_candidate)
                self.assertEqual((res["allowed"], res["signal"]), (False, "unknown_forecast"))
                self.assertIsNone(res["headroom"]["active_vcpus"])
                self.assertIsNone(res["headroom"]["candidate_vcpus"])

    def test_invalid_cap_and_recover_margin_settings_rejected(self):
        self.assertEqual(validate_settings({"max_active_vcpus": 176, "vcpu_recover_margin": 6})["max_active_vcpus"], 176)
        for key in ("max_active_vcpus", "vcpu_recover_margin"):
            for value in (-1, float("nan"), float("inf"), "176", None, True):
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(ValueError, key):
                        validate_settings({key: value})


if __name__ == "__main__":
    unittest.main()
