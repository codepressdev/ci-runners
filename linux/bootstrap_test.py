"""bootstrap.py on a simulated clean machine: what it refuses, that a bad download installs nothing, and what a whole
run installs and builds. Simulated: no download, root, VM or host change (a fake System records what would be done)."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bootstrap
import build_image
import firecracker_image as image

HERE = Path(__file__).resolve().parent
MEMBER = "release-v1.17.0-x86_64/firecracker-v1.17.0-x86_64"
PRIVATE = ["192.0.2.10"]  # stands in for a NAT'd host's private address (leak-check: documentation range)


def kernel_body(release="6.8.0-147-generic"):
    kernel = bytearray(4096)
    kernel[0x202:0x206] = b"HdrS"
    struct.pack_into("<H", kernel, 0x20e, 0x100)
    text = (release + " (SIMULATED)").encode()
    kernel[0x300:0x300 + len(text)] = text
    return bytes(kernel)


def firecracker_archive(binary=b"SIMULATED FIRECRACKER"):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        info = tarfile.TarInfo(MEMBER)
        info.size = len(binary)
        tar.addfile(info, io.BytesIO(binary))
    return data.getvalue()


class SystemTests(unittest.TestCase):
    def test_a_directory_made_under_umask_0077_leaves_its_new_parents_traversable(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "usr" / "local" / "libexec" / "acme"
            old = os.umask(0o077)
            try:
                bootstrap.System().directory(target, 0o755)
                bootstrap.System().directory(target / "runs", 0o710)
            finally:
                os.umask(old)
            for path in (Path(tmp) / "usr", Path(tmp) / "usr" / "local", Path(tmp) / "usr" / "local" / "libexec", target):
                self.assertEqual(path.stat().st_mode & 0o777, 0o755, path)
            self.assertEqual((target / "runs").stat().st_mode & 0o777, 0o710)


class FakeSystem:
    """A clean machine: KVM, cgroup v2 and every command, no CI user, group or slice, forwarding off."""

    def __init__(self, kvm=True, euid=0, addresses=PRIVATE, ready=False, memory_gib=15.6):
        self.kvm_present, self.uid, self.addrs, self.ready, self.memory = kvm, euid, addresses, ready, memory_gib
        self.done = []

    def memory_gib(self):
        return self.memory

    def euid(self):
        return self.uid

    def kvm(self):
        return self.kvm_present

    def cgroup_v2(self):
        return True

    def which(self, tool):
        return "/usr/bin/" + tool

    def user_exists(self, name):
        return self.ready

    def group_exists(self, name):
        return self.ready

    def slice_exists(self, name):
        return self.ready

    def ip_forward(self):
        return self.ready

    def addresses(self):
        return list(self.addrs)

    def run(self, argv):
        self.done.append(("run", [str(part) for part in argv]))

    def write(self, path, text, mode=0o644):
        self.done.append(("write", str(path)))
        if str(path).startswith(tempfile.gettempdir()) or "bootstrap-" in str(path):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(text)

    def install(self, source, destination, mode):
        self.done.append(("install", str(destination), mode))

    def directory(self, path, mode, group=None):
        self.done.append(("directory", str(path), mode) + ((group,) if group else ()))

    def copy(self, source, destination, mode, sparse):
        self.done.append(("copy", str(source), str(destination), sparse))


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bootstrap-")
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.state = self.root / "state" / "acme-firecracker"
        self.config = self.root / "config.json"
        self.write_config({"image_copy": "sparse", "class_shapes": {"small": [1, 2]}, "mem_reserve_gib": 2,
                           "builder_memory_gib": 4, "require_global_host_cidr": False, "large_host_checks": False})
        self.keyring = self.root / "keyring.gpg"
        self.keyring.write_text("SIMULATED")
        self.bodies = {"firecracker-v1.17.0-x86_64.tgz": firecracker_archive(),
                       "actions-runner-2.338.2.tar.gz": b"SIMULATED RUNNER",
                       build_image.IMAGE_NAME: b"SIMULATED IMAGE", build_image.BOOT_NAMES["kernel"]: kernel_body(),
                       build_image.BOOT_NAMES["initrd"]: b"SIMULATED INITRD"}
        self.pins = self.write_pins()
        self.fetched = []

    def write_config(self, host):
        self.config.write_text(json.dumps({"repositories": ["acme/widgets"], "name_prefix": "acme",
                                           "names": {"firecracker_state": str(self.state),
                                                     "firecracker_libexec": str(self.root / "libexec")},
                                           "host": host}))

    def write_pins(self, **wrong):
        digest = {name: hashlib.sha256(body).hexdigest() for name, body in self.bodies.items()}
        pins = {"schema": 1,
                "firecracker": {"version": "v1.17.0", "member": MEMBER,
                                "url": "https://example.com/firecracker/firecracker-v1.17.0-x86_64.tgz",
                                "sha256": wrong.get("firecracker", digest["firecracker-v1.17.0-x86_64.tgz"])},
                "runner": {"version": "2.338.2",
                           "sha256": wrong.get("runner", digest["actions-runner-2.338.2.tar.gz"])},
                "ubuntu": {"release_date": "20261017", "keyring": str(self.keyring)}}
        path = self.root / "pins.json"
        path.write_text(json.dumps(pins))
        return path

    def args(self, **changes):
        values = {"config": str(self.config), "profile": str(bootstrap.MINIMAL), "work": str(self.root / "work"),
                  "pins": str(self.pins), "keyring": None, "host_setup": True, "build_seconds": 3600, "dry_run": False}
        return argparse.Namespace(**{**values, **changes})

    def fetch(self, url, destination):
        self.fetched.append(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.name == "SHA256SUMS":
            listed = [build_image.IMAGE_NAME] if destination.parent.name == "downloads" else list(build_image.BOOT_NAMES.values())
            destination.write_text("".join(f"{hashlib.sha256(self.bodies[n]).hexdigest()} *{n}\n" for n in listed))
        else:
            destination.write_bytes(self.bodies.get(destination.name, b"SIMULATED SIGNATURE"))

    @staticmethod
    def gpgv(argv, **kwargs):
        return SimpleNamespace(returncode=0, stdout=("[GNUPG:] VALIDSIG " + image.SIGNER + " x\n").encode(), stderr=b"")

    def run_all(self, config, output, helper, boots, **kwargs):
        self.built = (config, output, helper, kwargs)
        native = Path(output) / "native"
        native.mkdir(parents=True)
        (native / "rootfs.ext4").write_text("SIMULATED")
        (native / "manifest.json").write_text("{}")
        return {"build": {"native": str(native)}}

    def bootstrap(self, system, **changes):
        with patch.object(image, "BUILD_ROOT", image.BUILD_ROOT), patch.object(image, "HELPER", image.HELPER), \
                patch.object(build_image, "check_helper", lambda helper: None), \
                patch.object(build_image.os, "geteuid", return_value=0):
            return bootstrap.bootstrap(self.args(**changes), system, fetch=self.fetch, run=self.gpgv, run_all=self.run_all)

    def assert_nothing_installed(self, system):
        self.assertEqual([step for step in system.done], [], "nothing is done to the host")

    def test_a_machine_without_kvm_is_refused_with_the_fix_before_anything_else(self):
        system = FakeSystem(kvm=False)
        with self.assertRaisesRegex(bootstrap.BootstrapError, r"^kvm_missing /dev/kvm is missing.*Fix: .*modprobe kvm_intel"):
            self.bootstrap(system)
        self.assertEqual(self.fetched, [], "nothing is downloaded")
        self.assert_nothing_installed(system)
        dry = self.bootstrap(FakeSystem(kvm=False), dry_run=True)
        self.assertTrue(any(problem.startswith("kvm_missing") for problem in dry["problems"]))

    def test_a_wrong_firecracker_or_runner_checksum_stops_naming_it_and_installs_nothing(self):
        for which, code, name in (("firecracker", "firecracker_checksum_mismatch", "firecracker-v1.17.0-x86_64.tgz"),
                                  ("runner", "runner_checksum_mismatch", "actions-runner-2.338.2.tar.gz")):
            with self.subTest(which=which):
                self.pins = self.write_pins(**{which: "0" * 64})
                system = FakeSystem()
                with self.assertRaisesRegex(bootstrap.BootstrapError, "^" + code + " " + name.replace(".", r"\.")):
                    self.bootstrap(system, work=str(self.root / ("work-" + which)))
                self.assert_nothing_installed(system)
                self.assertFalse(self.state.with_name(self.state.name + "-build").exists())

    def test_a_failed_ubuntu_signature_or_checksum_stops_naming_the_file_and_installs_nothing(self):
        def bad_signature(argv, **kwargs):
            return SimpleNamespace(returncode=0, stdout=b"[GNUPG:] BADSIG x\n", stderr=b"")

        system = FakeSystem()
        with patch.object(image, "BUILD_ROOT", image.BUILD_ROOT), \
                self.assertRaisesRegex(RuntimeError, "^signature_invalid " + build_image.IMAGE_NAME):
            bootstrap.bootstrap(self.args(), system, fetch=self.fetch, run=bad_signature, run_all=self.run_all)
        self.assert_nothing_installed(system)

        self.bodies[build_image.BOOT_NAMES["initrd"]] = b"SIMULATED INITRD"
        fetch = self.fetch

        def tampered(url, destination):
            fetch(url, destination)
            if destination.name == build_image.BOOT_NAMES["initrd"]:
                destination.write_bytes(b"TAMPERED")

        system = FakeSystem()
        with self.assertRaisesRegex(RuntimeError, "download_hash_mismatch unpacked/" + build_image.BOOT_NAMES["initrd"]):
            bootstrap.bootstrap(self.args(work=str(self.root / "work2")), system, fetch=tampered, run=self.gpgv,
                                run_all=self.run_all)
        self.assert_nothing_installed(system)

    def test_missing_host_pieces_are_named_and_made_only_on_request(self):
        system = FakeSystem()
        with self.assertRaisesRegex(bootstrap.BootstrapError,
                                    "^host_setup_needed group acme,user acme,slice acmeci.slice,ipv4_forwarding; fix: run again with --host-setup"):
            self.bootstrap(system, host_setup=False)
        self.assertEqual(self.fetched, [])
        self.assert_nothing_installed(system)

    def test_a_host_with_less_memory_than_the_builder_and_the_reserve_is_refused_with_the_fix(self):
        # bootstrap.config.json: a 4 GiB builder and a 2 GiB reserve fit a 7.6 GiB machine; 5.5 GiB does not.
        self.assertEqual(self.bootstrap(FakeSystem(memory_gib=7.6), dry_run=True)["problems"], [])
        with self.assertRaisesRegex(bootstrap.BootstrapError, r"^host_memory_too_small .*4 \+ mem_reserve_gib 2 = 6 GiB, "
                                    r"more than this host's 5\.5 GiB.*fix: lower builder_memory_gib or mem_reserve_gib"):
            self.bootstrap(FakeSystem(memory_gib=5.5))
        self.assertEqual(self.fetched, [], "nothing is downloaded")
        # A config without them means the large server's 8 GiB builder and 48 GiB reserve: refused on 16 GiB.
        self.write_config({})
        dry = self.bootstrap(FakeSystem(), dry_run=True)
        self.assertTrue(any(problem.startswith("host_memory_too_small") and "56 GiB" in problem for problem in dry["problems"]))

    def test_a_config_that_requires_a_global_address_refuses_a_natd_host_before_any_download(self):
        self.write_config({"require_global_host_cidr": True, "builder_memory_gib": 4, "mem_reserve_gib": 2})
        with self.assertRaisesRegex(bootstrap.BootstrapError, "^host_public_address_missing"):
            self.bootstrap(FakeSystem())
        self.assertEqual(self.fetched, [])
        # A host with a global address passes, and its policy lists it.
        dry = self.bootstrap(FakeSystem(addresses=["9.9.9.9", "192.0.2.10"]), dry_run=True)
        self.assertEqual(dry["host_policy"]["denied_cidrs"], ["9.9.9.9/32", "192.0.2.10/32"])
        self.assertTrue(dry["host_policy"]["require_global_host_cidr"])

    def test_a_dry_run_says_what_it_would_do_and_changes_nothing(self):
        system = FakeSystem(euid=1000)
        plan = self.bootstrap(system, dry_run=True)
        self.assertEqual(plan["problems"][0], "root_required run it with sudo")
        self.assertEqual(plan["host_setup"], ["group acme", "user acme", "slice acmeci.slice", "ipv4_forwarding"])
        self.assertEqual(plan["host_policy"], {"denied_cidrs": ["192.0.2.10/32"], "require_global_host_cidr": False,
                                               "large_host_checks": False, "rootfs_size_gib": 8, "builder_memory_gib": 4})
        self.assertEqual(plan["settings"]["class_shapes"], "small=1x2")
        self.assertEqual(plan["build"]["rootfs_size_gib"], 8, "the minimal profile's disk")
        self.assertEqual(plan["build"]["stop"], "build")
        self.assertTrue(plan["first_build"])
        self.assertEqual(len(plan["downloads"]), 9)
        self.assertEqual(self.fetched, [])
        self.assert_nothing_installed(system)
        self.assertFalse((self.root / "work").exists())

    def test_a_clean_machine_gets_the_host_pieces_the_helper_and_a_first_image_staged_for_fcd(self):
        system = FakeSystem()
        result = self.bootstrap(system)
        # Every download came first, then the host.
        self.assertEqual(len(self.fetched), 9)
        runs = [step[1] for step in system.done if step[0] == "run"]
        self.assertEqual(runs[:2], [["groupadd", "--system", "acme"],
                                    ["useradd", "--system", "--gid", "acme", "--no-create-home", "--home-dir",
                                     "/nonexistent", "--shell", "/usr/sbin/nologin", "acme"]])
        self.assertIn(["usermod", "--append", "--groups", "kvm", "acme"], runs)
        self.assertIn(["systemctl", "start", "acmeci.slice"], runs)
        self.assertIn(["sysctl", "-w", "net.ipv4.ip_forward=1"], runs)
        libexec = self.root / "libexec"
        installed = {step[1]: step[2] for step in system.done if step[0] == "install"}
        self.assertEqual(installed, {str(libexec / "firecracker_host.py"): 0o755, str(libexec / "firecracker.py"): 0o644,
                                     str(libexec / "ci_names.py"): 0o644})
        self.assertIn(("write", str(libexec / "names.json")), system.done, "the helper's names beside it")
        # The builder VM's Firecracker (the CI user) must reach its config in runs/<id>: runs lets only the CI group through.
        build_root = Path(str(self.state) + "-build")
        self.assertIn(("directory", str(build_root / "runs"), 0o710, "acme"), system.done)
        # The first build: no earlier manifest or assets, the policy this run wrote, stopped after build.
        config, output, helper, kwargs = self.built
        self.assertEqual(helper, str(libexec / "firecracker_host.py"))
        self.assertEqual(kwargs["stop"], "build")
        self.assertEqual(kwargs["host_policy"], str(self.root / "work" / "host-policy.json"))
        self.assertEqual(kwargs["shapes"], {"small": (1, 2)})
        written = json.loads(Path(config).read_text())
        self.assertEqual(written["rootfs_size_gib"], 8)
        self.assertEqual(written["runner"], {"version": "2.338.2", "sha256": hashlib.sha256(b"SIMULATED RUNNER").hexdigest()})
        self.assertEqual(written["firecracker"]["sha256"], hashlib.sha256(b"SIMULATED FIRECRACKER").hexdigest())
        policy = json.loads((self.root / "work" / "host-policy.json").read_text())
        self.assertEqual(policy["denied_cidrs"], ["192.0.2.10/32"])
        # What install-fcd.sh reads, the rootfs copied sparse as the config asks.
        assets = Path(str(self.state) + "-pool") / "assets"
        copies = {Path(step[2]).name: step[3] for step in system.done if step[0] == "copy"}
        self.assertEqual(copies, {"rootfs.ext4": True, "manifest.json": False, "vmlinux": False, "initrd": False,
                                  "firecracker": False, "host-policy.json": False})
        self.assertEqual(result["pool_assets"], str(assets))
        self.assertIn("install-fcd.sh", result["next"])

    def test_a_host_already_set_up_is_left_as_it_is(self):
        system = FakeSystem(ready=True)
        self.bootstrap(system, host_setup=False)
        runs = [step[1] for step in system.done if step[0] == "run"]
        self.assertFalse([argv for argv in runs if argv[0] in ("groupadd", "useradd", "usermod", "systemctl", "sysctl")])


if __name__ == "__main__":
    unittest.main()
