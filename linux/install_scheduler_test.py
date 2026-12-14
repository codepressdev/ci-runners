"""install-scheduler.sh warns when the git mirror's copy of ci_runtime_config.py differs from the one it installs."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "install-scheduler.sh"
WARNING = "warning: the git mirror's"


class InstallSchedulerDriftTest(unittest.TestCase):
    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("install-scheduler.sh refuses root")
        tmp = tempfile.TemporaryDirectory(prefix="install-scheduler-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home, self.root = self.tmp / "home", self.tmp / "home" / "ci-server"
        self.root.mkdir(parents=True)
        # The directory comes from the deployment's names (ci_names.py `hostcache_libexec`), here a scratch one.
        self.libexec = self.tmp / "libexec" / "acme-hostcache"
        (self.root / "config.json").write_text(json.dumps({"name_prefix": "acme",
                                                           "names": {"hostcache_libexec": str(self.libexec)}}))
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "systemctl"  # the installer only reloads user units; nothing reaches systemd
        self.calls = self.tmp / "systemctl.calls"
        fake.write_text(f'#!/bin/sh\necho "$*" >> {self.calls}\nexit 0\n')
        fake.chmod(0o755)
        self.env = {**os.environ, "HOME": str(self.home), "CI_SERVER_ROOT": str(self.root),
                    "FCD_SOCKET": str(self.tmp / "fcd.sock"), "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        for name in ("XDG_CONFIG_HOME", "CI_RUNNERS_CONFIG", "HOSTCACHE_LIBEXEC"):
            self.env.pop(name, None)

    def install(self, *args, **env):
        done = subprocess.run(["bash", str(SCRIPT), *args], env={**self.env, **env}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.root / "sched/bin/ci_runtime_config.py").read_bytes(), (HERE / "ci_runtime_config.py").read_bytes())
        return done

    def test_a_stale_hostcache_copy_is_named_with_the_command_that_refreshes_it(self):
        self.libexec.mkdir(parents=True)
        stale = self.libexec / "ci_runtime_config.py"
        stale.write_text('POLICY_KEYS = ("repository", "priority", "max_vms", "hosted")\n')
        done = self.install()
        self.assertIn(f"{WARNING} {stale} differs from the one just installed", done.stderr)
        self.assertIn(f"run: bash {HERE}/hostcache/install-hostcache.sh", done.stderr)
        # It warns and replaces nothing: that copy is root's, and the mirror loads it only when its unit restarts.
        self.assertEqual(stale.read_text(), 'POLICY_KEYS = ("repository", "priority", "max_vms", "hosted")\n')

    def test_a_matching_copy_and_a_host_without_hostcache_say_nothing(self):
        done = self.install()  # no hostcache installed: no directory
        self.assertNotIn(WARNING, done.stderr)
        self.assertFalse(self.libexec.exists())
        self.libexec.mkdir(parents=True)
        shutil.copy(HERE / "ci_runtime_config.py", self.libexec / "ci_runtime_config.py")
        self.assertNotIn(WARNING, self.install().stderr)

    def test_hostcache_libexec_overrides_the_configured_directory(self):
        other = self.tmp / "elsewhere"
        other.mkdir()
        (other / "ci_runtime_config.py").write_text("stale\n")
        self.libexec.mkdir(parents=True)
        shutil.copy(HERE / "ci_runtime_config.py", self.libexec / "ci_runtime_config.py")
        self.assertIn(f"{WARNING} {other}/ci_runtime_config.py differs", self.install(HOSTCACHE_LIBEXEC=str(other)).stderr)

    def test_the_recovery_timer_is_written_with_the_scheduler_and_enabled_and_started_only_on_request(self):
        self.install()
        units = self.home / ".config/systemd/user"
        service = (units / "ci-server-scheduler-recover.service").read_text()
        self.assertIn(f"{self.root}/sched/bin/scheduler_recover.py once --root {self.root}", service)
        self.assertIn("Slice=acmeci-control.slice", service.splitlines())
        self.assertNotIn("@ROOT@", service)
        self.assertNotIn("{{", service + (units / "ci-server-scheduler-recover.timer").read_text())
        self.assertIn("OnUnitActiveSec=60s", (units / "ci-server-scheduler-recover.timer").read_text().splitlines())
        self.assertEqual((self.root / "sched/bin/scheduler_recover.py").read_bytes(), (HERE / "scheduler_recover.py").read_bytes())
        self.assertEqual(self.calls.read_text().splitlines(), ["--user daemon-reload"])  # nothing enabled or started unasked
        self.install("--enable")
        self.assertEqual(self.calls.read_text().splitlines()[1:], [
            "--user daemon-reload",
            "--user enable ci-server-scheduler.service ci-server-scheduler-recover.timer",
        ])  # --enable alone restarts nothing
        self.install("--start")
        self.assertEqual(self.calls.read_text().splitlines()[3:], [
            "--user daemon-reload",
            "--user restart ci-server-scheduler.service",
            "--user start ci-server-scheduler-recover.timer",
        ])


if __name__ == "__main__":
    unittest.main()
