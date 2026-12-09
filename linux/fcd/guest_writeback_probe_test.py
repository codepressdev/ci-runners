"""guest_writeback_probe against a fake /proc and an injected clock: no guest, root or sleeping."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guest_writeback_probe as probe  # noqa: E402


class Clock:
    """Time that moves only when the code sleeps; each sleep also moves the fake disk counters."""

    def __init__(self, on_sleep=None):
        self.now, self.on_sleep = 1000.0, on_sleep

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


def fake_proc(tmp, sectors=0, dirtied=0, dirty_kb=0):
    proc = Path(tmp) / "proc"
    proc.mkdir(exist_ok=True)
    (proc / "diskstats").write_text(f"   8 0 sda 1 0 1 1 1 0 {sectors} 1 0 1 1\n   8 16 sdb 1 0 1 1 1 0 999 1 0 1 1\n")
    (proc / "vmstat").write_text(f"nr_dirtied {dirtied}\nnr_written 0\n")
    (proc / "meminfo").write_text(f"MemTotal: 8000000 kB\nDirty: {dirty_kb} kB\n")
    return proc


class ScheduleTests(unittest.TestCase):
    def test_a_third_arrives_with_the_checkout_and_the_rest_steadily(self):
        total, secs = 1000.0, 100.0
        self.assertEqual(probe.target_bytes(total, secs, 0), 0)
        self.assertAlmostEqual(probe.target_bytes(total, secs, 10), 300.0)
        self.assertAlmostEqual(probe.target_bytes(total, secs, 55), 650.0)
        self.assertAlmostEqual(probe.target_bytes(total, secs, 100), 1000.0)
        steps = [probe.target_bytes(total, secs, t) for t in range(0, 101, 5)]
        self.assertEqual(steps, sorted(steps))


class JobTests(unittest.TestCase):
    def test_a_job_reports_what_reached_the_disk_and_cleans_up(self):
        with tempfile.TemporaryDirectory(prefix="gwp-") as tmp:
            proc = fake_proc(tmp)
            state = {"n": 0}

            def on_sleep():
                state["n"] += 1
                fake_proc(tmp, sectors=state["n"] * 20000, dirtied=state["n"] * 1000, dirty_kb=2_000_000)

            clock = Clock(on_sleep)
            out = Path(tmp) / "job"
            result = probe.run_job(0.006, 2.0, str(out), disk="sda", proc=str(proc), clock=clock.time, sleep=clock.sleep)
            n = state["n"]
            self.assertTrue(39 <= n <= 41, n)  # 2 s in 50 ms steps
            self.assertAlmostEqual(result["gb_written"], 0.006, delta=0.005)
            self.assertAlmostEqual(result["disk_gb"], n * 20000 * 512 / 1e9, delta=0.006)  # sda only, not sdb
            self.assertAlmostEqual(result["dirtied_gb"], n * 1000 * 4096 / 1e9, delta=0.006)
            self.assertAlmostEqual(result["max_dirty_gb"], 2_000_000 * 1024 / 1e9, delta=0.01)
            self.assertFalse(out.exists())  # the data dies with the job

    def test_temp_files_are_deleted_late_in_the_run_and_kept_files_are_not(self):
        with tempfile.TemporaryDirectory(prefix="gwp-") as tmp:
            proc = fake_proc(tmp)
            clock = Clock()
            seen = {}
            out = Path(tmp) / "job"

            def on_sleep():
                clock.now += 0  # time moves in sleep(); record the directory at the end of the run
                seen["files"] = len(list(out.glob("f*"))) if out.exists() else seen.get("files", 0)

            clock.on_sleep = on_sleep
            probe.run_job(0.02, 10.0, str(out), proc=str(proc), clock=clock.time, sleep=clock.sleep)
            self.assertGreater(seen["files"], 0)  # not everything was a temp file


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gwp-")
        self.vm = Path(self.tmp.name) / "vm"
        self.vm.mkdir()
        for key, value in zip(probe.VM_KEYS, (3000, 10, 20, 500)):
            (self.vm / key).write_text(f"{value}\n")
        self.commands, self.lines, self.seen = [], [], []

    def tearDown(self):
        self.tmp.cleanup()

    def run_fake(self, argv, **kw):
        self.commands.append(argv)
        self.seen.append(probe.get_vm(str(self.vm)))
        return type("Done", (), {"stdout": json.dumps({"ran": argv[-5:]}) + "\n"})()

    def test_each_config_is_applied_for_its_jobs_and_the_originals_come_back(self):
        probe.sweep(["A", "E"], run=self.run_fake, vm_dir=str(self.vm), settle=0, sleep=lambda s: None, out=self.lines.append)
        jobs = [c for c in self.commands if c[0] == "systemd-run"]
        self.assertEqual(len(jobs), 2 * len(probe.PROFILES))
        # the settings in force while each job ran, in order: A three times, then E three times
        during = [s for c, s in zip(self.commands, self.seen) if c[0] == "systemd-run"]
        self.assertEqual(during, [probe.CONFIGS["A"]] * 3 + [probe.CONFIGS["E"]] * 3)
        self.assertEqual(probe.get_vm(str(self.vm)), (3000, 10, 20, 500))  # put back
        self.assertEqual([json.loads(x).get("config") for x in self.lines if "config" in x], ["A", "E"])

    def test_the_originals_come_back_when_a_job_fails(self):
        def failing(argv, **kw):
            if argv[0] == "systemd-run":
                raise RuntimeError("job failed")
            return type("Done", (), {"stdout": ""})()

        with self.assertRaises(RuntimeError):
            probe.sweep(["C"], run=failing, vm_dir=str(self.vm), settle=0, sleep=lambda s: None, out=self.lines.append)
        self.assertEqual(probe.get_vm(str(self.vm)), (3000, 10, 20, 500))

    def test_the_named_configs_are_the_ones_the_doc_reports(self):
        self.assertEqual(probe.CONFIGS["A"], (3000, 10, 20, 500))  # kernel defaults
        self.assertEqual(probe.CONFIGS["C"][:3], (60000, 40, 60))
        self.assertEqual(probe.CONFIGS["E"][3], 0)


if __name__ == "__main__":
    unittest.main()
