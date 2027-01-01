"""SIMULATED snapshot and acceptance-check flows against a scripted fake VM; never boots KVM."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import firecracker_image_check as check
import firecracker_image_snapshot as snap
import firecracker_image_vm as vm_tools

WARM = {"state": "done", "files": 270, "bytes": 130 << 20, "unreadable": 0, "seconds": 0.8}
READY = {"ready": True, "docker_ready": True, "ipv6_loopback": True, "balloon": True, "runner_processes": 0,
         "runner_warm": WARM, "job": {"state": "not_launched"}, "uptime_s": 3.0}
DISK_EXTENTS = snap.disk_extents  # the real reading; Fixture replaces the module's
ITABLE_GROUPS = snap.itable_groups  # the real reading; Fixture replaces the module's
LOOPBACK = {"loopbackIPv4": True, "loopbackIPv6": True, "localhostFamilies": [2, 10], "curlLocalhostIPv6Only": True}


def sha(data):
    return hashlib.sha256(data).hexdigest()


class World:
    """Everything the fake VMs share: scripted answers and a log of what the tooling did."""

    def __init__(self):
        self.events, self.specs = [], []
        self.agent_seconds = []
        self.ready = dict(READY)
        self.request_results = {"loopback": dict(LOOPBACK), "memory_probe": {"touched_mib": 6144}, "status": {"state": "not_launched", "pid": None},
                                "start_runner": {"state": "running", "pid": 77}, "ready": None}
        self.rss = [900 * 1024]
        self.statuses = []
        self.refuse_load = False
        self.refuse_load_classes = set()
        self.docker_fails = False


class FakeVm:
    def __init__(self, world, spec, **kwargs):
        self.world, self.spec, self.kwargs = world, spec, kwargs
        self.started, self.console = 0.0, [(0.4, "Linux version 6.8.0"), (2.9, "CI_FC_AGENT_READY uptime=2.31")]
        world.specs.append(spec)

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.world.events.append(("stop", self.spec["class"]))

    def start(self):
        self.world.events.append(("start", self.spec["class"], self.spec["network"]))
        return vm_tools.vm_configuration(self.spec)[0]

    def start_for_restore(self, tap):
        self.world.events.append(("restore-process", tap, self.spec["disk"]))

    def wait_agent(self, seconds=60):
        return self.world.agent_seconds.pop(0) if self.world.agent_seconds else 1.5

    def wait_docker(self, seconds=60):
        if self.world.docker_fails:
            raise RuntimeError("timeout_docker_ready")
        return 3.0, self.world.ready

    def wait_runner_warm(self, ready, seconds=60):
        return self.world.ready

    def console_marker(self, needle):
        return next(((at, line) for at, line in self.console if needle in line), None)

    def api(self, method, route, body=None, timeout=60):
        self.world.events.append(("api", method, route, body))
        if route == "/snapshot/create":
            Path(body["snapshot_path"]).write_bytes(b"VMSTATE")
            Path(body["mem_file_path"]).write_bytes(b"MEMORY" * 100)
        if route == "/snapshot/load" and (self.world.refuse_load or self.spec["class"] in self.world.refuse_load_classes):
            raise RuntimeError("firecracker_api_PUT/snapshot/load_400: cannot open drive")
        return {}

    def request(self, op, timeout=30, **fields):
        self.world.events.append(("request", op, fields))
        if op == "ready" and self.world.request_results["ready"] is not None:
            return self.world.request_results["ready"]
        if op == "ready":
            return self.world.ready
        if op == "status" and self.world.statuses:
            return self.world.statuses.pop(0)
        return self.world.request_results[op]

    def rss_kib(self):
        return self.world.rss.pop(0) if len(self.world.rss) > 1 else self.world.rss[0]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def wait(self, seconds):
        self.now += seconds


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fcsnap-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / "native"
        self.image.mkdir()
        (self.image / "rootfs.ext4").write_bytes(b"ROOTFS")
        inputs = {}
        for name, data in (("kernel", b"KERNEL"), ("initrd", b"INITRD")):
            (self.root / name).write_bytes(data)
            inputs[name] = {"file": str(self.root / name), "sha256": sha(data)}
        self.firecracker = self.root / "firecracker"
        self.install_firecracker("v1.17.0")
        inputs["firecracker"] = {"file": str(self.firecracker), "sha256": sha(self.firecracker.read_bytes())}
        (self.image / "manifest.json").write_text(json.dumps({"schema": 1, "rootfs": {"sha256": sha(b"ROOTFS")}, **inputs}))
        self.world, self.clock = World(), Clock()
        # The snapshot disks' extent counts (filefrag on the host): a test filesystem's own layout is not what is tested.
        self.disk_extents = {}
        extents = patch.object(snap, "disk_extents", side_effect=lambda path, run=None: self.disk_extents.get(Path(path).parent.name, 322))
        extents.start()
        self.addCleanup(extents.stop)
        # The snapshot disks' inode-table groups (dumpe2fs on the host), likewise: ItableListingTests reads real images.
        self.disk_itables = {}
        itables = patch.object(snap, "itable_groups", side_effect=lambda path, run=None, **_: self.disk_itables.get(
            Path(path).parent.name, {"groups": 640, "uninit": 0, "reason": None}))
        itables.start()
        self.addCleanup(itables.stop)

    def install_firecracker(self, version):
        self.firecracker.unlink(missing_ok=True)
        self.firecracker.write_text("#!/bin/sh\necho 'Firecracker %s'\n" % version)
        # Downloads are 0444: the tooling must run its own executable copy, never the download in place.
        self.firecracker.chmod(0o444)

    def refresh_manifest(self):
        manifest = json.loads((self.image / "manifest.json").read_text())
        manifest["firecracker"]["sha256"] = sha(self.firecracker.read_bytes())
        (self.image / "manifest.json").write_text(json.dumps(manifest))

    def make(self, spec, **kwargs):
        return FakeVm(self.world, spec, **kwargs)

    resident = {"runner": {"files": 266, "pages": 20000, "resident": 20000}, "libraries": {"files": 9, "pages": 10000, "resident": 10000},
                "control": {"files": 2, "pages": 2000, "resident": 1700}}

    def snapshot(self, name="small", **kwargs):
        kwargs.setdefault("residency", lambda out: self.resident)
        return snap.snapshot_class(name, self.image, self.image / "snapshots", self.make, clock=self.clock, wait=self.clock.wait,
                                   sync=lambda: None, **kwargs)


class SIMULATEDSnapshotTests(Fixture):
    def test_pauses_before_snapshotting_a_ready_guest_and_hashes_the_artifacts(self):
        value = self.snapshot()
        events = [e for e in self.world.events if e[0] != "request"]
        self.assertEqual([e[:3] if e[0] == "api" else e[:2] for e in events[:4]],
                         [("start", "small"), ("api", "PATCH", "/vm"), ("api", "PUT", "/snapshot/create"), ("stop", "small")])
        self.assertEqual(events[1][3], {"state": "Paused"})
        create = events[2][3]
        # Built in a hidden partial directory and renamed into place only once the snapshot loaded.
        partial, out = self.image / "snapshots/.small.partial", self.image / "snapshots/small"
        self.assertEqual((create["snapshot_type"], create["snapshot_path"], create["mem_file_path"]),
                         ("Full", str(partial / "vmstate"), str(partial / "memory")))
        self.assertFalse(partial.exists())
        self.assertEqual(value["class"], "small")
        self.assertEqual((value["vcpu_count"], value["mem_size_mib"]), (2, 8192))
        self.assertEqual(value["firecracker"], {"version": "v1.17.0", "file": str(self.image / "tools/firecracker"),
                                                "sha256": sha(self.firecracker.read_bytes())})
        self.assertEqual(value["files"]["vmstate"]["sha256"], sha(b"VMSTATE"))
        self.assertEqual(value["files"]["memory"]["sha256"], sha(b"MEMORY" * 100))
        self.assertEqual(value["files"]["disk"]["sha256"], sha(b"ROOTFS"))
        self.assertEqual(value["image"]["rootfs_sha256"], sha(b"ROOTFS"))
        self.assertEqual(json.loads((out / "manifest.json").read_text()), value)

    def test_manifest_records_what_a_restore_needs_to_know(self):
        value = self.snapshot()
        spec = self.world.specs[0]
        self.assertEqual(value["template"]["id"], spec["id"])
        self.assertEqual(value["template"]["tap"], "fci" + spec["id"][:10])
        self.assertEqual(value["paths_baked_into_vmstate"], {"drive_path_on_host": "disk.ext4", "vsock_uds_path": "vsock.sock"})
        self.assertTrue(value["balloon"]["free_page_reporting"] and value["balloon"]["deflate_on_oom"])
        self.assertIn("ci.fc_id=" + spec["id"], value["template"]["boot_args"])
        self.assertEqual(value["timings_seconds"]["agent_ready"], 1.5)
        self.assertEqual(spec["disk"], str(self.image / "snapshots/.small.partial/disk.ext4"))

    def test_a_snapshot_has_no_scratch_drive_unless_one_is_asked_for(self):
        value = self.snapshot()
        self.assertEqual(self.world.specs[0]["scratch_bytes"], 0)
        self.assertNotIn("scratch", value)
        self.assertNotIn("scratch_drive_path_on_host", value["paths_baked_into_vmstate"])

    def test_a_scratch_drive_is_baked_into_the_template_and_the_manifest_says_so(self):
        value = self.snapshot(scratch_gib=6)
        spec = self.world.specs[0]
        self.assertEqual(spec["scratch_bytes"], 6 << 30)
        self.assertEqual(value["scratch"], {"kind": "blk", "bytes": 6 << 30})
        self.assertEqual(value["paths_baked_into_vmstate"], {"drive_path_on_host": "disk.ext4", "vsock_uds_path": "vsock.sock",
                                                             "scratch_drive_path_on_host": "scratch.img"})  # fmt: skip
        # the template VM and the load check both have the drive, or the snapshot could not be loaded
        config = vm_tools.vm_configuration(spec)[0]
        self.assertEqual([d["path_on_host"] for d in config["drives"]], ["disk.ext4", "scratch.img"])
        self.assertTrue(all(s["scratch_bytes"] == 6 << 30 for s in self.world.specs))
        self.assertEqual(json.loads((self.image / "snapshots/small/manifest.json").read_text())["scratch"]["bytes"], 6 << 30)

    def test_the_drive_size_is_whole_blocks_and_per_class(self):
        self.assertEqual(self.snapshot(scratch_gib=0.0001)["scratch"]["bytes"] % 4096, 0)
        self.run_all(("medium", "large"), scratch_gib={"medium": 12, "large": 24})
        sizes = {s["class"]: s["scratch_bytes"] for s in self.world.specs}
        self.assertEqual((sizes["medium"], sizes["large"]), (12 << 30, 24 << 30))
        small = json.loads((self.image / "snapshots/small/manifest.json").read_text())
        self.assertEqual(small["scratch"]["bytes"], sizes["small"])  # the one already built keeps what it was built with

    def test_a_class_shape_boots_the_template_at_it_and_the_manifest_says_so(self):
        default = self.snapshot("medium")
        self.assertEqual((default["vcpu_count"], default["mem_size_mib"]), (4, 16384))
        self.assertEqual(default["machine_config"]["vcpu_count"], 4)
        self.world.specs.clear()
        self.run_all(("medium",))  # reused at its own shape
        self.world.specs.clear()
        self.image.joinpath("snapshots/medium").rename(self.image / "medium-default")
        value = self.snapshot("medium", shape=(6, 16))
        self.assertEqual((value["vcpu_count"], value["mem_size_mib"]), (6, 16384))
        self.assertEqual(value["machine_config"]["vcpu_count"], 6)
        # the template VM and the load check both boot at it: a snapshot only loads into its own shape
        self.assertTrue(all((s["vcpu"], s["memory_gib"]) == (6, 16) for s in self.world.specs))

    def test_a_finished_class_of_another_shape_is_refused_not_reused(self):
        self.run_all(("medium",))
        with self.assertRaisesRegex(RuntimeError, "class_snapshot_shape_differs"):
            self.run_all(("small",), shapes={"medium": (6, 16)})
        self.assertEqual(self.run_all(("small",))["reused"], ["medium"])  # at its own (default) shape it is kept

    def test_the_snapshot_loads_into_a_fresh_vmm_using_a_throwaway_disk(self):
        value = self.snapshot()
        restore = next(e for e in self.world.events if e[0] == "restore-process")
        out, partial = self.image / "snapshots/small", self.image / "snapshots/.small.partial"
        self.assertEqual(restore[1], value["template"]["tap"])
        self.assertNotEqual(restore[2], str(partial / "disk.ext4"))
        load = next(e for e in self.world.events if e[:3] == ("api", "PUT", "/snapshot/load"))[3]
        self.assertEqual(load, {"snapshot_path": str(partial / "vmstate"),
                                "mem_backend": {"backend_path": str(partial / "memory"), "backend_type": "File"}, "resume_vm": True})
        self.assertTrue(value["load_check"]["loaded"] and value["load_check"]["docker_ready"])
        self.assertFalse((out / "load-check").exists())
        self.assertEqual(json.loads((out / "manifest.json").read_text())["files"]["vmstate"]["file"], "vmstate")
        self.assertEqual(sha((out / "disk.ext4").read_bytes()), sha(b"ROOTFS"))

    def test_a_snapshot_that_will_not_load_fails_the_class(self):
        self.world.refuse_load = True
        with self.assertRaisesRegex(RuntimeError, "cannot open drive"):
            self.snapshot()
        self.assertFalse((self.image / "snapshots/small").exists())
        self.assertFalse((self.image / "snapshots/.small.partial/load-check").exists())
        self.assertFalse((self.image / "snapshots/.small.partial/manifest.json").exists())

    def test_a_guest_that_is_not_fully_ready_is_never_snapshotted(self):
        for change in ({"balloon": False}, {"ready": False}, {"ipv6_loopback": False}, {"runner_processes": 1}):
            with self.subTest(change=change):
                self.world.ready = {**READY, **change}
                self.world.events.clear()
                with self.assertRaisesRegex(RuntimeError, "guest_not_ready_for_snapshot"):
                    self.snapshot()
                self.assertFalse(any(e[:2] == ("api", "PUT") for e in self.world.events))
                self.assertFalse((self.image / "snapshots/small").exists())
                self.assertFalse((self.image / "snapshots/.small.partial/manifest.json").exists())
        # Each failed attempt was kept aside, none overwrote another.
        self.assertEqual(len(list((self.image / "snapshots").glob("small.failed-*"))), 3)

    def test_the_runner_files_must_be_in_the_page_cache_before_the_snapshot_is_taken(self):
        for label, warm in (("agent from before the warm step", None), ("still reading", {"state": "running"}),
                            ("failed", {"state": "failed", "error": "OSError"}), ("nothing found", {**WARM, "files": 0})):
            with self.subTest(label):
                self.world.ready = {**READY}
                if warm is None:
                    del self.world.ready["runner_warm"]
                else:
                    self.world.ready["runner_warm"] = warm
                with self.assertRaisesRegex(RuntimeError, "runner_files_not_in_page_cache"):
                    self.snapshot()
                self.assertFalse(any(e[:2] == ("api", "PUT") for e in self.world.events))
                self.assertFalse((self.image / "snapshots/small").exists())

    def test_a_snapshot_whose_memory_lacks_the_runner_files_is_not_kept_whatever_the_agent_said(self):
        seen = []
        self.resident = {**self.resident, "runner": {"files": 266, "pages": 20000, "resident": 17999}}  # 89.99%
        with self.assertRaisesRegex(RuntimeError, "runner_files_not_resident_in_snapshot"):
            self.snapshot(residency=lambda out: seen.append(out) or self.resident)
        self.assertEqual([path.name for path in seen], [".small.partial"])  # the memory file just written, before it is renamed into place
        self.assertFalse((self.image / "snapshots/small").exists())
        self.resident["runner"]["resident"] = 18000  # exactly 90%
        self.assertIn("runner_residency", self.snapshot())

    def test_a_residency_check_that_cannot_run_fails_the_class_and_names_why(self):
        def broken(out):
            raise OSError("debugfs: not found")
        with self.assertRaisesRegex(RuntimeError, "runner_residency_unmeasurable"):
            self.snapshot(residency=broken)
        self.assertFalse((self.image / "snapshots/small").exists())

    def test_other_firecracker_versions_and_drifted_inputs_are_refused_before_boot(self):
        self.install_firecracker("v1.16.0")
        self.refresh_manifest()
        with self.assertRaisesRegex(RuntimeError, "firecracker_1_17_required"):
            self.snapshot()
        self.install_firecracker("v1.17.0")
        with self.assertRaisesRegex(RuntimeError, "firecracker_input_hash_mismatch"):
            self.snapshot()
        self.refresh_manifest()
        (self.root / "kernel").write_bytes(b"TAMPERED")
        with self.assertRaisesRegex(RuntimeError, "kernel_input_hash_mismatch"):
            self.snapshot()
        self.assertEqual(self.world.events, [])

    def test_a_non_executable_download_runs_from_a_hash_verified_executable_copy(self):
        self.assertFalse(os.access(self.firecracker, os.X_OK))
        value = self.snapshot()
        staged = self.image / "tools/firecracker"
        self.assertEqual(value["firecracker"]["version"], "v1.17.0")
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o555)
        self.assertEqual(sha(staged.read_bytes()), sha(self.firecracker.read_bytes()))
        self.assertEqual(self.world.specs[0]["firecracker"], str(staged))
        self.assertEqual([p.name for p in staged.parent.iterdir()], ["firecracker"])

    def test_the_staged_copy_is_reused_but_never_trusted_after_it_drifts(self):
        self.run_all(("small",))
        staged = self.image / "tools/firecracker"
        inode = staged.stat().st_ino
        self.run_all(("small", "medium"))
        self.assertEqual(staged.stat().st_ino, inode)
        staged.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "staged_firecracker_drifted"):
            self.run_all(("large",))
        staged.chmod(0o555)
        staged.unlink()
        staged.write_text("#!/bin/sh\necho 'Firecracker v1.17.0'\n# tampered\n")
        staged.chmod(0o555)
        with self.assertRaisesRegex(RuntimeError, "staged_firecracker_drifted"):
            self.run_all(("large",))

    def test_a_finished_class_is_never_overwritten(self):
        self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "class_directory_exists"):
            self.snapshot()

    def run_all(self, classes=("small", "medium", "large"), stamp="t1", **kwargs):
        return snap.snapshot_all(self.image, classes, self.make, clock=self.clock, wait=self.clock.wait, sync=lambda: None, stamp=stamp,
                                 residency=lambda out: self.resident, **kwargs)

    def started(self):
        return [e[1] for e in self.world.events if e[0] == "start"]

    def test_a_failed_class_leaves_no_class_directory_and_a_rerun_redoes_only_it(self):
        self.world.refuse_load_classes = {"large"}
        with self.assertRaisesRegex(RuntimeError, "cannot open drive"):
            self.run_all()
        snapshots = self.image / "snapshots"
        self.assertEqual(sorted(p.name for p in snapshots.iterdir()), [".large.partial", "medium", "small"])
        self.assertFalse((snapshots / "manifest.json").exists())
        self.world.refuse_load_classes = set()
        self.world.events.clear()
        result = self.run_all()
        self.assertEqual(self.started(), ["large"])
        self.assertEqual((result["built"], result["reused"]), (["large"], ["small", "medium"]))
        self.assertEqual(sorted(p.name for p in snapshots.iterdir()), ["large", "large.failed-t1", "manifest.json", "medium", "small"])
        self.assertTrue((snapshots / "large.failed-t1/logs").exists() or (snapshots / "large.failed-t1/disk.ext4").exists())
        self.assertEqual(sorted(json.loads((snapshots / "manifest.json").read_text())["classes"]), ["large", "medium", "small"])

    def test_fast_is_built_only_when_asked_at_2x2_and_its_load_check_runs_in_2_gib(self):
        self.assertEqual(self.run_all()["classes"], ["small", "medium", "large"])  # the default list builds no fast
        self.assertFalse((self.image / "snapshots/fast").exists())
        self.world.specs.clear()
        self.world.events.clear()
        result = self.run_all(("fast",))
        self.assertEqual((result["built"], self.started()), (["fast"], ["fast"]))
        manifest = json.loads((self.image / "snapshots/fast/manifest.json").read_text())
        self.assertEqual((manifest["vcpu_count"], manifest["mem_size_mib"]), (2, 2048))
        self.assertTrue(manifest["load_check"]["loaded"])
        # the template VM and the load check both run at 2 vCPU / 2 GiB
        self.assertTrue(self.world.specs and all((s["vcpu"], s["memory_gib"]) == (2, 2) for s in self.world.specs))
        aggregate = json.loads((self.image / "snapshots/manifest.json").read_text())
        self.assertEqual(sorted(aggregate["classes"]), ["fast", "large", "medium", "small"])

    def test_a_failed_fast_build_leaves_the_three_and_their_aggregate_untouched(self):
        self.run_all()
        snapshots = self.image / "snapshots"
        before = {p: p.read_bytes() for p in snapshots.rglob("*") if p.is_file()}
        self.world.refuse_load_classes = {"fast"}
        with self.assertRaisesRegex(RuntimeError, "cannot open drive"):
            self.run_all(("fast",))
        self.assertFalse((snapshots / "fast").exists())
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(sorted(json.loads((snapshots / "manifest.json").read_text())["classes"]), ["large", "medium", "small"])

    def test_the_aggregate_lists_every_class_on_disk_not_just_the_requested_ones(self):
        self.run_all(("small",))
        self.world.events.clear()
        result = self.run_all(("large",))
        self.assertEqual(self.started(), ["large"])
        self.assertEqual(result["classes"], ["small", "large"])
        aggregate = json.loads((self.image / "snapshots/manifest.json").read_text())
        self.assertEqual(sorted(aggregate["classes"]), ["large", "small"])

    def test_a_finished_class_whose_files_or_image_drifted_is_refused_untouched(self):
        self.run_all(("small",))
        memory = self.image / "snapshots/small/memory"
        memory.write_bytes(b"CORRUPT")
        with self.assertRaisesRegex(RuntimeError, "class_snapshot_files_drifted"):
            self.run_all(("small",))
        self.assertEqual(memory.read_bytes(), b"CORRUPT")
        memory.write_bytes(b"MEMORY" * 100)
        (self.image / "manifest.json").write_text(json.dumps({**json.loads((self.image / "manifest.json").read_text()), "rebuilt": True}))
        with self.assertRaisesRegex(RuntimeError, "class_snapshot_for_another_image"):
            self.run_all(("small",))

    def test_all_three_classes_get_a_manifest_and_an_aggregate_binding_their_hashes(self):
        result = snap.snapshot_all(self.image, ("small", "medium", "large"), self.make, clock=self.clock, wait=self.clock.wait, sync=lambda: None,
                                   residency=lambda out: self.resident)
        aggregate = json.loads((self.image / "snapshots/manifest.json").read_text())
        self.assertEqual(result["classes"], ["small", "medium", "large"])
        self.assertEqual(sorted(aggregate["classes"]), ["large", "medium", "small"])
        sizes = {name: json.loads((self.image / "snapshots" / name / "manifest.json").read_text())["mem_size_mib"] for name in aggregate["classes"]}
        self.assertEqual(sizes, {"small": 8192, "medium": 16384, "large": 32768})
        for name, entry in aggregate["classes"].items():
            self.assertEqual(entry["manifest_sha256"], sha((self.image / "snapshots" / name / "manifest.json").read_bytes()))
            self.assertEqual(entry["vmstate_sha256"], sha(b"VMSTATE"))
        self.assertEqual(aggregate["firecracker"]["version"], "v1.17.0")
        self.assertEqual(aggregate["image_manifest_sha256"], sha((self.image / "manifest.json").read_bytes()))
        with self.assertRaisesRegex(RuntimeError, "unknown_class"):
            snap.snapshot_all(self.image, ("huge",), self.make)


class SnapshotDiskLayoutTests(Fixture):
    """A class's snapshot disk with more than SNAPSHOT_DISK_MAX_EXTENTS extents, or an unreadable count, fails the snapshot
    stage (fail-closed); the counts are logged and recorded in native/build-report.json."""

    def run_all(self, classes=("small", "medium", "large")):
        with patch.object(snap.sys, "stderr", self.log):
            return snap.snapshot_all(self.image, classes, self.make, clock=self.clock, wait=self.clock.wait, sync=lambda: None, stamp="t1",
                                     residency=lambda out: self.resident)

    def setUp(self):
        super().setUp()
        self.log = io.StringIO()
        (self.image / "build-report.json").write_text(json.dumps({"outcome": "NATIVE_BUILD_READY_NOT_CI_QUALIFIED", "native_rootfs_extents": {"count": 88, "reason": None}}))

    def test_disks_at_or_below_the_limit_pass_and_their_counts_are_logged_and_recorded(self):
        self.disk_extents = {"small": 322, "medium": snap.SNAPSHOT_DISK_MAX_EXTENTS}
        result = self.run_all()
        self.assertEqual(result["disk_extents"], {"small": 322, "medium": 2000, "large": 322})
        report = json.loads((self.image / "build-report.json").read_text())
        self.assertEqual(report["snapshot_disk_extents"], {"small": 322, "medium": 2000, "large": 322})
        self.assertEqual((report["outcome"], report["native_rootfs_extents"]["count"]), ("NATIVE_BUILD_READY_NOT_CI_QUALIFIED", 88), "finalize's report kept")
        self.assertFalse((self.image / "build-report.json.pending").exists())
        self.assertIn("FC_IMAGE_SNAPSHOT_DISK class=medium extents=2000 max=2000\n", self.log.getvalue())

    def test_a_disk_above_the_limit_fails_the_stage_and_writes_no_aggregate(self):
        self.disk_extents = {"medium": snap.SNAPSHOT_DISK_MAX_EXTENTS + 1}
        with self.assertRaisesRegex(RuntimeError, "^snapshot_disk_fragmented:medium:2001>2000$"):
            self.run_all()
        self.assertFalse((self.image / "snapshots/manifest.json").exists())
        self.assertNotIn("snapshot_disk_extents", json.loads((self.image / "build-report.json").read_text()))
        self.assertIn("FC_IMAGE_SNAPSHOT_DISK class=medium extents=2001 max=2000\n", self.log.getvalue())

    def test_a_reused_class_whose_disk_is_fragmented_is_refused_too(self):
        self.run_all(("small",))
        self.disk_extents = {"small": 6890}
        with self.assertRaisesRegex(RuntimeError, "^snapshot_disk_fragmented:small:6890>2000$"):
            self.run_all(("large",))

    def test_an_unreadable_count_fails_closed(self):
        self.disk_extents = {"large": None}
        with self.assertRaisesRegex(RuntimeError, "^snapshot_disk_extents_unreadable:large$"):
            self.run_all()
        self.assertFalse((self.image / "snapshots/manifest.json").exists())
        self.assertIn("FC_IMAGE_SNAPSHOT_DISK class=large extents=null max=2000\n", self.log.getvalue())

    def test_disks_whose_inode_tables_are_all_initialised_pass_and_the_count_is_logged_and_recorded(self):
        result = self.run_all()
        self.assertEqual(result["disk_itable_uninit"], {"small": 0, "medium": 0, "large": 0})
        report = json.loads((self.image / "build-report.json").read_text())
        self.assertEqual(report["snapshot_disk_itable_uninit"], {"small": 0, "medium": 0, "large": 0})
        self.assertEqual(report["native_rootfs_extents"]["count"], 88, "finalize's report kept")
        self.assertIn("FC_IMAGE_SNAPSHOT_ITABLE class=medium groups=640 uninit=0\n", self.log.getvalue())

    def test_a_disk_with_groups_lacking_an_initialised_inode_table_fails_the_stage_and_writes_no_aggregate(self):
        self.disk_itables = {"medium": {"groups": 640, "uninit": 180, "reason": None}}
        with self.assertRaisesRegex(RuntimeError, "^snapshot_itable_uninit:medium:180$"):
            self.run_all()
        self.assertFalse((self.image / "snapshots/manifest.json").exists())
        self.assertNotIn("snapshot_disk_itable_uninit", json.loads((self.image / "build-report.json").read_text()))
        self.assertIn("FC_IMAGE_SNAPSHOT_ITABLE class=medium groups=640 uninit=180\n", self.log.getvalue())

    def test_a_reused_class_snapshotted_from_an_older_unfinished_disk_is_refused(self):
        self.run_all(("small",))
        self.disk_itables = {"small": {"groups": 640, "uninit": 180, "reason": None}}
        with self.assertRaisesRegex(RuntimeError, "^snapshot_itable_uninit:small:180$"):
            self.run_all(("large",))
        self.assertEqual(list(json.loads((self.image / "snapshots/manifest.json").read_text())["classes"]), ["small"],
                         "the aggregate is still the first run's")

    def test_an_unreadable_inode_table_listing_fails_closed(self):
        self.disk_itables = {"large": {"groups": None, "uninit": None, "reason": "dumpe2fs_exit_1"}}
        with self.assertRaisesRegex(RuntimeError, "^snapshot_itable_unreadable:large:dumpe2fs_exit_1$"):
            self.run_all()
        self.assertFalse((self.image / "snapshots/manifest.json").exists())
        self.assertIn("FC_IMAGE_SNAPSHOT_ITABLE class=large groups=None uninit=null reason=dumpe2fs_exit_1\n", self.log.getvalue())

    def test_the_count_is_read_with_filefrag_through_the_run_seam(self):
        calls = []

        def run(stdout=None, error=None):
            def call(argv, timeout=0):
                calls.append(list(argv))
                if error:
                    raise error
                return SimpleNamespace(stdout=stdout, returncode=0)
            return call

        disk = self.image / "disk.ext4"
        self.assertEqual(DISK_EXTENTS(disk, run(str(disk).encode() + b": 322 extents found\n")), 322)
        self.assertEqual(calls, [["filefrag", str(disk)]])
        self.assertEqual(DISK_EXTENTS(disk, run(str(disk).encode() + b": 1 extent found\n")), 1)
        for name, call in (("unparsed", run(b"FIEMAP unsupported\n")), ("exit", run(error=subprocess.CalledProcessError(1, ["filefrag"]))),
                           ("timeout", run(error=subprocess.TimeoutExpired(["filefrag"], 60))), ("missing", run(error=FileNotFoundError(2, "filefrag")))):
            with self.subTest(name):
                self.assertIsNone(DISK_EXTENTS(disk, call))


UUID = "11111111-2222-3333-4444-555555555555"


@unittest.skipUnless(shutil.which("mkfs.ext4") and shutil.which("dumpe2fs"), "e2fsprogs (mkfs.ext4, dumpe2fs) not installed")
class ItableListingTests(unittest.TestCase):
    """The inode-table reading on real ext4 images: 16 MiB files made by mkfs.ext4 in a temporary folder, read by dumpe2fs.
    Nothing is mounted and nothing runs as root."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-itable-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def mkfs(self, name, lazy, features="metadata_csum"):
        """16 groups of 1 MiB. Fixed UUID, hash seed and clock, so two images differ only in what the options make differ.
        nodiscard: mke2fs would otherwise punch the file, see it read as zeros, and mark every table initialised."""
        path = self.root / name
        with path.open("wb") as stream:
            stream.truncate(16 << 20)
        subprocess.run(["mkfs.ext4", "-q", "-F", "-b", "1024", "-g", "1024", "-N", "2048", "-U", UUID, "-O", features,
                        "-E", "nodiscard,lazy_itable_init=%d,hash_seed=%s" % (lazy, UUID), str(path)],
                       check=True, capture_output=True, env={**os.environ, "E2FSPROGS_FAKE_TIME": "1766000000"}, timeout=60)
        return path

    def test_a_lazily_made_image_has_groups_without_an_initialised_inode_table_and_a_finished_one_has_none(self):
        calls = []

        def run(argv, timeout=0):
            calls.append(list(argv))
            return vm_tools.command(argv, timeout=timeout)

        lazy, finished = self.mkfs("lazy.ext4", 1), self.mkfs("finished.ext4", 0)
        self.assertEqual(ITABLE_GROUPS(lazy, run), {"groups": 16, "uninit": 16, "reason": None})
        self.assertEqual(ITABLE_GROUPS(finished, run), {"groups": 16, "uninit": 0, "reason": None})
        self.assertEqual(calls, [["dumpe2fs", str(lazy)], ["dumpe2fs", str(finished)]], "the full listing, never -h")

    def test_the_header_alone_is_the_same_for_both_images_and_is_never_taken_as_a_pass(self):
        lazy, finished = self.mkfs("lazy.ext4", 1), self.mkfs("finished.ext4", 0)
        header = lambda path: vm_tools.command(["dumpe2fs", "-h", str(path)]).stdout
        self.assertEqual(header(lazy), header(finished), "dumpe2fs -h cannot tell the unfinished image from the finished one")
        header_only = lambda argv, timeout=0: vm_tools.command([argv[0], "-h", *argv[1:]], timeout=timeout)
        self.assertEqual(ITABLE_GROUPS(lazy, header_only), {"groups": None, "uninit": None, "reason": "dumpe2fs_group_listing_incomplete"})

    def test_a_listing_that_cannot_be_read_or_is_not_whole_fails_closed(self):
        lazy = self.mkfs("lazy.ext4", 1)
        junk = self.root / "junk.ext4"
        junk.write_bytes(os.urandom(1 << 16))
        full = vm_tools.command(["dumpe2fs", str(lazy)]).stdout
        last = full.decode().splitlines().index(next(line for line in full.decode().splitlines() if line.startswith("Group 15:")))
        truncated = "\n".join(full.decode().splitlines()[:last]).encode()

        def raises(error):
            return lambda argv, timeout=0: (_ for _ in ()).throw(error)

        cases = (("missing", lazy, raises(FileNotFoundError(2, "dumpe2fs")), "dumpe2fs_unavailable_ENOENT"),
                 ("not ext4", junk, vm_tools.command, None),
                 ("timeout", lazy, raises(subprocess.TimeoutExpired(["dumpe2fs"], snap.ITABLE_CHECK_TIMEOUT)), "dumpe2fs_timeout"),
                 ("truncated", lazy, lambda argv, timeout=0: SimpleNamespace(stdout=truncated, returncode=0), "dumpe2fs_group_listing_incomplete"),
                 ("no header", lazy, lambda argv, timeout=0: SimpleNamespace(stdout=b"", returncode=0), "dumpe2fs_output_unparsed"))
        for name, path, run, reason in cases:
            with self.subTest(name):
                found = ITABLE_GROUPS(path, run)
                self.assertEqual((found["groups"], found["uninit"]), (None, None))
                if reason is None:
                    self.assertRegex(found["reason"], r"^dumpe2fs_exit_[0-9]+$")
                else:
                    self.assertEqual(found["reason"], reason)

    def test_a_filesystem_without_group_descriptor_checksums_has_no_lazy_init_and_counts_none(self):
        plain = self.mkfs("plain.ext4", 1, features="^metadata_csum,^uninit_bg")
        self.assertEqual(ITABLE_GROUPS(plain, vm_tools.command), {"groups": 16, "uninit": 0, "reason": None})

    def test_the_snapshot_guard_names_the_class_and_count_of_a_real_unfinished_disk(self):
        out_root = self.root / "snapshots"
        (out_root / "small").mkdir(parents=True)
        os.rename(self.mkfs("lazy.ext4", 1), out_root / "small" / "disk.ext4")
        with patch.object(snap.sys, "stderr", io.StringIO()), self.assertRaisesRegex(RuntimeError, "^snapshot_itable_uninit:small:16$"):
            snap.check_disk_itables(out_root, ["small"], vm_tools.command)

    def guard(self, disk, run=vm_tools.command):
        """What the snapshot guard makes of `disk` as the small class's: (its counts or its error's text, its log)."""
        target = self.root / "snapshots" / "small" / "disk.ext4"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        target.symlink_to(disk)
        with patch.object(snap.sys, "stderr", io.StringIO()) as log:
            try:
                return snap.check_disk_itables(self.root / "snapshots", ["small"], run), log.getvalue()
            except RuntimeError as error:
                return str(error), log.getvalue()

    def test_a_real_disk_with_a_stale_bitmap_checksum_is_judged_by_its_groups_as_a_snapshot_and_refused_otherwise(self):
        for bitmap, code in (("Block", 156), ("Inode", 147)):
            for lazy, uninit, outcome in ((0, 0, {"small": 0}), (1, 16, "snapshot_itable_uninit:small:16")):
                with self.subTest(bitmap, lazy=lazy):
                    disk = self.mkfs("stale.ext4", lazy)
                    listing = vm_tools.command(["dumpe2fs", str(disk)]).stdout.decode()
                    with disk.open("r+b") as stream:
                        stream.seek(1024 * int(re.search(bitmap + r" bitmap at (\d+)", listing)[1]))
                        byte = stream.read(1)[0]
                        stream.seek(-1, os.SEEK_CUR)
                        stream.write(bytes([byte ^ 1]))
                    self.assertEqual(ITABLE_GROUPS(disk), {"groups": None, "uninit": None, "reason": "dumpe2fs_exit_%d" % code})
                    self.assertEqual(self.guard(disk), (
                        outcome, "FC_IMAGE_SNAPSHOT_ITABLE class=small groups=16 uninit=%d bitmaps=stale\n" % uninit))

    def test_a_stale_bitmap_exit_without_the_whole_listing_or_any_other_exit_fails_the_snapshot_guard(self):
        disk = self.mkfs("finished.ext4", 0)
        full = vm_tools.command(["dumpe2fs", str(disk)]).stdout
        cases = [(code, output, reason) for code in (156, 147) for output, reason in (
            (full[:full.index(b"Group 15:")], "dumpe2fs_group_listing_incomplete"),
            (full[full.index(b"Group 0:"):], "dumpe2fs_output_unparsed"), (None, "dumpe2fs_output_unparsed"))]
        for code, output, reason in cases + [(code, full, "dumpe2fs_exit_%d" % code) for code in (1, 8, 146, 148, 155, 157)]:
            with self.subTest(code=code, reason=reason):
                def run(argv, timeout=0):
                    raise subprocess.CalledProcessError(code, argv, output)

                self.assertEqual(self.guard(disk, run)[0], "snapshot_itable_unreadable:small:" + reason)


class SIMULATEDCheckTests(Fixture):
    def setUp(self):
        super().setUp()
        self.scratch = self.root / "checks"

    def test_cold_boot_passes_when_p95_of_twenty_boots_is_within_five_seconds(self):
        self.world.agent_seconds = [3.0 + i * 0.05 for i in range(19)] + [9.0]  # one slow outlier is the 20th, not the 19th
        result = check.cold_boots(self.image, self.make, self.scratch)
        self.assertEqual(result["agent_ready_seconds"]["count"], 20)
        self.assertEqual(result["agent_ready_seconds"]["p95"], 3.0 + 18 * 0.05)
        self.assertTrue(result["passed"])
        self.assertEqual(result["boots"][0]["guest_uptime_at_agent_ready"], 2.31)
        self.assertEqual(result["boots"][0]["console"], {"kernel": 0.4, "agent": 2.9})
        self.assertEqual(result["first_boot"]["loopback"], LOOPBACK)

    def test_cold_boot_fails_when_two_of_twenty_boots_are_slow(self):
        self.world.agent_seconds = [3.0] * 18 + [6.5, 7.0]
        result = check.cold_boots(self.image, self.make, self.scratch)
        self.assertFalse(result["passed"])
        self.assertEqual(result["agent_ready_seconds"]["p95"], 6.5)

    def test_every_boot_uses_a_fresh_disk_copy_that_is_removed_afterwards(self):
        check.cold_boots(self.image, self.make, self.scratch, count=3)
        disks = [Path(spec["disk"]) for spec in self.world.specs]
        self.assertEqual(len(set(disks)), 3)
        self.assertFalse(any(path.exists() for path in disks))
        self.assertEqual((self.image / "rootfs.ext4").read_bytes(), b"ROOTFS")

    def test_a_failed_boot_still_removes_its_disk_copy(self):
        self.world.docker_fails = True
        with self.assertRaisesRegex(RuntimeError, "timeout_docker_ready"):
            check.cold_boots(self.image, self.make, self.scratch, count=1)
        self.assertEqual(list(self.scratch.glob("*.ext4")), [])

    def test_ipv6_needs_loopback_localhost_both_families_and_the_curl_check(self):
        good = check.ipv6_loopback({"loopback": LOOPBACK})
        self.assertTrue(good["passed"])
        self.assertEqual(good["guest_output"], LOOPBACK)
        for change in ({"loopbackIPv6": False}, {"curlLocalhostIPv6Only": False}, {"localhostFamilies": [2]}):
            with self.subTest(change=change):
                self.assertFalse(check.ipv6_loopback({"loopback": {**LOOPBACK, **change}})["passed"])

    def test_idle_boot_has_no_network_device_and_starts_no_runner(self):
        result = check.idle_without_network(self.image, self.make, self.scratch, wait=self.clock.wait)
        self.assertTrue(result["passed"])
        self.assertEqual(self.world.specs[0]["network"], False)
        self.assertEqual(result["idle_seconds"], 10)
        self.assertEqual(self.clock.now, 10)
        self.assertEqual([e[1] for e in self.world.events if e[0] == "request"], ["ready", "status"])
        for bad in ({"state": "running", "pid": 5}, {"state": "not_launched", "pid": 5}):
            self.world.request_results["status"] = bad
            self.assertFalse(check.idle_without_network(self.image, self.make, self.scratch, wait=self.clock.wait)["passed"])
        self.world.request_results["status"] = {"state": "not_launched", "pid": None}
        self.world.ready = {**READY, "runner_processes": 1}
        self.assertFalse(check.idle_without_network(self.image, self.make, self.scratch, wait=self.clock.wait)["passed"])

    def balloon(self, rss):
        self.world.rss = rss
        return check.balloon(self.image, self.make, self.scratch, wait=self.clock.wait, clock=self.clock)

    def test_balloon_passes_when_host_rss_falls_under_two_gib_after_the_guest_frees_six(self):
        result = self.balloon([900 * 1024, 6700 * 1024, 6700 * 1024, 4000 * 1024, 1500 * 1024])
        self.assertTrue(result["passed"])
        self.assertEqual((result["baseline_rss_mib"], result["peak_rss_mib"]), (900, 6700))
        self.assertEqual(result["samples"][-1]["rss_mib"], 1500)
        self.assertEqual(result["seconds_to_target"], 2)
        probe = next(e for e in self.world.events if e[:2] == ("request", "memory_probe"))
        self.assertEqual(probe[2], {"mib": 6144})

    def test_balloon_fails_when_memory_is_not_returned_within_sixty_seconds(self):
        result = self.balloon([900 * 1024, 6700 * 1024, 6700 * 1024])
        self.assertFalse(result["passed"])
        self.assertIsNone(result["seconds_to_target"])
        self.assertGreaterEqual(self.clock.now, 60)

    def test_balloon_is_not_credited_when_the_allocation_never_registered(self):
        result = self.balloon([900 * 1024, 1200 * 1024, 1200 * 1024])
        self.assertFalse(result["allocation_registered"])
        self.assertFalse(result["passed"])

    def test_runner_start_reports_the_pid_then_the_exit(self):
        self.world.statuses = [{"state": "running", "pid": 77, "runner_comms": ["run.sh"]},
                               {"state": "running", "pid": 77, "runner_comms": ["Runner.Listener", "run-helper.sh", "run.sh"]},
                               {"state": "terminal", "pid": 77, "exit_code": None, "signal": 9, "result": "timeout", "runner_comms": []}]
        result = check.runner_start(self.image, self.make, self.scratch, clock=self.clock, wait=self.clock.wait)
        self.assertTrue(result["passed"])
        self.assertTrue(result["listener_observed"])
        self.assertEqual(self.world.specs[0]["network"], False)
        request = next(e for e in self.world.events if e[:2] == ("request", "start_runner"))[2]
        self.assertEqual(request["job_seconds"], 20)
        self.assertNotIn("serverUrl", json.dumps(request).replace(request["jit_config"], ""))
        jit = json.loads(__import__("base64").b64decode(request["jit_config"]))
        self.assertEqual(sorted(jit), [".credentials", ".credentials_rsaparams", ".runner"])

    def test_a_runner_that_crashes_on_start_fails_even_though_it_exited(self):
        for statuses in ([{"state": "terminal", "pid": 77, "exit_code": 127, "signal": None, "result": "exit-code", "runner_comms": []}],
                         [{"state": "running", "pid": 77, "runner_comms": ["run.sh"]},
                          {"state": "terminal", "pid": 77, "exit_code": 134, "signal": None, "result": "exit-code", "runner_comms": []}]):
            with self.subTest(statuses=statuses):
                self.world.statuses = list(statuses)
                result = check.runner_start(self.image, self.make, self.scratch, clock=self.clock, wait=self.clock.wait)
                self.assertFalse(result["passed"])
                self.assertFalse(result["listener_observed"])

    def test_an_image_whose_agent_predates_runner_comms_is_named_not_blamed_on_the_runner(self):
        self.world.statuses = [{"state": "running", "pid": 77}, {"state": "terminal", "pid": 77, "exit_code": None, "signal": 9, "result": "timeout"}]
        result = check.runner_start(self.image, self.make, self.scratch, clock=self.clock, wait=self.clock.wait)
        self.assertFalse(result["passed"])
        self.assertFalse(result["listener_observed"])
        self.assertIn("guest_agent_lacks_runner_comms", result["error"])

    def test_runner_that_never_reports_an_exit_fails(self):
        self.world.statuses = [{"state": "running", "pid": 77, "runner_comms": ["Runner.Listener"]}] * 1000
        result = check.runner_start(self.image, self.make, self.scratch, clock=self.clock, wait=self.clock.wait)
        self.assertFalse(result["passed"])

    def test_run_checks_aggregates_and_writes_a_report(self):
        self.world.agent_seconds = [2.0] * 40
        self.world.statuses = [{"state": "not_launched", "pid": None},
                               {"state": "terminal", "pid": 77, "exit_code": 1, "signal": None, "result": "exit-code",
                                "runner_comms": ["Runner.Listener"]}]
        self.world.rss = [900 * 1024, 6700 * 1024, 1000 * 1024]
        report = check.run_checks(self.image, self.make, self.scratch, boots=3, wait=self.clock.wait, clock=self.clock)
        self.assertTrue(report["passed"], {k: v.get("passed") for k, v in report.items() if isinstance(v, dict)})
        saved = json.loads((self.scratch / "report.json").read_text())
        self.assertEqual(saved["passed"], True)
        self.assertEqual(sorted(k for k in saved if isinstance(saved[k], dict)),
                         ["balloon", "cold_boot", "idle_without_network", "ipv6_loopback", "runner_start"])


if __name__ == "__main__":
    unittest.main()
