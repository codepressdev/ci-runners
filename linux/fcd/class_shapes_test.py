#!/usr/bin/env python3
"""FCD_CLASS_SHAPES: per-class VM shape overrides, and changing a class's shape by hot swap with no restart.

Unset, every shape, manifest check, VM config and health `shapes` is the one CLASSES gives (the negative case).
"""

import json
import os
from unittest.mock import patch
import unittest

import fcd_test as fixtures
import generations_test


fcd = fixtures.fcd
DEFAULTS = {"small": (2, 8), "medium": (4, 16), "large": (8, 32)}


def from_env(value=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("FCD_")}
    if value is not None:
        env["FCD_CLASS_SHAPES"] = value
    with patch.dict(os.environ, env, clear=True):
        return fcd.Config.from_env()


class ParseTest(unittest.TestCase):
    def test_unset_or_empty_keeps_every_class_at_its_old_shape(self):
        self.assertEqual(fcd.CLASSES, {**DEFAULTS, "medium-lite": (4, 8), "fast": (2, 2), "medium-4c": (4, 16)})
        for value in (None, ""):
            cfg = from_env(value)
            self.assertEqual(cfg.class_shapes, "")
            self.assertEqual(cfg.shape_overrides, {})
            for klass, shape in DEFAULTS.items():
                self.assertEqual(cfg.shape(klass), shape)
                self.assertEqual(cfg.serving_shapes(klass), {shape})

    def test_an_override_changes_only_the_classes_it_names(self):
        cfg = from_env("medium=6x16")
        self.assertEqual(cfg.shape_overrides, {"medium": (6, 16)})
        self.assertEqual(cfg.shape("medium"), (6, 16))
        self.assertEqual(cfg.shape("small"), (2, 8))
        self.assertEqual(cfg.shape("large"), (8, 32))
        # the old snapshot keeps serving until the new one is activated
        self.assertEqual(cfg.serving_shapes("medium"), {(6, 16), (4, 16)})
        self.assertEqual(cfg.serving_shapes("small"), {(2, 8)})
        self.assertEqual(
            from_env(" medium = 6x16 , large=12x48 ").shape_overrides,
            {"medium": (6, 16), "large": (12, 48)},
        )
        self.assertEqual(from_env("small=1x2,large=16x64").shape("large"), (16, 64))

    def test_an_invalid_override_refuses_to_start_saying_why(self):
        cases = {
            "huge=6x16": "unknown class 'huge'",
            "fats=2x2": "unknown class 'fats'",
            "medium=6": "must be <class>=<vCPUs>x<GiB>",
            "medium": "must be <class>=<vCPUs>x<GiB>",
            "medium=6.5x16": "must be <class>=<vCPUs>x<GiB>",
            "medium=6x16.0": "must be <class>=<vCPUs>x<GiB>",
            "medium=-1x16": "must be <class>=<vCPUs>x<GiB>",
            "medium=6X16": "must be <class>=<vCPUs>x<GiB>",
            "medium=٦x16": "must be <class>=<vCPUs>x<GiB>",  # an Arabic-Indic six is not a whole number here
            "medium=0x16": "medium vCPUs must be 1 to 16, not 0",
            "medium=17x16": "medium vCPUs must be 1 to 16, not 17",
            "medium=6x1": "medium memory must be 2 to 64 GiB, not 1",
            "medium=6x65": "medium memory must be 2 to 64 GiB, not 65",
            "medium=6x16,medium=8x16": "class medium is given twice",
        }
        for value, message in cases.items():
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    from_env(value)
                self.assertIn("FCD_CLASS_SHAPES", str(caught.exception))
                self.assertIn(message, str(caught.exception))

    def test_a_bad_override_stops_the_daemon_before_it_serves(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FCD_")}
        env["FCD_CLASS_SHAPES"] = "medium=6x99"
        with patch.dict(os.environ, env, clear=True), patch.object(fcd, "serve") as serve:
            with self.assertRaises(ValueError):
                fcd.main(["serve"])
        serve.assert_not_called()


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.root = fixtures.tmpdir(self)

    def medium(self, vcpus, name="m"):
        return fixtures.write_snapshot(
            self.root / name, "medium", vcpu_count=vcpus, mem_size_mib=16384
        )

    def test_without_shapes_only_the_old_shape_is_accepted(self):
        snapshot = fcd.read_snapshot(self.medium(4, "four"), "medium", "v1.17.0")
        self.assertEqual(snapshot.shape, (4, 16))
        with self.assertRaises(fcd.SnapshotRefused) as caught:
            fcd.read_snapshot(self.medium(6, "six"), "medium", "v1.17.0")
        self.assertEqual(str(caught.exception), "manifest_class_shape_mismatch")

    def test_with_medium_6x16_a_6_vcpu_manifest_is_accepted_and_a_4_vcpu_one_refused(self):
        six = fcd.read_snapshot(self.medium(6, "six"), "medium", "v1.17.0", {(6, 16)})
        self.assertEqual(six.shape, (6, 16))
        with self.assertRaises(fcd.SnapshotRefused) as caught:
            fcd.read_snapshot(self.medium(4, "four"), "medium", "v1.17.0", {(6, 16)})
        self.assertEqual(str(caught.exception), "manifest_class_shape_mismatch")

    def test_serving_shapes_accept_either_while_the_switch_is_under_way(self):
        cfg = fixtures.config(self.root / "fcd", class_shapes="medium=6x16")
        shapes = cfg.serving_shapes("medium")
        self.assertEqual(
            fcd.read_snapshot(self.medium(4, "four"), "medium", "v1.17.0", shapes).shape, (4, 16)
        )
        self.assertEqual(
            fcd.read_snapshot(self.medium(6, "six"), "medium", "v1.17.0", shapes).shape, (6, 16)
        )
        with self.assertRaises(fcd.SnapshotRefused):
            fcd.read_snapshot(self.medium(8, "eight"), "medium", "v1.17.0", shapes)


class VmShapeTest(unittest.TestCase):
    def setUp(self):
        self.root = fixtures.tmpdir(self)

    def vm(self, cfg, snapshot=None, klass="medium"):
        return fcd.VM(cfg, klass, fcd.build_slots(cfg)[0], 0.0, snapshot)

    def snapshot(self, shape):
        return fcd.dataclasses.replace(fixtures.a_snapshot("medium"), shape=shape)

    def test_no_override_cold_boots_every_class_at_its_old_shape(self):
        cfg = fixtures.config(self.root)
        for klass, (vcpus, gib) in DEFAULTS.items():
            vm = self.vm(cfg, klass=klass)
            self.assertEqual((vm.vcpu, vm.memory_gib), (vcpus, gib))
            machine = fcd.vm_config(cfg, vm, "/k")["machine-config"]
            self.assertEqual(machine, {"vcpu_count": vcpus, "mem_size_mib": gib * 1024, "smt": False})

    def test_a_cold_boot_takes_the_configured_shape_and_a_restore_its_snapshots(self):
        cfg = fixtures.config(self.root, class_shapes="medium=6x16")
        cold = self.vm(cfg)
        self.assertEqual((cold.vcpu, cold.memory_gib), (6, 16))
        self.assertEqual(fcd.vm_config(cfg, cold, "/k")["machine-config"]["vcpu_count"], 6)
        old = self.vm(cfg, self.snapshot((4, 16)))
        self.assertEqual((old.vcpu, old.memory_gib), (4, 16))
        new = self.vm(cfg, self.snapshot((6, 16)))
        self.assertEqual(new.vcpu, 6)
        # a failed restore cold boots: the configured shape again
        old.use_snapshot(None)
        self.assertEqual(old.vcpu, 6)
        # a Snapshot made without a shape (as older callers build one) restores at the configured shape
        self.assertEqual(self.vm(cfg, fixtures.a_snapshot("medium")).vcpu, 6)


class StartupTest(fixtures.RestoreHostCase):
    async def discover(self, vcpus):
        fixtures.write_snapshot(self.snapshots, "medium", vcpu_count=vcpus)
        await self.host._discover_snapshots()
        if self.host.verify_task is not None:
            await self.host.verify_task
        return self.host.restore_status("medium")

    async def test_no_override_refuses_a_6_vcpu_medium_snapshot_as_before(self):
        self.assertEqual(
            await self.discover(6),
            {"state": "refused", "error": "manifest_class_shape_mismatch"},
        )
        self.assertEqual(self.host.class_shape("medium"), (4, 16))


class StartupOverrideTest(fixtures.RestoreHostCase):
    cfg_overrides = {"class_shapes": "medium=6x16"}

    async def test_a_restart_before_activation_keeps_restoring_the_old_snapshot(self):
        await StartupTest.discover(self, 4)
        self.assertEqual(self.host.restore_status("medium")["state"], "ready")
        self.assertEqual(self.host.snapshot_for("medium").shape, (4, 16))
        self.assertEqual(self.host.class_shape("medium"), (4, 16))

    def test_a_vms_cgroup_and_cpu_weight_follow_its_own_shape(self):
        def props(vm):
            argv = self.host.systemd_run_argv(vm)
            values = dict(a[len("--property="):].split("=", 1) for a in argv if a.startswith("--property="))
            return values["CPUWeight"], values["MemoryMax"]

        overhead = self.cfg.overhead_gib
        six = fcd.dataclasses.replace(fixtures.a_snapshot("medium"), shape=(6, 16))
        four = fcd.dataclasses.replace(fixtures.a_snapshot("medium"), shape=(4, 16))
        self.assertEqual(props(self.vm("medium", snapshot=six)), ("300", str((16 + overhead) * fixtures.GIB)))
        old = self.vm("medium", snapshot=four)
        self.assertEqual(props(old), ("200", str((16 + overhead) * fixtures.GIB)))
        old.use_snapshot(None)  # its restore failed: the cold boot is the configured 6x16
        self.assertEqual(props(old)[0], "300")
        self.assertEqual(props(self.vm("small"))[0], "100")  # a class the setting does not name: as before

    async def test_a_restart_after_activation_restores_the_new_snapshot(self):
        await StartupTest.discover(self, 6)
        self.assertEqual(self.host.restore_status("medium")["state"], "ready")
        self.assertEqual(self.host.class_shape("medium"), (6, 16))


class HotSwapShapeTest(generations_test.GenerationsCase):
    """The rollout order on a live daemon: stage and test a 6-vCPU medium, activate it, roll back, with no restart.
    The daemon and its generation lifecycle are generations_test's: real files and verification, fake VMMs."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.old_medium = await self.verified("medium")

    def source(self, gen, classes=("medium",), vcpus=6):
        root = super().source(gen, classes)
        for klass in classes:
            path = root / klass / "manifest.json"
            manifest = json.loads(path.read_text())
            manifest["vcpu_count"] = vcpus
            path.write_text(json.dumps(manifest))
        return root

    async def stage(self, gen="next", source=None, **fields):
        result = await self.daemon.op_snapshot_stage(
            {"gen": gen, "path": str(source or self.source(gen)), **fields},
            fixtures.Present(),
        )
        await self.host.staged[gen]["task"]
        return result

    async def create_medium(self):
        reply = await self.daemon.op_create({"class": "medium"}, fixtures.Present())
        return self.daemon.vms[reply["vm"]], reply

    async def medium_shape(self):
        return (await self.daemon.op_metrics({}, fixtures.Present()))["shapes"]["medium"]

    def staged_state(self, gen="next"):
        return self.host.staged_status()[gen]["classes"]["medium"]

    async def test_a_running_daemon_switches_medium_to_6_vcpus_and_back_with_no_restart(self):
        self.assertEqual(self.cfg.class_shapes, "")
        self.assertEqual(await self.medium_shape(), {"vcpus": 4, "memory_gib": 16})

        # A daemon started without the setting does not take a 6-vCPU medium on its own say-so.
        await self.stage("unasked")
        self.assertEqual(
            self.staged_state("unasked"),
            {"state": "refused", "error": "manifest_class_shape_mismatch"},
        )

        # Staged with the shape the refresh read from FCD_CLASS_SHAPES: verified, probed, serving untouched.
        await self.stage("next", shapes="medium=6x16")
        self.assertEqual(self.staged_state()["state"], "ready")
        probe = await self.daemon.op_snapshot_test_create(
            {"gen": "next", "class": "medium"}, fixtures.Present()
        )
        self.assertEqual(probe["shape"], {"vcpus": 6, "memory_gib": 16})
        await self.destroy(self.daemon.vms[probe["vm"]])
        before, reply = await self.create_medium()
        self.assertEqual(reply["shape"], {"vcpus": 4, "memory_gib": 16})
        self.assertEqual(reply["boot"], "restore")
        self.assertEqual(await self.medium_shape(), {"vcpus": 4, "memory_gib": 16})

        await self.activate("next", classes=["medium"])
        after, reply = await self.create_medium()
        self.assertEqual((reply["boot"], reply["shape"]), ("restore", {"vcpus": 6, "memory_gib": 16}))
        self.assertEqual(self.effects.loaded[after.id].read_bytes(), b"next:memory")
        self.assertEqual(await self.medium_shape(), {"vcpus": 6, "memory_gib": 16})
        # the VM restored before the switch keeps its own shape and memory file
        self.assertEqual((before.vcpu, before.snapshot.shape), (4, (4, 16)))
        self.assertIn(before.id, self.effects.running)
        self.assertEqual(self.effects.setups, 1)

        await self.daemon.op_snapshot_rollback({"class": "medium"}, fixtures.Present())
        rolled, reply = await self.create_medium()
        self.assertEqual((reply["boot"], reply["shape"]), ("restore", {"vcpus": 4, "memory_gib": 16}))
        self.assertEqual(await self.medium_shape(), {"vcpus": 4, "memory_gib": 16})
        self.assertEqual(self.effects.setups, 1)

    async def restarted(self, class_shapes):
        """A new daemon host on the same root after the switch, as an fcd restart reads it."""
        cfg = fcd.dataclasses.replace(self.cfg, class_shapes=class_shapes)
        host = fcd.SystemHost(cfg, self.runner, self.cgroups, self.root / "proc")
        host.loop = fcd.asyncio.get_running_loop()
        host.uid, host.gid = os.getuid(), os.getgid()
        host.refill_wake = fcd.asyncio.Event()
        host.pin = fixtures.FakePin
        host.mem_available = lambda: 100 * fixtures.GIB
        self.addAsyncCleanup(host.close)
        await host._discover_snapshots()
        if host.verify_task is not None:
            await host.verify_task
        return host

    async def test_a_restart_after_the_switch_keeps_6_vcpus_only_with_the_setting(self):
        await self.stage("next", shapes="medium=6x16")
        await self.activate("next", classes=["medium"])
        kept = await self.restarted("medium=6x16")
        self.assertEqual(kept.restore_status("medium")["state"], "ready")
        self.assertEqual(kept.class_shape("medium"), (6, 16))
        # the documented hazard: the line deleted and fcd restarted while 6x16 serves: medium is refused (cold boots)
        dropped = await self.restarted("")
        self.assertEqual(
            dropped.restore_status("medium"), {"state": "refused", "error": "manifest_class_shape_mismatch"}
        )
        self.assertEqual(dropped.class_shape("medium"), (4, 16))

    async def test_bad_request_shapes_are_refused_before_anything_is_staged(self):
        for shapes in ("medium=99x16", "huge=6x16", 6, ["medium=6x16"]):
            with self.subTest(shapes=shapes), self.assertRaises(fcd.ApiError) as caught:
                await self.daemon.op_snapshot_stage(
                    {"gen": "bad", "path": str(self.root / "nowhere"), "shapes": shapes},
                    fixtures.Present(),
                )
            self.assertEqual(caught.exception.code, "bad_request")
        self.assertNotIn("bad", self.host.staged)
        self.assertFalse((self.cfg.root / "snapshots.gen" / "bad").exists())

    async def test_a_4_vcpu_medium_staged_with_shapes_naming_6_is_refused(self):
        await self.stage("old", source=self.source("old", vcpus=4), shapes="medium=6x16")
        self.assertEqual(
            self.staged_state("old"),
            {"state": "refused", "error": "manifest_class_shape_mismatch"},
        )
        with self.assertRaises(fcd.ApiError):
            await self.activate("old", classes=["medium"])
        self.assertEqual(await self.medium_shape(), {"vcpus": 4, "memory_gib": 16})


class HotSwapConfiguredTest(HotSwapShapeTest):
    """A daemon started with FCD_CLASS_SHAPES=medium=6x16 (step 1 of the runbook, then a restart)."""

    cfg_overrides = {**generations_test.GenerationsCase.cfg_overrides, "class_shapes": "medium=6x16"}

    test_a_running_daemon_switches_medium_to_6_vcpus_and_back_with_no_restart = None  # run with the setting unset

    async def test_it_serves_its_old_4_vcpu_snapshot_and_stages_only_a_6_vcpu_one(self):
        self.assertEqual(self.old_medium.shape, (4, 16))
        self.assertEqual(await self.medium_shape(), {"vcpus": 4, "memory_gib": 16})
        await self.stage("old", source=self.source("old", vcpus=4))
        self.assertEqual(self.staged_state("old")["error"], "manifest_class_shape_mismatch")
        await self.stage("next")
        self.assertEqual(self.staged_state()["state"], "ready")
        await self.activate("next", classes=["medium"])
        _, reply = await self.create_medium()
        self.assertEqual(reply["shape"], {"vcpus": 6, "memory_gib": 16})
        # the predecessor (the default shape) stays a rollback target
        await self.daemon.op_snapshot_rollback({"class": "medium"}, fixtures.Present())
        _, reply = await self.create_medium()
        self.assertEqual(reply["shape"], {"vcpus": 4, "memory_gib": 16})


class MediumLiteTest(fixtures.RestoreHostCase):
    """medium-lite: a fourth, snapshot-less class. The three original classes keep their shapes, snapshots
    and settings; a name that is not exactly one of the four is still refused."""

    def test_the_original_classes_keep_their_shapes_and_medium_lite_is_4x8(self):
        cfg = fcd.Config()
        for klass, shape in DEFAULTS.items():
            self.assertEqual(cfg.shape(klass), shape)
            self.assertEqual(cfg.serving_shapes(klass), {shape})
        self.assertEqual(cfg.shape("medium-lite"), (4, 8))
        self.assertEqual(cfg.pinned_classes, frozenset(DEFAULTS))
        self.assertEqual(
            {k: cfg.warm_base(k) for k in fcd.CLASSES},
            {"small": 2, "medium": 2, "large": 1, "medium-lite": 0, "fast": 0, "medium-4c": 0},
        )
        self.assertEqual(fcd.SNAPSHOT_LESS_CLASSES, {"medium-lite", "medium-4c"})

    def test_an_unknown_class_name_is_still_refused(self):
        for bad in ("medium_lite=4x8", "mediumlite=4x8", "Medium-Lite=4x8", "medium-lite-x=4x8", "fats=2x2", "huge=4x8"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "unknown class"):
                fcd.parse_class_shapes(bad)
        self.assertEqual(fcd.parse_class_shapes("medium-lite=4x8"), {"medium-lite": (4, 8)})
        with self.assertRaises(ValueError):
            fcd.Config(pin_classes="small,medium-lit").pinned_classes

    async def test_discovery_cold_boots_medium_lite_and_leaves_the_original_snapshots_as_they_were(self):
        for klass in DEFAULTS:
            fixtures.write_snapshot(self.snapshots, klass)
        await self.host._discover_snapshots()
        await self.host.verify_task
        self.assertEqual({k: self.host.restore_status(k)["state"] for k in DEFAULTS}, dict.fromkeys(DEFAULTS, "ready"))
        self.assertEqual(
            self.host.restore_status("medium-lite"), {"state": "refused", "error": "cold_boot_class"}
        )
        self.assertIsNone(self.host.snapshot_for("medium-lite"))
        self.assertEqual({k: self.host.snapshot_for(k).shape for k in DEFAULTS}, DEFAULTS)


class MediumFourCoreTest(fixtures.RestoreHostCase):
    """medium-4c: a snapshot-less 4 vCPU / 16 GiB class, medium's memory at fewer cores. Unless the env reshapes it, small,
    medium, large and medium-lite keep their shapes, snapshots, warm targets and scratch figures."""

    def test_the_other_classes_keep_their_shapes_and_medium_4c_is_4x16_with_mediums_scratch_and_no_warm_pool(self):
        cfg = from_env()
        for klass, shape in {**DEFAULTS, "medium-lite": (4, 8), "fast": (2, 2)}.items():
            self.assertEqual((cfg.shape(klass), cfg.serving_shapes(klass)), (shape, {shape}))
        self.assertEqual(cfg.shape("medium-4c"), (4, 16))
        self.assertIn("medium-4c", fcd.SNAPSHOT_LESS_CLASSES)
        self.assertEqual(cfg.pinned_classes, frozenset(DEFAULTS))
        self.assertEqual(cfg.warm_base("medium-4c"), 0)
        self.assertEqual(cfg.scratch_bytes("medium-4c"), cfg.scratch_bytes("medium"))
        self.assertEqual(cfg.scratch_expected_bytes("medium-4c"), cfg.scratch_expected_bytes("medium"))
        self.assertEqual(cfg.scratch_bytes("medium-lite"), cfg.scratch_bytes("small"))
        # FCD_CLASS_SHAPES's live value reshapes only medium.
        served = from_env("medium=6x16")
        self.assertEqual((served.shape("medium"), served.shape("medium-4c"), served.shape("medium-lite")),
                         ((6, 16), (4, 16), (4, 8)))

    def test_near_miss_names_are_refused(self):
        for bad in ("medium_4c=4x16", "medium4c=4x16", "Medium-4C=4x16", "medium-4c-x=4x16", "medium-4=4x16"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "unknown class"):
                fcd.parse_class_shapes(bad)
        self.assertEqual(fcd.parse_class_shapes("medium-4c=4x16"), {"medium-4c": (4, 16)})

    async def test_discovery_cold_boots_medium_4c_and_leaves_the_original_snapshots_as_they_were(self):
        for klass in DEFAULTS:
            fixtures.write_snapshot(self.snapshots, klass)
        await self.host._discover_snapshots()
        await self.host.verify_task
        self.assertEqual({k: self.host.restore_status(k)["state"] for k in DEFAULTS}, dict.fromkeys(DEFAULTS, "ready"))
        self.assertEqual(self.host.restore_status("medium-4c"), {"state": "refused", "error": "cold_boot_class"})
        self.assertIsNone(self.host.snapshot_for("medium-4c"))
        self.assertEqual({k: self.host.snapshot_for(k).shape for k in DEFAULTS}, DEFAULTS)
        # So a create cold boots it at 4 vCPUs and 16 GiB.
        vm = self.vm("medium-4c")
        self.assertEqual((vm.vcpu, vm.memory_gib), (4, 16))
        self.assertEqual(fcd.vm_config(self.cfg, vm, "/k/vmlinux")["machine-config"],
                         {"vcpu_count": 4, "mem_size_mib": 16384, "smt": False})


class FastTest(fixtures.RestoreHostCase):
    """fast: a 2 vCPU / 2 GiB class with a snapshot of its own. Unless the env names it, the daemon keeps its old
    shapes, pins, warm targets and scratch figures for small, medium and large, and fast is a class like any with no snapshot."""

    def test_default_settings_leave_the_original_classes_as_they_were_and_fast_is_2x2(self):
        cfg = from_env()
        for klass, shape in DEFAULTS.items():
            self.assertEqual((cfg.shape(klass), cfg.serving_shapes(klass)), (shape, {shape}))
        self.assertEqual(cfg.shape("fast"), (2, 2))
        self.assertNotIn("fast", fcd.SNAPSHOT_LESS_CLASSES)
        self.assertEqual(cfg.pinned_classes, frozenset(DEFAULTS), "FCD_PIN_CLASSES without fast locks no new memory")
        self.assertEqual(cfg.warm_base("fast"), 0)
        self.assertEqual(cfg.scratch_bytes("fast"), cfg.scratch_bytes("small"))
        self.assertEqual(cfg.scratch_expected_bytes("fast"), cfg.scratch_expected_bytes("small"))
        self.assertNotIn("fast", cfg.cache_giveback_classes)

    def test_fast_is_accepted_in_the_shape_pin_and_warm_settings(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FCD_")}
        env.update(FCD_CLASS_SHAPES="fast=2x3", FCD_PIN_CLASSES="small,medium,fast", FCD_WARM_FAST="2")
        with patch.dict(os.environ, env, clear=True):
            cfg = fcd.Config.from_env()
        self.assertEqual(cfg.shape("fast"), (2, 3))
        self.assertEqual(cfg.serving_shapes("fast"), {(2, 3), (2, 2)})
        self.assertEqual(cfg.pinned_classes, frozenset({"small", "medium", "fast"}))
        self.assertEqual(cfg.warm_base("fast"), 2)
        self.assertEqual(cfg.shape("small"), (2, 8))

    async def test_without_a_fast_snapshot_fast_is_refused_as_missing_and_the_others_serve(self):
        for klass in DEFAULTS:
            fixtures.write_snapshot(self.snapshots, klass)
        await self.host._discover_snapshots()
        await self.host.verify_task
        self.assertEqual({k: self.host.restore_status(k)["state"] for k in DEFAULTS}, dict.fromkeys(DEFAULTS, "ready"))
        self.assertEqual(self.host.restore_status("fast")["state"], "refused")
        self.assertIsNone(self.host.snapshot_for("fast"))

    async def test_a_fast_snapshot_restores_at_2x2_beside_the_others(self):
        for klass in (*DEFAULTS, "fast"):
            fixtures.write_snapshot(self.snapshots, klass)
        await self.host._discover_snapshots()
        await self.host.verify_task
        self.assertEqual(self.host.restore_status("fast")["state"], "ready")
        self.assertEqual(self.host.snapshot_for("fast").shape, (2, 2))
        self.assertEqual({k: self.host.snapshot_for(k).shape for k in DEFAULTS}, DEFAULTS)


if __name__ == "__main__":
    unittest.main()
