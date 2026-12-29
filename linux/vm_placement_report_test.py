#!/usr/bin/env python3
"""vm_placement_report.py on made-up jobs: it finds a known difference, and none where there is none."""

import json
from pathlib import Path
import random
import tempfile
import unittest

import vm_placement_report as report


def rows(count=1200, cpu=1.0, elapsed=1.0, share=0.5, seed=1, node_fails=0.0, node_times_out=0.0, restore_cpu=None):
    """Jobs of very different sizes at different loads, each with a random setting. A node job uses `cpu` times the CPU
    seconds it would have used, and takes `elapsed` times as long. Heavier load makes every job cost more, and the
    share is higher then, so a comparison that ignored load would be wrong."""
    rng, out = random.Random(seed), []
    for i in range(count):
        name, base_cpu = rng.choice((("lint", 40), ("unit", 400), ("e2e", 3000)))
        busy = rng.choice((60, 120, 170))
        drawn = share if share in (0, 1) or busy < 150 else 0.8
        node = rng.random() < drawn
        cold = i % 2 == 0
        factor = (cpu if cold or restore_cpu is None else restore_cpu) if node else 1.0
        size = base_cpu * (1 + busy / 200) * rng.lognormvariate(0, 0.15)
        took = size / 3 * (elapsed if node else 1.0)
        conclusion = "success"
        if node and rng.random() < node_fails:
            conclusion = "failure"
        elif node and rng.random() < node_times_out:
            conclusion, took = "cancelled", base_cpu * 5  # GitHub's word for a job over its timeout-minutes
        out.append({
            "v": 1, "job_id": i, "workflow": "CI", "job_name": name, "class": "small", "conclusion": conclusion,
            "shape": {"vcpus": 2, "memory_gib": 8}, "boot": "cold" if cold else "restore", "host_busy_threads": busy,
            "t": {"first_step": 1000.0 + i, "done": 1000.0 + i + took}, "vm_end": {"reason": "job_completed", "runner": None},
            "resources": {"cpu_seconds": size * factor},
            "placement": {"policy": "node" if node else "none", "node": 1 if node else None, "share": drawn,
                          "memory_by_node": {"0": 10 if cold else 80, "1": 90 if cold else 20}},
        })
    return out


class ReportTest(unittest.TestCase):
    def run_report(self, data, **options):
        lines = []
        result = report.report(data, resamples=300, out=lines.append, **options)
        self.text = "\n".join(lines)
        return result

    def verdict(self):
        return self.text.rsplit("Rule decided before the test: ", 1)[1]

    def test_a_known_difference_is_found_with_an_interval_around_it(self):
        cpu = self.run_report(rows(cpu=0.9))["all"]["cpu"]
        self.assertAlmostEqual(cpu["diff"], -10, delta=2)
        self.assertTrue(cpu["low"] < -10 < cpu["high"] < 0, cpu)
        self.assertTrue(self.verdict().startswith("MET"), self.verdict())

    def test_no_difference_is_found_where_there_is_none(self):
        outside = 0
        for seed in range(20):
            result = self.run_report(rows(count=400, seed=seed), seed=seed)["all"]["cpu"]
            outside += not result["low"] < 0 < result["high"]
            self.assertTrue(self.verdict().startswith(("NOT MET", "TOO FEW")), self.verdict())
        self.assertLessEqual(outside, 3)  # a 95% interval misses 1 of 20; 4 or more has a 1.6% chance

    def test_small_groups_do_not_make_the_interval_too_narrow(self):
        # Two or three jobs of each setting per group: resampling n of n would be sure of differences that are noise.
        outside = 0
        for seed in range(20):
            data = rows(count=240, seed=seed)
            for i, row in enumerate(data):
                row["job_name"] += str(i % 5)
            result = self.run_report(data, seed=seed)["all"]["cpu"]
            outside += not result["low"] < 0 < result["high"]
        self.assertLessEqual(outside, 3)

    def test_less_cpu_with_slower_or_failing_jobs_does_not_meet_the_rule(self):
        result = self.run_report(rows(cpu=0.85, elapsed=1.2))
        self.assertAlmostEqual(result["all"]["elapsed"]["diff"], 20, delta=4)
        self.assertIn("jobs are slower", self.verdict())
        self.run_report(rows(cpu=0.85, node_fails=0.1))
        self.assertIn("more jobs fail", self.verdict())
        result = self.run_report(rows(cpu=0.85, node_times_out=0.1))
        self.assertIn("more jobs hit a time limit", self.verdict())
        self.assertAlmostEqual(result["all"]["time_limit"]["diff"], 10, delta=4)

    def test_a_cancelled_job_is_a_time_limit_only_past_every_success(self):
        data = rows(count=200)
        data[0].update(conclusion="cancelled")  # a newer push stopped it
        jobs = [report.job_of(row) for row in data]
        report.mark_time_limits(jobs)
        self.assertFalse(jobs[0]["time_limit"] or jobs[0]["failed"])

    def test_cold_boots_and_restores_are_apart_and_by_where_the_memory_was(self):
        result = self.run_report(rows(count=2400, cpu=0.8, restore_cpu=1.0))
        self.assertAlmostEqual(result["cold"]["cpu"]["diff"], -20, delta=3)
        self.assertAlmostEqual(result["restore"]["cpu"]["diff"], 0, delta=3)
        where = self.text.split("where the memory")[1]
        self.assertRegex(where, r"cold +90% or more on its node +-(19|20|21)\.")
        self.assertRegex(where, r"restore +under 50% on its node +[+-][012]\.")

    def test_too_few_jobs_is_said_and_concludes_nothing(self):
        self.run_report(rows(count=60, cpu=0.5))
        self.assertTrue(self.verdict().startswith("TOO FEW JOBS"), self.verdict())
        self.run_report([])
        self.assertIn("nothing to compare", self.text)
        self.assertTrue(self.verdict().startswith("TOO FEW JOBS"), self.verdict())

    def test_rows_that_are_no_part_of_the_test_are_left_out(self):
        old = [{k: v for k, v in row.items() if k not in ("placement", "boot", "host_busy_threads")} for row in rows(50)]
        off = [{**row, "placement": {"policy": "none", "node": None, "share": 0.0, "memory_by_node": None}}
               for row in rows(50, seed=2)]
        everyone = rows(50, share=1, seed=3)
        self.run_report([*old, *off, *everyone, *rows(100)])
        self.assertIn("250 records, 100 of them", self.text)

    def test_the_command_reads_files_skips_torn_lines_and_takes_a_period(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "timelines.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows(40)) + '{"v": 1, "torn')
            self.assertEqual(len(list(report.read_rows([path]))), 40)
        self.run_report(rows(40), since=report.when("2100-01-01T00:00Z"))
        self.assertIn("40 records, 0 of them", self.text)


if __name__ == "__main__":
    unittest.main()
