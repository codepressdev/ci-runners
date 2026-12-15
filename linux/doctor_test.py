"""doctor: each check on a fake machine, its fix, and the exit status."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import ci_names
import doctor

HERE = Path(__file__).resolve().parent
EXAMPLE = json.loads((HERE.parent / "config.example.json").read_text())
NAMES = ci_names.from_config(EXAMPLE)


class FakeSystem(doctor.System):
    """A healthy small host for the example config; each test breaks one thing."""

    def __init__(self):
        self.uid = 0
        self.has_kvm = True
        self.paths = {f"{NAMES.fcd_libexec}/firecracker", f"/sys/class/net/{(EXAMPLE.get('uplink_watch') or {}).get('iface', 'eth0')}"}
        self.firecracker = "Firecracker v1.17.0\n"
        self.xfs = "meta-data=/dev/loop0 ... reflink=1 bigtime=1\n"
        self.slices = {NAMES.slice}
        self.forward = True
        self.memory = 15.6
        self.addrs = ["192.0.2.10"]
        self.installed = {"acme/widgets": 200}
        self.permissions = {"actions": "read", "administration": "write", "actions_variables": "write"}
        self.key_ok = True
        self.health = 200
        self.listening = ""
        self.cmdlines = {}
        self.writes, self.runs = {}, []

    def euid(self):
        return self.uid

    def kvm(self):
        return self.has_kvm

    def exists(self, path):
        return str(path) in self.paths

    def capture(self, argv):
        if argv[-1] == "--version":
            return 0, self.firecracker
        if argv[0] == "xfs_info":
            return (0, self.xfs) if self.xfs else (1, "")
        if argv[0] == "ss":
            return 0, self.listening
        return 127, ""

    def cmdline(self, pid):
        return self.cmdlines.get(pid, "")

    def slice_exists(self, name):
        return name in self.slices

    def ip_forward(self):
        return self.forward

    def memory_gib(self):
        return self.memory

    def addresses(self):
        return self.addrs

    def app_jwt(self, app_id, key_path):
        if not self.key_ok:
            raise OSError("no such file")
        return "jwt"

    def github_status(self, path, bearer):
        return self.installed.get(path.split("/repos/")[1].rsplit("/installation")[0], 404)

    def github_get(self, path, bearer):
        status = self.github_status(path, bearer)
        return status, ({"permissions": dict(self.permissions)} if status == 200 else None)

    def http_status(self, url):
        return self.health

    def write(self, path, text, mode=0o644):
        self.writes[str(path)] = text

    def run(self, argv):
        self.runs.append([str(a) for a in argv])


def run_doctor(raw, system, *args):
    tmp = Path(tempfile.mkdtemp(prefix="doctor-"))
    try:
        path = tmp / "config.json"
        path.write_text(json.dumps(raw))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            status = doctor.main(["--config", str(path), *args], system=system)
        return status, out.getvalue()
    finally:
        shutil.rmtree(tmp, True)


def statuses(report):
    return {check["check"]: check["status"] for check in report.checks}


class DoctorTest(unittest.TestCase):
    def check(self, system, name, raw=None):
        report = doctor.doctor(raw or EXAMPLE, system)
        found = [c for c in report.checks if c["check"] == name]
        self.assertTrue(found, f"no {name} check in {statuses(report)}")
        return found[-1], report

    def test_a_healthy_host_passes(self):
        status, out = run_doctor(EXAMPLE, FakeSystem())
        self.assertEqual(status, 0, out)
        self.assertNotIn("FAIL", out)
        for name in ("config", "kvm", "firecracker", "reflink", "slice", "ip_forward", "host_memory", "host_address",
                     "app_key", "app_installed", "delivery", "ports"):
            self.assertIn(f"OK    {name}:", out)

    def test_no_kvm_is_reported_with_its_fix_and_fails(self):
        system = FakeSystem()
        system.has_kvm = False
        status, out = run_doctor(EXAMPLE, system)
        self.assertEqual(status, 1)
        self.assertRegex(out, r"FAIL  kvm: /dev/kvm is missing.*Fix: turn on hardware virtualization")

    def test_an_old_or_missing_firecracker_is_reported_with_its_fix(self):
        system = FakeSystem()
        system.firecracker = "Firecracker v1.10.1\n"
        status, out = run_doctor(EXAMPLE, system)
        self.assertEqual(status, 1)
        self.assertRegex(out, r"FAIL  firecracker: .* is Firecracker v1\.10\.1, older than the minimum v1\.17\. "
                              r"Fix: install Firecracker v1\.17\.\d+ \(bootstrap\.pins\.json\)")
        system.paths.discard(f"{NAMES.fcd_libexec}/firecracker")
        check, _ = self.check(system, "firecracker")
        self.assertEqual(check["status"], "fail")
        self.assertIn("run install.sh", check["fix"])
        system.paths.add(f"{NAMES.fcd_libexec}/firecracker")
        system.firecracker = "Firecracker v1.18.0\n"
        self.assertEqual(self.check(system, "firecracker")[0]["status"], "warn")

    def test_the_app_missing_from_a_repository_is_reported_with_its_fix(self):
        raw = {**EXAMPLE, "repositories": [{"repository": "acme/widgets", "repository_id": 1001},
                                           {"repository": "acme/gadgets", "repository_id": 1002}]}
        status, out = run_doctor(raw, FakeSystem())
        self.assertEqual(status, 1)
        self.assertIn("OK    app_installed: the App is installed on acme/widgets", out)
        self.assertRegex(out, r"FAIL  app_installed: the App is not installed on acme/gadgets\. Fix: open the App's "
                              r"settings, Install App, and add acme/gadgets")

    def test_retry_on_needs_actions_write_and_retry_off_checks_nothing(self):
        ec2 = {**EXAMPLE, "providers": {"plugins": [{"module": "ec2_spot", "provider": "ec2"}]}}
        system = FakeSystem()
        check, report = self.check(system, "retry_permission", ec2)  # retry on by default with ec2_spot
        self.assertEqual(check["status"], "fail")
        self.assertIn("Actions: read on acme/widgets", check["detail"])
        self.assertIn("Read and write", check["fix"])
        self.assertTrue(report.failed)
        system.permissions["actions"] = "write"
        self.assertEqual(self.check(system, "retry_permission", ec2)[0]["status"], "ok")
        system.permissions.pop("actions")
        self.assertIn("no access", self.check(system, "retry_permission", ec2)[0]["detail"])
        for raw in (EXAMPLE, {**ec2, "retry": {"enabled": False}}):
            self.assertNotIn("retry_permission", statuses(doctor.doctor(raw, FakeSystem())))
        self.assertEqual(self.check(FakeSystem(), "retry_permission", {**EXAMPLE, "retry": {"enabled": True}})[0]["status"],
                         "fail")
        # A controller-only host (how an EC2 spot deployment runs) checks it the same way.
        controller = {**controller_config(), "providers": {"plugins": [{"module": "ec2_spot", "provider": "spot"}]}}
        self.assertEqual(self.check(FakeSystem(), "retry_permission", controller)[0]["status"], "fail")
        system.permissions["actions"] = "write"
        self.assertEqual(self.check(system, "retry_permission", controller)[0]["status"], "ok")

    def test_an_unusable_app_key_fails_both_app_checks(self):
        system = FakeSystem()
        system.key_ok = False
        report = doctor.doctor(EXAMPLE, system)
        self.assertEqual((statuses(report)["app_key"], statuses(report)["app_installed"]), ("fail", "fail"))
        self.assertIn("Private keys", [c for c in report.checks if c["check"] == "app_key"][0]["fix"])

    def test_the_slice_and_ip_forward_are_reported_then_fixed(self):
        system = FakeSystem()
        system.slices, system.forward = set(), False
        status, out = run_doctor(EXAMPLE, system)
        self.assertEqual(status, 1)
        self.assertRegex(out, r"FAIL  slice: .*Fix: run doctor --fix")
        self.assertRegex(out, r"FAIL  ip_forward: .*Fix: run doctor --fix")
        self.assertEqual((system.writes, system.runs), ({}, []))  # nothing changed without --fix
        status, out = run_doctor(EXAMPLE, system, "--fix")
        self.assertEqual(status, 0, out)
        self.assertIn("FIXED slice", out)
        self.assertIn("FIXED ip_forward", out)
        self.assertEqual(system.writes[f"/etc/systemd/system/{NAMES.slice}"], f"[Unit]\nDescription={NAMES.title} CI VMs\n\n[Slice]\n")
        self.assertEqual(system.writes[f"/etc/sysctl.d/90-{NAMES.prefix}-ip-forward.conf"], "net.ipv4.ip_forward = 1\n")
        self.assertIn(["systemctl", "start", NAMES.slice], system.runs)
        self.assertIn(["sysctl", "-w", "net.ipv4.ip_forward=1"], system.runs)

    def test_fix_needs_root(self):
        system = FakeSystem()
        system.uid, system.forward = 1000, False
        status, out = run_doctor(EXAMPLE, system, "--fix")
        self.assertEqual(status, 1)
        self.assertIn("FAIL  fix: --fix needs root", out)
        self.assertEqual(system.runs, [])

    def test_reflink_only_warns(self):
        system = FakeSystem()
        system.xfs = "meta-data=/dev/loop0 reflink=0\n"
        status, out = run_doctor(EXAMPLE, system)
        self.assertEqual(status, 0)
        self.assertIn("WARN  reflink", out)
        system.xfs = ""
        self.assertEqual(run_doctor(EXAMPLE, system)[0], 0)

    def test_memory_below_builder_and_reserve_fails_with_bootstraps_rule(self):
        system = FakeSystem()
        system.memory = 5.0
        check, _ = self.check(system, "host_memory")
        self.assertEqual(check["status"], "fail")
        self.assertIn("more than this host's 5.0 GiB", check["detail"])
        self.assertIn("lower builder_memory_gib or mem_reserve_gib", check["fix"])

    def test_the_address_policy_is_checked_when_a_global_address_is_required(self):
        system = FakeSystem()
        raw = {**EXAMPLE, "host": {**EXAMPLE.get("host", {}), "require_global_host_cidr": True}}
        check, _ = self.check(system, "host_address", raw)
        self.assertEqual(check["status"], "fail")
        self.assertIn("require_global_host_cidr to false", check["fix"])
        system.addrs = ["192.0.2.10", "9.9.9.9"]
        self.assertEqual(self.check(system, "host_address", raw)[0]["status"], "ok")

    def test_the_uplink_interface_must_exist(self):
        system = FakeSystem()
        raw = {**EXAMPLE, "uplink_watch": {"iface": "ens9"}}
        check, _ = self.check(system, "uplink_iface", raw)
        self.assertEqual(check["status"], "fail")
        self.assertIn("ip -br link", check["fix"])

    def test_webhook_mode_needs_the_public_health_and_polling_mode_needs_nothing(self):
        system = FakeSystem()
        self.assertEqual(self.check(system, "delivery")[0]["status"], "ok")  # the example polls
        system.paths.add("/home/acme/ci-server/webhook.secret")
        raw = {**EXAMPLE, "webhook": {"secret_path": "/home/acme/ci-server/webhook.secret"},
               "public_url": "https://ci.example.com"}
        system.health = "unreachable (timed out)"
        check, _ = self.check(system, "delivery", raw)
        self.assertEqual(check["status"], "fail")
        self.assertIn("polling mode", check["fix"])
        system.health = 200
        self.assertEqual(self.check(system, "delivery", raw)[0]["status"], "ok")

    def test_a_port_held_by_another_process_fails(self):
        system = FakeSystem()
        system.listening = ('LISTEN 0 128 127.0.0.1:8787 0.0.0.0:* users:(("nginx",pid=41,fd=6))\n'
                            'LISTEN 0 128 192.0.2.1:8801 0.0.0.0:* users:(("python3",pid=42,fd=3))\n')
        system.cmdlines = {"41": "nginx: master process", "42": "python3 /usr/local/libexec/acme-hostcache/gitmirror.py"}
        check, _ = self.check(system, "ports")
        self.assertEqual(check["status"], "fail")
        self.assertIn("8787 (wanted by scheduler.py) is held by nginx", check["detail"])
        self.assertNotIn("8801", check["detail"])

    def test_a_config_failing_the_schema_fails_naming_the_field(self):
        status, out = run_doctor({**EXAMPLE, "host": {"image_copy": "fast"}}, FakeSystem())
        self.assertEqual(status, 1)
        self.assertIn("FAIL  config: host.image_copy must be one of", out)

    def test_off_linux_doctor_says_it_is_not_available_instead_of_crashing(self):
        for platform, shown in (("darwin", "macOS"), ("win32", "Windows")):
            with self.subTest(platform=platform), mock.patch.object(doctor.sys, "platform", platform):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(doctor.main(["--config", "unused.json"]), 2)
                self.assertIn(f"doctor: not available on {shown}", err.getvalue())

    def test_json_output(self):
        status, out = run_doctor(EXAMPLE, FakeSystem(), "--json")
        self.assertEqual(status, 0)
        self.assertEqual({c["status"] for c in json.loads(out)} - {"ok", "warn"}, set())


def controller_config():
    """The example as a controller-only deployment: every class a plugin provider's, no host caches."""
    raw = {key: value for key, value in EXAMPLE.items() if key not in ("hostcache", "install")}
    raw["host"] = {"mode": "controller"}
    raw["providers"] = {"plugins": [{"module": "spot_fleet", "provider": "spot"}]}
    raw["classes"] = [{"name": "spot-x", "provider": "spot", "placement_class": "spot-x",
                       "labels": ["self-hosted", "Linux", "X64", "spot-x"]}]
    raw["route_guard"] = {"enabled": False, "known_classes": ["spot-x"],
                          "route_variables": {"RUNNER_LINUX_SMALL": "spot-x"}}
    return raw


class ControllerOnlyTest(unittest.TestCase):
    def small_cloud_instance(self):
        """A small machine with no KVM, no Firecracker, no fcd volume, no VM slice, IPv4 forwarding off, 2 GiB of
        memory and only a private address."""
        system = FakeSystem()
        system.has_kvm = False
        system.paths = {f"/sys/class/net/{EXAMPLE['uplink_watch']['iface']}"}
        system.firecracker = ""
        system.xfs = ""
        system.slices = set()
        system.forward = False
        system.memory = 2.0
        system.addrs = ["10.0.0.5"]  # leak-check: allow a generic RFC 1918 address, the point of the test
        return system

    def test_a_controller_on_a_tree_with_no_kvm_reports_no_kvm_problem(self):
        status, out = run_doctor(controller_config(), self.small_cloud_instance())
        self.assertEqual(status, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertNotIn("WARN", out)
        self.assertNotIn("kvm:", out)
        self.assertIn("OK    mode: controller-only", out)
        for name in ("config", "uplink_iface", "app_key", "app_installed", "delivery", "ports"):
            self.assertIn(f"OK    {name}:", out)
        for name in ("firecracker", "reflink", "slice", "ip_forward", "host_memory", "host_address"):
            self.assertNotIn(f" {name}:", out)

    def test_it_still_checks_the_app_and_the_listener(self):
        system = self.small_cloud_instance()
        system.key_ok = False
        system.listening = 'LISTEN 0 128 0.0.0.0:8787 0.0.0.0:* users:(("nc",pid=9,fd=3))'
        system.cmdlines = {"9": "nc -l 8787"}
        report = doctor.doctor(controller_config(), system)
        self.assertEqual(statuses(report)["app_key"], "fail")
        self.assertEqual(statuses(report)["ports"], "fail")
        ports = [c for c in report.checks if c["check"] == "ports"][0]["detail"]
        self.assertIn("8787 (wanted by scheduler.py)", ports)
        system.listening = 'LISTEN 0 128 127.0.0.1:8802 0.0.0.0:* users:(("nc",pid=9,fd=3))'
        report = doctor.doctor(controller_config(), system)
        self.assertEqual(statuses(report)["ports"], "ok")  # the host caches' ports are not a controller's

    def test_a_pool_config_on_the_same_machine_still_fails_on_kvm(self):
        _status, out = run_doctor(EXAMPLE, self.small_cloud_instance())
        self.assertIn("FAIL  kvm:", out)
        self.assertNotIn("OK    mode:", out)


if __name__ == "__main__":
    unittest.main()
