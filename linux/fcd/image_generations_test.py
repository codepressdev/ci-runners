#!/usr/bin/env python3
"""Cold-boot image generations (image_stage, image_test_create, image_activate, image_rollback, image_reclaim)
with the real shard, spare, state-file and clone lifecycle; FICLONE is a copy and the VMM is faked."""

import asyncio
import errno
import json
import os
from pathlib import Path
import shutil
import threading
from unittest.mock import patch
import uuid

import fcd_test as fixtures


fcd = fixtures.fcd


class ImageEffects(fixtures.FakeHost):
    """The real SystemHost for images, clones and VM config; the VMM, guest and ip/ping commands are faked."""

    def __init__(self, real):
        super().__init__()
        self.real = real
        self.kernels, self.disk_bytes = {}, {}
        self.neighbours = None  # None: every guest answers ARP from its slot's MAC

    def __getattr__(self, name):
        return getattr(self.real, name)

    async def clone(self, vm):
        await self._step("clone", vm)
        await self.real.clone(vm)
        self.disks.add(vm.id)
        self.disk_bytes[vm.id] = vm.disk.read_bytes()

    async def start(self, vm):
        await self._step("start", vm)
        pid = next(self.pids)
        with patch.object(self.real, "_main_pid", return_value=pid):
            vm.pid = await self.real.start(vm)
        self.running[vm.id] = vm.pid
        self.kernels[vm.id] = json.loads(vm.config.read_text())["boot-source"]["kernel_image_path"]
        return vm.pid

    async def destroy(self, vm):
        await super().destroy(vm)
        shutil.rmtree(vm.dir, ignore_errors=True)
        self.real.image_release(vm)

    async def image_checks(self, vm):
        slot = vm.slot
        answer = self.neighbours or [{"dst": slot.guest_ip, "lladdr": slot.mac, "state": ["REACHABLE"]}]
        info = {"network": {"address": slot.guest_ip + "/30", "gateway": slot.gateway}, "boot_id": uuid.uuid4().hex}

        async def guest(vm, op, timeout, **fields):
            assert op == "info"
            return info

        which = lambda name, path=None: "/usr/bin/" + name if name == "ping" else None  # noqa: E731
        self.real.run.answers["neigh show"] = json.dumps(answer)
        with patch.object(self.real, "guest", guest), patch.object(fcd.shutil, "which", which):
            return await self.real.image_checks(vm)


class ImageCase(fixtures.RestoreHostCase):
    cfg_overrides = {"slots": 8, "image_shards": 2, "restore": False}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.copy_reflink()
        self.images = self.cfg.root / "images"
        self.image("current")
        self.host._make_shards()
        self.effects = ImageEffects(self.host)
        self.daemon = fcd.Fcd(self.cfg, self.effects, logger=lambda *a, **k: None)
        await self.daemon.start()
        self.addAsyncCleanup(self.daemon.shutdown)

    def image(self, name, initrd=True):
        directory = self.images / name
        directory.mkdir(parents=True)
        (directory / "rootfs.ext4").write_bytes(f"rootfs:{name}".encode())
        (directory / "vmlinux").write_bytes(f"kernel:{name}".encode())
        (directory / "manifest.json").write_text(json.dumps({"build": name}))
        if initrd:
            (directory / "initrd").write_bytes(f"initrd:{name}".encode())
        return directory

    async def call(self, op, **fields):
        handler = self.daemon.ops[op][0]
        return await handler(fields, fixtures.Present())

    async def staged(self, name):
        """images/<name> written, staged and passing one medium-lite test."""
        if not (self.images / name).exists():
            self.image(name)
        await self.call("image_stage", name=name)
        await self.call("image_test_create", name=name, **{"class": "medium-lite"})

    async def create(self, klass="medium-lite"):
        reply = await self.call("create", **{"class": klass})
        return self.daemon.vms[reply["vm"]]

    def booted_from(self, vm):
        return self.effects.disk_bytes[vm.id], Path(self.effects.kernels[vm.id]).parent.name

    def shard_dirs(self, name):
        return sorted(p.name for p in (self.images / name).iterdir() if p.name.startswith("shards"))


class ImageGenerationsTest(ImageCase):
    async def test_stage_test_activate_moves_new_cold_boots_and_a_running_vm_keeps_its_image(self):
        old = await self.create()
        self.assertEqual(self.booted_from(old), (b"rootfs:current", "current"))
        self.image("img-2")
        staged = await self.call("image_stage", name="img-2")
        self.assertEqual(staged["state"], "ready")
        self.assertEqual(staged["import"], {"files": 2, "reflinked": 2, "copied": 0, "copied_bytes": 0})
        probe = await self.call("image_test_create", name="img-2", **{"class": "medium-lite"})
        self.assertTrue(probe["ok"])
        self.assertTrue(probe["destroyed"])
        self.assertEqual(self.effects.disk_bytes[probe["vm"]], b"rootfs:img-2")
        self.assertNotIn(probe["vm"], self.daemon.vms)
        self.assertNotIn(probe["vm"], self.effects.running)
        self.assertTrue(probe["checks"]["arp"]["ok"] and probe["checks"]["identity"]["ok"])
        self.assertIn("ready", probe["phases_ms"])
        # Until activation a cold boot still uses the serving image.
        self.assertEqual(self.booted_from(await self.create()), (b"rootfs:current", "current"))

        self.assertEqual(await self.call("image_activate", name="img-2"), {"current": "img-2", "previous": "current"})
        new = await self.create()
        self.assertEqual(self.booted_from(new), (b"rootfs:img-2", "img-2"))
        self.assertEqual(Path(self.effects.kernels[new.id]), self.images / "img-2" / "vmlinux")
        # The VM running before activation is untouched: its own disk, the old kernel, still running.
        self.assertIn(old.id, self.effects.running)
        self.assertEqual(old.disk.read_bytes(), b"rootfs:current")
        self.assertEqual(Path(self.effects.kernels[old.id]), self.images / "current" / "vmlinux")
        self.assertEqual(self.effects.setups, 1)
        health = await self.call("health")
        self.assertEqual(health["image"]["current"], "img-2")
        self.assertEqual(health["image"]["previous"], "current")
        self.assertEqual(set(health["image"]["staged"]["img-2"]), {"state", "error", "import", "tests"})
        self.assertTrue(health["image"]["staged"]["img-2"]["tests"]["medium-lite"]["ok"])
        self.assertEqual(
            json.loads((self.cfg.root / fcd.IMAGE_STATE_FILE).read_text()), {"current": "img-2", "previous": "current"}
        )
        # Activating the current image again is a no-op that answers the same (a refresh that lost the reply).
        self.assertEqual(await self.call("image_activate", name="img-2"), {"current": "img-2", "previous": "current"})

    async def test_activation_replaces_the_spare_pool_with_clones_of_the_new_image(self):
        self.cfg.clone_pool = 2
        await self.host.refill()
        old_spares = list(self.host.spare)
        await self.staged("img-2")
        await self.call("image_activate", name="img-2")
        self.assertFalse(any(p.exists() for p in old_spares))
        await self.host.refill()
        self.assertEqual([p.read_bytes() for p in self.host.spare], [b"rootfs:img-2"] * 2)
        vm = await self.create()
        self.assertEqual(vm.disk_source, "spare")
        self.assertEqual(self.booted_from(vm), (b"rootfs:img-2", "img-2"))

    async def test_a_cross_device_image_or_a_failed_ficlone_is_refused_with_no_shards_and_nothing_copied(self):
        self.image("other-device")
        real_lstat = os.lstat

        def lstat(path, *a, **k):
            st = real_lstat(path, *a, **k)
            if str(path).endswith("other-device/rootfs.ext4"):
                fields = list(st[:10])
                fields[2] = st.st_dev + 1
                return os.stat_result(fields)
            return st

        with patch.object(fcd.os, "lstat", lstat), self.assertRaises(fcd.ApiError) as error:
            await self.call("image_stage", name="other-device")
        self.assertEqual((error.exception.code, error.exception.detail), ("image_refused", "image_cross_device:rootfs.ext4"))
        self.image("no-reflink")

        def refuse(src, dst, mode=0o600):
            raise OSError(errno.EOPNOTSUPP, "no reflink")

        with patch.object(fcd, "ficlone", refuse), self.assertRaises(fcd.ApiError) as error:
            await self.call("image_stage", name="no-reflink")
        self.assertEqual(error.exception.detail, "reflink_failed_same_device:" + errno.errorcode[errno.EOPNOTSUPP])
        staged = (await self.call("health"))["image"]["staged"]
        for name in ("other-device", "no-reflink"):
            self.assertEqual(staged[name]["state"], "refused")
            self.assertEqual(staged[name]["import"]["copied"], 0)
            self.assertEqual(staged[name]["import"]["reflinked"], 0)
            self.assertEqual(self.shard_dirs(name), [])
            with self.assertRaises(fcd.ApiError) as error:
                await self.call("image_activate", name=name)
            self.assertEqual(error.exception.code, "image_not_ready")
        self.assertEqual(self.host.image_name, "current")

    async def test_bad_names_links_and_missing_files_are_refused(self):
        (self.images / "linked").symlink_to(self.images / "current")
        self.image("no-manifest")
        (self.images / "no-manifest" / "manifest.json").unlink()
        for name, code in (
            ("..", "bad_request"),
            ("a/b", "bad_request"),
            ("current", "image_active"),
            ("missing", "image_refused"),
            ("linked", "image_refused"),
            ("no-manifest", "image_refused"),
        ):
            with self.subTest(name=name), self.assertRaises(fcd.ApiError) as error:
                await self.call("image_stage", name=name)
            self.assertEqual(error.exception.code, code)
        self.assertEqual(self.shard_dirs("current"), [self.host.shard_dir.name])
        self.image("no-initrd", initrd=False)
        await self.staged("no-initrd")
        await self.call("image_activate", name="no-initrd")
        vm = await self.create()
        self.assertNotIn("initrd_path", json.loads(vm.config.read_text())["boot-source"])

    async def test_a_test_vm_that_never_gets_agent_ready_is_destroyed_and_blocks_activation(self):
        self.image("img-2")
        await self.call("image_stage", name="img-2")
        with self.assertRaises(fcd.ApiError) as error:
            await self.call("image_activate", name="img-2")
        self.assertEqual(error.exception.code, "image_untested")
        self.cfg.ready_deadline = 0.05
        self.effects.fail_always["probe"] = fcd.HostError("not_ready:docker_ready=False")
        with self.assertRaises(fcd.ApiError) as error:
            await self.call("image_test_create", name="img-2", **{"class": "medium-lite"})
        self.assertEqual(error.exception.code, "image_test_failed")
        self.assertIn("ready_timeout", error.exception.detail)
        self.assertEqual(self.daemon.vms, {})
        self.assertEqual(self.effects.running, {})
        self.assertEqual(list((self.cfg.root / "vms").iterdir()), [])
        with self.assertRaises(fcd.ApiError) as error:
            await self.call("image_activate", name="img-2")
        self.assertEqual(error.exception.code, "image_untested")
        self.assertEqual(self.host.image_name, "current")
        # A failed ARP answer fails the test the same way, after the guest was ready.
        del self.effects.fail_always["probe"]
        self.cfg.ready_deadline = 5.0
        self.effects.neighbours = [{"dst": "192.0.2.1", "lladdr": "02:00:00:00:00:01", "state": ["REACHABLE"]}]
        with self.assertRaises(fcd.ApiError) as error:
            await self.call("image_test_create", name="img-2", **{"class": "medium-lite"})
        self.assertIn("did not answer ARP", error.exception.detail)
        self.assertEqual(self.daemon.vms, {})
        # Only a passing test makes it activatable.
        self.effects.neighbours = None
        await self.call("image_test_create", name="img-2", **{"class": "medium-lite"})
        await self.call("image_activate", name="img-2")
        self.assertEqual(self.host.image_name, "img-2")

    async def test_rollback_restores_the_previous_image_and_a_restart_comes_up_on_the_activated_one(self):
        await self.staged("img-2")
        await self.call("image_activate", name="img-2")
        self.assertEqual(await self.call("image_rollback"), {"current": "current", "previous": "img-2"})
        self.assertEqual(self.booted_from(await self.create()), (b"rootfs:current", "current"))
        await self.call("image_activate", name="img-2")  # tested once, still passing: no new test needed
        self.assertEqual(self.booted_from(await self.create()), (b"rootfs:img-2", "img-2"))

        restarted = fcd.SystemHost(self.cfg, self.runner, self.cgroups, self.root / "proc")
        self.addAsyncCleanup(restarted.close)
        restarted.uid, restarted.gid = os.getuid(), os.getgid()
        self.assertEqual((restarted.image_name, restarted.image_previous), ("img-2", "current"))
        self.assertEqual(restarted.image_dir, self.images / "img-2")
        restarted._make_shards()
        self.assertEqual(restarted.shards[0].read_bytes(), b"rootfs:img-2")
        self.assertEqual(restarted.image_status()["staged"], {})
        # The restarted daemon has no shards for the previous image: rollback makes them, by FICLONE only.
        self.assertEqual(await restarted.image_rollback(), {"current": "current", "previous": "img-2"})
        self.assertEqual(restarted.shards[0].read_bytes(), b"rootfs:current")
        self.assertEqual(restarted.image_status()["staged"]["current"]["import"]["copied"], 0)
        again = fcd.SystemHost(self.cfg, self.runner, self.cgroups, self.root / "proc")
        self.addAsyncCleanup(again.close)
        self.assertEqual((again.image_name, again.image_previous), ("current", "img-2"))

    async def test_a_saved_choice_whose_image_is_gone_is_ignored_and_fcd_image_is_used(self):
        (self.cfg.root / fcd.IMAGE_STATE_FILE).write_text('{"current": "gone", "previous": "current"}')
        host = fcd.SystemHost(self.cfg, self.runner, self.cgroups, self.root / "proc")
        self.addAsyncCleanup(host.close)
        self.assertEqual((host.image_name, host.image_previous, host.image_dir), ("current", None, self.images / "current"))
        self.assertIn(("image_state_ignored", {"reason": "image_missing", "current": "gone"}), self.logs)

    async def test_reclaim_keeps_current_previous_and_in_use_shards_and_touches_nothing_else(self):
        # Siblings of images/ on the store (the image builder's scratch, its builds) and the images' own files.
        builder = self.cfg.root / "image-builder" / "work"
        builder.mkdir(parents=True)
        (builder / "rootfs.ext4").write_text("building")
        (self.cfg.root / "image-builds" / "b1").mkdir(parents=True)
        (self.cfg.root / "image-builds" / "b1" / "shards").mkdir()
        await self.staged("img-2")
        await self.call("image_activate", name="img-2")
        held = await self.create()  # cloned from img-2
        for name in ("img-3", "img-4", "unused"):
            await self.staged(name)
        await self.call("image_activate", name="img-3")
        await self.call("image_activate", name="img-4")  # current img-4, previous img-3; img-2 is held by a VM
        result = await self.call("image_reclaim", keep=0)
        self.assertEqual(result["reclaimed"], ["unused"])
        self.assertEqual(sorted(result["retained"]), ["current", "img-2", "img-3", "img-4"])
        self.assertEqual(self.shard_dirs("unused"), [])
        for name in ("current", "img-2", "img-3", "img-4"):
            self.assertEqual(len(self.shard_dirs(name)), 1, name)
        await self.call("destroy", vm=held.id)
        result = await self.call("image_reclaim", keep=0)
        self.assertEqual(result["reclaimed"], ["img-2"])
        self.assertEqual(self.shard_dirs("img-2"), [])
        self.assertEqual(len(self.shard_dirs("current")), 1, "images/<FCD_IMAGE> is always kept")
        self.assertEqual(self.booted_from(await self.create()), (b"rootfs:img-4", "img-4"))
        await self.call("image_rollback")
        self.assertEqual(self.booted_from(await self.create()), (b"rootfs:img-3", "img-3"))
        # An image's own folder and files are the refresh's: reclaim and the startup sweep remove only shards.
        self.runner.answers.update({"list-units": "[]", "link": "[]", "-S": 1})
        await self.host.sweep()
        for name in ("current", "img-2", "img-3", "img-4", "unused"):
            self.assertEqual(
                sorted(p.name for p in (self.images / name).iterdir()),
                ["initrd", "manifest.json", "rootfs.ext4", "vmlinux"],
                name,
            )
        self.assertEqual((builder / "rootfs.ext4").read_text(), "building")
        self.assertTrue((self.cfg.root / "image-builds" / "b1" / "shards").is_dir())

    def blocking_ficlone(self):
        """A FICLONE that waits in its pool thread until released: (entered, release, ficlone)."""
        entered, release = threading.Event(), threading.Event()

        def ficlone(src, dst, mode=0o600):
            entered.set()
            assert release.wait(fixtures.GENEROUS)
            shutil.copyfile(src, dst)

        return entered, release, ficlone

    async def test_a_stage_whose_requester_goes_away_leaves_no_shards_behind(self):
        self.image("img-x")
        entered, release, ficlone = self.blocking_ficlone()
        orphaned, real = asyncio.Event(), self.host._image_orphaned

        def watched(work):
            real(work)
            orphaned.set()

        with patch.object(fcd, "ficlone", ficlone), patch.object(self.host, "_image_orphaned", watched):
            stage = asyncio.ensure_future(self.call("image_stage", name="img-x"))
            await asyncio.to_thread(entered.wait, fixtures.GENEROUS)
            stage.cancel()  # the requester's socket closed: the clone thread keeps going
            with self.assertRaises(asyncio.CancelledError):
                await stage
            self.assertEqual(self.host.image_sets["img-x"]["state"], "refused")
            release.set()
            await asyncio.wait_for(orphaned.wait(), fixtures.GENEROUS)
        self.assertEqual(self.shard_dirs("img-x"), [])
        self.assertEqual((await self.call("image_reclaim", keep=1))["reclaimed"], ["img-x"])

    async def test_a_stage_cancelled_just_as_its_clones_finish_leaves_no_shards_behind(self):
        self.image("img-x")
        loop = asyncio.get_running_loop()
        real = loop.run_in_executor

        def run_in_executor(pool, fn, *args):
            work = real(pool, fn, *args)
            if args and args[0] == self.host._image_shards:
                # Runs before the stage's own wake-up: the clones are done when the requester goes away.
                work.add_done_callback(lambda _: stage.cancel())
            return work

        with patch.object(loop, "run_in_executor", run_in_executor):
            stage = asyncio.ensure_future(self.call("image_stage", name="img-x"))
            with self.assertRaises(asyncio.CancelledError):
                await stage
        for _ in range(3):
            await asyncio.sleep(0)  # the done callback runs on the next loop turns
        self.assertEqual(self.host.image_sets["img-x"]["state"], "refused")
        self.assertEqual(self.shard_dirs("img-x"), [])

    async def test_a_spare_cloned_from_the_old_image_during_activation_never_joins_the_new_pool(self):
        await self.staged("img-2")
        entered, release, ficlone = self.blocking_ficlone()
        with patch.object(fcd, "ficlone", ficlone):
            making = asyncio.ensure_future(asyncio.to_thread(self.host._make_spare))
            await asyncio.to_thread(entered.wait, fixtures.GENEROUS)
            await self.call("image_activate", name="img-2")
            release.set()
            await making
        self.assertEqual(list(self.host.spare), [])
        spare_dir = getattr(self.host, "spare_dir", self.cfg.root / "spare")
        self.assertEqual(list(spare_dir.iterdir()), [])
        self.assertEqual(self.booted_from(await self.create()), (b"rootfs:img-2", "img-2"))

    async def test_a_vm_cloned_before_activation_boots_the_kernel_of_the_image_its_disk_came_from(self):
        await self.staged("img-2")
        gate = self.effects.gates["start"] = asyncio.Event()
        started = self.effects.entered.get("start", 0)
        creating = asyncio.ensure_future(self.create())
        await self.effects.reached("start", started + 1)  # its disk is cloned; the VMM has not started yet
        await self.call("image_activate", name="img-2")
        gate.set()
        vm = await creating
        self.assertEqual(self.booted_from(vm), (b"rootfs:current", "current"))

    async def test_a_warm_cold_boot_of_the_replaced_image_is_destroyed_on_activation(self):
        vm = await self.create()
        vm.warm = True
        self.daemon.warm["medium-lite"].append(vm)
        await self.staged("img-2")
        await self.call("image_activate", name="img-2")
        self.assertNotIn(vm, self.daemon.warm["medium-lite"])
        self.assertIsNotNone(vm.destroy_task)
        await vm.destroy_task
        self.assertNotIn(vm.id, self.effects.running)

    async def test_the_real_destroy_releases_the_vms_image(self):
        vm = self.vm("medium-lite", index=7)
        vm.dir.mkdir()
        vm.image_ref = "current"
        self.host.image_refs["current"] += 1
        await self.host.destroy(vm)
        self.assertIsNone(vm.image_ref)
        self.assertEqual(self.host.image_refs["current"], 0)

    async def test_socket_takes_exactly_the_documented_image_fields(self):
        self.assertEqual(
            {op: fields for op, (_, fields) in self.daemon.ops.items() if op.startswith("image_")},
            {
                "image_stage": {"name"},
                "image_test_create": {"name", "class"},
                "image_activate": {"name"},
                "image_rollback": set(),
                "image_reclaim": {"keep"},
            },
        )
        with self.assertRaises(fcd.ApiError) as error:
            await self.call("image_reclaim", keep=-1)
        self.assertEqual(error.exception.code, "bad_request")
        with self.assertRaises(fcd.ApiError) as error:
            await self.call("image_rollback")
        self.assertEqual(error.exception.code, "image_missing")
        with self.assertRaises(fcd.ApiError) as error:
            await self.call("image_test_create", name="never-staged", **{"class": "fast"})
        self.assertEqual(error.exception.code, "image_missing")


if __name__ == "__main__":
    import unittest

    unittest.main()
