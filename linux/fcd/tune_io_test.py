"""tune_io against a fake /proc, /sys and /etc: commands are recorded, never run."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tune_io  # noqa: E402

ROOT = "/var/lib/fcd"
KERNEL = {  # what the host ran with before the tool
    "dirty_expire_centisecs": 3000, "dirty_writeback_centisecs": 500, "dirty_ratio": 20,
    "dirty_background_ratio": 10, "dirty_bytes": 0, "dirty_background_bytes": 0,
}  # fmt: skip


class Host:
    def __init__(self, tmp, dio="0", euid=0, loop=True, total_gib=280, values=None):
        self.tmp = Path(tmp)
        self.proc, self.sys, self.etc = (
            self.tmp / "proc",
            self.tmp / "sys",
            self.tmp / "etc",
        )
        self.commands, self.lines = [], []
        mount = (
            f"36 25 7:3 / {ROOT} rw - xfs /dev/loop3 rw\n"
            if loop
            else f"36 25 8:1 / {ROOT} rw - xfs /dev/sda1 rw\n"
        )
        self.put(self.proc / "self" / "mountinfo", mount)
        self.put(
            self.proc / "meminfo",
            f"MemTotal: {total_gib << 20} kB\nMemAvailable: {100 << 20} kB\nDirty: 2097152 kB\nWriteback: 0 kB\n",
        )
        self.put(
            self.sys / "block" / "loop3" / "loop" / "backing_file", "/var/lib/fcd.img\n"
        )
        self.put(self.sys / "block" / "loop3" / "loop" / "dio", dio + "\n")
        for key, value in (values or KERNEL).items():
            self.put(self.proc / "sys" / "vm" / key, f"{value}\n")
        self.env = tune_io.Env(
            root=ROOT,
            proc=self.proc,
            sys_=self.sys,
            etc=self.etc,
            state=self.tmp / "state",
            libexec=self.tmp / "libexec",
            euid=euid,
            run=self.run,
            out=self.lines.append,
        )
        self.kernel_enables_dio = True

    @staticmethod
    def put(path, text):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)

    def run(self, argv):
        self.commands.append(argv)
        dio = self.sys / "block" / "loop3" / "loop" / "dio"
        if argv[:2] == ["losetup", "--direct-io=on"] and self.kernel_enables_dio:
            dio.write_text("1\n")
        if argv[:2] == ["losetup", "--direct-io=off"]:
            dio.write_text("0\n")
        return ""

    def vm(self, key):
        return int((self.proc / "sys" / "vm" / key).read_text())


class MountUnitTests(unittest.TestCase):
    def test_matches_systemd_escape(self):
        self.assertEqual(tune_io.mount_unit("/var/lib/fcd"), "var-lib-fcd.mount")
        self.assertEqual(
            tune_io.mount_unit("/var/lib/my-fcd"), "var-lib-my\\x2dfcd.mount"
        )


class LoopDioTests(unittest.TestCase):
    def test_apply_turns_it_on_installs_the_unit_and_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp)
            self.assertEqual(tune_io.main(["apply", "loop-dio"], env=host.env), 0)
            self.assertEqual(
                host.commands[0], ["losetup", "--direct-io=on", "/dev/loop3"]
            )
            self.assertIn(["systemctl", "enable", tune_io.UNIT], host.commands)
            unit = (host.etc / "systemd" / "system" / tune_io.UNIT).read_text()
            self.assertIn("After=var-lib-fcd.mount", unit)
            self.assertIn(f"Before={tune_io.NAMES.fcd_unit}", unit)
            self.assertIn(
                f"ExecStart=/usr/bin/python3 -I {host.tmp}/libexec/tune_io.py ensure loop-dio",
                unit,
            )
            self.assertTrue((host.tmp / "libexec" / "tune_io.py").exists())
            # The installed copy reads its names from beside itself.
            self.assertTrue((host.tmp / "libexec" / "ci_names.py").exists())
            host.commands.clear()
            tune_io.main(
                ["ensure", "loop-dio"], env=host.env
            )  # what the unit runs after a reboot
            self.assertEqual(host.commands, [])  # already on: nothing to do

    def test_a_kernel_that_refuses_is_an_error_not_a_silent_success(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp)
            host.kernel_enables_dio = False
            self.assertEqual(tune_io.main(["apply", "loop-dio"], env=host.env), 1)
            self.assertFalse((host.etc / "systemd" / "system" / tune_io.UNIT).exists())

    def test_rollback_turns_it_off_and_removes_the_unit(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp)
            tune_io.main(["apply", "loop-dio"], env=host.env)
            host.commands.clear()
            self.assertEqual(tune_io.main(["rollback", "loop-dio"], env=host.env), 0)
            self.assertEqual(
                host.commands[0], ["losetup", "--direct-io=off", "/dev/loop3"]
            )
            self.assertFalse((host.etc / "systemd" / "system" / tune_io.UNIT).exists())
            self.assertEqual(
                (host.sys / "block" / "loop3" / "loop" / "dio").read_text().strip(), "0"
            )

    def test_not_a_loop_volume_is_reported(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp, loop=False)
            self.assertEqual(tune_io.main(["apply", "loop-dio"], env=host.env), 1)


class WritebackTests(unittest.TestCase):
    def test_apply_sets_the_values_saves_the_originals_once_and_persists(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp)
            self.assertEqual(tune_io.main(["apply", "writeback"], env=host.env), 0)
            self.assertEqual(host.vm("dirty_expire_centisecs"), 60000)
            self.assertEqual(host.vm("dirty_background_bytes"), 32 << 30)
            self.assertEqual(host.vm("dirty_bytes"), 64 << 30)
            saved = json.loads(
                (host.tmp / "state" / "writeback-before.json").read_text()
            )
            self.assertEqual(saved, KERNEL)
            conf = (host.etc / "sysctl.d" / tune_io.SYSCTL_FILE).read_text()
            self.assertIn("vm.dirty_expire_centisecs = 60000", conf)
            tune_io.main(
                ["apply", "writeback", "--expire-s", "300"], env=host.env
            )  # re-apply keeps the original copy
            self.assertEqual(
                json.loads((host.tmp / "state" / "writeback-before.json").read_text()),
                KERNEL,
            )
            self.assertEqual(host.vm("dirty_expire_centisecs"), 30000)

    def test_rollback_restores_exactly_what_was_there(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            custom = {
                **KERNEL,
                "dirty_ratio": 15,
                "dirty_background_ratio": 5,
                "dirty_expire_centisecs": 1500,
            }
            host = Host(tmp, values=custom)
            tune_io.main(["apply", "writeback"], env=host.env)
            self.assertEqual(tune_io.main(["rollback", "writeback"], env=host.env), 0)
            for key, value in custom.items():
                self.assertEqual(host.vm(key), value, key)
            self.assertFalse((host.etc / "sysctl.d" / tune_io.SYSCTL_FILE).exists())
            self.assertFalse((host.tmp / "state" / "writeback-before.json").exists())

    def test_a_dry_run_rollback_by_a_user_who_cannot_read_the_saved_copy_does_not_crash(self):
        # the saved copy is written 0600 by root; a dry run by anyone else used to end in a PermissionError
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp, euid=1000)
            saved = host.tmp / "state" / "writeback-before.json"
            host.put(saved, json.dumps(KERNEL))
            real = Path.read_text

            def deny(path, *args, **kwargs):
                if Path(path) == saved:
                    raise PermissionError(13, "Permission denied", str(path))
                return real(path, *args, **kwargs)

            with mock.patch.object(Path, "read_text", deny):
                self.assertEqual(tune_io.main(["rollback", "writeback", "--dry-run"], env=host.env), 0)
                self.assertEqual(tune_io.main(["rollback", "--dry-run"], env=host.env), 0)  # both targets
            text = "\n".join(host.lines)
            self.assertIn("readable by root only", text)
            self.assertIn("loop-dio: dry run, nothing changed", text)
            self.assertEqual(host.vm("dirty_expire_centisecs"), 3000)  # nothing was written
            self.assertTrue(saved.exists())

    def test_rollback_without_a_saved_copy_falls_back_to_the_kernel_defaults(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(
                tmp,
                values={
                    **KERNEL,
                    "dirty_expire_centisecs": 60000,
                    "dirty_bytes": 64 << 30,
                },
            )
            self.assertEqual(tune_io.main(["rollback", "writeback"], env=host.env), 0)
            self.assertEqual(
                (host.vm("dirty_expire_centisecs"), host.vm("dirty_bytes")), (3000, 0)
            )

    def test_a_cap_that_is_too_large_a_share_of_ram_is_refused_unless_forced(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp)
            self.assertEqual(
                tune_io.main(
                    [
                        "apply",
                        "writeback",
                        "--hard-gib",
                        "120",
                        "--background-gib",
                        "60",
                    ],
                    env=host.env,
                ),
                1,
            )
            self.assertEqual(
                host.vm("dirty_expire_centisecs"), 3000
            )  # nothing was changed
            self.assertEqual(
                tune_io.main(
                    [
                        "apply",
                        "writeback",
                        "--hard-gib",
                        "120",
                        "--background-gib",
                        "60",
                        "--force",
                    ],
                    env=host.env,
                ),
                0,
            )
            self.assertEqual(
                tune_io.main(
                    [
                        "apply",
                        "writeback",
                        "--hard-gib",
                        "10",
                        "--background-gib",
                        "20",
                    ],
                    env=host.env,
                ),
                1,
            )


class SafetyTests(unittest.TestCase):
    def test_changes_need_root_but_dry_run_and_status_do_not(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-") as tmp:
            host = Host(tmp, euid=1000)
            self.assertEqual(tune_io.main(["apply", "writeback"], env=host.env), 1)
            self.assertEqual(tune_io.main(["rollback"], env=host.env), 1)
            self.assertEqual(host.vm("dirty_expire_centisecs"), 3000)
            self.assertEqual(
                tune_io.main(["apply", "loop-dio", "--dry-run"], env=host.env), 0
            )
            self.assertEqual(
                tune_io.main(["apply", "writeback", "--dry-run"], env=host.env), 0
            )
            self.assertEqual(host.commands, [])  # nothing ran
            self.assertEqual(host.vm("dirty_expire_centisecs"), 3000)
            self.assertFalse((host.tmp / "state").exists())
            self.assertEqual(tune_io.main(["status"], env=host.env), 0)
            text = "\n".join(host.lines)
            self.assertIn("direct I/O off", text)
            self.assertIn("vm.dirty_expire_centisecs = 3000", text)
            self.assertIn("dirty now 2.00 GiB", text)


class NamesTests(unittest.TestCase):
    """The unit, sysctl file, state and libexec directories come from the names beside tune_io.py."""

    def test_defaults_without_names_json(self):
        self.assertEqual((tune_io.UNIT, tune_io.SYSCTL_FILE), ("ci-runners-fcd-loop-dio.service", "91-ci-runners-fcd-writeback.conf"))
        env = tune_io.Env(euid=0)
        self.assertEqual((str(env.state), str(env.libexec)), ("/var/lib/ci-runners-fcd-tune", "/usr/local/libexec/ci-runners-fcd"))

    def test_names_json_beside_it(self):
        with tempfile.TemporaryDirectory(prefix="tune-io-names-") as tmp:
            here = Path(__file__).resolve().parent
            (Path(tmp) / "tune_io.py").write_text((here / "tune_io.py").read_text())
            (Path(tmp) / "ci_names.py").write_text((here.parent / "ci_names.py").read_text())
            (Path(tmp) / "names.json").write_text(json.dumps(tune_io.ci_names.derive("acme").dump()))
            spec = importlib.util.spec_from_file_location("tune_io_names_copy", Path(tmp) / "tune_io.py")
            copy = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(copy)
        self.assertEqual((copy.UNIT, copy.SYSCTL_FILE), ("acme-fcd-loop-dio.service", "91-acme-fcd-writeback.conf"))
        env = copy.Env(euid=0)
        self.assertEqual((str(env.state), str(env.libexec)), ("/var/lib/acme-fcd-tune", "/usr/local/libexec/acme-fcd"))
        self.assertIn("Before=acme-fcd.service", copy.unit_text(env).splitlines())


if __name__ == "__main__":
    unittest.main()
