"""SIMULATED native-image boundaries; never runs KVM, mounts, networking or apt."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name+".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


image, builder = load("firecracker_image"), load("firecracker_image_builder")
ID = "a"*32


def load_fcd():
    """The daemon's own module (fcd/fcd.py), for holding the builder's parsers to its."""
    spec = importlib.util.spec_from_file_location("fcd_for_image_test", Path(__file__).with_name("fcd") / "fcd.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

# The profile's own files, staged under profile/, and the inputs a pnpm monorepo's profile would name from its root.
HERE = Path(__file__).resolve().parent
PROFILE_FILES = ("profile/profile.json", "profile/bake.sh")
REPOSITORY_INPUTS = ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", ".node-version", "scripts/ci-service-images.json")


def listing(groups=640, unzeroed=()):
    """A full dumpe2fs listing of an 80 GiB image in the shape the CI host's dumpe2fs 1.47 prints (Dec 22's: groups 460-639
    without ITABLE_ZEROED); `unzeroed`, the groups lacking it."""
    lines = ["Filesystem features:      has_journal ext_attr resize_inode dir_index filetype extent 64bit flex_bg sparse_super large_file huge_file dir_nlink extra_isize metadata_csum",
             "Block count:              %d" % (groups*32768), "First block:              0", "Blocks per group:         32768",
             "Group descriptor size:    64", ""]
    for n in range(groups):
        flags = "INODE_UNINIT, BLOCK_UNINIT" + ("" if n in unzeroed else ", ITABLE_ZEROED")
        lines += ["Group %d: (Blocks %d-%d) csum 0x%04x [%s]" % (n, n*32768, n*32768+32767, n, flags), "  Inode table at 1-1024"]
    return SimpleNamespace(stdout=("\n".join(lines)+"\n").encode(), returncode=0)


class SIMULATEDNativeImageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-native-SIMULATED-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls = []
        self.markers = []
        self.original_marker = builder.serial_marker
        marker = patch.object(builder, "serial_marker", side_effect=lambda identity, stage, error_type=None:
                              self.markers.append((identity, stage, error_type)))
        marker.start();self.addCleanup(marker.stop)

    def file(self, name, content=b"SIMULATED"):
        path = self.root/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def signed(self, value="a"*64, name="image.img"):
        return {"file": str(self.file("SHA256SUMS", (value+" *"+name+"\n").encode())),
                "signature": str(self.file("signature")), "keyring": str(self.file("keyring")),
                "signing_fingerprint": image.SIGNER}

    def signature_run(self, argv, **kwargs):
        self.calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=("[GNUPG:] VALIDSIG "+image.SIGNER+" synthetic\n").encode(), stderr=b"")

    def test_exact_signature_and_filename_are_required(self):
        row = self.signed()
        proof = image.signed_checksum(row, "image.img", "a"*64, self.root, "good", self.signature_run)
        self.assertEqual(proof["signing_fingerprint"], image.SIGNER)
        for mutation, code in (({"signing_fingerprint": "F"*40}, "untrusted_signing_identity"),
                               ({}, "signed_checksum_missing_or_mismatch")):
            with self.subTest(mutation=mutation), self.assertRaisesRegex(RuntimeError, code):
                image.signed_checksum({**row, **mutation}, "wrong.img", "a"*64, self.root, "bad", self.signature_run)
        self.assertEqual(len(self.calls), 2)  # untrusted identity refuses before gpg invocation

    def test_invalid_signature_preserves_raw_failure(self):
        row = self.signed()
        def bad(argv):
            raise subprocess.CalledProcessError(1, argv, output=b"SIMULATED BAD SIGNATURE", stderr=b"bad")
        with self.assertRaisesRegex(RuntimeError, "signature_invalid"):
            image.signed_checksum(row, "image.img", "a"*64, self.root, "bad", bad)
        self.assertEqual((self.root/"bad-signature.status").read_bytes(), b"SIMULATED BAD SIGNATURE")

    def config(self):
        prefix = "https://cloud-images.ubuntu.com/releases/noble/release-20261017/"
        kernel = bytearray(4096)
        kernel[0x202:0x206] = b"HdrS"
        struct.pack_into("<H", kernel, 0x20e, 0x100)
        version = b"6.8.0-147-generic (SIMULATED)\0"
        kernel[0x300:0x300+len(version)] = version
        assets = {"ubuntu_image": self.file("ubuntu.img"), "kernel": self.file("kernel", kernel),
                  "initrd": self.file("initrd"), "firecracker": self.file("firecracker")}
        cfg = {"schema": 1, "origin": {"kind": "canonical-cloud-image", "release_date": "20261017",
               "url": prefix+"ubuntu-24.04-server-cloudimg-amd64.img", "sha256": image.sha(assets["ubuntu_image"])},
               "ubuntu_image": str(assets["ubuntu_image"]), "kernel": {"release": "6.8.0-147-generic"},
               "initrd": {}, "firecracker": {}, "runner": {"version": "2.1.0", "sha256": "a"*64},
               "pnpm": {"version": "12.1.0", "sha256": "b"*64}}
        for key, suffix in (("kernel", "vmlinuz-generic"), ("initrd", "initrd-generic"), ("firecracker", "binary")):
            cfg[key].update(file=str(assets[key]), sha256=image.sha(assets[key]),
                            url=prefix+"unpacked/ubuntu-24.04-server-cloudimg-amd64-"+suffix)
        cfg["checksums"] = self.signed(cfg["origin"]["sha256"], "ubuntu-24.04-server-cloudimg-amd64.img")
        sums = self.file("boot-sums", "".join(f'{cfg[k]["sha256"]} *ubuntu-24.04-server-cloudimg-amd64-{s}\n'
                         for k, s in (("kernel", "vmlinuz-generic"), ("initrd", "initrd-generic"))).encode())
        cfg["boot_checksums"] = {**cfg["checksums"], "file": str(sums)}
        return cfg

    def verify_run(self, argv, **kwargs):
        if argv[0] == "lsinitramfs":
            return SimpleNamespace(stdout=b"usr/lib/modules/6.8.0-147-generic/modules.dep\n")
        return self.signature_run(argv, **kwargs)

    def test_corruption_and_mismatched_initrd_refuse_before_boot(self):
        cfg = self.config()
        image.verify_inputs(cfg, self.root, self.verify_run)
        cfg["origin"]["sha256"] = "0"*64
        with self.assertRaisesRegex(RuntimeError, "ubuntu_hash_mismatch"):
            image.verify_inputs(cfg, self.root, self.verify_run)
        cfg = self.config()
        def wrong_initrd(argv, **kwargs):
            if argv[0] == "lsinitramfs":
                return SimpleNamespace(stdout=b"lib/modules/6.8.0-999-generic/modules.dep\n")
            return self.signature_run(argv, **kwargs)
        with self.assertRaisesRegex(RuntimeError, "initrd_kernel_release_mismatch"):
            image.verify_inputs(cfg, self.root, wrong_initrd)

    def test_the_kernel_pattern_and_the_tool_pins_come_from_the_profile(self):
        minimal = image.profiles.load(HERE/"profiles/minimal")
        # The minimal profile installs no pnpm, so a config without a pnpm pin is complete for it, and not for the
        # builder without a profile (an image from before profiles always carried pnpm).
        cfg = self.config()
        del cfg["pnpm"]
        image.verify_inputs(cfg, self.root, self.verify_run, minimal)
        with self.assertRaisesRegex(RuntimeError, "tool_pin_required"):
            image.verify_inputs(cfg, self.root, self.verify_run)
        # The guest kernel release must match the profile's pattern, whatever it is.
        other = {**minimal, "readiness": {**minimal["readiness"], "kernel_release": r"6\.11\.0-[0-9]+-generic"}}
        with self.assertRaisesRegex(RuntimeError, "matching_ubuntu_generic_kernel_required"):
            image.verify_inputs(self.config(), self.root, self.verify_run, other)
        wide = {**minimal, "readiness": {**minimal["readiness"], "kernel_release": r"6\.8\.0-147-generic"}}
        image.verify_inputs(self.config(), self.root, self.verify_run, wide)
        # A profile that installs pnpm needs its pin.
        with self.assertRaisesRegex(RuntimeError, "tool_pin_required"):
            image.verify_inputs(cfg, self.root, self.verify_run, {**minimal, "toolchains": {**minimal["toolchains"], "pnpm": True}})

    def test_apt_quiesce_bound_is_an_optional_finite_whole_number_of_seconds(self):
        image.verify_inputs({**self.config(), "apt_quiesce_seconds": 5}, self.root, self.verify_run)
        for bad in (0, 3601, True, "30", 1.5, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, "finite_apt_quiesce_required"):
                image.verify_inputs({**self.config(), "apt_quiesce_seconds": bad}, self.root, self.verify_run)

    def test_backing_images_snapshots_and_unbounded_disks_refuse(self):
        baseline = {"format": "qcow2", "virtual-size": 4*image.GIB}
        image.qcow_info(baseline)
        for mutation in ({"backing-filename": "other"}, {"snapshots": [{}]}, {"format": "raw"},
                         {"virtual-size": 81*image.GIB}):
            with self.subTest(mutation=mutation), self.assertRaises(RuntimeError):
                image.qcow_info({**baseline, **mutation})

    def gpt(self, partitions=((8, 31, b"cloudimg-rootfs"),)):
        disk = bytearray(128*512)
        entries = bytearray(4*128)
        for i, (first, last, label) in enumerate(partitions):
            row = memoryview(entries)[i*128:(i+1)*128]
            row[:16] = b"x"*16
            struct.pack_into("<QQ", row, 32, first, last)
            offset = first*512+1024
            disk[offset+56:offset+58] = b"\x53\xef"
            disk[offset+120:offset+136] = label.ljust(16, b"\0")
        disk[1024:1024+len(entries)] = entries
        header = bytearray(512)
        header[:8] = b"EFI PART"
        struct.pack_into("<II", header, 12, 92, 0)
        struct.pack_into("<QQ", header, 40, 8, 120)
        struct.pack_into("<QIII", header, 72, 2, 4, 128, zlib.crc32(entries))
        struct.pack_into("<I", header, 16, zlib.crc32(header[:92]))
        disk[512:1024] = header
        return disk

    def test_gpt_checks_crc_unique_root_and_overlap(self):
        self.assertEqual(image.root_partition(io.BytesIO(self.gpt()))["offset"], 8*512)
        for bad in (self.gpt(((8, 31, b"cloudimg-rootfs"), (32, 63, b"cloudimg-rootfs"))),
                    self.gpt(((8, 31, b"cloudimg-rootfs"), (16, 47, b"BOOT"))),
                    self.gpt(((8, 31, b"other"),))):
            with self.subTest(), self.assertRaises(RuntimeError):
                image.root_partition(io.BytesIO(bad))
        bad = self.gpt();bad[1024] ^= 1
        with self.assertRaisesRegex(RuntimeError, "gpt_entries_crc"):
            image.root_partition(io.BytesIO(bad))

    def test_mount_identity_drift_retains_fence_and_never_detaches(self):
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[0] == "losetup":
                return SimpleNamespace(stdout=b"/dev/loop42\n")
            if argv[0] == "findmnt":
                return SimpleNamespace(stdout=b"/dev/loop99\n")
            return SimpleNamespace(stdout=b"")
        with self.assertRaisesRegex(RuntimeError, "IMAGE_CLEANUP_UNCERTAIN"):
            image.mounted(self.root/"disk", self.root, lambda root: None, run)
        self.assertFalse(any("--detach" in x or x[0] == "umount" for x in self.calls))

    def test_lost_create_response_never_retries_and_cleanup_failure_is_retained(self):
        helper = self.file("helper")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 60}})
        manifest = self.file("manifest.json", b'{"SIMULATED":true}')
        self.file("assets/manifest.json", manifest.read_bytes())
        scope = patch.object(image, "BUILD_ROOT", self.root)
        scope.start();self.addCleanup(scope.stop)
        def run(argv, **kwargs):
            self.calls.append(argv)
            raise subprocess.CalledProcessError(1, argv)
        with self.assertRaises(subprocess.CalledProcessError):
            image.build(self.root, ID, helper, run, clock=lambda: 0, wait=lambda seconds: self.fail("unexpected wait"))
        self.assertEqual([x[1] for x in self.calls], ["create", "seal-image"])
        failure = json.loads((self.root/"builder-failure.json").read_text())
        self.assertIn("cleanup_uncertain", failure)
        self.assertFalse((self.root/"native/manifest.json").exists())

    def test_builder_expiry_still_allows_owned_cleanup_outside_envelope(self):
        helper = self.file("helper")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 60}})
        manifest = self.file("manifest.json", b'{"SIMULATED":true}')
        self.file("assets/manifest.json", manifest.read_bytes())
        scope = patch.object(image, "BUILD_ROOT", self.root)
        scope.start();self.addCleanup(scope.stop)
        tick = [0]
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[1] == "create":
                tick[0] = 61
                return SimpleNamespace(stdout=json.dumps({"id": ID, "run": str(self.root/"runs"/ID),
                    "manifest_sha256": image.sha(self.root/"manifest.json")}).encode())
            return SimpleNamespace(stdout=b'{}')
        with self.assertRaisesRegex(RuntimeError, "builder_deadline_expired"):
            image.build(self.root, ID, helper, run, clock=lambda: tick[0], wait=lambda seconds: self.fail("unexpected wait"))
        self.assertEqual([x[1] for x in self.calls], ["create", "seal-image"])

    def test_unknown_or_incomplete_seal_receipt_never_publishes(self):
        receipt = self.file("seal.json", json.dumps({"id": ID, "artifact": "/tmp/wrong", "sha256": "0"*64}).encode())
        with self.assertRaisesRegex(RuntimeError, "exact_stopped_builder_receipt_required"):
            image.finalize(self.root, receipt, run=lambda *a, **k: self.fail("external command before receipt validation"))
        self.assertFalse((self.root/"native").exists())

    def builder_fixture(self):
        payload = self.root/str(builder.PAYLOAD).lstrip("/")
        payload.mkdir(parents=True)
        names = ("guest-setup.sh", "guest_client_probe.py", "guest_loopback_probe.py", "hostcache_preload.mjs", "firecracker_guest_agent.py", "firecracker-guest-agent.service")
        for name in names:
            (payload/name).write_text("SIMULATED "+name)
        for directory in ("etc/systemd/system/multi-user.target.wants", "etc/sysctl.d", "proc/sys/kernel/random"):
            (self.root/directory).mkdir(parents=True, exist_ok=True)
        (self.root/"proc/cmdline").write_text("SIMULATED")
        (self.root/"proc/sys/kernel/random/boot_id").write_text("SIMULATED_BOOT")
        inputs = {"files": {n: builder.sha(payload/n) for n in names}, "build_seconds": 60,
                  "runner": {"version": "2.1.0", "sha256": "a"*64}, "pnpm": {"version": "12.1.0", "sha256": "b"*64},
                  "origin": {"kind": "canonical-cloud-image"}, "kernel": {"sha256": "c"*64, "release": "6.8.0-147-generic"}, "initrd": {"sha256": "d"*64}, "firecracker": {"sha256": "e"*64}}
        image.save(self.root/"etc/ci-server-inputs.json", inputs)
        readiness = {"ready": True, "docker_ready": True, "uid": 1001}
        class Guest:
            def __init__(self, *args, **kwargs):
                pass
            def prepare(self):
                return {"ready": True, "smoke": "SIMULATED published service"}
            def info(self):
                return readiness
        return inputs, SimpleNamespace(boot_config=lambda text: {"id": ID}, configure_network=lambda *a, **k: None, Guest=Guest)

    def test_failed_installer_never_enables_agent_or_claims_readiness(self):
        inputs, agent = self.builder_fixture()
        def fail(argv, **kwargs):
            self.calls.append(argv)
            if argv[0] == "uname":
                return inputs["kernel"]["release"]
            if argv[0] == "bash":
                raise RuntimeError("SIMULATED installer failure")
            return ""
        with self.assertRaises(RuntimeError):
            builder.provision(inputs, agent, self.root, fail, clock=lambda: 0)
        result = json.loads((self.root/"etc/ci-firecracker-build-result.json").read_text())
        self.assertEqual((result["status"], result["stage"]), ("FAIL", "guest-setup"))
        self.assertEqual(sum(x[0] == "bash" for x in self.calls), 1)
        self.assertFalse((self.root/"etc/systemd/system/multi-user.target.wants/ci-firecracker-agent.service").exists())

    def test_success_calls_installer_once_then_smoke_and_preserves_typed_agent(self):
        inputs, agent = self.builder_fixture()
        def run(argv, **kwargs):
            self.calls.append(argv)
            return inputs["kernel"]["release"] if argv[0] == "uname" else ""
        result = builder.provision(inputs, agent, self.root, run, clock=lambda: 0)
        self.assertEqual(result["status"], "READY_NOT_QUALIFIED")
        self.assertEqual(sum(x[0] == "bash" for x in self.calls), 1)
        self.assertTrue((self.root/"etc/systemd/system/multi-user.target.wants/ci-firecracker-agent.service").is_symlink())
        with self.assertRaisesRegex(RuntimeError, "dirty_builder_refused"):
            builder.provision(inputs, agent, self.root, run, clock=lambda: 0)

    def test_ci_probe_is_accessible_under_private_builder_umask(self):
        inputs, agent = self.builder_fixture()
        checked = []
        def run(argv, **kwargs):
            if argv[0] == "uname":
                return inputs["kernel"]["release"]
            if argv[0] == "bash":
                probe = self.root/"usr/local/lib/ci-server/guest_client_probe.py"
                # The shared installer executes this path as the other ci UID.
                # Its required directory traversal/file read must survive the
                # same restrictive umask as the actual one-shot unit.
                self.assertEqual(probe.parent.stat().st_mode & 0o777, 0o755)
                self.assertTrue(probe.stat().st_mode & 0o004)
                checked.append(True)
            return ""
        previous = os.umask(0o077)
        try:
            builder.provision(inputs, agent, self.root, run, clock=lambda: 0)
        finally:
            os.umask(previous)
        self.assertEqual(checked, [True])

    def test_running_kernel_mismatch_stops_before_any_installer(self):
        inputs, agent = self.builder_fixture()
        def run(argv, **kwargs):
            self.calls.append(argv)
            return "6.18.54"
        with self.assertRaisesRegex(RuntimeError, "running_kernel_mismatch"):
            builder.provision(inputs, agent, self.root, run, clock=lambda: 0)
        self.assertFalse(any(x[0] == "bash" for x in self.calls))

    def test_readiness_and_credential_failure_prevent_sealing(self):
        inputs, agent = self.builder_fixture()
        result = {"status": "READY_NOT_QUALIFIED", "id": ID, "sources": inputs["files"],
                  "inputs_sha256": image.sha(self.root/"etc/ci-server-inputs.json"),
                  "readiness": {"ready": True, "docker_ready": True, "uid": 1001}}
        path = self.root/"etc/ci-firecracker-build-result.json"
        path.write_text(json.dumps(result))
        control = self.root/"etc/ci-firecracker-image.json"
        def pin_control():
            control.write_text(json.dumps({"build_result_sha256": image.sha(path)}))
        pin_control()
        expected_inputs = image.sha(self.root/"etc/ci-server-inputs.json")
        cache = self.root/"home/ci/.cache";cache.mkdir(parents=True)
        for mutation in ({"id": "b"*32}, {"status": "FAIL"}, {"readiness": {"ready": True}}):
            path.write_text(json.dumps({**result, **mutation}))
            pin_control()
            with self.subTest(mutation=mutation), self.assertRaisesRegex(RuntimeError, "readiness_missing_or_mismatch"):
                image.seal_root(self.root, inputs["files"], {"id": ID}, expected_inputs)
            self.assertTrue(cache.exists())
        path.write_text(json.dumps(result))
        pin_control()
        credential = self.file("opt/runner/.credentials")
        with self.assertRaisesRegex(RuntimeError, "credentials_or_launch_state_refused"):
            image.seal_root(self.root, inputs["files"], {"id": ID}, expected_inputs)
        self.assertTrue(credential.exists())
        self.assertTrue(cache.exists())

    def test_actual_guest_prepare_and_info_shapes_feed_builder_receipt(self):
        inputs, _ = self.builder_fixture()
        agent = load("firecracker_guest_agent")
        (self.root/"proc/cmdline").write_text(f"ci.fc_id={ID} ci.fc_ip=172.31.254.2/30 ci.fc_gateway=172.31.254.1 ci.fc_dns=1.1.1.1")
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[:2] == ["uname", "-r"]:
                return inputs["kernel"]["release"]
            if "id" in argv and "-u" in argv:
                return "1001"
            return "SIMULATED_TOOL_VERSION"
        with patch.object(agent.os, "chown"), patch.object(agent.Guest, "smoke", return_value={"service_network": True}):
            result = builder.provision(inputs, agent, self.root, run, clock=lambda: 0)
        self.assertTrue(result["readiness"]["prepare"]["ipv6_loopback"])
        self.assertTrue(result["readiness"]["docker_ready"])
        self.assertEqual(result["readiness"]["uid"], 1001)
        self.assertIsNone(result["readiness"]["job"]["launch_request_id"])

    def test_guest_deadline_stops_later_business_commands(self):
        inputs, agent = self.builder_fixture()
        tick = [0]
        def run(argv, **kwargs):
            self.calls.append(argv)
            tick[0] = 61
            return inputs["kernel"]["release"]
        with self.assertRaisesRegex(RuntimeError, "builder_deadline_expired"):
            builder.provision(inputs, agent, self.root, run, clock=lambda: tick[0])
        self.assertEqual(self.calls, [["systemctl", "stop", *builder.APT_UNITS]])
        self.assertEqual(json.loads((self.root/"etc/ci-firecracker-build-result.json").read_text())["status"], "FAIL")

    def test_input_bytes_drift_never_reaches_sealing_mutations(self):
        inputs, agent = self.builder_fixture()
        expected = image.sha(self.root/"etc/ci-server-inputs.json")
        builder.provision(inputs, agent, self.root,
                          lambda argv, **kwargs: inputs["kernel"]["release"] if argv[0] == "uname" else "",
                          clock=lambda: 0)
        with (self.root/"etc/ci-server-inputs.json").open("a") as stream:
            stream.write(" ")
        with self.assertRaisesRegex(RuntimeError, "guest_input_or_result_bytes_mismatch"):
            image.seal_root(self.root, inputs["files"], {"id": ID}, expected)
        self.assertTrue((self.root/str(builder.PAYLOAD).lstrip("/")).exists())

    def test_installed_manifest_mismatch_refuses_before_create(self):
        helper = self.file("helper")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 60}})
        self.file("manifest.json", b'{"purpose":"image-builder"}')
        self.file("assets/manifest.json", b'{"purpose":"different"}')
        with patch.object(image, "BUILD_ROOT", self.root), self.assertRaisesRegex(RuntimeError, "installed_builder_manifest_mismatch"):
            image.build(self.root, ID, helper, run=lambda *a, **k: self.fail("command before manifest admission"))

    def test_guest_symlink_ancestors_refuse_reads_writes_and_deletes(self):
        external = self.root/"external"
        external.mkdir()
        sentinel = external/"sentinel";sentinel.write_text("KEEP EXTERNAL")
        guest = self.root/"guest";guest.mkdir()
        for ancestor, relative in (("etc", "etc/sentinel"), ("usr", "usr/local/lib/sentinel"),
                                   ("run", "run/ci-firecracker/sentinel"), ("var", "var/lib/sentinel")):
            with self.subTest(ancestor=ancestor):
                link = guest/ancestor;link.symlink_to(external, target_is_directory=True)
                with self.assertRaisesRegex(RuntimeError, "guest_symlink_path_refused"):
                    image.guest_path(guest, relative).write_text("ESCAPED")
                self.assertEqual(sentinel.read_text(), "KEEP EXTERNAL")
                link.unlink()
        (guest/"etc").mkdir()
        leaf = guest/"etc/resolv.conf";leaf.symlink_to(sentinel)
        with self.assertRaisesRegex(RuntimeError, "guest_symlink_path_refused"):
            image.guest_path(guest, "etc/resolv.conf").read_text()
        image.guest_path(guest, "etc/resolv.conf", unlink_leaf=True).unlink()
        self.assertEqual(sentinel.read_text(), "KEEP EXTERNAL")

    def test_actual_overlay_refuses_ancestor_escape_before_external_mutation(self):
        guest = self.root/"guest";guest.mkdir()
        external = self.root/"external";external.mkdir()
        sentinel = external/"hostname";sentinel.write_text("KEEP EXTERNAL")
        (guest/"etc").symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "guest_symlink_path_refused"):
            image.overlay(guest, self.root, {"kernel": {"release": "6.8.0-147-generic"}}, {})
        self.assertEqual(sentinel.read_text(), "KEEP EXTERNAL")
        self.assertEqual(list(external.iterdir()), [sentinel])

    def test_actual_sealer_preserves_external_cache_and_its_sentinel(self):
        inputs, agent = self.builder_fixture()
        expected = image.sha(self.root/"etc/ci-server-inputs.json")
        builder.provision(inputs, agent, self.root,
                          lambda argv, **kwargs: inputs["kernel"]["release"] if argv[0] == "uname" else "",
                          clock=lambda: 0)
        external_temp = tempfile.TemporaryDirectory(prefix="fc-native-external-sentinel-")
        self.addCleanup(external_temp.cleanup)
        external = Path(external_temp.name)
        cache = external/".cache";cache.mkdir()
        sentinel = cache/"sentinel";sentinel.write_text("KEEP EXTERNAL")
        (self.root/"home").mkdir()
        (self.root/"home/ci").symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "guest_symlink_path_refused"):
            image.seal_root(self.root, inputs["files"], {"id": ID}, expected)
        self.assertEqual(sentinel.read_text(), "KEEP EXTERNAL")
        self.assertTrue((self.root/str(builder.PAYLOAD).lstrip("/")).is_dir())

    def mount_reply_fixture(self, observation, leave_mounted=False):
        state = {"mounted": True}
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[0] == "losetup":
                return SimpleNamespace(stdout=b"/dev/loop42\n")
            if argv[0] == "mount":
                raise subprocess.CalledProcessError(1, argv, stderr=b"SIMULATED lost mount reply")
            if argv[0] == "findmnt":
                if not state["mounted"]:
                    raise subprocess.CalledProcessError(1, argv, output=b"", stderr=b"")
                if isinstance(observation, Exception):
                    raise observation
                return SimpleNamespace(stdout=json.dumps({"filesystems": observation}).encode())
            if argv[0] == "umount" and not leave_mounted:
                state["mounted"] = False
            return SimpleNamespace(stdout=b"")
        return run

    def test_lost_mount_reply_unmounts_only_exact_owned_mount_before_detach(self):
        run = self.mount_reply_fixture([{"target": str(self.root), "source": "/dev/loop42"}])
        with self.assertRaises(subprocess.CalledProcessError):
            image.mounted(self.root/"disk", self.root, lambda root: self.fail("action after failed mount"), run)
        operations = [argv[0] for argv in self.calls]
        self.assertEqual(operations, ["losetup", "mount", "findmnt", "umount", "findmnt", "losetup"])
        self.assertEqual(self.calls[-1], ["losetup", "--detach", "/dev/loop42"])

    def test_unknown_or_ambiguous_mount_observation_retains_loop_without_mutation(self):
        variants = ([{"target": str(self.root), "source": "/dev/loop99"}],
                    [{"target": str(self.root), "source": "/dev/loop42"}]*2,
                    [{"target": "/different", "source": "/dev/loop42"}],
                    subprocess.CalledProcessError(1, ["findmnt"], output=b"", stderr=b"SIMULATED permission error"))
        for observation in variants:
            self.calls.clear()
            with self.subTest(observation=observation), self.assertRaisesRegex(RuntimeError, "IMAGE_CLEANUP_UNCERTAIN"):
                image.mounted(self.root/"disk", self.root, lambda root: self.fail("action after mount error"),
                              self.mount_reply_fixture(observation))
            self.assertFalse(any(x[0] == "umount" or "--detach" in x for x in self.calls))

    def test_successful_umount_reply_without_actual_absence_never_detaches(self):
        run = self.mount_reply_fixture([{"target": str(self.root), "source": "/dev/loop42"}], leave_mounted=True)
        with self.assertRaisesRegex(RuntimeError, "IMAGE_CLEANUP_UNCERTAIN"):
            image.mounted(self.root/"disk", self.root, lambda root: self.fail("action after mount error"), run)
        self.assertTrue(any(x[0] == "umount" for x in self.calls))
        self.assertFalse(any("--detach" in x for x in self.calls))

    def test_diagnostic_or_non_normal_shutdown_export_cannot_be_published(self):
        receipt = {"id": ID, "artifact": str(image.BUILD_ROOT/"builds"/ID/"rootfs.ext4"),
                   "sha256": "a"*64, "no_launch_history": True, "process_absent": True,
                   "cleanup_complete": True, "normal_shutdown": True, "diagnostic_only": False}
        for changed in ({"normal_shutdown": False}, {"normal_shutdown": None},
                        {"diagnostic_only": True}, {"diagnostic_only": None}):
            with self.subTest(changed=changed):
                path = self.file("shutdown-receipt.json", json.dumps({**receipt, **changed}).encode())
                with self.assertRaisesRegex(RuntimeError, "exact_stopped_builder_receipt_required"):
                    image.finalize(self.root, path, run=lambda *a, **k: self.fail("operation before normal shutdown proof"))
                self.assertFalse((self.root/"native").exists())

    def test_guest_failure_markers_expose_only_identity_stage_and_error_type(self):
        inputs, agent = self.builder_fixture()
        private = "SIMULATED_PRIVATE_SETUP_DIAGNOSTIC"
        def run(argv, **kwargs):
            if argv[0] == "uname":
                return inputs["kernel"]["release"]
            if argv[0] == "systemctl":
                return ""
            raise RuntimeError(private)
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream), self.assertRaises(RuntimeError):
            builder.provision(inputs, agent, self.root, run, clock=lambda: 0, emit=self.original_marker)
        output = stream.getvalue()
        self.assertIn("CI_FC_IMAGE_STAGE id="+ID+" stage=guest-setup", output)
        self.assertIn("CI_FC_IMAGE_FAIL id="+ID+" stage=guest-setup error=RuntimeError", output)
        self.assertNotIn(private, output)

    def test_console_markers_bind_run_manifest_id_and_file_generation(self):
        run = self.root/"runs"/ID;run.mkdir(parents=True)
        console = run/"console.log"
        console.write_text("CI_FC_IMAGE_FAIL id="+"b"*32+" stage=guest-setup error=RuntimeError\n"
                           "serial-prefix CI_FC_IMAGE_STAGE id="+ID+" stage=guest-setup")
        created = {"id": ID, "run": str(run), "manifest_sha256": "c"*64}
        with patch.object(image, "BUILD_ROOT", self.root):
            with self.assertRaisesRegex(RuntimeError, "builder_console_identity_mismatch"):
                image.BuilderConsole(ID, {**created, "run": "/different"}, "c"*64)
            reader = image.BuilderConsole(ID, created, "c"*64)
            self.assertEqual(reader.read(), [])
            with console.open("a") as stream:
                stream.write("\nCI_FC_IMAGE_FAIL id="+ID+" stage=guest-setup error=RuntimeError\n")
            markers = reader.read()
            self.assertEqual([m["kind"] for m in markers], ["STAGE", "FAIL"])
            replacement = run/"replacement";replacement.write_text("SIMULATED replacement")
            os.replace(replacement, console)
            with self.assertRaisesRegex(RuntimeError, "builder_console_generation_changed"):
                reader.read()

    def test_actual_build_boundary_seals_immediately_on_its_own_failure_marker(self):
        helper = self.file("helper")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 5400}})
        manifest = self.file("manifest.json", b'{"SIMULATED":true}')
        self.file("assets/manifest.json", manifest.read_bytes())
        run_dir = self.root/"runs"/ID;run_dir.mkdir(parents=True)
        (run_dir/"console.log").write_text("CI_FC_IMAGE_FAIL id="+ID+" stage=guest-setup error=CalledProcessError\n")
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[1] == "create":
                return SimpleNamespace(stdout=json.dumps({"id": ID, "run": str(run_dir),
                    "manifest_sha256": image.sha(manifest)}).encode())
            self.assertEqual(argv[1], "seal-image")
            return SimpleNamespace(stdout=b'{"cleanup_complete":true,"diagnostic_only":true,"normal_shutdown":false}')
        with patch.object(image, "BUILD_ROOT", self.root), contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaisesRegex(RuntimeError, "builder_reported_failure"):
            image.build(self.root, ID, helper, run, clock=lambda: 0,
                        wait=lambda seconds: self.fail("no wait after explicit failure"))
        self.assertEqual([argv[1] for argv in self.calls], ["create", "seal-image"])
        failure = json.loads((self.root/"builder-failure.json").read_text())
        self.assertTrue(failure["preservation_and_cleanup_receipt"]["diagnostic_only"])
        self.assertFalse((self.root/"native").exists())

    def test_a_builder_whose_vmm_exited_stops_at_once_instead_of_waiting_out_the_deadline(self):
        helper = self.file("helper")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 5400}})
        manifest = self.file("manifest.json", b'{"SIMULATED":true}')
        self.file("assets/manifest.json", manifest.read_bytes())
        run_dir = self.root/"runs"/ID;run_dir.mkdir(parents=True)
        (run_dir/"console.log").write_text("Firecracker panicked: Unable to open or read from the configuration file\n")
        infos = []
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[1] == "create":
                return SimpleNamespace(stdout=json.dumps({"id": ID, "run": str(run_dir),
                    "manifest_sha256": image.sha(manifest)}).encode())
            if argv[1] == "info":
                infos.append(argv)
                if len(infos) == 1:  # the guest agent is not up yet: keep waiting
                    raise subprocess.CalledProcessError(1, argv, stderr=b'{"code": "guest_reply_uncertain"}\n')
                raise subprocess.CalledProcessError(1, argv, stderr=b'{"code": "unit_absence_unproved", "ok": false}\n')
            return SimpleNamespace(stdout=b'{"cleanup_complete":true,"diagnostic_only":true,"normal_shutdown":false}')
        with patch.object(image, "BUILD_ROOT", self.root), contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaisesRegex(RuntimeError, "^builder_vmm_exited$"):
            image.build(self.root, ID, helper, run, clock=lambda: 0, wait=lambda seconds: None)
        self.assertEqual([argv[1] for argv in self.calls], ["create", "info", "info", "seal-image"])
        self.assertEqual(json.loads((self.root/"builder-failure.json").read_text())["outcome"], "FAIL")

    def test_failed_seal_records_the_helper_code_before_the_preserving_retry(self):
        helper = self.file("helper")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 5400}})
        manifest = self.file("manifest.json", b'{"SIMULATED":true}')
        self.file("assets/manifest.json", manifest.read_bytes())
        run_dir = self.root/"runs"/ID;run_dir.mkdir(parents=True)
        (run_dir/"console.log").write_text("CI_FC_IMAGE_STAGE id="+ID+" stage=complete\n")
        seals = []
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[1] == "create":
                return SimpleNamespace(stdout=json.dumps({"id": ID, "run": str(run_dir),
                    "manifest_sha256": image.sha(manifest)}).encode())
            if argv[1] == "info":
                return SimpleNamespace(stdout=b'{"uid":1001,"docker_ready":true}')
            seals.append(argv)
            if len(seals) == 1:
                raise subprocess.CalledProcessError(1, argv, stderr=b'{"code": "vmm_identity_changed", '
                                                    b'"error": "RuntimeError", "ok": false, "retained": true}\n')
            return SimpleNamespace(stdout=b'{"cleanup_complete":true,"diagnostic_only":true,"normal_shutdown":false}')
        with patch.object(image, "BUILD_ROOT", self.root), contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaises(subprocess.CalledProcessError):
            image.build(self.root, ID, helper, run, clock=lambda: 0, wait=lambda seconds: None)
        self.assertEqual(len(seals), 2)
        failure = json.loads((self.root/"builder-failure.json").read_text())
        self.assertEqual(failure["stage_error_code"], "vmm_identity_changed")
        for stderr in (None, b"", b"not json\n", b'{"code": "Has Spaces"}\n', b'["x"]\n'):
            with self.subTest(stderr=stderr):
                self.assertIsNone(image.helper_error_code(subprocess.CalledProcessError(1, ["x"], stderr=stderr)))
        self.assertIsNone(image.helper_error_code(RuntimeError("builder_reported_failure")))

    def test_installer_child_uses_public_tool_umask_while_parent_logs_stay_private(self):
        logdir = self.root/"private-setup-logs"
        argv = ["bash", "/SIMULATED/guest-setup.sh", "2.1.0", "a"*64, "12.1.0", "b"*64]
        def child(actual_argv, **kwargs):
            self.assertEqual(actual_argv, argv)
            self.assertEqual(kwargs["umask"], 0o022)
            self.assertTrue(kwargs["check"])
            self.assertEqual(kwargs["timeout"], 123)
            for name in ("stdout", "stderr"):
                self.assertEqual(os.fstat(kwargs[name].fileno()).st_mode & 0o777, 0o600)
                kwargs[name].write(b"SIMULATED private installer output")
            # A child-only argument must not relax the parent writing these logs.
            parent_mask = os.umask(0o077)
            self.assertEqual(parent_mask, 0o077)
        previous = os.umask(0o077)
        try:
            logdir.mkdir(mode=0o700)
            with patch.object(builder.subprocess, "run", side_effect=child) as execute:
                self.assertEqual(builder.run_installer(argv, logdir, timeout=123), "")
            execute.assert_called_once()
            self.assertEqual(logdir.stat().st_mode & 0o777, 0o700)
            for name in ("setup.stdout.raw", "setup.stderr.raw"):
                self.assertEqual((logdir/name).stat().st_mode & 0o777, 0o600)
        finally:
            os.umask(previous)

    def test_docker_first_initialization_uses_selected_legacy_backends(self):
        inputs, agent = self.builder_fixture()
        backend = {"iptables": "nft", "ip6tables": "nft"}
        daemon = {}
        def run(argv, **kwargs):
            self.calls.append(argv)
            if argv[0] == "uname":
                return inputs["kernel"]["release"]
            if argv[0] == "update-alternatives":
                backend[argv[2]] = "legacy"
            if argv[0] == "bash":
                # Shared installer/package postinst starts Docker on first use.
                daemon.update(backend)
            return ""
        class BackendGuest:
            def __init__(self, *args, **kwargs):
                pass
            def prepare(self):
                if daemon != backend:
                    raise RuntimeError("SIMULATED_DOCKER_NAT_CHAIN_MISSING")
                return {"ready": True}
            def info(self):
                return {"ready": True, "docker_ready": True, "uid": 1001}
        agent.Guest = BackendGuest
        result = builder.provision(inputs, agent, self.root, run, clock=lambda: 0)
        self.assertEqual(result["status"], "READY_NOT_QUALIFIED")
        self.assertEqual(daemon, {"iptables": "legacy", "ip6tables": "legacy"})
        self.assertEqual(sum(argv[0] == "bash" for argv in self.calls), 1)

    def test_non_setup_failure_preserves_private_stderr_stdout_without_console_leak(self):
        logdir = self.root/"private-command-logs"
        argv = ["docker", "run", "SIMULATED_ARG_NEVER_LOGGED"]
        private_error, private_output = b"SIMULATED_DNAT_FAILURE", b"SIMULATED_PARTIAL_STDOUT"
        def failed(actual_argv, **kwargs):
            self.assertEqual(actual_argv, argv)
            self.assertEqual(os.fstat(kwargs["stderr"].fileno()).st_mode & 0o777, 0o600)
            kwargs["stderr"].write(private_error)
            raise subprocess.CalledProcessError(125, actual_argv, output=private_output)
        previous = os.umask(0o077)
        console = io.StringIO()
        try:
            logdir.mkdir(mode=0o700)
            with patch.object(builder.subprocess, "run", side_effect=failed), contextlib.redirect_stdout(console), \
                 contextlib.redirect_stderr(console), self.assertRaises(subprocess.CalledProcessError):
                builder.run_command(argv, logdir, timeout=30)
            stderr = logdir/"commands.stderr.raw"
            stdout = logdir/"commands.failed-stdout.raw"
            self.assertIn(private_error, stderr.read_bytes())
            self.assertIn(private_output, stdout.read_bytes())
            self.assertEqual(console.getvalue(), "")
            for path in (stderr, stdout):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(argv[-1].encode(), path.read_bytes())
        finally:
            os.umask(previous)

    def test_ipv6_stage_and_full_error_type_survive_exact_console_parser(self):
        run = self.root/"runs"/ID;run.mkdir(parents=True)
        console = run/"console.log"
        stage, error_type = "actual-ci-docker-ipv6-service-readiness", "CalledProcessError"
        console.write_text(f"serial-prefix CI_FC_IMAGE_FAIL id={ID} stage={stage} error={error_type}\n")
        created = {"id": ID, "run": str(run), "manifest_sha256": "c"*64}
        with patch.object(image, "BUILD_ROOT", self.root):
            reader = image.BuilderConsole(ID, created, "c"*64)
            self.assertEqual(reader.read(), [{"kind": "FAIL", "id": ID, "stage": stage, "error_type": error_type}])
            with console.open("a") as stream:
                stream.write(f"CI_FC_IMAGE_FAIL id={ID} stage="+"a"*65+" error=RuntimeError\n")
                stream.write(f"CI_FC_IMAGE_FAIL id={ID} stage=ipv6 error="+"E"*129+"\n")
            self.assertEqual(reader.read(), [])

    def test_failure_result_file_and_parent_are_durable_before_failure_marker(self):
        inputs, agent = self.builder_fixture()
        durable = []
        actual_fsync = os.fsync
        def sync(fd):
            actual_fsync(fd)
            durable.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        def run(argv, **kwargs):
            if argv[0] == "uname":
                return inputs["kernel"]["release"]
            if argv[0] == "bash":
                raise RuntimeError("SIMULATED installer failure")
            return ""
        failures = []
        def emit(identity, stage, error_type=None):
            if error_type:
                self.assertEqual(durable, ["file", "directory"])
                result = json.loads((self.root/"etc/ci-firecracker-build-result.json").read_text())
                self.assertEqual((result["status"], result["stage"], result["error"]), ("FAIL", "guest-setup", "RuntimeError"))
                failures.append(True)
        with patch.object(builder.os, "fsync", side_effect=sync), self.assertRaises(RuntimeError):
            builder.provision(inputs, agent, self.root, run, clock=lambda: 0, emit=emit)
        self.assertEqual(failures, [True])

    def test_bootstrap_does_not_emit_failure_permission_before_diagnostic_is_durable(self):
        result_path = self.root/"etc/bootstrap-result.json"
        with patch.object(builder, "write_result", side_effect=OSError("SIMULATED storage failure")), \
             patch.object(builder, "serial_marker") as marker, contextlib.redirect_stdout(io.StringIO()):
            builder.bootstrap_failure(ID, "RuntimeError", result_path)
        marker.assert_not_called()


class StoreReflinkTests(unittest.TestCase):
    """#31463: a builder root on fcd's store clones the asset rootfs by FICLONE; finalize makes native/rootfs.ext4 with one
    deliberate byte copy (cp --reflink=never) for a contiguous layout. A builder root elsewhere copies with cp --reflink=auto as before.
    The kernel call and the commands are faked, so this runs on any filesystem."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-native-reflink-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls, self.clones = [], []
        self.cp = lambda src, dst: shutil.copyfile(src, dst)
        self.filefrag = lambda path: SimpleNamespace(stdout=(path+": 88 extents found\n").encode(), returncode=0)
        self.dumpe2fs = lambda path: listing()

    def scope(self, store):
        build_root = self.root/"fcd"/"image-builder" if store else self.root/"build"
        build_root.mkdir(parents=True)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for patcher in (patch.object(image, "BUILD_ROOT", build_root), patch.object(image, "STORE", self.root/"fcd"),
                        patch.object(image, "GIB", 4096), patch.object(image.os, "chown")):
            stack.enter_context(patcher)
        return build_root

    def runner(self, argv, timeout=0):
        self.calls.append(list(argv))
        if argv[0] == "cp":
            self.cp(argv[-2], argv[-1])
        if argv[0] == "filefrag":
            return self.filefrag(argv[-1])
        if argv[0] == "dumpe2fs":
            return self.dumpe2fs(argv[-1])
        return SimpleNamespace(stdout=b"", returncode=0)

    def clone_file(self, src, dst):
        self.clones.append((os.fstat(src).st_ino, os.fstat(dst).st_ino))
        os.write(dst, os.read(src, 1 << 20))

    def refuse(self, code):
        return lambda src, dst: (_ for _ in ()).throw(OSError(code, os.strerror(code)))

    def sealed_export(self, build_root):
        exported = build_root/"builds"/ID/"rootfs.ext4"
        exported.parent.mkdir(parents=True)
        exported.write_bytes(os.urandom(4096))
        receipt = {"id": ID, "artifact": str(exported), "sha256": image.sha(exported), "no_launch_history": True, "process_absent": True,
                   "cleanup_complete": True, "normal_shutdown": True, "diagnostic_only": False}
        output = self.root/"out"
        output.mkdir()
        cfg = {"rootfs_size_gib": 1, "origin": {"sha256": "c"*64, "kind": "canonical-cloud-image"}, "kernel": {}, "initrd": {}, "firecracker": {}}
        (output/"verified-inputs.json").write_text(json.dumps({"config": cfg, "signature_proofs": {}}))
        (output/"sources.json").write_text("{}")
        (output/"guest-inputs.json").write_text("{}")
        (output/"builder-seal-receipt.json").write_text(json.dumps(receipt))
        return exported, output

    def finalize(self, output, clone_file):
        with patch.object(image, "clone_file", side_effect=clone_file), \
                patch.object(image, "mounted", side_effect=lambda rootfs, root, action, run: {"ready": True}):
            return image.finalize(output, output/"builder-seal-receipt.json", run=self.runner)

    def test_on_the_store_finalize_byte_copies_the_export_without_a_clone_and_leaves_the_export_untouched(self):
        exported, output = self.sealed_export(self.scope(store=True))
        before, info = exported.read_bytes(), exported.stat()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = self.finalize(output, lambda src, dst: self.fail("FICLONE for native/rootfs.ext4"))
        rootfs = output/"native"/"rootfs.ext4"
        self.assertEqual(self.clones, [])
        self.assertEqual(self.calls[0], ["cp", "--reflink=never", "--sparse=always", "--no-clobber", str(exported), str(rootfs)])
        self.assertEqual([argv[0] for argv in self.calls[1:]], ["e2fsck", "e2fsck", "dumpe2fs", "filefrag"],
                         "fsck, the seal (mounted), the check, the inode tables, the count")
        self.assertEqual(self.calls[-2], ["dumpe2fs", str(rootfs)], "the full group listing of the finished native rootfs, never -h")
        self.assertEqual(self.calls[-1], ["filefrag", str(rootfs)], "the extents of the finished native rootfs")
        self.assertNotEqual(rootfs.stat().st_ino, exported.stat().st_ino)
        self.assertEqual((rootfs.read_bytes(), exported.read_bytes()), (before, before))
        after = exported.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns, after.st_size), (info.st_ino, info.st_mtime_ns, info.st_size), "the sealed export is not rewritten")
        manifest = json.loads((output/"native"/"manifest.json").read_text())
        self.assertEqual(manifest["build"]["id"], ID)
        self.assertEqual(result["manifest_sha256"], image.sha(output/"native"/"manifest.json"))
        report = json.loads((output/"native"/"build-report.json").read_text())
        self.assertEqual(report["native_rootfs_extents"], {"count": 88, "reason": None})
        self.assertEqual(report["native_rootfs_itable"], {"groups": 640, "uninit": 0})
        self.assertIn("FC_IMAGE_NATIVE rootfs_extents=88\n", stderr.getvalue())
        self.assertIn("FC_IMAGE_ITABLE stage=native groups=640 uninit=0\n", stderr.getvalue())

    def test_a_native_rootfs_with_groups_lacking_an_initialised_inode_table_fails_and_writes_no_native_image(self):
        def raises(error):
            return lambda path: (_ for _ in ()).throw(error)

        cases = (("uninit", lambda path: listing(unzeroed=range(460, 640)), "rootfs_itable_uninit:180"),
                 ("exit", raises(subprocess.CalledProcessError(1, ["dumpe2fs"])), "rootfs_itable_unreadable:dumpe2fs_exit_1"),
                 # Accepted on a paused guest's snapshot disk only: nothing has this one mounted.
                 ("stale block bitmap", raises(subprocess.CalledProcessError(156, ["dumpe2fs"], listing().stdout)),
                  "rootfs_itable_unreadable:dumpe2fs_exit_156"),
                 ("stale inode bitmap", raises(subprocess.CalledProcessError(147, ["dumpe2fs"], listing().stdout)),
                  "rootfs_itable_unreadable:dumpe2fs_exit_147"),
                 ("missing", raises(FileNotFoundError(image.errno.ENOENT, "dumpe2fs")), "rootfs_itable_unreadable:dumpe2fs_unavailable_ENOENT"),
                 ("timeout", raises(subprocess.TimeoutExpired(["dumpe2fs"], 300)), "rootfs_itable_unreadable:dumpe2fs_timeout"),
                 ("header only", lambda path: SimpleNamespace(stdout=b"\n".join(listing().stdout.split(b"\n")[:5]), returncode=0),
                  "rootfs_itable_unreadable:dumpe2fs_group_listing_incomplete"))
        for store in (True, False):
            for name, dumpe2fs, code in cases:
                with self.subTest(name, store=store):
                    exported, output = self.sealed_export(self.scope(store=store))
                    self.dumpe2fs, self.calls = dumpe2fs, []
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr), self.assertRaisesRegex(RuntimeError, "^"+code+"$"):
                        self.finalize(output, lambda src, dst: self.fail("FICLONE for native/rootfs.ext4"))
                    self.assertFalse((output/"native").exists(), "no native/ to promote, and none to block a rerun")
                    self.assertEqual([argv[0] for argv in self.calls], ["cp", "e2fsck", "e2fsck", "dumpe2fs"], "checked after the seal")
                    self.assertIn("FC_IMAGE_ITABLE stage=native ", stderr.getvalue())
                    shutil.rmtree(self.root/("fcd" if store else "build"))
                    shutil.rmtree(output)

    def test_on_the_store_a_failed_or_timed_out_copy_is_named_and_writes_no_native_image(self):
        def exits(src, dst):
            Path(dst).write_bytes(b"partial")
            raise subprocess.CalledProcessError(1, ["cp"])

        def times_out(src, dst):
            Path(dst).write_bytes(b"partial")
            raise subprocess.TimeoutExpired(["cp"], image.NATIVE_COPY_TIMEOUT)

        for name, cp, code in (("exit", exits, "native_copy_failed:exit_1"), ("timeout", times_out, "native_copy_failed:timeout")):
            with self.subTest(name):
                exported, output = self.sealed_export(self.scope(store=True))
                info = exported.stat()
                self.cp, self.calls = cp, []
                with self.assertRaisesRegex(RuntimeError, "^"+code+"$"):
                    self.finalize(output, lambda src, dst: self.fail("FICLONE for native/rootfs.ext4"))
                self.assertFalse((output/"native").exists(), "no native/rootfs.ext4, and no half-made native/ to block a rerun")
                self.assertEqual([argv[0] for argv in self.calls], ["cp"], "no fsck, no seal")
                self.assertEqual((exported.stat().st_ino, exported.stat().st_mtime_ns), (info.st_ino, info.st_mtime_ns))
                shutil.rmtree(self.root/"fcd")
                shutil.rmtree(output)

    def test_on_the_store_a_copy_that_differs_from_the_receipt_is_export_copy_mismatch_and_writes_no_native_image(self):
        def wrong_bytes(src, dst):
            Path(dst).write_bytes(bytes(4096))

        def short(src, dst):
            Path(dst).write_bytes(Path(src).read_bytes()[:-1])

        for name, cp in (("sha256", wrong_bytes), ("size", short)):
            with self.subTest(name):
                exported, output = self.sealed_export(self.scope(store=True))
                self.cp, self.calls = cp, []
                with self.assertRaisesRegex(RuntimeError, "^export_copy_mismatch$"):
                    self.finalize(output, lambda src, dst: self.fail("FICLONE for native/rootfs.ext4"))
                self.assertFalse((output/"native").exists())
                self.assertEqual([argv[0] for argv in self.calls], ["cp"], "no fsck, no seal")
                self.assertTrue(exported.is_file())
                shutil.rmtree(self.root/"fcd")
                shutil.rmtree(output)

    def test_an_unreadable_extent_count_is_recorded_as_null_with_its_reason_and_the_build_goes_on(self):
        def raises(error):
            return lambda path: (_ for _ in ()).throw(error)

        cases = (("missing", raises(FileNotFoundError(image.errno.ENOENT, "filefrag")), "filefrag_unavailable_ENOENT"),
                 ("exit", raises(subprocess.CalledProcessError(1, ["filefrag"])), "filefrag_exit_1"),
                 ("timeout", raises(subprocess.TimeoutExpired(["filefrag"], 60)), "filefrag_timeout"),
                 ("unparsed", lambda path: SimpleNamespace(stdout=b"FIEMAP unsupported\n", returncode=0), "filefrag_output_unparsed"))
        for name, filefrag, reason in cases:
            with self.subTest(name):
                exported, output = self.sealed_export(self.scope(store=True))
                self.filefrag = filefrag
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    result = self.finalize(output, lambda src, dst: self.fail("FICLONE for native/rootfs.ext4"))
                self.assertEqual(result["native"], str(output/"native"))
                report = json.loads((output/"native"/"build-report.json").read_text())
                self.assertEqual(report["outcome"], "NATIVE_BUILD_READY_NOT_CI_QUALIFIED")
                self.assertEqual(report["native_rootfs_extents"], {"count": None, "reason": reason})
                self.assertIn("FC_IMAGE_NATIVE rootfs_extents=null reason="+reason+"\n", stderr.getvalue())
                shutil.rmtree(self.root/"fcd")
                shutil.rmtree(output)

    def test_on_root_finalize_copies_with_cp_as_before_and_carries_on_past_the_copy(self):
        exported, output = self.sealed_export(self.scope(store=False))
        with contextlib.redirect_stderr(io.StringIO()):
            self.finalize(output, lambda src, dst: self.fail("FICLONE off the store"))
        self.assertEqual(self.calls[0], ["cp", "--reflink=auto", "--sparse=always", "--no-clobber", str(exported), str(output/"native"/"rootfs.ext4")])
        self.assertEqual([argv[0] for argv in self.calls[1:]], ["e2fsck", "e2fsck", "dumpe2fs", "filefrag"], "the same check off the store")
        self.assertTrue((output/"native"/"manifest.json").is_file())

    def assets_fixture(self, build_root, boot=b"KERNEL"):
        (build_root/"assets").mkdir()
        (build_root/"assets/host-policy.json").write_text('{"denied_cidrs": []}')
        output = self.root/"bundle"
        output.mkdir()
        config = {}
        for name, data in {"kernel": boot, "initrd": b"INITRD", "firecracker": b"FC"}.items():
            (self.root/name).write_bytes(data)
            config[name] = {"file": str(self.root/name), "sha256": image.hashlib.sha256(data).hexdigest()}
        (output/"verified-inputs.json").write_text(json.dumps({"config": config}))
        (output/"rootfs.ext4").write_bytes(b"ROOTFS")
        (output/"manifest.json").write_text(json.dumps({"purpose": "image-builder", "rootfs": {"sha256": image.hashlib.sha256(b"ROOTFS").hexdigest()}}))
        return output

    def test_on_the_store_asset_install_clones_the_rootfs_and_byte_copies_only_the_small_boot_files(self):
        build_root = self.scope(store=True)
        output = self.assets_fixture(build_root)
        stderr = io.StringIO()
        with patch.object(image, "clone_file", side_effect=self.clone_file), contextlib.redirect_stderr(stderr):
            image.install_builder_assets(output, run=self.runner, stamp="t1")
        self.assertEqual(len(self.clones), 1, "rootfs.ext4 only")
        self.assertEqual((build_root/"assets/rootfs.ext4").read_bytes(), b"ROOTFS")
        self.assertEqual(sorted(Path(argv[-1]).name for argv in self.calls), ["firecracker", "host-policy.json", "initrd", "manifest.json", "vmlinux"])
        self.assertTrue(all(argv[:2] == ["cp", "--reflink=never"] for argv in self.calls), "an explicit byte copy, never --reflink=auto")
        boot = sum(len(data) for data in (b"KERNEL", b"INITRD", b"FC")) + (output/"manifest.json").stat().st_size + len('{"denied_cidrs": []}')
        self.assertIn("FC_IMAGE_ASSETS rootfs=reflink boot_files_byte_copied=%d" % boot, stderr.getvalue())

    def test_on_the_store_boot_files_over_the_cap_or_a_refused_rootfs_clone_never_replace_the_assets(self):
        build_root = self.scope(store=True)
        output = self.assets_fixture(build_root)
        with patch.object(image, "BOOT_COPY_MAX", 10), patch.object(image, "clone_file", side_effect=self.clone_file), \
                self.assertRaisesRegex(RuntimeError, "boot_file_copy_over_cap"):
            image.install_builder_assets(output, run=self.runner, stamp="t1")
        self.assertEqual((self.calls, self.clones), ([], []))
        self.assertFalse((build_root/"assets.new-t1").exists())
        for stamp, code, name in (("t2", image.errno.EXDEV, "EXDEV"), ("t3", image.errno.EOPNOTSUPP, "EOPNOTSUPP")):
            with self.subTest(errno=name):
                with patch.object(image, "clone_file", side_effect=self.refuse(code)), \
                        self.assertRaisesRegex(RuntimeError, "^asset_reflink_refused:" + name + "$"):
                    image.install_builder_assets(output, run=self.runner, stamp=stamp)
                self.assertEqual([p.name for p in (build_root/"assets").iterdir()], ["host-policy.json"])
                self.assertFalse((build_root/("assets.prev-" + stamp)).exists())
                self.assertFalse((build_root/("assets.new-" + stamp)/"rootfs.ext4").exists())
                self.assertFalse(any(Path(argv[-1]).name == "rootfs.ext4" or "--reflink=auto" in argv for argv in self.calls),
                                 "no byte copy of the rootfs after a refused clone")


class SIMULATEDOrchestrationTests(unittest.TestCase):
    """The one-script flow: config, builder-asset install, ordered stages and the guest module check."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-native-flow-SIMULATED-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def previous_manifest(self):
        def proof(name):
            return {"command": ["gpgv", "--status-fd=1", "--keyring", "/d/"+name+"/keyring", "/d/"+name+"/SHA256SUMS.gpg", "/d/"+name+"/SHA256SUMS"]}
        value = {"origin": {"kind": "canonical-cloud-image", "release_date": "20261017", "url": "https://u/x.img", "sha256": "a"*64,
                            "verification": {"image": proof("checksums"), "kernel": proof("boot_checksums"), "initrd": proof("boot_checksums")}},
                 "kernel": {"file": "/d/k", "sha256": "b"*64, "bytes": 1, "url": "https://u/k", "release": "6.8.0-147-generic"},
                 "initrd": {"file": "/d/i", "sha256": "c"*64, "bytes": 1, "url": "https://u/i"},
                 "firecracker": {"file": "/d/f", "sha256": "d"*64}}
        path = self.root/"previous.json"
        path.write_text(json.dumps(value))
        return path

    def test_config_reuses_the_authenticated_downloads_and_pins_the_new_tools(self):
        downloads = self.root/"downloads"
        downloads.mkdir()
        (downloads/"ubuntu.img").write_bytes(b"IMG")
        out = self.root/"config.json"
        result = image.make_config(self.previous_manifest(), downloads, ("2.338.0", "e"*64), ("12.3.4", "f"*64), out)
        config = json.loads(out.read_text())
        self.assertEqual(result["config_sha256"], image.sha(out))
        self.assertEqual(config["ubuntu_image"], str(downloads/"ubuntu.img"))
        self.assertEqual(config["checksums"], {"file": "/d/checksums/SHA256SUMS", "signature": "/d/checksums/SHA256SUMS.gpg",
                                                 "keyring": "/d/checksums/keyring", "signing_fingerprint": image.SIGNER})
        self.assertEqual(config["boot_checksums"]["file"], "/d/boot_checksums/SHA256SUMS")
        self.assertEqual((config["runner"], config["pnpm"]), ({"version": "2.338.0", "sha256": "e"*64}, {"version": "12.3.4", "sha256": "f"*64}))
        self.assertEqual(config["kernel"]["release"], "6.8.0-147-generic")
        self.assertNotIn("verification", config["origin"])
        with self.assertRaises(FileExistsError):
            image.make_config(self.previous_manifest(), downloads, ("2.338.0", "e"*64), ("12.3.4", "f"*64), out)

    def test_config_needs_exactly_one_downloaded_ubuntu_image(self):
        downloads = self.root/"downloads"
        downloads.mkdir()
        for count in (0, 2):
            for index in range(count):
                (downloads/("u%d.img" % index)).write_bytes(b"IMG")
            with self.assertRaisesRegex(RuntimeError, "single_ubuntu_image_required"):
                image.make_config(self.previous_manifest(), downloads, ("2.338.0", "e"*64), ("12.3.4", "f"*64), self.root/("c%d.json" % count))

    def install_fixture(self):
        build_root = self.root/"build"
        (build_root/"assets").mkdir(parents=True)
        (build_root/"assets/host-policy.json").write_text('{"denied_cidrs": []}')
        output = self.root/"output"
        output.mkdir()
        files = {"kernel": b"KERNEL", "initrd": b"INITRD", "firecracker": b"FC"}
        config = {}
        for name, data in files.items():
            (self.root/name).write_bytes(data)
            config[name] = {"file": str(self.root/name), "sha256": image.hashlib.sha256(data).hexdigest()}
        (output/"verified-inputs.json").write_text(json.dumps({"config": config}))
        (output/"rootfs.ext4").write_bytes(b"ROOTFS")
        (output/"manifest.json").write_text(json.dumps({"purpose": "image-builder", "rootfs": {"sha256": image.hashlib.sha256(b"ROOTFS").hexdigest()}}))
        return build_root, output

    def install(self, output, stamp="t1"):
        copy = lambda argv, timeout=0: subprocess.run(argv, check=True)
        with patch.object(image, "BUILD_ROOT", self.root/"build"), patch.object(image.os, "chown"):
            return image.install_builder_assets(output, run=copy, stamp=stamp)

    def test_builder_assets_are_staged_verified_and_swapped_keeping_the_previous(self):
        build_root, output = self.install_fixture()
        result = self.install(output)
        assets = build_root/"assets"
        self.assertEqual({p.name for p in assets.iterdir()}, {"rootfs.ext4", "manifest.json", "vmlinux", "initrd", "firecracker", "host-policy.json"})
        self.assertEqual((assets/"vmlinux").read_bytes(), b"KERNEL")
        self.assertEqual((assets/"host-policy.json").read_text(), '{"denied_cidrs": []}')
        self.assertEqual(stat.S_IMODE((assets/"rootfs.ext4").stat().st_mode), 0o444)
        self.assertEqual(stat.S_IMODE((assets/"firecracker").stat().st_mode), 0o555)
        self.assertEqual(result["previous"], str(build_root/"assets.prev-t1"))
        self.assertTrue((build_root/"assets.prev-t1/host-policy.json").exists())
        self.assertFalse((build_root/"assets.new-t1").exists())

    def test_a_first_build_installs_the_assets_with_the_host_policy_it_is_given(self):
        build_root, output = self.install_fixture()
        shutil.rmtree(build_root/"assets")
        copy = lambda argv, timeout=0: subprocess.run(argv, check=True)
        with patch.object(image, "BUILD_ROOT", build_root), patch.object(image.os, "chown"):
            with self.assertRaisesRegex(RuntimeError, "first_build_needs_host_policy"):
                image.install_builder_assets(output, run=copy, stamp="t1")
            self.assertFalse((build_root/"assets").exists())
            policy = self.root/"host-policy.json"
            policy.write_text('{"denied_cidrs": ["192.0.2.10/32"], "require_global_host_cidr": false}')
            result = image.install_builder_assets(output, run=copy, stamp="t2", host_policy=policy)
            self.assertIsNone(result["previous"])
            self.assertEqual((build_root/"assets/host-policy.json").read_text(), policy.read_text())
            self.assertEqual(stat.S_IMODE((build_root/"assets/host-policy.json").stat().st_mode), 0o444)
            # A later build carries the installed policy over and refuses another.
            with self.assertRaisesRegex(RuntimeError, "host_policy_carried_over_from_previous_assets"):
                image.install_builder_assets(output, run=copy, stamp="t3", host_policy=policy)

    def test_all_stops_after_the_stage_it_is_asked_to(self):
        order = []
        stages = {name: (lambda name=name: order.append(name) or {"stage": name}) for name in image.STAGES}
        with contextlib.redirect_stderr(io.StringIO()):
            result = image.run_all("/c.json", "/out", "/helper", stages=stages, stop="build")
        self.assertEqual(order, ["prepare", "install", "build"])
        self.assertNotIn("snapshot", result)

    def test_the_rootfs_size_is_the_configs_and_bounded(self):
        self.assertEqual(image.rootfs_gib({}), 80)
        self.assertEqual(image.rootfs_gib({"rootfs_size_gib": 8}), 8)
        for bad in (0, 81, "8", 8.0):
            with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, "rootfs_size_gib_invalid"):
                image.rootfs_gib({"rootfs_size_gib": bad})

    def test_a_hash_mismatch_never_replaces_the_live_assets(self):
        build_root, output = self.install_fixture()
        (output/"rootfs.ext4").write_bytes(b"TAMPERED")
        with self.assertRaisesRegex(RuntimeError, "rootfs_ext4_install_hash_mismatch"):
            self.install(output)
        self.assertEqual({p.name for p in (build_root/"assets").iterdir()}, {"host-policy.json"})
        self.assertFalse((build_root/"assets.prev-t1").exists())

    def test_only_a_builder_manifest_may_be_installed_as_builder_assets(self):
        build_root, output = self.install_fixture()
        (output/"manifest.json").write_text(json.dumps({"purpose": "ci-runner", "rootfs": {"sha256": "0"*64}}))
        with self.assertRaisesRegex(RuntimeError, "builder_manifest_required"):
            self.install(output)
        self.assertFalse((build_root/"assets.new-t1").exists())

    def test_all_runs_prepare_install_build_snapshot_then_check_in_that_order(self):
        order = []
        stages = {name: (lambda name=name: order.append(name) or {"stage": name}) for name in ("prepare", "install", "build", "snapshot", "check")}
        with contextlib.redirect_stderr(io.StringIO()) as log:
            result = image.run_all("/c.json", "/out", "/helper", stages=stages)
        self.assertEqual(order, ["prepare", "install", "build", "snapshot", "check"])
        self.assertRegex(result["builder_id"], "^[a-f0-9]{32}$")
        self.assertIn("FC_IMAGE_STAGE_DONE check", log.getvalue())

    def test_all_passes_classes_and_boot_input_overrides_to_snapshot_and_check(self):
        seen = {}
        with patch.object(image, "snapshot", side_effect=lambda output, classes, overrides, scratch_gib=None: seen.update(snapshot=(output, classes, overrides, scratch_gib)) or {}), \
             patch.object(image, "check", side_effect=lambda output, boots, overrides: seen.update(check=(output, boots, overrides)) or {}), \
             contextlib.redirect_stderr(io.StringIO()):
            stages = {name: (lambda: {}) for name in ("prepare", "install", "build")}
            image.run_all("/c.json", "/out", "/helper", boots=5, stages=stages, classes=("medium",), overrides={"kernel": "/k"})
        self.assertEqual(seen["snapshot"], ("/out", ("medium",), {"kernel": "/k"}, None))  # no scratch drive unless asked
        self.assertEqual(seen["check"], ("/out", 5, {"kernel": "/k"}))

    def test_class_shapes_take_fcds_form_and_bounds(self):
        fcd = load_fcd()
        self.assertEqual(image.class_shapes(""), {})
        cases = ("medium=6x16", " medium = 6x16 , large=12x48", "small=1x2,large=16x64", "huge=6x16", "medium=6", "medium",
                 "medium=6.5x16", "medium=-1x16", "medium=6X16", "medium=0x16", "medium=17x16", "medium=6x1", "medium=6x65",
                 "medium=6x16,medium=8x16", "medium=\u0666x16", "fast=2x2", "fast=2x3", "fats=2x2")
        for text in cases:
            with self.subTest(text):
                try:
                    want = fcd.parse_class_shapes(text)
                except ValueError:
                    with self.assertRaises(RuntimeError):
                        image.class_shapes(text)
                else:
                    self.assertEqual(image.class_shapes(text), want)

    def test_scratch_sizes_are_per_class_gib_and_a_bad_one_is_refused_before_anything_is_built(self):
        self.assertEqual(image.scratch_sizes(""), {})
        self.assertEqual(image.scratch_sizes("small=6,medium=12.5,large=24"), {"small": 6.0, "medium": 12.5, "large": 24.0})
        for bad in ("huge=1", "small", "small=x", "small=0", "small=2000", "small=1,small=2", "small=-1"):
            with self.subTest(bad), self.assertRaises(RuntimeError):
                image.scratch_sizes(bad)

    def test_assets_directory_stays_traversable_for_the_builder_vm_under_a_private_umask(self):
        # main() runs under umask 077; the builder VM runs as another user and must traverse this directory.
        build_root, output = self.install_fixture()
        previous = os.umask(0o077)
        try:
            self.install(output)
        finally:
            os.umask(previous)
        assets = build_root/"assets"
        self.assertEqual(stat.S_IMODE(assets.stat().st_mode), 0o755)
        self.assertEqual({p.name: stat.S_IMODE(p.stat().st_mode) for p in assets.iterdir()},
                         {"rootfs.ext4": 0o444, "manifest.json": 0o444, "vmlinux": 0o444, "initrd": 0o444, "firecracker": 0o555,
                          "host-policy.json": 0o444})

    def test_a_rerun_on_the_same_output_keeps_every_earlier_attempts_records(self):
        helper = self.root/"helper"
        helper.write_bytes(b"SIMULATED")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 60}})
        (self.root/"manifest.json").write_bytes(b'{"SIMULATED":true}')
        (self.root/"assets").mkdir()
        (self.root/"assets/manifest.json").write_bytes(b'{"SIMULATED":true}')
        calls = []

        def fail(argv, **kwargs):
            calls.append(argv[1])
            raise subprocess.CalledProcessError(1, argv)
        with patch.object(image, "BUILD_ROOT", self.root):
            for attempt in (1, 2):
                with self.assertRaises(subprocess.CalledProcessError):
                    image.build(self.root, "%032x" % attempt, helper, fail, clock=lambda: 0, wait=lambda seconds: None)
        self.assertEqual(calls, ["create", "seal-image", "create", "seal-image"])
        self.assertTrue((self.root/"attempts/1/builder-failure.json").exists())
        self.assertTrue((self.root/"builder-failure.json").exists())
        self.assertFalse((self.root/"attempts/2").exists())
        self.assertEqual(image.archive_attempt(self.root), self.root/"attempts/2")
        self.assertIsNone(image.archive_attempt(self.root))

    def test_an_unsettled_builder_run_is_named_before_any_create_attempt(self):
        helper = self.root/"helper"
        helper.write_bytes(b"SIMULATED")
        image.save(self.root/"verified-inputs.json", {"config": {"build_seconds": 60}})
        (self.root/"manifest.json").write_bytes(b'{"SIMULATED":true}')
        (self.root/"assets").mkdir()
        (self.root/"assets/manifest.json").write_bytes(b'{"SIMULATED":true}')
        for name, phase in (("cleaned0", "cleaned"), ("stuck1", "sealing")):
            (self.root/"runs"/name).mkdir(parents=True)
            (self.root/"runs"/name/"state.json").write_text(json.dumps({"phase": phase}))
        (self.root/"runs/broken2").mkdir()
        (self.root/"runs/broken2/state.json").write_text("{")
        with patch.object(image, "BUILD_ROOT", self.root):
            self.assertEqual(image.unsettled_builder_runs(), ["broken2", "stuck1"])
            with self.assertRaisesRegex(RuntimeError, r"unsettled_builder_runs broken2,stuck1; settle each with: .*helper cleanup --builder --id"):
                image.build(self.root, ID, helper, run=lambda *a, **k: self.fail("create attempted past an unsettled run"))
        self.assertFalse((self.root/"attempts").exists())

    def test_all_can_resume_at_a_later_stage_on_the_same_output(self):
        order = []
        stages = {name: (lambda name=name: order.append(name) or {}) for name in image.STAGES}
        with contextlib.redirect_stderr(io.StringIO()) as log:
            image.run_all(None, "/out", "/helper", stages=stages, start="build")
        self.assertEqual(order, ["build", "snapshot", "check"])
        self.assertIn("FC_IMAGE_STAGE_SKIP prepare", log.getvalue())
        self.assertIn("FC_IMAGE_STAGE_SKIP install", log.getvalue())

    def test_a_failed_stage_stops_the_run_before_later_stages(self):
        order = []

        def boom():
            raise RuntimeError("builder_deadline_expired")
        stages = {"prepare": lambda: order.append("prepare"), "install": lambda: order.append("install"), "build": boom,
                  "snapshot": lambda: order.append("snapshot"), "check": lambda: order.append("check")}
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(RuntimeError, "builder_deadline_expired"):
            image.run_all("/c.json", "/out", "/helper", stages=stages)
        self.assertEqual(order, ["prepare", "install"])

    def test_overlay_requires_the_balloon_driver_in_the_guest_kernel(self):
        modules = "usr/lib/modules/6.8.0-147-generic"
        guest = self.root/"guest"
        (guest/modules).mkdir(parents=True)
        self.assertFalse(image.has_module(guest, modules, "virtio_balloon"))
        (guest/modules/"modules.dep").write_text("kernel/drivers/virtio/virtio_net.ko.zst: kernel/net/core/failover.ko.zst\n")
        self.assertFalse(image.has_module(guest, modules, "virtio_balloon"))
        (guest/modules/"modules.dep").write_text("kernel/drivers/virtio/virtio_balloon.ko.zst: kernel/mm/x.ko.zst\n")
        self.assertTrue(image.has_module(guest, modules, "virtio_balloon"))
        (guest/modules/"modules.dep").write_text("")
        (guest/modules/"modules.builtin").write_text("kernel/drivers/virtio/virtio_balloon.ko\n")
        self.assertTrue(image.has_module(guest, modules, "virtio_balloon"))
        with self.assertRaisesRegex(RuntimeError, "guest_kernel_lacks_virtio_balloon"):
            lacking = self.root/"lacking"
            (lacking/modules).mkdir(parents=True)
            (lacking/modules/"modules.dep").write_text("")
            image.overlay(lacking, self.root, {"kernel": {"release": "6.8.0-147-generic"}}, {})

    def make_profile(self, repo, inputs, **extra):
        """A profile beside a repository (input_root names it), like the one a pnpm monorepo would keep."""
        directory = self.root/"profile"
        directory.mkdir(exist_ok=True)
        (directory/"bake.sh").write_text("# SIMULATED bake\n")
        row = {"schema": 1, "name": "widgets", "input_root": os.path.relpath(repo, directory), "inputs": list(inputs),
               "toolchains": {"apt": [], "node": None, "pnpm": True, "docker": True}, "prepull_images": [], "action_archives": [],
               "readiness": {"docker": True, "pnpm": True, "kernel_release": "6\\.8\\.0-[0-9]+-generic"},
               "drift": {"toolchain": ["profile.json", "bake.sh"]}, **extra}
        (directory/"profile.json").write_text(json.dumps(row))
        return image.profiles.load(directory)

    def test_overlay_stages_the_lockfile_the_pnpm_bake_reads_next_to_the_hash_bound_sources(self):
        modules = "usr/lib/modules/6.8.0-147-generic"
        guest = self.root/"guest"
        (guest/modules).mkdir(parents=True)
        (guest/modules/"modules.dep").write_text("kernel/drivers/virtio/virtio_balloon.ko.zst:\n")
        staged = self.root/"inputs"
        staged.mkdir()
        names = (*image.SOURCES, *PROFILE_FILES, *REPOSITORY_INPUTS)
        for name in names:
            (staged/name).parent.mkdir(parents=True, exist_ok=True)
            (staged/name).write_text("SERVICE TimeoutStartSec=21600\n" if name.endswith(".service") else "SIMULATED "+name)
        cfg = {"kernel": {"release": "6.8.0-147-generic"}, "origin": {}, "runner": {}, "pnpm": {},
               "initrd": {}, "firecracker": {}, "apt_quiesce_seconds": 5}
        summary = {"name": "widgets", "toolchains": {"pnpm": True}, "readiness": {"docker": True, "pnpm": True}}
        image.overlay(guest, self.root, cfg, {name: "0"*64 for name in names}, summary)
        payload = guest/"usr/local/lib/ci-firecracker-build"
        self.assertEqual(sorted(path.relative_to(payload).as_posix() for path in payload.rglob("*") if path.is_file()),
                         sorted(names))
        self.assertEqual((payload/"scripts/ci-service-images.json").read_text(), "SIMULATED scripts/ci-service-images.json")
        self.assertEqual((payload/"pnpm-lock.yaml").read_text(), "SIMULATED pnpm-lock.yaml")
        self.assertEqual((payload/"profile/bake.sh").read_text(), "SIMULATED profile/bake.sh")
        recorded = json.loads((guest/"etc/ci-server-inputs.json").read_text())
        # A config's apt_quiesce_seconds (QA compresses the builder's 900 s apt-lock wait) reaches the guest inputs.
        self.assertEqual(recorded["apt_quiesce_seconds"], 5)
        # The profile reaches the guest: guest-setup.sh and the guest agent read its readiness there.
        self.assertEqual((recorded["profile"], recorded["pnpm"]), (summary, {}))
        # Ubuntu's automatic upgrades are masked in the builder rootfs, so not even a boot-time catch-up runs them.
        for unit in builder.APT_UNITS:
            self.assertEqual(os.readlink(guest/"etc/systemd/system"/unit), "/dev/null", unit)

    def test_a_profile_without_pnpm_records_no_pnpm_pin_for_the_guest(self):
        modules = "usr/lib/modules/6.8.0-147-generic"
        guest = self.root/"guest"
        (guest/modules).mkdir(parents=True)
        (guest/modules/"modules.dep").write_text("kernel/drivers/virtio/virtio_balloon.ko.zst:\n")
        (self.root/"inputs").mkdir()
        for name in image.SOURCES:
            (self.root/"inputs"/name).write_text("SERVICE TimeoutStartSec=21600\n" if name.endswith(".service") else "SIMULATED")
        cfg = {"kernel": {"release": "6.8.0-147-generic"}, "origin": {}, "runner": {}, "pnpm": {"version": "9.0.0"},
               "initrd": {}, "firecracker": {}}
        image.overlay(guest, self.root, cfg, {name: "0"*64 for name in image.SOURCES},
                      {"name": "minimal", "toolchains": {"pnpm": False}, "readiness": {"docker": False, "pnpm": False}})
        self.assertNotIn("pnpm", json.loads((guest/"etc/ci-server-inputs.json").read_text()))

    def test_rust_target_base_is_optional_and_staged_only_with_an_exact_archive_pin(self):
        inputs = self.root/"inputs"
        inputs.mkdir()
        sources = {}
        image.stage_rust_target_base({}, inputs, sources)
        self.assertEqual(sources, {})
        self.assertEqual(list(inputs.iterdir()), [])
        archive = self.root/"rust-export.tar.gz"
        archive.write_bytes(b"PINNED EXPORT")
        row = {"file": str(archive), "sha256": image.sha(archive)}
        image.stage_rust_target_base({"rust_target_base": row}, inputs, sources, {"rust_target_base": {"installer": "x.py"}})
        self.assertEqual((inputs/"terminal-rust-base.tar.gz").read_bytes(), b"PINNED EXPORT")
        self.assertEqual(json.loads((inputs/"terminal-rust-base.json").read_text()), {"sha256": row["sha256"]})
        self.assertEqual(sources, {name: image.sha(inputs/name) for name in ("terminal-rust-base.tar.gz", "terminal-rust-base.json")})
        for mutation in ({"sha256": "0"*64}, {"sha256": "invalid"}, {"file": "relative.tar.gz"}, {"unexpected": True}):
            with self.subTest(mutation=mutation), self.assertRaises(RuntimeError):
                image.rust_target_base({"rust_target_base": {**row, **mutation}})
        with self.assertRaisesRegex(RuntimeError, "profile_takes_no_rust_target_base"):
            image.rust_target_base({"rust_target_base": row}, {"name": "minimal"})
        archive.unlink()
        archive.symlink_to(inputs/"terminal-rust-base.tar.gz")
        with self.assertRaisesRegex(RuntimeError, "regular_absolute"):
            image.rust_target_base({"rust_target_base": row})

    WORKSPACE = (
        "packages:\n  - apps/*\n\n# applied by pnpm install and read again by pnpm fetch\n"
        "patchedDependencies:\n"
        '  "@scope/pkg@1.2.3": patches/@scope__pkg@1.2.3.patch\n'
        "\n  plain@4.5.6: 'patches/plain@4.5.6.patch'\n"
        "overrides:\n  other: patches/not-a-patch.patch\n"
    )

    def test_patch_inputs_lists_the_files_pnpm_fetch_reads_and_refuses_what_the_bake_cannot_copy(self):
        workspace = self.root/"pnpm-workspace.yaml"
        workspace.write_text(self.WORKSPACE)
        self.assertEqual(image.profiles.patch_inputs(workspace), ["patches/@scope__pkg@1.2.3.patch", "patches/plain@4.5.6.patch"])
        workspace.write_text("packages:\n  - apps/*\npatchedDependencies: {}\n")
        self.assertEqual(image.profiles.patch_inputs(workspace), [])
        for entry, error in (("a@1: elsewhere/a.patch", "patch_path_unsupported"),
                             ("a@1: patches/../../etc/passwd", "patch_path_unsupported"),
                             ("a@1: /patches/a.patch", "patch_path_unsupported"),
                             ("a@1: patches", "patch_path_unsupported"),
                             ("a@1: patches/a.patch # note", "patched_dependency_unreadable")):
            with self.subTest(entry=entry):
                workspace.write_text("patchedDependencies:\n  "+entry+"\n")
                with self.assertRaisesRegex(RuntimeError, error):
                    image.profiles.patch_inputs(workspace)

    def test_profile_inputs_and_listed_patches_are_staged_and_hashed_together(self):
        repo, inputs, sources = self.root/"repo", self.root/"staged", {}
        (repo/"patches").mkdir(parents=True)
        inputs.mkdir()
        for name in REPOSITORY_INPUTS:
            (repo/name).parent.mkdir(parents=True, exist_ok=True)
            (repo/name).write_text("SIMULATED "+name)
        (repo/"pnpm-workspace.yaml").write_text(self.WORKSPACE)
        (repo/"patches/@scope__pkg@1.2.3.patch").write_text("SIMULATED patch one")
        (repo/"patches/plain@4.5.6.patch").write_text("SIMULATED patch two")
        (repo/"patches/unlisted.patch").write_text("SIMULATED unlisted")
        profile = self.make_profile(repo, REPOSITORY_INPUTS, pnpm_workspace={"file": "pnpm-workspace.yaml"})
        image.stage_profile_inputs(profile, inputs, sources)
        staged = ["patches/@scope__pkg@1.2.3.patch", "patches/plain@4.5.6.patch"]
        self.assertEqual(sorted(sources), sorted((*PROFILE_FILES, *REPOSITORY_INPUTS, *staged)))
        self.assertEqual(sources["patches/plain@4.5.6.patch"], image.sha(repo/"patches/plain@4.5.6.patch"))
        pins = "scripts/ci-service-images.json"
        self.assertEqual(sources[pins], image.sha(repo/pins))
        original_pin_hash = sources[pins]
        (repo/pins).write_text("SIMULATED updated service pin")
        image.stage_profile_inputs(profile, inputs, sources)
        self.assertNotEqual(sources[pins], original_pin_hash)
        self.assertEqual((inputs/pins).read_text(), "SIMULATED updated service pin")
        self.assertEqual((inputs/staged[0]).read_text(), "SIMULATED patch one")
        self.assertFalse((inputs/"patches/unlisted.patch").exists())
        (repo/staged[1]).unlink()
        with self.assertRaisesRegex(RuntimeError, "profile_input_missing: patches/plain@4.5.6.patch"):
            image.stage_profile_inputs(profile, self.root/"again", {})
        self.assertFalse((self.root/"again").exists(), "nothing is copied for a profile with a missing input")

    def make_workspace(self, listing="packages:\n  - apps/*\n  - packages/*\n  - 'infra/*'\n  # not a library\n  - scripts/agent-hooks  # hooks\n"):
        repo = self.root/"repo"
        for name in ("package.json", "pnpm-lock.yaml", ".node-version", "scripts/ci-service-images.json"):
            (repo/name).parent.mkdir(parents=True, exist_ok=True)
            (repo/name).write_text("SIMULATED "+name)
        (repo/"pnpm-workspace.yaml").write_text(listing)
        for name in ("apps/web/package.json", "apps/web/.npmrc", "apps/web/src/package.json", "apps/no-manifest/readme.md",
                     "apps/node_modules/dep/package.json", "packages/ui/package.json", "infra/terraform/package.json",
                     "scripts/agent-hooks/package.json", "scripts/other/package.json", "extras/lib/package.json",
                     "packages/builder/package.json",
                     "packages/builder/bands/v42/package.json", "packages/builder/bands/v42/pnpm-lock.yaml",
                     "packages/builder/bands/v42/pnpm-workspace.yaml", "packages/builder/bands/v26/package.json"):
            (repo/name).parent.mkdir(parents=True, exist_ok=True)
            (repo/name).write_text("SIMULATED "+name)
        return repo

    BANDS = ("packages/builder/bands/v42",)

    def test_workspace_inputs_are_the_manifests_the_workspace_file_lists_and_the_extra_projects(self):
        repo = self.make_workspace()
        self.assertEqual(image.profiles.workspace_inputs(repo, "pnpm-workspace.yaml", self.BANDS), [
            "apps/web/package.json", "apps/web/.npmrc", "packages/builder/package.json", "packages/ui/package.json",
            "infra/terraform/package.json", "scripts/agent-hooks/package.json",
            "packages/builder/bands/v42/package.json", "packages/builder/bands/v42/pnpm-lock.yaml",
            "packages/builder/bands/v42/pnpm-workspace.yaml"])
        self.assertEqual(image.profiles.workspace_inputs(self.make_workspace("packages:\n  - apps/*\n"), "pnpm-workspace.yaml", self.BANDS),
                         ["apps/web/package.json", "apps/web/.npmrc", *[f"packages/builder/bands/v42/{name}" for name in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml")]])
        self.assertEqual(image.profiles.workspace_inputs(self.make_workspace("packages:\n  - nowhere/*\n  - missing\n"), "pnpm-workspace.yaml", self.BANDS)[:1],
                         ["packages/builder/bands/v42/package.json"])
        self.assertEqual(image.profiles.workspace_inputs(self.make_workspace("packages:\n  - apps/*\n")),
                         ["apps/web/package.json", "apps/web/.npmrc"], "no extra project unless the profile names one")

    def test_workspace_inputs_refuse_a_listing_the_bake_would_read_differently_from_pnpm(self):
        for listing, error in (("packages:\n  - apps/**\n", "workspace_package_glob_unsupported"),
                               ("packages:\n  - '!apps/web'\n", "workspace_package_glob_unsupported"),
                               ("packages:\n  - ../outside/*\n", "workspace_package_glob_unsupported"),
                               ("packages:\n  - apps/*/src\n", "workspace_package_glob_unsupported"),
                               ("packages: [apps/*]\n", "workspace_packages_unreadable"),
                               ("packages:\n  apps/*\n", "workspace_packages_unreadable")):
            with self.subTest(listing=listing):
                with self.assertRaisesRegex(RuntimeError, error):
                    image.profiles.workspace_inputs(self.make_workspace(listing))

    def test_a_workspace_manifest_that_is_a_link_is_refused(self):
        repo = self.make_workspace("packages:\n  - apps/*\n")
        (repo/"apps/web/package.json").unlink()
        (repo/"apps/web/package.json").symlink_to("/etc/hostname")
        with self.assertRaisesRegex(RuntimeError, "workspace_input_is_a_link"):
            image.profiles.workspace_inputs(repo)

    def test_the_workspace_manifests_are_staged_and_hashed_with_the_lockfile(self):
        repo, inputs, sources = self.make_workspace(), self.root/"staged", {}
        inputs.mkdir()
        profile = self.make_profile(repo, REPOSITORY_INPUTS, pnpm_workspace={"file": "pnpm-workspace.yaml", "extra_projects": list(self.BANDS)})
        image.stage_profile_inputs(profile, inputs, sources)
        for name in (*REPOSITORY_INPUTS, "apps/web/package.json", "apps/web/.npmrc", "packages/builder/bands/v42/pnpm-lock.yaml"):
            self.assertEqual(sources[name], image.sha(repo/name), name)
            self.assertEqual((inputs/name).read_text(), (repo/name).read_text())
        self.assertNotIn("packages/builder/bands/v26/package.json", sources, "only the extra projects the profile names")
        self.assertNotIn("extras/lib/package.json", sources)

    def test_overlay_carries_the_staged_patch_files_into_the_guest_payload(self):
        modules = "usr/lib/modules/6.8.0-147-generic"
        guest = self.root/"guest"
        (guest/modules).mkdir(parents=True)
        (guest/modules/"modules.dep").write_text("kernel/drivers/virtio/virtio_balloon.ko.zst:\n")
        staged = self.root/"inputs"
        (staged/"patches").mkdir(parents=True)
        names = (*image.SOURCES, *PROFILE_FILES, *REPOSITORY_INPUTS, "patches/a@1.patch")
        for name in names:
            (staged/name).parent.mkdir(parents=True, exist_ok=True)
            (staged/name).write_text("SERVICE TimeoutStartSec=21600\n" if name.endswith(".service") else "SIMULATED "+name)
        cfg = {"kernel": {"release": "6.8.0-147-generic"}, "origin": {}, "runner": {}, "pnpm": {},
               "initrd": {}, "firecracker": {}}
        image.overlay(guest, self.root, cfg, {name: "0"*64 for name in names})
        payload = guest/"usr/local/lib/ci-firecracker-build"
        self.assertEqual((payload/"patches/a@1.patch").read_text(), "SIMULATED patches/a@1.patch")
        self.assertEqual(sorted(path.name for path in payload.iterdir()),
                         sorted({*image.SOURCES, *[Path(name).parts[0] for name in (*PROFILE_FILES, *REPOSITORY_INPUTS)], "patches"}))

    def test_a_runner_directory_or_link_already_in_the_upstream_image_is_dirty(self):
        guest = self.root/"guest"
        (guest/"usr/lib/modules/6.8.0-147-generic").mkdir(parents=True)
        for name, make in (("opt/runner", lambda p: p.mkdir(parents=True)), ("opt/actions-runner", lambda p: (p.parent.mkdir(parents=True, exist_ok=True), p.symlink_to("/nowhere")))):
            with self.subTest(name=name):
                make(guest/name)
                with self.assertRaisesRegex(RuntimeError, "dirty_upstream_refused|guest_symlink_path_refused"):
                    image.overlay(guest, self.root, {"kernel": {"release": "6.8.0-147-generic"}}, {})
                shutil.rmtree(guest/"opt")


class PrepareItableTests(unittest.TestCase):
    """prepare grows the Ubuntu root with every new group's inode table initialised, and checks the full group listing before the
    builder image is mounted, installed or booted. Inputs, partition and mount are faked; the commands go through the `run` seam."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-native-prepare-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls, self.mounts = [], []
        self.dumpe2fs = lambda path: listing()
        self.resize = lambda: None
        (self.root/"config.json").write_text(json.dumps({"rootfs_size_gib": 1, "ubuntu_image": str(self.root/"ubuntu.img"),
                                                          "origin": {"sha256": "c"*64}}))

    def runner(self, argv, timeout=0, **kwargs):
        argv = [str(x) for x in argv]
        self.calls.append((argv, timeout, kwargs))
        if argv[:2] == ["qemu-img", "info"]:
            return SimpleNamespace(stdout=b"{}", returncode=0)
        if argv[:2] == ["qemu-img", "convert"]:
            Path(argv[-1]).write_bytes(b"RAW")
        if argv[0] == "dd":
            Path(next(a for a in argv if a.startswith("of="))[3:]).write_bytes(b"ROOTFS")
        if argv[0] == "resize2fs":
            self.resize()
        if argv[0] == "dumpe2fs":
            return self.dumpe2fs(argv[-1])
        return SimpleNamespace(stdout=b"", returncode=0)

    def prepare(self, env=None):
        stack = contextlib.ExitStack()
        for patcher in (patch.object(image.profiles, "load", return_value={"directory": str(self.root/"profile")}), patch.object(image, "profile_plan", return_value=[]),
                        patch.object(image, "verify_inputs", return_value={}), patch.object(image.profiles, "summary", return_value={}),
                        patch.object(image, "stage", return_value={}), patch.object(image, "qcow_info"),
                        patch.object(image, "root_partition", return_value={"offset": 0, "bytes": 4096, "number": 1}),
                        patch.object(image, "mounted", side_effect=lambda rootfs, root, action, run: self.mounts.append(len(self.calls))),
                        patch.object(image, "manifest", return_value={"schema": 1, "origin": {}}),
                        patch.dict(image.os.environ, env or {}), contextlib.redirect_stderr(io.StringIO())):
            stack.enter_context(patcher)
        with stack:
            return image.prepare(self.root/"config.json", self.root/"out", self.root/"profile", run=self.runner)

    def test_the_grow_initialises_every_new_groups_inode_table_and_is_checked_before_the_image_is_mounted(self):
        self.prepare(env={"RESIZE2FS_FORCE_LAZY_ITABLE_INIT": "1"})
        names = [argv[0] for argv, _, _ in self.calls]
        rootfs = str(self.root/"out"/"rootfs.ext4")
        self.assertEqual(names[names.index("truncate"):], ["truncate", "e2fsck", "resize2fs", "dumpe2fs"])
        argv, timeout, kwargs = self.calls[names.index("resize2fs")]
        self.assertEqual((argv, timeout), (["resize2fs", rootfs], image.RESIZE_TIMEOUT))
        self.assertEqual(kwargs["env"]["RESIZE2FS_FORCE_ITABLE_INIT"], "1")
        self.assertNotIn("RESIZE2FS_FORCE_LAZY_ITABLE_INIT", kwargs["env"], "it would win over the forced init")
        self.assertEqual(kwargs["env"]["PATH"], image.os.environ["PATH"])
        self.assertEqual(self.calls[names.index("dumpe2fs")][0], ["dumpe2fs", rootfs])
        self.assertEqual(self.mounts, [len(self.calls)], "the overlay mount comes after the check, so before install, build, the native copy and snapshots")

    def test_a_grow_that_leaves_groups_unfinished_or_fails_stops_prepare_before_the_mount(self):
        def raises(error):
            def fail():
                raise error
            return fail

        cases = (("uninit", None, lambda path: listing(unzeroed=range(460, 640)), "rootfs_itable_uninit:180"),
                 ("unreadable", None, lambda path: (_ for _ in ()).throw(subprocess.CalledProcessError(8, ["dumpe2fs"])),
                  "rootfs_itable_unreadable:dumpe2fs_exit_8"),
                 ("resize exit", raises(subprocess.CalledProcessError(1, ["resize2fs"])), None, "rootfs_itable_init_failed:exit_1"),
                 ("resize timeout", raises(subprocess.TimeoutExpired(["resize2fs"], image.RESIZE_TIMEOUT)), None, "rootfs_itable_init_failed:timeout"),
                 ("resize missing", raises(FileNotFoundError(image.errno.ENOENT, "resize2fs")), None, "rootfs_itable_init_failed:unavailable_ENOENT"))
        for name, resize, dumpe2fs, code in cases:
            with self.subTest(name):
                self.calls, self.mounts = [], []
                self.resize, self.dumpe2fs = resize or (lambda: None), dumpe2fs or (lambda path: listing())
                with self.assertRaisesRegex(RuntimeError, "^"+code+"$"):
                    self.prepare()
                self.assertEqual(self.mounts, [], "no overlay, no builder manifest")
                self.assertFalse((self.root/"out"/"manifest.json").exists())
                shutil.rmtree(self.root/"out")  # a rerun of prepare needs a new output


if __name__ == "__main__":
    print("SIMULATED_ONLY_NOT_NATIVE_BUILD_OR_CI_QUALIFICATION", flush=True)
    unittest.main()
