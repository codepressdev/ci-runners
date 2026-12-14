"""ci_names: the default names, the names a prefix derives, overrides, refusals, names.json and the CLI."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import ci_names

HERE = Path(__file__).resolve().parent


def refusal(callable_, *args):
    try:
        callable_(*args)
    except ci_names.NamesError as error:
        return error.code
    return None


class DeriveTest(unittest.TestCase):
    def test_the_defaults_are_the_ci_runners_names(self):
        names = ci_names.DEFAULT
        self.assertEqual(names.prefix, "ci-runners")
        self.assertEqual((names.user, names.group, names.title), ("ci-runners", "ci-runners", "Self-hosted"))
        # "ci" is already a word of the prefix, so the label prefix is the prefix itself.
        self.assertEqual(names.label_prefix, "ci-runners")
        self.assertEqual(names.label("small"), "ci-runners-small")
        self.assertEqual((names.slice, names.control_slice), ("cirunners.slice", "cirunners-control.slice"))
        self.assertEqual(names.root, "/home/ci-runners/ci-server")
        self.assertEqual(names.fcd_unit, "ci-runners-fcd.service")
        self.assertEqual(names.fcd_libexec, "/usr/local/libexec/ci-runners-fcd")
        self.assertEqual(names.uplink_state, "ci-runners-uplink-watch")
        self.assertEqual(names.user_agent, "ci-runners-route-guard")
        self.assertEqual(ci_names.from_config({}), names)
        self.assertEqual(ci_names.from_config(None), names)

    def test_a_prefix_without_a_ci_word_gets_one_in_its_labels_and_slices(self):
        names = ci_names.derive("codepress", {"title": "CodePress"})
        self.assertEqual((names.user, names.group, names.title), ("codepress", "codepress", "CodePress"))
        self.assertEqual(names.label_prefix, "codepress-ci")
        self.assertEqual(names.label("medium"), "codepress-ci-medium")
        self.assertEqual((names.slice, names.control_slice), ("codepressci.slice", "codepressci-control.slice"))
        self.assertEqual(names.root, "/home/codepress/ci-server")
        self.assertEqual((names.fcd_unit, names.fcd_tag), ("codepress-fcd.service", "codepress-fcd"))
        self.assertEqual(names.fcd_tune_unit, "codepress-fcd-loop-dio.service")
        self.assertEqual(names.fcd_sysctl_file, "91-codepress-fcd-writeback.conf")
        self.assertEqual(names.firecracker_unit_prefix, "codepress-fc-")
        self.assertEqual(names.firecracker_state, "/var/lib/codepress-firecracker")
        self.assertEqual(names.image_run_root, "/run/codepress-fc-image")
        self.assertEqual(names.hostcache_env_file, "/etc/default/codepress-hostcache")
        self.assertEqual(names.user_agent, "codepress-ci-route-guard")
        self.assertEqual(ci_names.from_config({"name_prefix": "codepress", "names": {"title": "CodePress"}}), names)

    def test_overrides_replace_one_name_and_what_follows_from_the_user(self):
        names = ci_names.derive("acme", {"user": "builder", "slice": "builds.slice", "title": "Acme Builds"})
        self.assertEqual((names.user, names.group), ("builder", "builder"))
        self.assertEqual(names.root, "/home/builder/ci-server")
        self.assertEqual(names.slice, "builds.slice")
        self.assertEqual(names.control_slice, "acmeci-control.slice")
        self.assertEqual(names.fcd_unit, "acme-fcd.service")
        self.assertEqual(ci_names.derive("acme", {"group": "kvm-users"}).group, "kvm-users")
        self.assertEqual(ci_names.derive("acme", {"root": "/srv/ci"}).root, "/srv/ci")

    def test_refusals_are_named(self):
        for prefix in ("Acme", "acme_ci", "-acme", "acme-", "a" * 25, "", 7, None):
            with self.subTest(prefix=prefix):
                self.assertEqual(refusal(ci_names.derive, prefix), "invalid_name_prefix")
        for overrides in ({"bogus": "x"}, {"prefix": "acme"}):
            with self.subTest(overrides=overrides):
                self.assertEqual(refusal(ci_names.derive, "acme", overrides), "unknown_name")
        self.assertEqual(refusal(ci_names.derive, "acme", ["user"]), "invalid_names")
        for overrides in ({"slice": "acme"}, {"control_slice": "acme.scope"}, {"fcd_unit": "acme-fcd"},
                          {"fcd_libexec": "usr/local/libexec/acme"}, {"root": "/home/../etc"}, {"user": "a b"},
                          {"user": ""}, {"title": "x" * 41}, {"title": "Acme\nExecStart=/bin/sh"}, {"group": 5},
                          {"fcd_tag": "acme;rm"}):
            with self.subTest(overrides=overrides):
                self.assertEqual(refusal(ci_names.derive, "acme", overrides), "invalid_name")
        self.assertEqual(refusal(ci_names.from_config, {"name_prefix": "Bad Name"}), "invalid_name_prefix")


class InstalledTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="names-installed-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_without_a_names_file_the_defaults(self):
        self.assertEqual(ci_names.installed(self.dir), ci_names.DEFAULT)

    def test_the_names_an_installer_wrote(self):
        acme = ci_names.derive("acme", {"title": "Acme", "user": "builder"})
        (self.dir / ci_names.NAMES_FILE).write_text(json.dumps(acme.dump()))
        self.assertEqual(ci_names.installed(self.dir), acme)

    def test_a_bad_names_file_is_refused_never_replaced_by_the_defaults(self):
        acme = ci_names.derive("acme").dump()
        bad = {
            "not JSON": ("{", "invalid_names_file"),
            "not an object": ("[]", "invalid_names_file"),
            "a name missing": (json.dumps({k: v for k, v in acme.items() if k != "slice"}), "invalid_names_file"),
            "an unknown name": (json.dumps({**acme, "extra": "x"}), "invalid_names_file"),
            "a refused name": (json.dumps({**acme, "slice": "acme"}), "invalid_name"),
            "a refused prefix": (json.dumps({**acme, "prefix": "Acme"}), "invalid_name_prefix"),
        }
        for case, (text, code) in bad.items():
            with self.subTest(case=case):
                (self.dir / ci_names.NAMES_FILE).write_text(text)
                self.assertEqual(refusal(ci_names.installed, self.dir), code)


class RenderTest(unittest.TestCase):
    def test_placeholders_become_names_and_extra_values(self):
        names = ci_names.derive("acme")
        text = "Slice={{slice}}\nUser={{user}}\nX={{extra}}\nKeep=@ROOT@ %i ${HOME}\n"
        self.assertEqual(ci_names.render(text, names, {"extra": "1"}),
                         "Slice=acmeci.slice\nUser=acme\nX=1\nKeep=@ROOT@ %i ${HOME}\n")

    def test_an_unknown_placeholder_is_refused(self):
        self.assertEqual(refusal(ci_names.render, "Slice={{slcie}}\n", ci_names.DEFAULT), "unknown_placeholder")

    def test_every_unit_template_renders_completely(self):
        names = ci_names.derive("acme", {"title": "Acme"})
        units = ci_names.units(names)
        self.assertEqual(sorted(units), sorted(["ci-server-scheduler.service", "ci-server-scheduler-recover.service",
                                                "ci-server-scheduler-recover.timer", "ci-server-route-guard.service",
                                                "ci-server-uplink-watch.service", "ci-server-uplink-watch.timer",
                                                "acme-fcd.service", "ci-hostcache@.service"]))
        for name, text in units.items():
            with self.subTest(unit=name):
                self.assertNotIn("{{", text)
                lines = text.splitlines()
                self.assertTrue(any(line.startswith("Description=Acme ") for line in lines))
                self.assertFalse(any(line.startswith("Documentation=") for line in lines))
        self.assertIn("Slice=acmeci-control.slice", units["ci-server-scheduler.service"].splitlines())
        self.assertIn("Slice=acmeci-control.slice", units["ci-server-scheduler-recover.service"].splitlines())
        self.assertIn("ExecStart=/usr/bin/python3 -I /usr/local/libexec/acme-fcd/fcd.py serve",
                      units["acme-fcd.service"].splitlines())
        self.assertIn("User=acme", units["ci-hostcache@.service"].splitlines())
        self.assertIn("StateDirectory=acme-uplink-watch", units["ci-server-uplink-watch.service"].splitlines())


class CliTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="names-cli-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.config = self.dir / "config.json"
        self.config.write_text(json.dumps({"repositories": ["acme/widgets"], "name_prefix": "acme",
                                           "names": {"title": "Acme"}}))

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ci_names.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_json_and_get(self):
        code, out, _ = self.main("json", "--config", str(self.config))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), ci_names.derive("acme", {"title": "Acme"}).dump())
        self.assertEqual(self.main("get", "slice", "--config", str(self.config))[:2], (0, "acmeci.slice\n"))
        self.assertEqual(self.main("get", "slice")[:2], (0, "cirunners.slice\n"))

    def test_render_and_units(self):
        template = self.dir / "x.service"
        template.write_text("Description={{title}} x\nExecStart={{fcd_libexec}}/{{tool}}\n")
        code, out, _ = self.main("render", str(template), "--config", str(self.config), "--set", "tool=fcd.py")
        self.assertEqual((code, out), (0, "Description=Acme x\nExecStart=/usr/local/libexec/acme-fcd/fcd.py\n"))
        code, out, _ = self.main("units", str(self.dir / "units"), "--config", str(self.config))
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in (self.dir / "units").iterdir()),
                         sorted(name for name in ci_names.units(ci_names.derive("acme", {"title": "Acme"}))))

    def test_refusals_exit_1_with_the_code(self):
        bad = self.dir / "bad.json"
        bad.write_text(json.dumps({"name_prefix": "acme", "names": {"slcie": "x.slice"}}))
        for argv, code in ((("json", "--config", str(bad)), "unknown_name"),
                           (("json", "--config", str(self.dir / "absent.json")), "missing_config"),
                           (("render", str(self.dir / "absent.service")), "absent.service")):
            with self.subTest(argv=argv):
                status, out, err = self.main(*argv)
                self.assertEqual((status, out), (1, ""))
                self.assertIn(code, err)
        template = self.dir / "y.service"
        template.write_text("X={{nope}}\n")
        status, _, err = self.main("render", str(template))
        self.assertEqual(status, 1)
        self.assertIn("unknown_placeholder", err)

    def test_it_runs_isolated_as_installers_run_it(self):
        out = subprocess.run([sys.executable, "-I", str(HERE / "ci_names.py"), "get", "fcd_unit", "--config",
                              str(self.config)], capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout, "acme-fcd.service\n")


if __name__ == "__main__":
    unittest.main()
