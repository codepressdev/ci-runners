import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import ci_names
import maintenance_hold

T0 = 1_800_000_000.0
HERE = Path(__file__).resolve().parent


class HoldCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hold-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def cli(self, *argv, now=T0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = maintenance_hold.main(["--root", str(self.root), *argv], now=lambda: now, out=out)
        return code, out.getvalue() + err.getvalue()


class CliTests(HoldCase):
    def test_hold_then_release_round_trip(self):
        code, text = self.cli("hold", "--reason", "imgswap", "--max", "30m")
        self.assertEqual(code, 0)
        self.assertIn("maintenance hold set: reason=imgswap, expires", text)
        self.assertIn("(in 30 min)", text)
        data = json.loads(maintenance_hold.path(self.root).read_text())
        self.assertEqual(data, {"reason": "imgswap", "started_at": T0, "max_s": 1800.0})
        self.assertEqual(oct(maintenance_hold.path(self.root).stat().st_mode & 0o777), "0o600")
        self.assertEqual(maintenance_hold.read(self.root, T0 + 1799)[0], "active")
        self.assertEqual(maintenance_hold.read(self.root, T0 + 1800)[0], "expired")
        self.assertEqual([p.name for p in maintenance_hold.path(self.root).parent.iterdir()], ["hold.json"])
        code, text = self.cli("status", now=T0 + 60)
        self.assertIn("active: reason=imgswap", text)
        code, text = self.cli("release")
        self.assertEqual(code, 0)
        self.assertIn("released (active, reason=imgswap)", text)
        self.assertEqual(maintenance_hold.read(self.root, T0), ("none", None, None))
        code, text = self.cli("release")  # idempotent
        self.assertEqual(code, 0)
        self.assertIn("nothing to release", text)

    def test_the_default_is_thirty_minutes_and_a_second_hold_replaces_the_first(self):
        self.cli("hold", "--reason", "fcd-restart")
        self.assertEqual(maintenance_hold.active(self.root, T0).max_s, 1800.0)
        code, text = self.cli("hold", "--reason", "fcd-restart", "--max", "1h", now=T0 + 600)
        self.assertEqual(code, 0)
        self.assertIn("replaced", text)
        self.assertEqual(maintenance_hold.active(self.root, T0 + 600).expires_at, T0 + 600 + 3600)

    def test_a_max_above_the_ceiling_or_not_positive_is_refused_and_writes_nothing(self):
        for value in ("61m", "2h", "3601", "0"):
            with self.subTest(value):
                code, text = self.cli("hold", "--reason", "imgswap", "--max", value)
                self.assertEqual(code, 2)
                self.assertIn("refused", text)
                self.assertFalse(maintenance_hold.path(self.root).exists())

    def test_durations(self):
        for text, seconds in (("30m", 1800), ("1h", 3600), ("90s", 90), ("600", 600), ("1.5m", 90)):
            self.assertEqual(maintenance_hold.duration(text), seconds)
        with self.assertRaises(Exception):
            maintenance_hold.duration("soon")

    def test_the_installed_wrapper_runs_the_module(self):
        env = {**os.environ, "CI_SERVER_ROOT": str(self.root)}
        done = subprocess.run([str(HERE / "ci-maint"), "status"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("no maintenance hold", done.stdout)


class DefaultRootTests(unittest.TestCase):
    @staticmethod
    def fresh(env):
        """maintenance_hold imported anew under `env`: DEFAULT_ROOT is read at import."""
        with mock.patch.dict(os.environ, env, clear=True):
            spec = importlib.util.spec_from_file_location("maintenance_hold_fresh", HERE / "maintenance_hold.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module

    def test_the_default_root_is_ci_server_root_else_the_default_names_root(self):
        self.assertEqual(self.fresh({}).DEFAULT_ROOT, Path(ci_names.DEFAULT.root))
        self.assertEqual(self.fresh({"CI_SERVER_ROOT": "/srv/ci"}).DEFAULT_ROOT, Path("/srv/ci"))


class ReadTests(HoldCase):
    def write(self, text):
        path = maintenance_hold.path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_anything_but_a_well_formed_hold_inside_its_window_is_no_hold(self):
        good = {"reason": "imgswap", "started_at": T0, "max_s": 600}
        cases = {
            "{": "unparseable",
            "[]": "not_an_object",
            json.dumps({**good, "reason": " "}): "no_reason",
            json.dumps({**good, "max_s": "600"}): "bad_times",
            json.dumps({**good, "started_at": True}): "bad_times",
            json.dumps({**good, "max_s": 3601}): "max_s_out_of_range:3601",
            json.dumps({**good, "max_s": 0}): "max_s_out_of_range:0",
            json.dumps({**good, "started_at": T0 + 61}): "started_in_future",
        }
        for text, why in cases.items():
            with self.subTest(text):
                self.write(text)
                self.assertEqual(maintenance_hold.read(self.root, T0), ("invalid", None, why))
                self.assertIsNone(maintenance_hold.active(self.root, T0))
        self.write(json.dumps(good))
        self.assertEqual(maintenance_hold.read(self.root, T0)[0], "active")
        self.assertEqual(maintenance_hold.read(self.root, T0 + 600)[0], "expired")
        self.assertIsNone(maintenance_hold.active(self.root, T0 + 600))


if __name__ == "__main__":
    unittest.main()
