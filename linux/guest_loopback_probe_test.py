"""Execute the baked probe and the guest-setup.sh functions against simulated boundaries.

These regressions do not establish fresh-boot or physical guest capability; the
image build and `loopback` agent operation run the same probe inside the guest.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import unittest
from unittest import mock

from image_publication_test import shell_function

GUEST_SETUP = Path(__file__).with_name("guest-setup.sh")
spec = importlib.util.spec_from_file_location("guest_loopback_probe", Path(__file__).with_name("guest_loopback_probe.py"))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
JOB_PATH = "/home/ci/.cargo/bin:/home/ci/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
BOOT_ID = "11111111-1111-4111-8111-111111111111"


def configured_policy(script):
    """Interpret the actual sysctl config with Linux's all-interface write rule."""
    config = re.search(r"^cat > /etc/sysctl.d/90-ci-server-ipv6.conf <<'EOF'\n(.*?)^EOF$", script, re.MULTILINE | re.DOTALL).group(1)
    # eth0 exists before systemd-sysctl runs; docker0 is created later and inherits `default`.
    policy = {"all": 0, "default": 0, "lo": 0, "eth0": 0}
    for line in config.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=")
        family, version, conf, interface, setting = key.strip().split(".")
        assert (family, version, conf, setting) == ("net", "ipv6", "conf", "disable_ipv6"), key
        if interface == "all":
            policy.update({name: int(value) for name in policy if name != "default"})
        else:
            policy[interface] = int(value)
    policy["docker0"] = policy["default"]
    return policy


def sysctl_tree(directory, disabled):
    directory.mkdir(exist_ok=True)
    for name, value in disabled.items():
        (directory / name).mkdir()
        (directory / name / "disable_ipv6").write_text(f"{value}\n")
    return directory


class FakeSocket:
    def __init__(self, events, fail_family=None):
        self.events, self.fail_family = events, fail_family

    def __call__(self, family, kind):
        self.family = family
        self.events.append(("socket", family))
        return self

    def __enter__(self):
        return self

    def bind(self, endpoint):
        self.events.append(("bind", endpoint))
        if self.family == self.fail_family:
            raise OSError(99, "simulated unavailable loopback")

    def __exit__(self, *error):
        self.events.append(("close", self.family))


def addrinfo(*families):
    return lambda host, port, type=0: [(family, type, 6, "", ("::1" if family == socket.AF_INET6 else "127.0.0.1", port)) for family in families]


class Completed:
    def __init__(self, returncode=0, stdout=probe.BODY, stderr=b""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="ci-loopback-probe.")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.policy = configured_policy(GUEST_SETUP.read_text())

    def test_the_configured_sysctl_policy_enables_ipv6_only_on_loopback(self):
        self.assertEqual(self.policy, {"all": 1, "default": 1, "lo": 0, "eth0": 1, "docker0": 1})
        probe.policy(sysctl_tree(self.root, self.policy))

    def test_any_enabled_non_loopback_interface_or_missing_required_entry_is_refused(self):
        cases = {"disabled-loopback": {"lo": 1}, "enabled-nic": {"eth0": 0}, "enabled-default": {"default": 0},
                 "enabled-all": {"all": 0}, "missing-all": {"all": None}, "missing-default": {"default": None},
                 "missing-loopback": {"lo": None}}
        for name, changes in cases.items():
            with self.subTest(case=name):
                measured = {k: v for k, v in {**self.policy, **changes}.items() if v is not None}
                directory = sysctl_tree(self.root / name, measured)
                with self.assertRaisesRegex(RuntimeError, "expected IPv6 enabled only on loopback: ipv6Disable="):
                    probe.policy(directory)

    def test_both_loopback_families_must_bind_and_every_socket_is_closed(self):
        events = []
        probe.bind_loopbacks(FakeSocket(events))
        self.assertEqual(events, [("socket", socket.AF_INET), ("bind", ("127.0.0.1", 0)), ("close", socket.AF_INET),
                                  ("socket", socket.AF_INET6), ("bind", ("::1", 0)), ("close", socket.AF_INET6)])
        for family in (socket.AF_INET, socket.AF_INET6):
            events = []
            with self.assertRaises(OSError):
                probe.bind_loopbacks(FakeSocket(events, family))
            self.assertEqual(events[-1], ("close", family))

    def test_localhost_must_resolve_to_both_families(self):
        self.assertEqual(probe.localhost_families(addrinfo(socket.AF_INET, socket.AF_INET6)), [2, 10])
        for families in ((socket.AF_INET,), (socket.AF_INET6,), ()):
            with self.subTest(families=families), self.assertRaisesRegex(RuntimeError, "localhost must resolve"):
                probe.localhost_families(addrinfo(*families))

    def test_curl_must_reach_a_server_bound_only_to_ipv6_loopback(self):
        bound = []

        class Server:
            server_address = ("::1", 4321)

            def __init__(self, address, handler):
                bound.append(address)
                self.stopped = False

            def __enter__(self):
                return self

            def __exit__(self, *error):
                pass

            def serve_forever(self):
                pass

            def shutdown(self):
                self.stopped = True

        commands = []

        def curl(argv, **kwargs):
            commands.append(argv)
            return Completed()

        self.assertTrue(probe.curl_localhost_reaches_ipv6_only_server(curl, Server))
        self.assertEqual(bound, [("::1", 0)])
        self.assertEqual(commands[0][0], "curl")
        self.assertEqual(commands[0][-1], "http://localhost:4321/")
        for result in (Completed(7, b"", b"Connection refused"), Completed(0, b"wrong")):
            with self.subTest(returncode=result.returncode), self.assertRaisesRegex(RuntimeError, "did not reach"):
                probe.curl_localhost_reaches_ipv6_only_server(lambda argv, **kw: result, Server)

    def test_the_probe_server_refuses_dual_stack_and_skips_reverse_lookup(self):
        server = probe.OnlyIPv6.__new__(probe.OnlyIPv6)
        server.socket = mock.Mock()
        server.socket.getsockname.return_value = ("::1", 4321, 0, 0)
        with mock.patch.object(probe.socketserver.TCPServer, "server_bind") as bind, mock.patch.object(probe.socket, "getfqdn") as fqdn:
            server.server_bind()
        server.socket.setsockopt.assert_called_once_with(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        bind.assert_called_once()
        fqdn.assert_not_called()
        self.assertEqual((server.server_name, server.server_port), ("localhost", 4321))
        self.assertEqual(probe.OnlyIPv6.address_family, socket.AF_INET6)

    def test_capabilities_report_the_measured_state(self):
        events = []
        boot = self.root / "boot_id"
        boot.write_text(BOOT_ID + "\n")
        sysctl_tree(self.root / "conf", self.policy)
        with mock.patch.object(probe.os, "getuid", return_value=1001), mock.patch.object(probe, "BOOT_ID_PATH", boot), \
             mock.patch.dict(os.environ, PATH=JOB_PATH):
            result = probe.loopback_capabilities(root=self.root / "conf", factory=FakeSocket(events),
                                                 resolve=addrinfo(socket.AF_INET, socket.AF_INET6),
                                                 curl=(lambda argv, **kw: Completed(), type("S", (), {
                                                     "server_address": ("::1", 1), "__init__": lambda self, *a: None,
                                                     "__enter__": lambda self: self, "__exit__": lambda self, *e: None,
                                                     "serve_forever": lambda self: None, "shutdown": lambda self: None})))
        self.assertEqual(result, {"loopbackIPv4": True, "loopbackIPv6": True, "localhostFamilies": [2, 10],
                                  "curlLocalhostIPv6Only": True, "ipv6Disable": self.policy, "uid": 1001,
                                  "jobPath": JOB_PATH, "bootId": BOOT_ID})

    def test_a_wrong_user_or_malformed_boot_id_is_refused_before_any_socket(self):
        events = []
        boot = self.root / "boot_id"
        boot.write_text("not-a-uuid\n")
        with mock.patch.object(probe, "BOOT_ID_PATH", boot):
            with mock.patch.object(probe.os, "getuid", return_value=0), self.assertRaisesRegex(RuntimeError, "UID 1001"):
                probe.loopback_capabilities(factory=FakeSocket(events))
            with mock.patch.object(probe.os, "getuid", return_value=1001), self.assertRaises(ValueError):
                probe.loopback_capabilities(factory=FakeSocket(events))
        self.assertEqual(events, [])


class GuestSetupFunctionTests(unittest.TestCase):
    """Run the checked-in shell functions with stubbed system commands."""

    def run_function(self, name, prelude, call, env=None):
        script = GUEST_SETUP.read_text()
        harness = "set -euo pipefail\n" + prelude + "\n" + shell_function(script, name) + "\n" + call + "\n"
        return subprocess.run(["bash", "-c", harness], capture_output=True, text=True, env={**os.environ, **(env or {})})

    def test_every_unit_the_slim_guest_must_not_run_is_masked_and_docker_is_not(self):
        result = self.run_function(
            "mask_slim_guest_units",
            'systemctl() { printf "%s\\n" "$@"; }\nmkdir() { echo "mkdir $*" >&2; }\ntouch() { echo "touch $*" >&2; }',
            "mask_slim_guest_units")
        self.assertEqual(result.returncode, 0, result.stderr)
        words = result.stdout.split()
        self.assertEqual(words[0], "mask")
        masked = set(words[1:])
        for unit in ("snapd.service", "snapd.socket", "ModemManager.service", "udisks2.service", "unattended-upgrades.service",
                     "apport.service", "plymouth-start.service", "cloud-init.service", "cloud-init-local.service",
                     "cloud-config.service", "cloud-final.service", "motd-news.service", "motd-news.timer",
                     "apt-daily.timer", "apt-daily-upgrade.timer", "fwupd-refresh.timer", "man-db.timer", "getty@tty1.service"):
            self.assertIn(unit, masked)
        self.assertFalse({unit for unit in masked if unit.startswith(("docker", "containerd", "ci-firecracker"))})
        self.assertIn("touch /etc/cloud/cloud-init.disabled", result.stderr)

    def test_remove_snapd_purges_only_installed_snap_packages_and_deletes_their_state(self):
        stubs = (
            "dpkg-query() { case \"${!#}\" in snapd) printf 'ii ';; *) printf 'un ';; esac; }\n"
            'apt-get() { echo "apt-get $*"; }\nrm() { echo "rm $*"; }')
        result = self.run_function("remove_snapd", stubs, "remove_snapd")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "apt-get purge -y snapd",
            "rm -rf -- /var/lib/snapd /var/cache/snapd /var/snap /snap",
        ])

    def snap_rootfs(self, status="Package: snapd\nStatus: deinstall ok not-installed\n"):
        scratch = tempfile.TemporaryDirectory(prefix="guest-snapd-")
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        (root / "var/lib/dpkg").mkdir(parents=True)
        (root / "var/lib/dpkg/status").write_text("Package: git\nStatus: install ok installed\n\n" + status)
        (root / "etc/systemd/system/multi-user.target.wants").mkdir(parents=True)
        (root / "usr/lib/systemd/system").mkdir(parents=True)
        # What mask_slim_guest_units leaves after the purge: masks of units that no longer exist.
        (root / "etc/systemd/system/snapd.service").symlink_to("/dev/null")
        (root / "etc/systemd/system/snapd.socket").symlink_to("/dev/null")
        return root

    def assert_no_snapd(self, root):
        return self.run_function("assert_no_snapd", "", "assert_no_snapd", env={"CI_SERVER_ROOTFS": str(root)})

    def test_snapd_check_passes_a_purged_rootfs_with_masks_left(self):
        result = self.assert_no_snapd(self.snap_rootfs())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_snapd_check_fails_the_build_when_snapd_is_put_back(self):
        cases = {
            "package snapd": lambda root: self.snap_rootfs("Package: snapd\nArchitecture: amd64\nStatus: install ok installed\n"),
            "package lxd-installer": lambda root: self.snap_rootfs("Package: lxd-installer\nStatus: deinstall ok config-files\n"),
            "path /var/lib/snapd": lambda root: (root / "var/lib/snapd/seed").mkdir(parents=True),
            "path /usr/bin/snap": lambda root: ((root / "usr/bin").mkdir(parents=True), (root / "usr/bin/snap").touch()),
            "unit /usr/lib/systemd/system/snapd.snap-repair.timer":
                lambda root: (root / "usr/lib/systemd/system/snapd.snap-repair.timer").touch(),
            "unit /etc/systemd/system/multi-user.target.wants/lxd-installer.socket":
                lambda root: (root / "etc/systemd/system/multi-user.target.wants/lxd-installer.socket").symlink_to(
                    "/usr/lib/systemd/system/lxd-installer.socket"),
        }
        for found, put_back in cases.items():
            with self.subTest(found):
                root = self.snap_rootfs()
                replaced = put_back(root)
                result = self.assert_no_snapd(replaced if isinstance(replaced, Path) else root)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"  {found}\n", result.stderr)

    def test_loopback_probe_runs_as_the_job_user_under_a_bounded_timeout(self):
        prelude = (f'job_path="{JOB_PATH}"\n'
                   'timeout() { echo "timeout $*"; shift 2; "$@"; }\n'
                   'runuser() { echo "runuser $*"; }')
        result = self.run_function("probe_loopback", prelude, "probe_loopback", {"CI_SERVER_LOOPBACK_PROBE_TIMEOUT_SECONDS": "3"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "timeout --kill-after=5 3s runuser -u ci -- env HOME=/home/ci PATH=" + JOB_PATH + " /usr/bin/python3 /usr/local/lib/ci-server/guest_loopback_probe.py",
            "runuser -u ci -- env HOME=/home/ci PATH=" + JOB_PATH + " /usr/bin/python3 /usr/local/lib/ci-server/guest_loopback_probe.py"])
        for bad in ("0", "-1", "ten"):
            with self.subTest(timeout=bad):
                refused = self.run_function("probe_loopback", prelude, "probe_loopback", {"CI_SERVER_LOOPBACK_PROBE_TIMEOUT_SECONDS": bad})
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("positive seconds", refused.stderr)


if __name__ == "__main__":
    unittest.main()
