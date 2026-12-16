"""install-scheduler.sh: what it installs under <root>/sched/bin (a scheduler that imports, with the ec2_spot plugin),
from a package checkout the CI user cannot write to, and its warning when the git mirror's copy of
ci_runtime_config.py differs from the one it installs."""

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


class InstallSchedulerCase(unittest.TestCase):
    script = SCRIPT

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
        done = subprocess.run(["bash", str(self.script), *args], env={**self.env, **env}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.root / "sched/bin/ci_runtime_config.py").read_bytes(), (HERE / "ci_runtime_config.py").read_bytes())
        return done


class InstallSchedulerDriftTest(InstallSchedulerCase):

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


def set_modes(top, dir_mode, file_mode):
    """Every directory under `top` (itself included) to `dir_mode` and every file to `file_mode`."""
    os.chmod(top, dir_mode)  # first, so a read-only tree can be walked and changed back
    for dirpath, dirnames, filenames in os.walk(top):
        for name in dirnames:
            os.chmod(os.path.join(dirpath, name), dir_mode)
        for name in filenames:
            os.chmod(os.path.join(dirpath, name), file_mode)


def read_only(top):
    """Every directory 0555 and every file 0444 under `top`, as a root-owned a+rX checkout is to the CI user."""
    set_modes(top, 0o555, 0o444)


class InstallFromReadOnlyPackageTest(InstallSchedulerCase):
    """A controller-only EC2 spot deployment installs the scheduler from a checkout its CI user cannot write to
    (/opt/ci-runners, root's, a+rX), and the installed scheduler loads the ec2_spot plugin and an override of it."""

    def setUp(self):
        super().setUp()
        package = self.tmp / "opt-ci-runners"
        shutil.copytree(HERE, package / "linux", ignore=shutil.ignore_patterns("__pycache__"))
        self.addCleanup(set_modes, package, 0o755, 0o644)  # writable again, so the temporary directory can go
        read_only(package)
        self.package = package / "linux"
        self.script = self.package / "install-scheduler.sh"

    def load_plugins(self, entries):
        """providers.load of a config.json whose providers.plugins is `entries`, in a fresh python3 that imports only
        from <root>/sched/bin (and the entries' own `path`): {module name: the file it was imported from}."""
        config = self.tmp / "plugins-config.json"
        config.write_text(json.dumps({"providers": {"plugins": entries}}))
        probe = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import scheduler, ci_runtime_config, providers\n"
            "raw = json.loads(open(sys.argv[2]).read())\n"
            "loaded = providers.load(ci_runtime_config.plugins(raw))\n"
            "print(json.dumps({p.module_name: p.module.__file__ for p in loaded}))\n"
        )
        done = subprocess.run(["python3", "-B", "-I", "-c", probe, str(self.root / "sched/bin"), str(config)],
                              cwd=self.tmp, env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_scheduler_and_the_ec2_spot_plugin_install_and_load_from_a_read_only_checkout(self):
        self.install()
        self.assertEqual([str(path) for path in self.package.rglob("__pycache__")], [])  # nothing written beside the sources
        bin_dir = self.root / "sched/bin"

        # The docs' plain entry: ec2_spot itself, found beside the scheduler with no `path`.
        loaded = self.load_plugins([{"module": "ec2_spot", "provider": "ec2"}])
        self.assertEqual(loaded, {"ec2_spot": str(bin_dir / "ec2_spot/__init__.py")})

        # A deployment's override module, kept in its own directory, subclassing the installed provider.
        override = self.tmp / "acme-ci"
        override.mkdir()
        (override / "acme_spot.py").write_text(
            "from ec2_spot.provider import Ec2SpotFleet\n\n\n"
            "class AcmeFleet(Ec2SpotFleet):\n    pass\n\n\n"
            "def create(ctx):\n    return AcmeFleet(ctx)\n")
        loaded = self.load_plugins([{"module": "acme_spot", "path": str(override), "provider": "ec2"}])
        self.assertEqual(loaded, {"acme_spot": str(override / "acme_spot.py")})
        self.assertEqual((bin_dir / "reclaim_retry.py").read_bytes(), (HERE / "reclaim_retry.py").read_bytes())
        # The plugin's runtime modules only: no tests, fake EC2, image builder or instance agent on the controller.
        self.assertEqual(sorted(path.name for path in (bin_dir / "ec2_spot").iterdir()), ["__init__.py", "aws.py", "provider.py"])


if __name__ == "__main__":
    unittest.main()
