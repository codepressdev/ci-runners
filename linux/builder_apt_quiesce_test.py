"""The image builder quiets Ubuntu's automatic upgrades before any apt work (build 20261110-1).

That night apt-daily-upgrade held the dpkg lock for ~20 minutes, then needrestart restarted
ci-firecracker-image-builder.service mid-build, and the second start died as stage=bootstrap error=FileExistsError.
"""

import configparser
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from image_publication_test import shell_function

HERE = Path(__file__).parent
GUEST_SETUP = HERE / "guest-setup.sh"
ID = "a" * 32


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = load("firecracker_image_builder")


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class BuilderQuiescesAptFirst(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="fc-apt-quiesce-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.events = []
        self.markers = []
        payload = self.root / str(builder.PAYLOAD).lstrip("/")
        payload.mkdir(parents=True)
        names = ("guest-setup.sh", "guest_client_probe.py", "guest_loopback_probe.py", "hostcache_preload.mjs",
                 "firecracker_guest_agent.py", "firecracker-guest-agent.service")
        for name in names:
            (payload / name).write_text("SIMULATED " + name)
        for directory in ("etc/systemd/system/multi-user.target.wants", "proc/sys/kernel/random"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        (self.root / "proc/cmdline").write_text("SIMULATED")
        (self.root / "proc/sys/kernel/random/boot_id").write_text("SIMULATED_BOOT")
        self.inputs = {"files": {n: builder.sha(payload / n) for n in names}, "build_seconds": 3600,
                       "apt_quiesce_seconds": 30,
                       "runner": {"version": "2.1.0", "sha256": "a" * 64}, "pnpm": {"version": "12.1.0", "sha256": "b" * 64},
                       "origin": {}, "kernel": {"sha256": "c" * 64, "release": "6.8.0-147-generic"},
                       "initrd": {"sha256": "d" * 64}, "firecracker": {"sha256": "e" * 64}}
        (self.root / "etc/ci-server-inputs.json").write_text(json.dumps(self.inputs))
        events = self.events

        class Guest:
            def __init__(self, *args, **kwargs):
                pass

            def prepare(self):
                return {"ready": True}

            def info(self):
                return {"ready": True, "docker_ready": True, "uid": 1001}

        self.agent = type("Agent", (), {
            "boot_config": staticmethod(lambda text: {"id": ID}),
            "configure_network": staticmethod(lambda *a, **k: events.append(("network",))),
            "Guest": Guest,
        })

    def run_cmd(self, argv, timeout=30):
        self.events.append(tuple(argv))
        return self.inputs["kernel"]["release"] if argv[0] == "uname" else ""

    def provision(self, lock_held, clock=None):
        clock = clock or FakeClock()
        return builder.provision(self.inputs, self.agent, self.root, self.run_cmd, clock=clock, sleep=clock.sleep,
                                 emit=lambda identity, stage, error=None: self.markers.append((stage, error)),
                                 lock_held=lock_held)

    def test_units_stop_then_mask_and_locks_clear_before_network_and_guest_setup(self):
        polls = {"n": 0}

        def held(path):
            self.events.append(("lock?", path.relative_to(self.root).as_posix()))
            # The dpkg frontend lock is held for the first two polls, as by an unattended-upgrade finishing a package.
            if path.name == "lock-frontend":
                polls["n"] += 1
                return polls["n"] <= 2
            return False

        clock = FakeClock()
        result = self.provision(held, clock)
        self.assertEqual(result["status"], "READY_NOT_QUALIFIED")
        stop = self.events.index(("systemctl", "stop", *builder.APT_UNITS))
        mask = self.events.index(("systemctl", "mask", *builder.APT_UNITS))
        lock_checks = [i for i, e in enumerate(self.events) if e[0] == "lock?"]
        network = self.events.index(("network",))
        setup = next(i for i, e in enumerate(self.events) if e[0] == "bash")
        self.assertEqual(stop, 0, "stopping Ubuntu's upgrades is the builder's first command")
        self.assertLess(stop, mask)
        self.assertLess(mask, min(lock_checks))
        self.assertLess(max(lock_checks), network)
        self.assertLess(network, setup)
        self.assertEqual(set(builder.APT_UNITS), {"apt-daily.timer", "apt-daily-upgrade.timer", "apt-daily.service",
                                                  "apt-daily-upgrade.service", "unattended-upgrades.service"})
        self.assertEqual(clock.now, 2, "waited for the held lock, one poll a second")
        self.assertEqual([m[0] for m in self.markers][:2], ["source-verification", "apt-quiesce"])

    def test_a_lock_that_never_clears_fails_the_build_before_any_apt_work(self):
        with self.assertRaisesRegex(RuntimeError, "apt_lock_still_held"):
            self.provision(lambda path: path.name == "lock-frontend")
        self.assertFalse(any(e[0] == "bash" for e in self.events))
        self.assertNotIn(("network",), self.events)
        self.assertEqual(self.markers[-1], ("apt-quiesce", "RuntimeError"))

    def test_real_lock_probe_sees_another_process_holding_the_dpkg_lock(self):
        lock = self.root / "lock-frontend"
        self.assertFalse(builder.apt_lock_held(lock), "a missing lock file is free")
        lock.touch()
        self.assertFalse(builder.apt_lock_held(lock))
        holder = subprocess.Popen(
            [sys.executable, "-I", "-c",
             "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR); fcntl.lockf(fd, fcntl.LOCK_EX);"
             " print('held', flush=True); sys.stdin.read()", str(lock)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.stdin.close)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        self.assertTrue(builder.apt_lock_held(lock))
        holder.stdin.close()
        holder.wait()
        self.assertFalse(builder.apt_lock_held(lock))


class SecondStartRefused(unittest.TestCase):
    def test_second_start_fails_by_name_not_file_exists(self):
        with tempfile.TemporaryDirectory(prefix="fc-claim-") as temp:
            logdir = Path(temp) / "ci-firecracker-build"
            builder.claim_run(logdir)
            self.assertTrue(logdir.is_dir())
            with self.assertRaisesRegex(builder.BuilderAlreadyStarted, "builder_already_started") as raised:
                builder.claim_run(logdir)
            self.assertNotIsInstance(raised.exception, OSError)

    def test_main_claims_the_run_before_anything_else(self):
        # A restarted builder finds the first run's log directory: main() must fail by name before it reads any input.
        with tempfile.TemporaryDirectory(prefix="fc-claim-") as temp:
            logdir = Path(temp) / "ci-firecracker-build"
            logdir.mkdir()
            previous = os.umask(0o022)
            self.addCleanup(os.umask, previous)
            with patch.object(builder.os, "geteuid", return_value=0), \
                 patch.object(builder.json, "loads", side_effect=AssertionError("read inputs before the claim")), \
                 self.assertRaises(builder.BuilderAlreadyStarted):
                builder.main(logdir)

    def test_second_start_marker_names_the_cause(self):
        with tempfile.TemporaryDirectory(prefix="fc-claim-") as temp:
            printed = []
            original = builder.serial_marker
            builder.serial_marker = lambda identity, stage, error=None: printed.append((identity, stage, error))
            try:
                builder.bootstrap_failure(ID, builder.BuilderAlreadyStarted.__name__, Path(temp) / "result.json")
            finally:
                builder.serial_marker = original
            self.assertEqual(printed, [(ID, "bootstrap", "BuilderAlreadyStarted")])

    def test_unit_refuses_manual_start_and_stop(self):
        # needrestart and any operator act through `systemctl restart/start/stop`, which these refuse; boot's
        # multi-user.target.wants start is not manual and still runs the build once.
        unit = configparser.ConfigParser(strict=False, interpolation=None)
        unit.optionxform = str
        unit.read(HERE / "firecracker-image-builder.service")
        self.assertEqual(unit["Unit"].get("RefuseManualStart"), "yes")
        self.assertEqual(unit["Unit"].get("RefuseManualStop"), "yes")
        self.assertEqual(unit["Service"].get("Restart"), "no")


class GuestSetupNeedrestartListMode(unittest.TestCase):
    script = GUEST_SETUP.read_text()

    def commands(self):
        """Top-level command lines of guest-setup.sh with their line numbers, comments and function bodies skipped."""
        lines, depth = [], 0
        for number, line in enumerate(self.script.splitlines(), 1):
            stripped = line.strip()
            if re.match(r"^[a-z_]+\(\) \{$", line):
                depth += 1
                continue
            if depth and line == "}":
                depth -= 1
                continue
            if depth or not stripped or stripped.startswith("#"):
                continue
            lines.append((number, stripped))
        return lines

    def test_needrestart_is_list_only_before_the_first_apt_call(self):
        commands = self.commands()
        apt = [n for n, line in commands if re.match(r"^(apt-get|apt|dpkg|pnpm dlx \S+ install-deps)\b", line)
               or " install-deps " in line]
        self.assertTrue(apt, "guest-setup.sh runs apt")
        env = [n for n, line in commands if line == "export NEEDRESTART_MODE=l"]
        conf = [n for n, line in commands if line == "write_needrestart_list_mode"]
        self.assertEqual(len(env), 1)
        self.assertEqual(len(conf), 1)
        self.assertLess(env[0], min(apt))
        self.assertLess(conf[0], min(apt))
        self.assertNotRegex(self.script.replace("export NEEDRESTART_MODE=l", ""), r"NEEDRESTART_MODE=",
                            "nothing may switch needrestart out of list mode for a later apt call")

    def test_written_needrestart_config_sets_list_mode(self):
        with tempfile.TemporaryDirectory(prefix="fc-needrestart-") as temp:
            body = shell_function(self.script, "write_needrestart_list_mode")
            subprocess.run(["bash", "-euo", "pipefail", "-c", body + "\nwrite_needrestart_list_mode"], check=True,
                           env={**os.environ, "CI_SERVER_NEEDRESTART_CONF_DIR": temp})
            conf = Path(temp) / "90-ci-server-list-only.conf"
            self.assertEqual(conf.stat().st_mode & 0o777, 0o644)
            # needrestart's config is Perl; evaluate it the way needrestart.conf's conf.d include does.
            restart = subprocess.run(["perl", "-e", "our %nrconf; do $ARGV[0] or die $@ || $!; print $nrconf{restart}",
                                      str(conf)], check=True, capture_output=True, text=True).stdout
            self.assertEqual(restart, "l")


if __name__ == "__main__":
    unittest.main()
