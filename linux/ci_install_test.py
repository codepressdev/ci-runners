"""install.sh (ci_install.py): the dry-run tree of the example config, idempotence, refusals before any change, and the
order a real install runs in.

The expected tree is checked in under install_expected/: plan.txt (what the dry run prints) and tree/ (every file it
writes under --root). After a deliberate change, rewrite it with
    CI_INSTALL_UPDATE_EXPECTED=1 python3 -m unittest ci_install_test
and review the diff.
"""

import contextlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import ci_install
import ci_names

HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent
EXAMPLE = PACKAGE / "config.example.json"
EXPECTED = HERE / "install_expected"


def shell_default(path, variable):
    """The value a shell script gives `variable` in its first plain assignment: `v=value` or, for
    `v=${OVERRIDE:-value}`, the default. (names_live_test.py, which the public tree leaves out, has the same.)"""
    for line in Path(path).read_text().splitlines():
        match = re.fullmatch(rf"{re.escape(variable)}=(\S+?)(?:\s+#.*)?", line.strip())
        if match:
            value = match[1].strip("\"'")
            override = re.fullmatch(r"\$\{[A-Z_]+:-(.*)\}", value)
            return override[1] if override else value
    raise ValueError(f"{path}: no {variable}=")


# Settings the component installers read from the environment; a dry run must not pick up the caller's.
FCD_ENV = ("FCD_ROOT", "FCD_VOLUME_FILE", "FCD_VOLUME_DEVICE")


def clean_env():
    return mock.patch.dict(os.environ, {key: "" for key in FCD_ENV}, clear=False)


def dry_run(config, root, *extra):
    out, err = io.StringIO(), io.StringIO()
    with clean_env(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        for key in FCD_ENV:
            os.environ.pop(key, None)
        status = ci_install.main(["--config", str(config), "--dry-run", "--root", str(root), *extra])
    return status, out.getvalue(), err.getvalue()


def tree(root):
    root = Path(root)
    return {str(path.relative_to(root)): path.read_text() for path in sorted(root.rglob("*")) if path.is_file()}


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ci-install-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def config(self, raw, name="config.json"):
        path = self.tmp / name
        path.write_text(json.dumps(raw))
        return path


class ExpectedTreeTest(Case):
    def test_the_example_config_gives_the_checked_in_tree(self):
        status, out, err = dry_run(EXAMPLE, self.tmp / "root")
        self.assertEqual(status, 0, err)
        got = tree(self.tmp / "root")
        if os.environ.get("CI_INSTALL_UPDATE_EXPECTED") == "1":
            shutil.rmtree(EXPECTED, ignore_errors=True)
            shutil.copytree(self.tmp / "root", EXPECTED / "tree")
            (EXPECTED / "plan.txt").write_text(out)
        self.assertEqual(out, (EXPECTED / "plan.txt").read_text())
        self.assertEqual(got, tree(EXPECTED / "tree"))

    def test_the_plan_runs_bootstrap_then_the_installers_in_order(self):
        _status, out, _err = dry_run(EXAMPLE, self.tmp / "root")
        order = [step for step in ("bootstrap.py", "install-fcd.sh", "install-scheduler.sh", "install-hostcache.sh",
                                   "install-route-guard.sh", "install-uplink-watch.sh") if step in out]
        self.assertEqual(order, ["bootstrap.py", "install-fcd.sh", "install-scheduler.sh", "install-hostcache.sh",
                                 "install-route-guard.sh", "install-uplink-watch.sh"])
        self.assertLess(out.index("useradd"), out.index("ci-server/config.json 0600"))  # the owner exists first
        settings = tree(self.tmp / "root")["etc/default/acme-hostcache"]
        self.assertIn("HOSTCACHE_CACHE_REPOSITORY_IDS=", settings)
        self.assertIn("UPLINK_WATCH_IFACE=", tree(self.tmp / "root")["etc/default/acme-uplink-watch"])

    def test_a_second_run_changes_nothing(self):
        dry_run(EXAMPLE, self.tmp / "root")
        before = tree(self.tmp / "root")
        status, out, _err = dry_run(EXAMPLE, self.tmp / "root")
        self.assertEqual(status, 0)
        self.assertNotIn("\nwrite ", "\n" + out)
        self.assertEqual(tree(self.tmp / "root"), before)

    def test_an_existing_image_skips_bootstrap_and_an_existing_user_is_kept(self):
        root = self.tmp / "root"
        names = ci_names.from_config(json.loads(EXAMPLE.read_text()))
        image = root / f"{names.firecracker_state.lstrip('/')}-pool/assets/rootfs.ext4"
        image.parent.mkdir(parents=True)
        image.write_text("image")
        (root / "etc").mkdir()
        (root / "etc/group").write_text(f"{names.group}:x:990:\n")
        # bootstrap.py --host-setup makes the user with no home; the user services need one.
        (root / "etc/passwd").write_text(f"{names.user}:x:990:990::/nonexistent:/usr/sbin/nologin\n")
        _status, out, _err = dry_run(EXAMPLE, root)
        self.assertIn("skip  bootstrap (skipped: an image exists)", out)
        self.assertNotIn("bootstrap.py", out)
        self.assertNotIn("groupadd", out)
        self.assertNotIn("useradd", out)
        self.assertIn(f"usermod --home /home/{names.user} {names.user}", out)


class RefusalTest(Case):
    def refuse(self, raw):
        touched = []
        with mock.patch.object(ci_install.Facts, "read", side_effect=lambda *a: touched.append("facts")), \
                mock.patch.object(ci_install.Machine, "write", side_effect=lambda *a: touched.append("write")), \
                mock.patch.object(ci_install.Machine, "run", side_effect=lambda *a: touched.append("run")):
            status, out, err = dry_run(self.config(raw), self.tmp / "root")
        self.assertEqual(touched, [])
        self.assertFalse((self.tmp / "root").exists())
        self.assertEqual(status, 2)
        self.assertIn("nothing on this machine was changed", err)
        return err

    def test_a_config_failing_the_schema_is_refused_naming_the_field(self):
        example = json.loads(EXAMPLE.read_text())
        for change, field in (({"host": {**example.get("host", {}), "image_copy": "fast"}}, "host.image_copy"),
                              ({"repositorys": ["acme/widgets"]}, "repositorys"),
                              ({"name_prefix": "Acme"}, "name_prefix"),
                              ({"uplink_watch": {"iface": "en 0"}}, "uplink_watch.iface")):
            with self.subTest(field=field):
                err = self.refuse({**example, **change})
                self.assertIn(f"install: config: {field} ", err)
        without = {key: value for key, value in example.items() if key != "route_guard"}
        self.assertIn("install: config: route_guard is required", self.refuse(without))

    def test_a_contradictory_host_mode_is_refused_with_its_code(self):
        example = json.loads(EXAMPLE.read_text())
        controller_beside_local = {**example, "host": {**example["host"], "mode": "controller"}}
        for raw, code in ((controller_beside_local, "controller_mode_local_class"),
                          (controller_config("pool"), "pool_mode_without_local_class"),
                          ({**example, "host": {**example["host"], "mode": "edge"}}, "host.mode")):
            with self.subTest(code=code):
                self.assertIn(code, self.refuse(raw))

    def test_the_host_caches_need_repository_ids(self):
        example = json.loads(EXAMPLE.read_text())
        raw = {key: value for key, value in example.items() if key != "hostcache"}
        raw["repositories"] = ["acme/widgets"]
        err = self.refuse(raw)
        self.assertIn("hostcache.repository_ids missing_hostcache_repository_ids", err)
        raw["repositories"] = [{"repository": "acme/widgets", "repository_id": 1001},
                               {"repository": "acme/gadgets", "repository_id": 1002}]
        self.assertEqual(ci_install.hostcache_repository_ids(raw), [1001, 1002])

    def test_root_is_for_dry_runs_and_a_real_install_needs_root(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ci_install.main(["--config", str(EXAMPLE), "--root", str(self.tmp)]), 2)
        self.assertIn("root_needs_dry_run", err.getvalue())
        with mock.patch.object(ci_install.sys, "platform", "darwin"), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ci_install.main(["--config", str(EXAMPLE)]), 2)
        self.assertIn("install.sh is not available on macOS", err.getvalue())
        with mock.patch.object(ci_install.sys, "platform", "linux"), \
                mock.patch.object(ci_install.os, "geteuid", return_value=1000), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ci_install.main(["--config", str(EXAMPLE)]), 2)
        self.assertIn("root_required", err.getvalue())


def controller_config(mode="controller"):
    """The example as a controller-only deployment: every class a plugin provider's, no host caches. `mode`: its
    host.mode (None: unset, which the plugin-only classes resolve to controller)."""
    raw = json.loads(EXAMPLE.read_text())
    raw.pop("hostcache")
    raw.pop("install")
    raw["host"] = {} if mode is None else {"mode": mode}
    raw["providers"] = {"plugins": [{"module": "spot_fleet", "provider": "spot", "settings": {}}]}
    raw["classes"] = [{"name": "spot-x", "provider": "spot", "placement_class": "spot-x",
                       "labels": ["self-hosted", "Linux", "X64", "spot-x"]}]
    raw["route_guard"] = {"enabled": False, "classes": ["spot-x"], "known_classes": ["spot-x"],
                          "route_variables": {"RUNNER_LINUX_SMALL": "spot-x"}}
    return raw


class ControllerOnlyTest(Case):
    # Every word of a plan line that belongs to a pool host's VM side: fcd, the image, the host caches, the VM slice,
    # IPv4 forwarding and the kvm group.
    VM_HOST = re.compile(r"fcd|bootstrap|hostcache|\.slice|ip-forward|ip_forward|kvm|polkit")

    def plan_of(self, raw):
        status, out, err = dry_run(self.config(raw), self.tmp / "root")
        self.assertEqual(status, 0, err)
        return out

    def test_a_controller_only_plan_has_no_vm_host_step_and_still_installs_scheduler_and_guard(self):
        out = self.plan_of(controller_config())
        acted = [line for line in out.splitlines() if line.startswith(("run ", "write", "keep "))]
        self.assertEqual([line for line in acted if self.VM_HOST.search(line)], [])
        self.assertIn("skip  vm host (controller-only host: no kvm group, VM slice, IPv4 forwarding, host caches, "
                      "image or fcd)", out)
        order = [step for step in ("useradd", "enable-linger", "ci-server/config.json", "install-scheduler.sh",
                                   "install-route-guard.sh", "install-uplink-watch.sh") if step in out]
        self.assertEqual(order, ["useradd", "enable-linger", "ci-server/config.json", "install-scheduler.sh",
                                 "install-route-guard.sh", "install-uplink-watch.sh"])
        self.assertEqual(sorted(path for path in tree(self.tmp / "root") if self.VM_HOST.search(path)), [])
        self.assertIn("home/acme/.config/systemd/user/ci-server-scheduler.service", tree(self.tmp / "root"))
        self.assertIn("home/acme/.config/systemd/user/ci-server-route-guard.service", tree(self.tmp / "root"))

    def test_plugin_only_classes_without_host_mode_plan_the_same(self):
        explicit = self.plan_of(controller_config())
        shutil.rmtree(self.tmp / "root")
        self.assertEqual(self.plan_of(controller_config(None)), explicit)

    def test_configured_polkit_units_are_still_written(self):
        raw = controller_config()
        raw["install"] = {"polkit_units": ["acme-extra.service"]}
        self.plan_of(raw)
        self.assertIn('"acme-extra.service"', tree(self.tmp / "root")["etc/polkit-1/rules.d/50-acme-ci-runners.rules"])

    def test_a_leftover_bootstrap_work_directory_does_not_refuse_a_controller(self):
        work = self.tmp / "work"
        (work / "build").mkdir(parents=True)
        actions = ci_install.plan(controller_config(), ci_install.Facts(False, False, None, False), env={},
                                  work=str(work))
        self.assertFalse(any(isinstance(a, ci_install.Step) and "bootstrap" in " ".join(a.argv) for a in actions))

    def test_a_pool_config_plans_exactly_the_checked_in_plan_with_or_without_host_mode(self):
        """The negative golden: install_expected/plan.txt is the plan the example gave before controller-only mode
        existed, and a local-class config with host.mode pool, or with no host.mode, still gives it byte for byte."""
        example = json.loads(EXAMPLE.read_text())
        self.assertEqual(example["host"]["mode"], "pool")
        unset = {**example, "host": {k: v for k, v in example["host"].items() if k != "mode"}}
        for raw in (example, unset):
            with self.subTest(mode=raw["host"].get("mode")):
                shutil.rmtree(self.tmp / "root", ignore_errors=True)
                self.assertEqual(self.plan_of(raw), (EXPECTED / "plan.txt").read_text())
                got, want = tree(self.tmp / "root"), tree(EXPECTED / "tree")
                config = "home/acme/ci-server/config.json"
                self.assertEqual(json.loads(got.pop(config)), raw)
                want.pop(config)
                self.assertEqual(got, want)


class FakeMachine(ci_install.Machine):
    def __init__(self, root, fail=None):
        super().__init__(root)
        self.events, self.fail = [], fail

    def write(self, file, text):
        self.events.append(("write", file.path))
        super().write(file, text)

    def run(self, step, package):
        self.events.append(("run", step.what))
        if step.what == self.fail:
            raise ci_install.InstallError("step_failed", step.what)


class RealInstallTest(Case):
    def test_a_real_install_writes_only_its_own_files_and_runs_each_installer(self):
        raw = json.loads(EXAMPLE.read_text())
        names = ci_names.from_config(raw)
        actions = ci_install.plan(raw, ci_install.Facts(False, False, None, False), env={})
        machine = FakeMachine(self.tmp)
        ci_install.apply(actions, machine, PACKAGE, dry_run=False, out=lambda line: None)
        written = [path for kind, path in machine.events if kind == "write"]
        self.assertIn(f"{names.root}/config.json", written)
        self.assertNotIn(f"/etc/systemd/system/{names.fcd_unit}", written)  # install-fcd.sh writes that one
        ran = [what for kind, what in machine.events if kind == "run"]
        self.assertEqual([what for what in ran if what in ("bootstrap", "fcd", "scheduler", "hostcache", "route guard",
                                                           "uplink watch")],
                         ["bootstrap", "fcd", "scheduler", "hostcache", "route guard", "uplink watch"])

    def test_a_failed_step_stops_the_install(self):
        raw = json.loads(EXAMPLE.read_text())
        actions = ci_install.plan(raw, ci_install.Facts(True, True, "/home/acme", True), env={})
        machine = FakeMachine(self.tmp, fail="fcd")
        with self.assertRaises(ci_install.InstallError):
            ci_install.apply(actions, machine, PACKAGE, dry_run=False, out=lambda line: None)
        self.assertNotIn(("run", "scheduler"), machine.events)

    def test_a_settings_file_keeps_lines_it_does_not_own(self):
        file = ci_install.File("/etc/default/acme-hostcache", "HOSTCACHE_CACHE_MAX_GIB=100\n",
                               merge_keys=("HOSTCACHE_CACHE_MAX_GIB",))
        self.assertEqual(ci_install.merged("HOSTCACHE_SEED=/srv/seed\nHOSTCACHE_CACHE_MAX_GIB=150\n", file),
                         "HOSTCACHE_SEED=/srv/seed\nHOSTCACHE_CACHE_MAX_GIB=100\n")

    def test_sudoers_is_written_only_for_configured_commands(self):
        raw = json.loads(EXAMPLE.read_text())
        raw["install"] = {**raw.get("install", {}), "sudo_commands": ["/usr/bin/systemctl restart acme-fcd.service"]}
        status, _out, err = dry_run(self.config(raw), self.tmp / "root")
        self.assertEqual(status, 0, err)
        sudoers = tree(self.tmp / "root")["etc/sudoers.d/acme-ci-runners"]
        self.assertIn("acme ALL=(root) NOPASSWD: /usr/bin/systemctl restart acme-fcd.service", sudoers)
        raw["install"]["sudo_commands"] = []
        _status, out, _err = dry_run(self.config(raw), self.tmp / "root")
        self.assertIn("remove /etc/sudoers.d/acme-ci-runners", out)
        self.assertNotIn("etc/sudoers.d/acme-ci-runners", tree(self.tmp / "root"))


class RecordingMachine(ci_install.Machine):
    """The real machine (root /), seen through `existing`: every write and remove is recorded, none is made."""

    def __init__(self, existing):
        super().__init__(Path("/"))
        self.existing, self.events = existing, []

    def read(self, path):
        return self.existing.get(path)

    def mode(self, path):
        return None

    def write(self, file, text):
        self.events.append(("write", file.path))

    def remove(self, path):
        self.events.append(("remove", path))

    def run(self, step, package):
        self.events.append(("run", step.what))


class DryRunTest(Case):
    def test_a_dry_run_without_root_writes_and_removes_nothing_but_prints_the_plan(self):
        raw = json.loads(EXAMPLE.read_text())
        raw["install"] = {**raw.get("install", {}), "sudo_commands": []}
        actions = ci_install.plan(raw, ci_install.Facts(False, False, None, False), env={})
        machine = RecordingMachine({"/etc/sudoers.d/acme-ci-runners": "acme ALL=(root) NOPASSWD: /bin/true\n"})
        lines = []
        ci_install.apply(actions, machine, PACKAGE, dry_run=True, out=lines.append)
        self.assertEqual(machine.events, [])
        names = ci_names.from_config(raw)
        self.assertIn(f"write {names.root}/config.json 0600 {names.user}:{names.group} (install.sh)", lines)
        self.assertIn(f"write /etc/systemd/system/{names.fcd_unit} 0644 root:root (install-fcd.sh)", lines)
        self.assertIn("remove /etc/sudoers.d/acme-ci-runners (install.sudo_commands is empty)", lines)

    def test_main_without_root_dry_runs_against_this_machine_and_changes_nothing(self):
        touched = []
        out, err = io.StringIO(), io.StringIO()
        with clean_env(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(ci_install.Machine, "write", lambda *a: touched.append("write")), \
                mock.patch.object(ci_install.Machine, "remove", lambda *a: touched.append("remove")), \
                mock.patch.object(ci_install.Machine, "run", lambda *a: touched.append("run")):
            status = ci_install.main(["--config", str(EXAMPLE), "--dry-run"])
        self.assertEqual(status, 0, err.getvalue())
        self.assertEqual(touched, [])
        self.assertIn("write /home/acme/ci-server/config.json", out.getvalue())
        self.assertTrue(out.getvalue().endswith("install: done (dry run: nothing changed)\n"))


class ComponentInstallersTest(unittest.TestCase):
    """The dry run predicts the files the component installers write; these are the settings it predicts them from."""

    def test_the_paths_and_substitutions_are_the_installers_own(self):
        self.assertEqual(shell_default(HERE / "fcd/install-fcd.sh", "root"), ci_install.FCD_ROOT)
        self.assertEqual(shell_default(HERE / "fcd/install-fcd.sh", "volume"), ci_install.FCD_VOLUME_FILE)
        for script, line in (("fcd/install-fcd.sh", "sed \"s|@ROOT@|$root|g\""),
                             ("install-scheduler.sh", "sed \"s|@ROOT@|$root|g\""),
                             ("install-route-guard.sh", "sed \"s|@ROOT@|$root|g\""),
                             ("install-uplink-watch.sh", "sed \"s|@LIBDIR@|$libdir|g\""),
                             ("install-scheduler.sh", "unit_dir=$HOME/.config/systemd/user"),
                             ("install-route-guard.sh", "unit_dir=$HOME/.config/systemd/user"),
                             ("hostcache/install-hostcache.sh", "> /etc/systemd/system/ci-hostcache@.service")):
            with self.subTest(script=script, line=line):
                self.assertIn(line, (HERE / script).read_text())

    def test_the_mount_unit_name_is_systemd_escapes(self):
        self.assertEqual(ci_install.mount_unit_name("/var/lib/fcd"), "var-lib-fcd.mount")
        self.assertEqual(ci_install.mount_unit_name("/srv/ci-fcd"), "srv-ci\\x2dfcd.mount")


if __name__ == "__main__":
    unittest.main()
