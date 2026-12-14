"""scheduler_recover.py and its units: a scheduler its start limit left failed is started again after the cool-down,
each attempt is logged, and nothing else is ever started (a full root once kept the scheduler down)."""

import configparser
import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import scheduler_recover

HERE = Path(__file__).resolve().parent
T0 = 1_800_000_000.0


class FakeUnit:
    """The scheduler's unit as systemd runs it: Restart=always, and failed after StartLimitBurst starts in StartLimitIntervalSec."""

    def __init__(self, burst=10, interval_s=300.0, enabled="enabled"):
        self.burst, self.interval_s, self.enabled = burst, interval_s, enabled
        self.state, self.result, self.changed_at, self.n_restarts = "active", "success", T0, 0
        self.starts = []
        self.calls = []
        self.healthy = True  # whether the process stays up once started
        self.refuse_start = False  # systemd refuses the start (a broken unit file, a dead user manager)

    def crash_loop(self, now):
        """The process exits at once, again and again, until the start limit trips."""
        t = now
        while self.state != "failed":
            self.starts = [s for s in self.starts if t - s < self.interval_s]
            if len(self.starts) >= self.burst:
                self.state, self.result, self.changed_at = "failed", "start-limit-hit", t
                break
            self.starts.append(t)
            self.n_restarts += 1
            t += 2.0  # RestartSec
        return t

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "show":
            return 0, "\n".join([f"ActiveState={self.state}", f"Result={self.result}", f"NRestarts={self.n_restarts}",
                                 f"UnitFileState={self.enabled}", f"StateChangeTimestamp=@{int(self.changed_at)}", ""])
        if args[0] == "reset-failed":
            self.state, self.result, self.starts = "inactive", "success", []
            return 0, ""
        if args[:2] == ("start", "--no-block"):
            if self.state == "failed" or self.refuse_start:
                return 1, ""  # start-limit-hit refuses a start until reset-failed
            self.state = "active" if self.healthy else self.state
            return 0, ""
        raise AssertionError(args)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sched-recover-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.unit = FakeUnit()
        self.now = T0
        self.err = io.StringIO()

    def once(self, advance=60.0):
        self.now += advance
        with contextlib.redirect_stderr(self.err):
            return scheduler_recover.once(self.tmp, run=self.unit, clock=lambda: self.now)

    def events(self, name):
        return [line for line in map(json.loads, self.err.getvalue().splitlines()) if line["event"] == name]

    def ledger(self):
        path = self.tmp / "sched" / "recoveries.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class RecoveryTests(Case):
    def test_a_running_scheduler_is_left_alone(self):
        for _ in range(10):
            self.assertEqual(self.once(), "running")
        self.assertEqual([c[0] for c in self.unit.calls], ["show"] * 10)
        self.assertEqual(self.err.getvalue(), "")

    def test_a_stopped_scheduler_is_inactive_and_left_alone_however_long_it_waits(self):
        self.unit.state, self.unit.result, self.unit.changed_at = "inactive", "success", self.now  # systemctl stop
        for _ in range(30):
            self.assertEqual(self.once(), "running")
        self.assertEqual({c[0] for c in self.unit.calls}, {"show"})
        self.assertEqual(self.unit.state, "inactive")
        self.assertEqual(self.ledger(), [])

    def test_after_repeated_failures_the_unit_recovers_once_the_cool_down_has_passed_and_says_so(self):
        self.now = self.unit.crash_loop(self.now)  # 10 starts, then start-limit-hit
        self.assertEqual((self.unit.state, self.unit.result), ("failed", "start-limit-hit"))
        outcomes = [self.once() for _ in range(4)]  # the timer's minutes within the 300 s cool-down
        self.assertEqual(outcomes, ["cooling"] * 4)
        self.assertEqual(self.unit.state, "failed")
        self.assertEqual(self.once(), "recovered")  # 300 s after the failure
        self.assertEqual(self.unit.state, "active")
        self.assertEqual(self.unit.calls[-2:], [("reset-failed", "ci-server-scheduler.service"), ("start", "--no-block", "ci-server-scheduler.service")])
        [event] = self.events("scheduler_recover")
        self.assertEqual((event["result"], event["n_restarts"], event["failed_for_s"], event["attempt_in_last_hour"]), ("start-limit-hit", "10", 300, 1))
        self.assertEqual([r["attempt_in_last_hour"] for r in self.ledger()], [1])
        self.assertEqual(self.once(), "running")

    def test_a_scheduler_that_keeps_failing_is_tried_once_per_cool_down_and_every_try_is_counted(self):
        self.unit.healthy = False
        for attempt in range(1, 4):
            self.unit.state, self.unit.result, self.unit.changed_at = "active", "success", self.now
            self.now = self.unit.crash_loop(self.now)
            while self.once() == "cooling":
                pass
            self.assertEqual(self.ledger()[-1]["attempt_in_last_hour"], attempt)
        self.assertEqual(len(self.events("scheduler_recover")), 3)
        self.assertEqual(sum(c[0] == "reset-failed" for c in self.unit.calls), 3)

    def test_a_disabled_unit_or_the_opt_out_file_keeps_a_failed_scheduler_down(self):
        self.now = self.unit.crash_loop(self.now)
        self.unit.enabled = "disabled"
        self.assertEqual(self.once(600), "disabled")
        self.unit.enabled = "enabled"
        (self.tmp / "sched").mkdir()
        (self.tmp / "sched" / "no-auto-recover").touch()
        self.assertEqual(self.once(), "opted_out")
        self.assertNotIn("reset-failed", [c[0] for c in self.unit.calls])
        self.assertEqual(len(self.events("scheduler_recover_skipped")), 2)
        (self.tmp / "sched" / "no-auto-recover").unlink()
        self.assertEqual(self.once(), "recovered")

    def test_a_ledger_that_cannot_be_written_still_recovers(self):
        self.now = self.unit.crash_loop(self.now)
        (self.tmp / "sched").write_text("not a directory")  # what a full or broken disk looks like to it
        self.assertEqual(self.once(600), "recovered")
        self.assertEqual(len(self.events("scheduler_recover_record_failed")), 1)
        self.assertEqual(len(self.events("scheduler_recover")), 1)

    def test_a_refused_start_is_reported(self):
        self.now = self.unit.crash_loop(self.now)
        self.unit.refuse_start = True
        self.assertEqual(self.once(600), "start_failed")
        self.assertEqual(self.events("scheduler_recover")[0]["start_rc"], 1)


def unit(name):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string((HERE / name).read_text())
    return parser


class UnitFileTests(unittest.TestCase):
    def test_the_scheduler_keeps_a_finite_start_limit_so_a_crash_loop_shows(self):
        sched = unit("ci-server-scheduler.service")
        self.assertEqual(sched["Unit"]["StartLimitIntervalSec"], "300")
        self.assertEqual(sched["Unit"]["StartLimitBurst"], "10")
        self.assertEqual((sched["Service"]["Restart"], sched["Service"]["RestartSec"]), ("always", "2"))

    def test_the_recovery_runs_every_minute_with_the_start_limit_interval_as_its_cool_down(self):
        sched = unit("ci-server-scheduler.service")
        service, timer = unit("ci-server-scheduler-recover.service"), unit("ci-server-scheduler-recover.timer")
        command = service["Service"]["ExecStart"].split()
        self.assertEqual(command[:3], ["/usr/bin/python3", "@ROOT@/sched/bin/scheduler_recover.py", "once"])
        self.assertEqual(command[command.index("--unit") + 1], "ci-server-scheduler.service")
        self.assertEqual(float(command[command.index("--cooldown-s") + 1]), float(sched["Unit"]["StartLimitIntervalSec"]))
        self.assertEqual(scheduler_recover.COOLDOWN_S, float(sched["Unit"]["StartLimitIntervalSec"]))
        self.assertEqual(service["Service"]["Type"], "oneshot")
        self.assertEqual(service["Service"]["Slice"], sched["Service"]["Slice"])  # outside the agent ceiling, like the scheduler
        self.assertEqual(timer["Timer"]["OnUnitActiveSec"], "60s")
        self.assertEqual(timer["Install"]["WantedBy"], "timers.target")


if __name__ == "__main__":
    unittest.main()
