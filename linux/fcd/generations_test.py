#!/usr/bin/env python3
"""Snapshot generation lifecycle with real files/verification and fake VMMs."""

import asyncio
import concurrent.futures
import errno
import json
import mmap
import os
from pathlib import Path
import shutil
import stat
import threading
from unittest.mock import patch

import fcd_test as fixtures


fcd = fixtures.fcd


class GenerationEffects(fixtures.FakeHost):
    """Keep the generation/file lifecycle real; replace only VM/host effects."""

    def __init__(self, real):
        super().__init__()
        self.real = real
        self.snapshots = real.snapshots
        self.loaded = {}
        self.mapped = {}

    def __getattr__(self, name):
        return getattr(self.real, name)

    def snapshot_for(self, klass):
        return self.real.snapshot_for(klass)

    def restore_status(self, klass):
        return self.real.restore_status(klass)

    def restore_settled(self):
        return self.real.restore_settled()

    def restore_pool(self):
        return self.real.restore_pool()

    def refuse_snapshot(self, klass, reason):
        return self.real.refuse_snapshot(klass, reason)

    def take_standby(self, klass, snapshot):
        return self.real.take_standby(klass, snapshot)

    async def clone(self, vm):
        await self._step("clone", vm)
        await self.real.clone(vm)
        self.disks.add(vm.id)

    async def load(self, vm):
        await super().load(vm)

        async def api(vm, method, route, body, timeout):
            self.loaded[vm.id] = Path(body["mem_backend"]["backend_path"])
            with self.loaded[vm.id].open("rb") as memory:
                self.mapped[vm.id] = mmap.mmap(
                    memory.fileno(), 0, access=mmap.ACCESS_COPY
                )
            return {}

        with patch.object(self.real, "_api", api):
            await self.real.load(vm)

    async def destroy(self, vm):
        await super().destroy(vm)
        mapped = self.mapped.pop(vm.id, None)
        if mapped is not None:
            mapped.close()
        shutil.rmtree(vm.dir, ignore_errors=True)


class GenerationsCase(fixtures.RestoreHostCase):
    """A started daemon over a real generation lifecycle, and its helpers; no tests of its own."""

    cfg_overrides = {"slots": 8, "snapshot_memory": "share"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg.root.chmod(0o755)  # root's alone, as installed, whatever the umask (fcd.open_stage_input)
        self.copy_reflink()
        self.pins = []

        def pin(path):
            result = fixtures.FakePin(path)
            self.pins.append(result)
            return result

        self.host.pin = pin
        self.host.mem_available = lambda: 100 * fixtures.GIB
        self.original = await self.verified()
        self.effects = GenerationEffects(self.host)
        self.daemon = fcd.Fcd(self.cfg, self.effects, logger=lambda *a, **k: None)
        await self.daemon.start()
        self.addAsyncCleanup(self.daemon.shutdown)

    def source(self, gen, classes=("small",)):
        # Where rebuild-plan.sh stages it: snapshot_stage takes nothing else (fcd.STAGE_INPUT).
        root = self.cfg.root / ("snapshots.refresh-" + gen)
        for klass in classes:
            directory = fixtures.write_snapshot(root, klass)
            manifest_path = directory / "manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["image"] = {"manifest_sha256": fixtures.sha(gen.encode())}
            for name, filename in fcd.SNAPSHOT_FILES.items():
                data = (gen + ":" + filename).encode()
                (directory / filename).write_bytes(data)
                manifest["files"][name].update(
                    sha256=fixtures.sha(data), logical_bytes=len(data)
                )
            manifest_path.write_text(json.dumps(manifest))
        return root

    async def stage(self, gen="next", source=None):
        result = await self.daemon.op_snapshot_stage(
            {"gen": gen, "path": str(source or self.source(gen))}, fixtures.Present()
        )
        await self.host.staged[gen]["task"]
        return result

    async def activate(self, gen="next", **fields):
        return await self.daemon.op_snapshot_activate(
            {"gen": gen, **fields}, fixtures.Present()
        )

    async def create(self):
        reply = await self.daemon.op_create({"class": "small"}, fixtures.Present())
        return self.daemon.vms[reply["vm"]]

    async def destroy(self, vm):
        await self.daemon.op_destroy({"vm": vm.id}, fixtures.Present())

    def generations(self):
        return self.host.generations_status()["small"]

    async def reclaim(self, keep=1):
        return await self.daemon.op_snapshot_reclaim({"keep": keep}, fixtures.Present())


class SnapshotGenerationsTest(GenerationsCase):
    async def test_stage_activate_and_rollback_keep_live_vms_on_their_memory_files(
        self,
    ):
        old = await self.create()
        old_inode = os.stat(self.effects.loaded[old.id]).st_ino
        await self.stage()
        self.assertIs(self.host.snapshot_for("small"), self.original)
        probe = await self.daemon.op_snapshot_test_create(
            {"gen": "next", "class": "small"}, fixtures.Present()
        )
        test_vm = self.daemon.vms[probe["vm"]]
        self.assertEqual(self.effects.loaded[test_vm.id].read_bytes(), b"next:memory")
        listed = await self.daemon.op_list({}, fixtures.Present())
        self.assertNotIn(test_vm.id, [v["vm"] for v in listed["vms"]])
        await self.destroy(test_vm)

        await self.activate()
        current = await self.create()
        self.assertEqual(self.effects.loaded[current.id].read_bytes(), b"next:memory")
        self.assertEqual(os.stat(old.snapshot.path("memory")).st_ino, old_inode)
        self.assertEqual(
            old.snapshot.path("memory").read_bytes(), fixtures.FILES["memory"]
        )
        self.assertIn(old.id, self.effects.running)
        self.assertEqual(self.effects.mapped[old.id][:], fixtures.FILES["memory"])
        self.assertEqual(
            (self.snapshots / "small" / "memory").read_bytes(), b"next:memory"
        )
        self.assertEqual(self.effects.setups, 1)

        await self.daemon.op_snapshot_rollback({"class": "small"}, fixtures.Present())
        rolled_back = await self.create()
        self.assertEqual(
            self.effects.loaded[rolled_back.id].read_bytes(), fixtures.FILES["memory"]
        )
        self.assertIn(current.id, self.effects.running)
        self.assertEqual(self.effects.mapped[current.id][:], b"next:memory")
        self.assertEqual(self.effects.setups, 1)

    async def test_activation_during_background_hashing_is_refused_while_serving_continues(
        self,
    ):
        source = self.source("next")
        entered, release = threading.Event(), threading.Event()
        real_hash = fcd.hash_file

        def gated(path, stop=None):
            entered.set()
            release.wait()
            return real_hash(path, stop)

        with patch.object(fcd, "hash_file", gated):
            try:
                await self.daemon.op_snapshot_stage(
                    {"gen": "next", "path": str(source)}, fixtures.Present()
                )
                await asyncio.wait_for(
                    asyncio.to_thread(entered.wait), fixtures.GENEROUS
                )
                with self.assertRaises(fcd.ApiError):
                    await self.activate()
                old = await self.create()
                self.assertIs(old.snapshot, self.original)
                health = await self.daemon.op_health({}, fixtures.Present())
                self.assertEqual(health["status"], "ok")
                self.assertEqual(
                    health["restore"]["staged"]["next"]["classes"]["small"]["state"],
                    "verifying",
                )
            finally:
                release.set()
                await self.host.staged["next"]["task"]

    async def test_hash_mismatch_and_post_verify_changes_cannot_replace_the_serving_class(
        self,
    ):
        source = self.source("bad")
        (source / "small" / "memory").write_bytes(b"Xad:memory")
        await self.stage("bad", source)
        with self.assertRaises(fcd.ApiError):
            await self.activate("bad")
        self.assertIs(self.host.snapshot_for("small"), self.original)
        await self.stage()
        staged = self.host.staged["next"]["snapshots"]["small"]
        memory = staged.path("memory")
        before = memory.stat()
        memory.chmod(0o644)
        memory.write_bytes(b"Xext:memory")
        # The stamp is stat identity, and a same-size rewrite inside one filesystem timestamp tick
        # keeps the mtime: give it the later mtime any real post-verification write would carry.
        os.utime(memory, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        with self.assertRaises(fcd.ApiError):
            await self.activate()
        self.assertIs(self.host.snapshot_for("small"), self.original)
        self.assertEqual((await self.create()).snapshot, self.original)

    async def test_old_files_become_removable_only_after_the_last_vm_is_proved_destroyed(
        self,
    ):
        old = await self.create()
        await self.stage("one")
        await self.activate("one")
        legacy = self.generations()["previous"]
        await self.stage("two")
        await self.activate("two")
        record = self.generations()["generations"][legacy]
        self.assertEqual(record["refs"], 1)
        self.assertFalse(record["removable"])
        self.assertTrue(old.snapshot.path("memory").exists())
        gate = self.effects.gates["destroy"] = asyncio.Event()
        teardown = self.daemon._start_destroy(old, "test")
        await self.effects.reached("destroy", 1)
        self.assertFalse(self.generations()["generations"][legacy]["removable"])
        gate.set()
        await teardown
        record = self.generations()["generations"][legacy]
        self.assertEqual(record["refs"], 0)
        self.assertTrue(record["removable"])
        result = await self.reclaim()
        self.assertIn("snapshots.gen/" + legacy + "/small", result["reclaimed"])
        self.assertFalse(Path(record["path"]).exists())
        self.assertEqual(
            (await self.create()).snapshot.path("memory").read_bytes(), b"two:memory"
        )

    async def test_test_vm_uses_normal_admission_and_failed_probe_never_cold_boots(
        self,
    ):
        await self.stage()
        self.cfg.slots = 1
        self.daemon.free = {min(self.daemon.free)}
        old = await self.create()
        with self.assertRaises(fcd.ApiError) as error:
            await self.daemon.op_snapshot_test_create(
                {"gen": "next", "class": "small"}, fixtures.Present()
            )
        self.assertEqual(error.exception.code, "capacity")
        await self.destroy(old)
        self.effects.fail_once["load"] = [fcd.HostError("probe_load_failed")]
        with self.assertRaises(fcd.ApiError):
            await self.daemon.op_snapshot_test_create(
                {"gen": "next", "class": "small"}, fixtures.Present()
            )
        self.assertIs(self.host.snapshot_for("small"), self.original)
        self.assertEqual(self.daemon.counters["cold_booted"], 0)
        self.assertEqual(self.daemon.vms, {})

    async def test_inflight_old_create_does_not_consume_a_new_generation_spare(self):
        gate = self.effects.gates["clone"] = asyncio.Event()
        creating = asyncio.create_task(self.create())
        try:
            await self.effects.reached("clone", 1)
            await self.stage()
            await self.activate()
            snapshot = self.host.snapshot_for("small")
            self.host._make_restore_spare(snapshot)
            gate.set()
            old = await creating
            self.assertIs(old.snapshot, self.original)
            self.assertEqual(
                (old.dir / "vmstate").read_bytes(), fixtures.FILES["vmstate"]
            )
            current = await self.create()
            self.assertEqual((current.dir / "vmstate").read_bytes(), b"next:vmstate")
        finally:
            gate.set()
            await asyncio.gather(creating, return_exceptions=True)

    async def test_reclaim_keeps_serving_and_newest_previous_and_removes_failed_import(
        self,
    ):
        def stored_bytes():
            return sum(
                path.stat().st_size
                for directory in self.cfg.root.glob("snapshots.*")
                for path in directory.rglob("*")
                if path.is_file() and not path.is_symlink()
            )

        await self.stage("one")
        await self.activate("one")
        legacy = self.generations()["previous"]
        before_night = stored_bytes()
        await self.stage("two")
        await self.activate("two")
        source = self.source("failed")
        (source / "small" / "memory").write_bytes(b"Xailed:memory")
        await self.stage("failed", source)
        failed_input = source
        # The refused import is deleted as soon as it is refused, before any reclaim.
        self.assertFalse(
            (self.cfg.root / "snapshots.gen" / "failed" / "small").exists()
        )
        before_reclaim = stored_bytes()
        generations = self.cfg.root / "snapshots.gen"
        one_set = sum(
            path.stat().st_size
            for path in (generations / "two").rglob("*")
            if path.is_file()
        )
        result = await self.reclaim()
        self.assertEqual({path.name for path in generations.iterdir()}, {"one", "two"})
        self.assertLess(stored_bytes(), before_reclaim)
        self.assertLessEqual(stored_bytes(), before_night + one_set)
        self.assertIn("snapshots.gen/" + legacy + "/small", result["reclaimed"])
        self.assertNotIn("snapshots.gen/failed/small", result["reclaimed"])
        self.assertIn(failed_input.name, result["reclaimed"])
        self.assertNotIn("failed", self.host.staged)
        self.assertEqual(self.generations()["previous"], "one")
        self.assertEqual((await self.create()).snapshot.generation, "two")
        await self.daemon.op_snapshot_rollback({"class": "small"}, fixtures.Present())
        self.assertEqual((await self.create()).snapshot.generation, "one")

    async def test_reclaim_never_unlinks_a_live_mapping_or_destroy_retry_reference(
        self,
    ):
        old = await self.create()
        await self.stage("one")
        await self.activate("one")
        await self.stage("two")
        await self.activate("two")
        memory = old.snapshot.path("memory")
        await self.reclaim()
        self.assertTrue(memory.exists())
        self.assertEqual(self.effects.mapped[old.id][:], fixtures.FILES["memory"])
        self.effects.fail_once["destroy"] = [fcd.HostError("still_mapped")]
        retrying, release = asyncio.Event(), asyncio.Event()

        async def retry_delay(seconds):
            self.assertEqual(seconds, self.cfg.destroy_retry)
            retrying.set()
            await release.wait()

        with patch.object(fcd.asyncio, "sleep", retry_delay):
            teardown = self.daemon._start_destroy(old, "test")
            try:
                await asyncio.wait_for(retrying.wait(), fixtures.GENEROUS)
                await self.reclaim()
                self.assertTrue(memory.exists())
                self.assertEqual(self.host.snapshot_refs[id(old.snapshot)], 1)
                release.set()
                await teardown
            finally:
                release.set()
                await asyncio.gather(teardown, return_exceptions=True)
        await self.reclaim()
        self.assertFalse(memory.exists())

    async def test_reclaim_preserves_an_inflight_restore_reference(self):
        gate = self.effects.gates["clone"] = asyncio.Event()
        creating = asyncio.create_task(self.create())
        try:
            await self.effects.reached("clone", 1)
            await self.stage("one")
            await self.activate("one")
            await self.stage("two")
            await self.activate("two")
            await self.reclaim()
            self.assertTrue(self.original.path("memory").exists())
            gate.set()
            old = await creating
            self.assertEqual(self.effects.mapped[old.id][:], fixtures.FILES["memory"])
        finally:
            gate.set()
            await asyncio.gather(creating, return_exceptions=True)

    async def test_reclaim_recovers_retirement_order_and_failed_imports_after_restart(
        self,
    ):
        await self.stage("one")
        await self.activate("one")
        await self.stage("two")
        await self.activate("two")
        await self.stage("failed-swap")
        with patch.object(fcd.os, "replace", side_effect=OSError("pointer refused")):
            with self.assertRaises(OSError):
                await self.activate("failed-swap")
        failed = self.cfg.root / "snapshots.gen" / "failed" / "small"
        failed.mkdir(parents=True)
        (failed / "memory").write_bytes(b"interrupted import")
        restarted = fcd.SystemHost(
            self.cfg, self.runner, self.cgroups, self.root / "proc"
        )
        self.addAsyncCleanup(restarted.close)
        restarted.loop = asyncio.get_running_loop()
        restarted.pin = fixtures.FakePin
        restarted.refill_wake = asyncio.Event()
        await restarted._discover_snapshots()
        self.assertIsNone(restarted.snapshot_for("small"))
        self.assertFalse(restarted.restore_settled())
        report = restarted.generations_status()["small"]
        self.assertEqual(report["current"], "two")
        self.assertEqual(report["manifest_sha256"], fixtures.sha(b"two"))
        # Even before verification completes the serving symlink is protected.
        await restarted.snapshot_reclaim()
        await restarted.verify_task
        self.assertEqual(
            {path.name for path in (self.cfg.root / "snapshots.gen").iterdir()},
            {"one", "two"},
        )
        self.assertEqual(restarted.snapshot_for("small").generation, "two")

    async def test_reclaim_waits_for_active_import_and_releases_completed_unused_pins(
        self,
    ):
        source = self.source("next", ("small", "medium"))
        (source / "medium" / "memory").write_bytes(b"Xext:memory")
        entered, release = threading.Event(), threading.Event()
        importing = self.host._import_generation

        def gated(*args):
            entered.set()
            release.wait()
            return importing(*args)

        with patch.object(self.host, "_import_generation", gated):
            try:
                await self.daemon.op_snapshot_stage(
                    {"gen": "next", "path": str(source)}, fixtures.Present()
                )
                await asyncio.wait_for(
                    asyncio.to_thread(entered.wait), fixtures.GENEROUS
                )
                await self.reclaim(0)
                self.assertTrue(source.exists())
                self.assertTrue((self.cfg.root / "snapshots.gen" / "next").exists())
            finally:
                release.set()
                await self.host.staged["next"]["task"]
        self.assertEqual(
            self.host.staged["next"]["classes"]["medium"]["state"], "refused"
        )
        pinned = self.host.staged["next"]["pins"]["small"]
        await self.reclaim(0)
        self.assertEqual(pinned.closed, 1)
        self.assertFalse(source.exists())
        self.assertNotIn("next", self.host.staged)
        self.assertIs((await self.create()).snapshot, self.original)

    async def test_reclaim_removes_queued_activation_target_before_it_can_be_used(self):
        await self.stage()
        entered, release = asyncio.Event(), asyncio.Event()
        activate = self.host._activate_generation_set

        async def gated(targets):
            entered.set()
            await release.wait()
            return await activate(targets)

        with patch.object(self.host, "_activate_generation_set", gated):
            task = asyncio.create_task(self.activate())
            try:
                await asyncio.wait_for(entered.wait(), fixtures.GENEROUS)
                await self.reclaim(0)
                release.set()
                with self.assertRaises(fcd.ApiError):
                    await task
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
        self.assertIs(self.host.snapshot_for("small"), self.original)
        with self.assertRaises(fcd.ApiError) as error:
            await self.daemon.op_snapshot_test_create(
                {"gen": "next", "class": "small"}, fixtures.Present()
            )
        self.assertEqual(error.exception.code, "generation_missing")

    async def test_reclaim_preserves_stabilized_serving_files_after_refused_activation(
        self,
    ):
        await self.stage()
        with patch.object(
            self.host, "_pin_memory", side_effect=fcd.HostError("memory_pressure")
        ):
            # Force activation to pin instead of reusing the successful stage pin.
            self.host.staged["next"]["pins"].pop("small").close()
            with self.assertRaises(fcd.HostError):
                await self.activate()
        memory = self.original.path("memory")
        self.assertIn("snapshots.gen", str(memory))
        self.assertFalse((self.snapshots / "small").is_symlink())
        await self.reclaim(0)
        self.assertTrue(memory.exists())
        self.assertIs((await self.create()).snapshot, self.original)

    async def test_pin_headroom_defers_staged_pin_and_activation_releases_previous_pin(
        self,
    ):
        old_pin = self.pins[0]
        self.host.mem_available = lambda: 0
        await self.stage()
        self.assertTrue(self.host.staged["next"]["pin_deferred"])
        self.assertEqual(len(self.pins), 1)
        self.assertEqual(old_pin.closed, 0)
        await self.activate()
        self.assertEqual(old_pin.closed, 1)
        self.assertEqual(len(self.pins), 2)
        self.assertEqual(self.host.pins["small"].path.read_bytes(), b"next:memory")

    async def test_restart_discovers_the_activated_pointer_without_staging_again(self):
        await self.stage()
        await self.activate()
        restarted = fcd.SystemHost(
            self.cfg, self.runner, self.cgroups, self.root / "proc"
        )
        self.addAsyncCleanup(restarted.close)
        restarted.loop = asyncio.get_running_loop()
        restarted.pin = fixtures.FakePin
        restarted.refill_wake = asyncio.Event()
        await restarted._discover_snapshots()
        await restarted.verify_task
        snapshot = restarted.snapshot_for("small")
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.path("memory").read_bytes(), b"next:memory")
        self.assertFalse(snapshot.dir.is_symlink())

    async def test_stage_pin_is_reused_on_activation_and_kept_out_of_removable_generations(
        self,
    ):
        await self.stage()
        self.assertFalse(self.host.staged["next"]["pin_deferred"])
        staged_pin = self.host.staged["next"]["pins"]["small"]
        self.assertFalse(self.generations()["generations"]["next"]["removable"])
        await self.activate()
        self.assertIs(self.host.pins["small"], staged_pin)
        self.assertEqual(len(self.pins), 2)
        self.assertEqual(self.pins[0].closed, 1)

    async def test_ready_and_inflight_old_warm_vms_cannot_be_handed_out_after_activation(
        self,
    ):
        self.cfg.warm_headroom = 0
        self.cfg.warm_pool = True
        ready = await self.daemon._provision("small", warm=True)
        self.daemon.warm["small"].append(ready)
        gate = self.effects.gates["clone"] = asyncio.Event()
        self.daemon.warm_building["small"] += 1
        building = asyncio.create_task(self.daemon._warm_build("small"))
        try:
            await self.effects.reached("clone", 2)
            inflight = next(v for v in self.daemon.vms.values() if v is not ready)
            await self.stage()
            await self.activate()
            self.assertEqual(list(self.daemon.warm["small"]), [])
            gate.set()
            await building
            await asyncio.wait_for(inflight.gone.wait(), fixtures.GENEROUS)
            await asyncio.wait_for(ready.gone.wait(), fixtures.GENEROUS)
            current = await self.create()
            self.assertEqual(
                current.snapshot.path("memory").read_bytes(), b"next:memory"
            )
            self.assertFalse(current.warm_hit)
        finally:
            gate.set()
            await asyncio.gather(building, return_exceptions=True)

    async def test_socket_accepts_only_the_documented_generation_fields(self):
        await self.daemon.bind()
        client = await fixtures.Client.open(self.cfg.socket)
        self.addCleanup(client.close)
        source = self.source("socket")
        staged = await client.call(op="snapshot_stage", gen="socket", path=str(source))
        self.assertTrue(staged["ok"])
        await self.host.staged["socket"]["task"]
        probe = await client.call(
            op="snapshot_test_create", gen="socket", **{"class": "small"}
        )
        self.assertTrue(probe["ok"])
        refused_assign = await client.call(
            op="assign", vm=probe["vm"], jit_config="test"
        )
        self.assertFalse(refused_assign["ok"])
        self.assertEqual(refused_assign["error"], "probe_vm")
        self.assertTrue((await client.call(op="destroy", vm=probe["vm"]))["ok"])
        activated = await client.call(
            op="snapshot_activate", gen="socket", classes=["small"]
        )
        self.assertEqual(activated["activated"], {"small": "socket"})
        health = await client.call(op="health")
        self.assertEqual(
            health["restore"]["generations"]["small"]["manifest_sha256"],
            json.loads((source / "small" / "manifest.json").read_text())["image"][
                "manifest_sha256"
            ],
        )
        self.assertTrue(
            (await client.call(op="snapshot_rollback", **{"class": "small"}))["ok"]
        )
        invalid = await client.call(op="snapshot_activate", gen="socket", force=True)
        self.assertEqual(invalid["error"], "bad_request")
        for keep in (-1, True, "1"):
            with self.subTest(keep=keep):
                invalid = await client.call(op="snapshot_reclaim", keep=keep)
                self.assertEqual(invalid["error"], "bad_request")
        self.assertTrue((await client.call(op="snapshot_reclaim"))["ok"])
        self.assertTrue((await client.call(op="snapshot_reclaim", keep=0))["ok"])
        self.assertNotIn("small", self.host.previous)

    async def test_unverified_member_refuses_the_whole_requested_class_set(self):
        source = self.source("mixed", ("small", "medium"))
        (source / "medium" / "memory").write_bytes(b"Xixed:memory")
        await self.stage("mixed", source)
        with self.assertRaises(fcd.ApiError):
            await self.activate("mixed")
        self.assertIs(self.host.snapshot_for("small"), self.original)
        await self.activate("mixed", classes=["small"])
        self.assertEqual(
            self.host.snapshot_for("small").path("memory").read_bytes(), b"mixed:memory"
        )

    async def test_shutdown_interrupts_staged_hashing_without_publishing_ready(self):
        entered, release = threading.Event(), threading.Event()
        real_hash = fcd.hash_file

        def gated(path, stop=None):
            entered.set()
            release.wait()
            return real_hash(path, stop)

        with patch.object(fcd, "hash_file", gated):
            try:
                await self.daemon.op_snapshot_stage(
                    {"gen": "stop", "path": str(self.source("stop"))},
                    fixtures.Present(),
                )
                await asyncio.wait_for(
                    asyncio.to_thread(entered.wait), fixtures.GENEROUS
                )
                closing = asyncio.create_task(self.host.close())
                self.host.verify_stop.set()
                release.set()
                await closing
                self.assertNotEqual(
                    self.host.staged["stop"]["classes"]["small"]["state"], "ready"
                )
                self.assertIs(self.host.snapshot_for("small"), self.original)
            finally:
                release.set()

    async def test_parallel_stages_reserve_the_headroom_for_pending_pins(self):
        self.host.mem_available = lambda: len(b"one:memory")
        entered, release = threading.Event(), threading.Event()
        real_hash = fcd.hash_file

        def gated(path, stop=None):
            entered.set()
            release.wait()
            return real_hash(path, stop)

        with patch.object(fcd, "hash_file", gated):
            try:
                await self.daemon.op_snapshot_stage(
                    {"gen": "one", "path": str(self.source("one"))}, fixtures.Present()
                )
                await asyncio.wait_for(
                    asyncio.to_thread(entered.wait), fixtures.GENEROUS
                )
                await self.daemon.op_snapshot_stage(
                    {"gen": "two", "path": str(self.source("two"))}, fixtures.Present()
                )
                self.assertFalse(self.host.staged["one"]["pin_deferred"])
                self.assertTrue(self.host.staged["two"]["pin_deferred"])
            finally:
                release.set()
                await asyncio.gather(
                    *(entry["task"] for entry in self.host.staged.values())
                )

    def test_cross_filesystem_import_checks_stop_between_copy_chunks(self):
        source = self.source("copy")
        snapshot = fcd.read_snapshot(source / "small", "small", "v1.17.0")
        destination = self.root / "copy-import"
        destination.mkdir()
        unsupported = OSError(errno.EXDEV, "cross filesystem")
        with (
            patch.object(fcd.os, "link", side_effect=unsupported),
            patch.object(fcd, "ficlone", side_effect=unsupported),
            patch.object(fcd, "same_device", return_value=False),
            patch.object(fcd, "HASH_CHUNK", 8),
            patch.object(
                self.host.verify_stop, "is_set", side_effect=[False, False, True]
            ),
            self.assertRaises(concurrent.futures.CancelledError),
        ):
            self.host._import_generation({"small": snapshot}, destination)
        self.assertEqual((destination / "small" / "manifest.json").stat().st_size, 8)
        self.assertFalse((destination / "small" / "memory").exists())

    async def test_same_device_clone_failure_refuses_import_and_leaves_no_partial_generation(
        self,
    ):
        clone, cloned = fcd.ficlone, []

        def clone_first_file_only(src, dst, mode=0o600):
            if cloned:
                raise OSError(errno.EOPNOTSUPP, "Operation not supported")
            cloned.append(dst)
            clone(src, dst, mode)

        with (
            patch.object(fcd, "ficlone", clone_first_file_only),
            patch.object(fcd, "log") as logged,
        ):
            await self.stage("noclone")
        # Linux names errno 95 ENOTSUP in errno.errorcode; EOPNOTSUPP is its alias.
        reason = "reflink_failed_same_device:" + errno.errorcode[errno.EOPNOTSUPP]
        status = self.host.staged_status()["noclone"]
        self.assertEqual(
            status["classes"]["small"], {"state": "refused", "error": reason}
        )
        self.assertIsNone(status["import"])
        destination = self.cfg.root / "snapshots.gen" / "noclone"
        self.assertEqual(list(destination.iterdir()), [])
        self.assertNotIn("noclone", self.generations()["generations"])
        events = [call.args[0] for call in logged.mock_calls]
        self.assertIn("generation_import_refused", events)
        self.assertNotIn("generation_import_copied", events)
        with self.assertRaises(fcd.ApiError):
            await self.activate("noclone")
        self.assertIs(self.host.snapshot_for("small"), self.original)
        await self.reclaim()
        self.assertFalse(destination.exists())
        self.assertNotIn("noclone", self.host.staged)

    async def test_cross_device_import_copies_and_reports_copied_files_and_bytes(self):
        source = self.source("copied")
        files = ("manifest.json", *fcd.SNAPSHOT_FILES.values())
        size = sum((source / "small" / name).stat().st_size for name in files)
        with (
            patch.object(
                fcd, "ficlone", side_effect=OSError(errno.EXDEV, "cross device")
            ),
            patch.object(fcd, "same_device", return_value=False),
            patch.object(fcd, "log") as logged,
        ):
            await self.stage("copied", source)
        status = self.host.staged_status()["copied"]
        self.assertEqual(status["classes"]["small"]["state"], "ready")
        self.assertEqual(
            status["import"],
            {
                "files": len(files),
                "reflinked": 0,
                "copied": len(files),
                "copied_bytes": size,
            },
        )
        logged.assert_any_call(
            "generation_import_copied",
            gen="copied",
            files=len(files),
            bytes=size,
            **{"class": "small"},
        )
        await self.activate("copied")
        vm = await self.create()
        self.assertEqual(self.effects.mapped[vm.id][:], b"copied:memory")

    async def test_source_write_after_final_activation_check_cannot_change_verified_memory(
        self,
    ):
        source = self.source("owned")
        for path in (source / "small").iterdir():
            path.chmod(0o644)
        await self.stage("owned", source)
        snapshot = self.host.staged["owned"]["snapshots"]["small"]
        swap = self.host._swap_snapshot_pointer

        def overwrite_before_swap(snapshot, old):
            (source / "small" / "memory").chmod(0o644)
            (source / "small" / "memory").write_bytes(b"Xwned:memory")
            swap(snapshot, old)

        with patch.object(self.host, "_swap_snapshot_pointer", overwrite_before_swap):
            await self.activate("owned")
        self.assertEqual(
            fcd.hash_file(snapshot.path("memory")), snapshot.files["memory"][0]
        )
        vm = await self.create()
        self.assertEqual(self.effects.mapped[vm.id][:], b"owned:memory")


class StageInputNoFollowTest(GenerationsCase):
    """snapshot_stage reads a folder the builder's user filled: it takes only <root>/snapshots.refresh-<name>, never
    follows a link in it, and nothing it imports is readable by others until its hashes match."""

    def sentinel(self, data=b"root-only secret"):
        path = self.root / "sentinel"
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    def assert_nothing_imported(self, gen):
        destination = self.cfg.root / "snapshots.gen" / gen
        left = (
            [p for p in destination.rglob("*") if p.is_file()]
            if destination.exists()
            else []
        )
        self.assertEqual(left, [])

    async def assert_refused_request(self, gen, path):
        with self.assertRaises(fcd.ApiError) as error:
            await self.daemon.op_snapshot_stage(
                {"gen": gen, "path": str(path)}, fixtures.Present()
            )
        self.assertEqual(error.exception.code, "bad_request")
        self.assertNotIn(gen, self.host.staged)
        self.assertFalse((self.cfg.root / "snapshots.gen" / gen).exists())

    async def test_a_path_outside_the_staging_folder_is_refused(self):
        valid = self.source("valid")
        elsewhere = self.root / "elsewhere"
        shutil.copytree(valid, elsewhere)
        await self.assert_refused_request("outside", elsewhere)
        other_name = self.cfg.root / "other-name"
        shutil.copytree(valid, other_name)
        await self.assert_refused_request("named", other_name)
        await self.assert_refused_request(
            "dotdot", self.cfg.root / "snapshots.refresh-x" / ".." / valid.name
        )
        await self.assert_refused_request("nested", valid / "small")
        link = self.cfg.root / "snapshots.refresh-link"
        os.symlink(elsewhere, link)
        await self.assert_refused_request("link", link)
        valid.chmod(0o777)
        await self.assert_refused_request("writable", valid)
        valid.chmod(0o755)
        # The staging folder is fcd's root: one that others may write is not root's alone.
        self.cfg.root.chmod(0o775)
        await self.assert_refused_request("open-root", valid)
        self.cfg.root.chmod(0o755)
        # `cp -a` of a build folder's `.` gives the input that folder's owner and mode: that alone is no refusal.
        valid.chmod(0o750)
        await self.stage("valid", valid)
        self.assertEqual(
            self.host.staged_status()["valid"]["classes"]["small"]["state"], "ready"
        )

    async def test_a_linked_class_folder_or_file_is_refused_and_nothing_is_left(self):
        secret = self.sentinel()
        linked_class = self.source("linked-class")
        elsewhere = self.root / "elsewhere-small"
        shutil.move(linked_class / "small", elsewhere)
        os.symlink(elsewhere, linked_class / "small")
        await self.stage("linked-class", linked_class)
        self.assertEqual(
            self.host.staged_status()["linked-class"]["classes"]["small"],
            {"state": "refused", "error": "snapshot_dir_not_a_folder"},
        )
        self.assert_nothing_imported("linked-class")
        for filename, error in (
            ("memory", "memory_size_mismatch"),
            ("manifest.json", "manifest_unreadable"),
        ):
            gen = "linked-" + filename.replace(".", "-")
            source = self.source(gen)
            (source / "small" / filename).unlink()
            os.symlink(secret, source / "small" / filename)
            await self.stage(gen, source)
            self.assertEqual(
                self.host.staged_status()[gen]["classes"]["small"],
                {"state": "refused", "error": error},
            )
            self.assert_nothing_imported(gen)
        self.assertEqual(secret.read_bytes(), b"root-only secret")
        self.assertIs(self.host.snapshot_for("small"), self.original)

    async def test_a_file_swapped_for_a_link_after_it_was_read_is_never_copied(self):
        importing = self.host._import_generation
        for gen, swap, error in (
            ("swap-link", os.symlink, "snapshot_file_not_regular"),
            ("swap-hardlink", os.link, "snapshot_replaced"),
        ):
            source = self.source(gen)
            memory = source / "small" / "memory"
            # The worst case: the root file even holds the bytes the manifest's hash names.
            secret = self.root / (gen + "-secret")
            secret.write_bytes(memory.read_bytes())
            secret.chmod(0o600)

            def swapped(*args, memory=memory, secret=secret, swap=swap):
                memory.unlink()
                swap(secret, memory)
                return importing(*args)

            with patch.object(self.host, "_import_generation", swapped):
                await self.stage(gen, source)
            self.assertEqual(
                self.host.staged_status()[gen]["classes"]["small"],
                {"state": "refused", "error": error},
            )
            self.assert_nothing_imported(gen)
            self.assertNotIn(gen, self.generations()["generations"])

    async def test_imports_stay_root_only_until_their_hashes_match_and_refused_ones_are_deleted(
        self,
    ):
        entered, release = threading.Event(), threading.Event()
        real_hash = fcd.hash_file
        modes = {}

        def gated(path, stop=None):
            if not entered.is_set():
                directory = Path(path).parent
                modes.update(
                    {
                        p.name: stat.S_IMODE(p.stat().st_mode)
                        for p in directory.iterdir()
                    }
                )
                entered.set()
                release.wait()
            return real_hash(path, stop)

        bad = self.source("bad")
        (bad / "small" / "memory").write_bytes(b"Xad:memory")
        with patch.object(fcd, "hash_file", gated):
            try:
                await self.daemon.op_snapshot_stage(
                    {"gen": "bad", "path": str(bad)}, fixtures.Present()
                )
                await asyncio.wait_for(
                    asyncio.to_thread(entered.wait), fixtures.GENEROUS
                )
            finally:
                release.set()
                await self.host.staged["bad"]["task"]
        self.assertEqual(
            modes, dict.fromkeys(("manifest.json", *fcd.SNAPSHOT_FILES.values()), 0o600)
        )
        self.assertEqual(
            self.host.staged_status()["bad"]["classes"]["small"],
            {"state": "refused", "error": "memory_hash_mismatch"},
        )
        self.assertFalse((self.cfg.root / "snapshots.gen" / "bad" / "small").exists())
        self.assertNotIn("bad", self.generations()["generations"])
        await self.stage("good")
        directory = self.cfg.root / "snapshots.gen" / "good" / "small"
        self.assertEqual(
            {p.name: stat.S_IMODE(p.stat().st_mode) for p in directory.iterdir()},
            dict.fromkeys(("manifest.json", *fcd.SNAPSHOT_FILES.values()), 0o444),
        )
