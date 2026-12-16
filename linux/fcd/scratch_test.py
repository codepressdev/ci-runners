#!/usr/bin/env python3
"""RAM scratch (FCD_SCRATCH) tests: the Fcd's grants and denials against a model of the host, the real SystemHost's
files, mount, sweep and guest call against temporary directories, and that none of it exists with scratch off.

No KVM, root, tmpfs mount or sleeps: the tmpfs is a temporary directory and every wait is on an event."""

import asyncio
import dataclasses
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import threading
import unittest
from unittest.mock import patch


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


base = load("fcd_test")
fcd = base.fcd
GIB = 1024**3
GENEROUS = base.GENEROUS


# ----------------------------------------------------------------------------- configuration


class ConfigTest(unittest.TestCase):
    def test_scratch_is_off_by_default_and_the_flag_is_the_whole_rollback(self):
        self.assertFalse(fcd.Config().scratch)
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(fcd.Config.from_env().scratch)
        for value, expected in (("1", True), ("true", True), ("0", False), ("", False), ("off", False)):
            with patch.dict(os.environ, {"FCD_SCRATCH": value}, clear=True):
                self.assertIs(fcd.Config.from_env().scratch, expected, value)

    def test_sizes_are_per_class_and_whole_blocks(self):
        cfg = fcd.Config()
        self.assertEqual(
            [cfg.scratch_bytes(k) for k in ("small", "medium", "large")], [6 * GIB, 12 * GIB, 24 * GIB]
        )
        env = {"FCD_SCRATCH_SMALL_GIB": "1.5", "FCD_SCRATCH_MEDIUM_GIB": "0", "FCD_SCRATCH_LARGE_GIB": "100"}
        with patch.dict(os.environ, env, clear=True):
            cfg = fcd.Config.from_env()
        self.assertEqual(cfg.scratch_bytes("small"), int(1.5 * GIB))
        self.assertEqual(cfg.scratch_bytes("medium"), 0)  # 0 turns the class off
        self.assertEqual(cfg.scratch_bytes("large"), 100 * GIB)
        self.assertEqual(fcd.Config(scratch_small_gib=0.0000001).scratch_bytes("small") % 4096, 0)

    def test_what_a_new_vm_is_expected_to_fill_is_per_class_and_configurable(self):
        cfg = fcd.Config()
        self.assertEqual(
            {k: cfg.scratch_expected_bytes(k) for k in fcd.CLASSES},
            # medium-lite and fast: small's; medium-4c: medium's (the same 16 GiB guest)
            {"small": 3 * GIB, "medium": 5 * GIB, "large": 8 * GIB, "medium-lite": 3 * GIB, "fast": 3 * GIB,
             "medium-4c": 5 * GIB},
        )
        with patch.dict(os.environ, {"FCD_SCRATCH_EXPECT_MEDIUM_GIB": "7.5"}, clear=True):
            self.assertEqual(fcd.Config.from_env().scratch_expected_bytes("medium"), int(7.5 * GIB))

    def test_the_tmpfs_floor_is_16_gib_unless_set(self):
        self.assertEqual(fcd.Config().scratch_tmpfs_floor_gib, 16)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(fcd.Config.from_env().scratch_tmpfs_floor_gib, 16)
        with patch.dict(os.environ, {"FCD_SCRATCH_TMPFS_FLOOR_GIB": "2.5"}, clear=True):
            self.assertEqual(fcd.Config.from_env().scratch_tmpfs_floor_gib, 2.5)
        with patch.dict(os.environ, {"FCD_SCRATCH_TMPFS_FLOOR_GIB": "0"}, clear=True):
            self.assertEqual(fcd.Config.from_env().scratch_tmpfs_floor_gib, 0)  # no margin: the ledger alone

    def test_a_bad_setting_is_an_error_at_start(self):
        for env in (
            {"FCD_SCRATCH_SMALL_GIB": "-1"},
            {"FCD_SCRATCH_TMPFS_FLOOR_GIB": "-1"},
            {"FCD_SCRATCH_TOTAL_GIB": "-5"},
            {"FCD_SCRATCH_PSI_MAX": "0"},
            {"FCD_SCRATCH": "1", "FCD_SCRATCH_DIR": "relative/dir"},
            {"FCD_SCRATCH": "1", "FCD_SCRATCH_DIR": "/run"},  # a directory the sweep must never own
            {"FCD_SCRATCH": "1", "FCD_SCRATCH_SWEEP_S": "0"},
            {"FCD_SCRATCH": "1", "FCD_SCRATCH_TOTAL_GIB": "0"},  # tmpfs reads size=0 as no limit at all
        ):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    fcd.Config.from_env()
        # The directory is judged by where it points, not by how it is spelled, and with the flag off as much as on:
        # the startup sweep reads it then too, and `mount` would put a tmpfs over it with the flag on.
        tmp = base.tmpdir(self)
        (tmp / "to-run").symlink_to("/run")
        for directory in (
            "/", "//", "/run", "//run", "/run/", "/run/.", "/run/x/..", "/tmp", "//tmp", "/var", "relative/dir",
            "/etc", "/dev/shm", "/dev/shm/", "/run/lock", "/run/user", str(tmp / "to-run"), str(tmp / "to-run") + "/",
        ):
            for flag in ("0", "1"):
                with self.subTest(directory=directory, flag=flag):
                    env = {"FCD_SCRATCH": flag, "FCD_SCRATCH_DIR": directory}
                    with patch.dict(os.environ, env, clear=True):
                        with self.assertRaisesRegex(ValueError, "dedicated absolute directory"):
                            fcd.Config.from_env()
        for directory in ("/run/fcd-scratch", "/run/fcd-scratch/", "//run/fcd-scratch", "/var/lib/fcd-scratch"):
            with self.subTest(directory), patch.dict(os.environ, {"FCD_SCRATCH_DIR": directory}, clear=True):
                fcd.Config.from_env()
        with patch.dict(os.environ, {"FCD_SCRATCH": "1", "FCD_SCRATCH_TOTAL_GIB": "0", "FCD_SCRATCH_MOUNT": "0"}, clear=True):
            fcd.Config.from_env()  # an operator's own mount has the size the operator gave it


class ManifestTest(unittest.TestCase):
    """What a class snapshot says about the scratch drive baked into its vmstate."""

    def read(self, baked=None, declared="absent", klass="small"):
        root = base.tmpdir(self)
        extra = {}
        if declared != "absent":
            extra["scratch"] = declared
        directory = base.write_snapshot(root, klass, **extra)
        manifest = json.loads((directory / "manifest.json").read_text())
        manifest["paths_baked_into_vmstate"].update(baked or {})
        (directory / "manifest.json").write_text(json.dumps(manifest))
        return fcd.read_snapshot(directory, klass, "v1.17.0")

    def test_a_snapshot_built_without_a_scratch_drive_has_none(self):
        self.assertEqual(self.read().scratch_bytes, 0)

    def test_a_declared_drive_is_read(self):
        snapshot = self.read({"scratch_drive_path_on_host": "scratch.img"}, {"kind": "blk", "bytes": 6 * GIB})
        self.assertEqual(snapshot.scratch_bytes, 6 * GIB)

    def test_a_declaration_fcd_cannot_honour_refuses_the_class_so_it_cold_boots(self):
        good = {"scratch_drive_path_on_host": "scratch.img"}
        for name, baked, declared in (
            ("no path in vmstate", {}, {"kind": "blk", "bytes": 6 * GIB}),
            ("another path", {"scratch_drive_path_on_host": "other.img"}, {"kind": "blk", "bytes": 6 * GIB}),
            ("path only", good, "absent"),
            ("pmem", good, {"kind": "pmem", "bytes": 6 * GIB}),
            ("too small", good, {"kind": "blk", "bytes": 4096}),
            ("not whole blocks", good, {"kind": "blk", "bytes": 6 * GIB + 1}),
            ("not a number", good, {"kind": "blk", "bytes": "6G"}),
            ("not an object", good, "blk"),
        ):
            with self.subTest(name), self.assertRaisesRegex(fcd.SnapshotRefused, "scratch_drive_unsupported"):
                self.read(baked, declared)


# ------------------------------------------------------------- the daemon, against a model of the host


class ScratchHost(base.FakeHost):
    """FakeHost that also models RAM scratch: the tmpfs files (vm id -> bytes the guest has written there), the
    host's memory readings, and what a guest agent answers when it is told about scratch."""

    def __init__(self):
        super().__init__()
        self.normal()
        self.files, self.told = {}, []
        self.agent = "on"  # "on", or the reason the fake agent cannot mount the drive
        self.refuse = None  # a code the fake agent refuses the op with
        self.pool = None  # a tmpfs of this many bytes whose free space follows `files`; else `free` is set by hand

    def normal(self):
        self.mounted, self.readable = True, True
        self.available, self.pressure, self.free = 300 * GIB, 0.0, 64 * GIB

    async def clone(self, vm):
        await super().clone(vm)
        size = vm.snapshot.scratch_bytes if vm.snapshot is not None else vm.scratch_want
        if size:  # what SystemHost makes: a cold boot's drive, or the one a restore's snapshot has
            if vm.id in self.files:  # O_EXCL: a file the earlier attempt's destroy left is an error, not a reuse
                raise fcd.HostError("scratch_file_exists")
            vm.scratch_tmpfs, vm.scratch_size = True, size
            self.files[vm.id] = 0

    async def probe(self, vm, timeout):
        result = await super().probe(vm, timeout)
        if not vm.scratch_done:
            vm.scratch_done = True
            size = vm.scratch_size if vm.scratch_want else 0
            self.told.append((vm.id, size))
            if size and self.refuse:
                vm.scratch_want, vm.scratch_state = 0, "off:guest_refused:" + self.refuse
            elif size and self.agent == "on":
                vm.scratch_state = "on"
            elif size:
                vm.scratch_want, vm.scratch_state = 0, "off:" + self.agent
        return result

    async def destroy(self, vm):
        await super().destroy(vm)
        if vm.scratch_tmpfs:  # the real destroy removes what the VM had attached, and only that
            self.files.pop(vm.id, None)
        vm.scratch_released = True  # the real destroy releases a VM once its VMM is gone, with or without a file
        await self._step("rmtree", vm)  # the slow part comes after the file is gone, as in SystemHost.destroy

    def scratch_usable(self):
        return self.mounted

    def scratch_used(self, vm):
        return self.files.get(vm.id, 0)

    def scratch_free(self):
        if not self.readable:
            raise fcd.HostError("scratch_unreadable")
        return self.free if self.pool is None else self.pool - sum(self.files.values())

    def mem_available(self):
        if not self.readable:
            raise fcd.HostError("meminfo_unreadable")
        return self.available

    def memory_pressure(self):
        if not self.readable:
            raise fcd.HostError("pressure_unreadable")
        return self.pressure

    def scratch_status(self):
        return {
            "ready": self.mounted,
            "error": None,
            "dir": "/run/fcd-scratch",
            "caps_bytes": {"small": 6 * GIB, "medium": 12 * GIB, "large": 24 * GIB},
            "owned": len(self.files),
            "total_bytes": 64 * GIB if self.pool is None else self.pool,
            "free_bytes": self.scratch_free(),
        }


class ScratchCase(base.DaemonCase):
    cfg_overrides = {"scratch": True}

    async def asyncSetUp(self):
        self.root = base.tmpdir(self)
        self.cfg = base.config(self.root, **self.cfg_overrides)
        self.host = ScratchHost()
        self.logs = []
        self.fcd = fcd.Fcd(self.cfg, self.host, logger=lambda event, **f: self.logs.append((event, f)))
        await self.fcd.start()
        await self.fcd.bind()
        self.addAsyncCleanup(self.fcd.shutdown)

    async def metrics(self, client=None):
        return await (client or await self.client()).call(op="metrics")

    def ledger(self):
        """(committed, capacity, unwritten) of the tmpfs: charged, drives in full, charged and not written yet."""
        return tuple(self.fcd._scratch_ledger())

    async def vm_of(self, created):
        return self.fcd.vms[created["vm"]]


class GrantTest(ScratchCase):
    async def test_a_granted_vm_has_a_scratch_drive_and_its_guest_is_told_the_size(self):
        client = await self.client()
        created = await self.create(client)
        self.assertTrue(created["ok"])
        self.assertNotIn("scratch", created)  # a create is answered exactly as it was
        vm = await self.vm_of(created)
        self.assertEqual((vm.scratch_state, vm.scratch_size, vm.scratch_want), ("on", 6 * GIB, 6 * GIB))
        self.assertEqual(self.host.told, [(vm.id, 6 * GIB)])
        report = await self.metrics(client)
        self.assertEqual(
            report["vms"][0]["scratch"], {"state": "on", "cap_bytes": 6 * GIB, "used_bytes": 0}
        )
        self.host.files[vm.id] = 2 * GIB  # what the guest has written since
        report = await self.metrics(client)
        self.assertEqual(report["vms"][0]["scratch"]["used_bytes"], 2 * GIB)
        scratch = report["scratch"]
        self.assertEqual((scratch["used_bytes"], scratch["vms"]), (2 * GIB, 1))
        self.assertEqual(scratch["counters"], {"on": 1, "off": {}})
        self.assertEqual(scratch["caps_bytes"], {"small": 6 * GIB, "medium": 12 * GIB, "large": 24 * GIB})
        health = await client.call(op="health")
        self.assertEqual(health["scratch"]["used_bytes"], 2 * GIB)

    async def test_destroy_gives_the_memory_back(self):
        client = await self.client()
        created = await self.create(client)
        self.host.files[created["vm"]] = GIB
        await client.call(op="destroy", vm=created["vm"])
        self.assertEqual(self.host.files, {})
        self.assert_pool_clean()
        self.assertEqual((await self.metrics(client))["scratch"]["used_bytes"], 0)

    async def test_a_vmm_that_dies_mid_job_loses_its_scratch_with_it(self):
        client = await self.client()
        created = await self.create(client)
        vm = created["vm"]
        await client.call(op="assign", vm=vm, jit_config="JIT")
        self.host.files[vm] = 3 * GIB
        self.host.kill(vm)  # SIGKILL of the VMM: the pidfd fires
        await self.settled(vm)
        self.assertEqual(self.host.files, {})
        self.assert_pool_clean()

    async def test_a_guest_that_cannot_mount_runs_on_its_image_disk_and_reserves_nothing(self):
        self.host.agent = "mount_failed"
        created = await self.create()
        self.assertTrue(created["ok"])  # scratch is an optimisation: the VM is created all the same
        vm = await self.vm_of(created)
        self.assertEqual((vm.scratch_state, vm.scratch_want), ("off:mount_failed", 0))
        self.assertEqual(self.fcd._scratch_owed(), 0)
        self.assertEqual(self.fcd.counters["scratch"], {"on": 0, "off": {"mount_failed": 1}})

    async def test_an_agent_that_refuses_the_op_is_not_an_error_either(self):
        self.host.refuse = "unknown_request_fields"
        created = await self.create()
        vm = await self.vm_of(created)
        self.assertEqual((created["ok"], vm.scratch_state), (True, "off:guest_refused:unknown_request_fields"))

    async def test_the_scheduler_can_decline_scratch_for_one_create(self):
        client = await self.client()
        declined = await client.call(op="create", scratch=False, **{"class": "small"})
        vm = await self.vm_of(declined)
        self.assertEqual((declined["ok"], vm.scratch_state, vm.scratch_size), (True, "off:declined_by_scheduler", 0))
        self.assertEqual(self.host.told, [(vm.id, 0)])  # and the job's log says why
        granted = await client.call(op="create", scratch=True, **{"class": "small"})
        self.assertEqual((await self.vm_of(granted)).scratch_state, "on")
        bad = await client.call(op="create", scratch="no", **{"class": "small"})
        self.assertEqual(bad["error"], "bad_request")



class WarmScratchTest(ScratchCase):
    cfg_overrides = {"scratch": True, "warm_headroom": 0}

    async def test_the_warm_pool_builds_with_scratch_like_any_other_create(self):
        vm = await self.fcd._provision("small", warm=True)
        self.assertEqual(vm.scratch_state, "on")


class SizesTest(ScratchCase):
    cfg_overrides = {
        "scratch": True,
        "scratch_small_gib": 1,
        "scratch_medium_gib": 2.5,
        "scratch_large_gib": 0,
    }

    async def test_each_class_has_its_own_size_and_zero_turns_a_class_off(self):
        client = await self.client()
        small = await self.create(client)
        medium = await client.call(op="create", **{"class": "medium"})
        large = await client.call(op="create", **{"class": "large"})
        self.assertEqual((await self.vm_of(small)).scratch_size, GIB)
        self.assertEqual((await self.vm_of(medium)).scratch_size, int(2.5 * GIB))
        vm = await self.vm_of(large)
        self.assertEqual((vm.scratch_size, vm.scratch_state), (0, "off:class_disabled"))


class BudgetTest(ScratchCase):
    """The host's memory is one budget: scratch is granted only from what is left above the floor."""

    async def test_a_vm_the_host_cannot_spare_scratch_for_starts_without_it_and_the_guest_is_told_why(self):
        client = await self.client()
        # a small VM expects to fill 3 GiB; the floor is 48
        cases = {
            "available_memory": lambda h: setattr(h, "available", 50 * GIB),
            "memory_pressure": lambda h: setattr(h, "pressure", 25.0),
            "scratch_full": lambda h: setattr(h, "free", 2 * GIB),
            "unavailable": lambda h: setattr(h, "mounted", False),
            "unknown_metrics": lambda h: setattr(h, "readable", False),
        }
        for reason, arrange in cases.items():
            with self.subTest(reason):
                self.host.normal()
                arrange(self.host)
                created = await self.create(client)
                self.assertTrue(created["ok"], created)  # the job still gets its VM
                vm = await self.vm_of(created)
                self.assertEqual((vm.scratch_state, vm.scratch_size, vm.scratch_want), ("off:" + reason, 0, 0))
                self.assertNotIn(vm.id, self.host.files)
                self.assertEqual(self.host.told[-1], (vm.id, 0))
                await client.call(op="destroy", vm=vm.id)
        self.assertEqual(
            self.fcd.counters["scratch"]["off"],
            {"available_memory": 1, "memory_pressure": 1, "scratch_full": 1, "unavailable": 1, "unknown_metrics": 1},
        )
        self.host.normal()
        self.assertEqual((await self.vm_of(await self.create(client))).scratch_state, "on")

    async def test_the_floor_is_a_setting_and_the_boundary_is_inclusive(self):
        self.host.available = (48 + 3) * GIB  # exactly the floor and what a small VM is expected to fill
        self.assertEqual((await self.vm_of(await self.create())).scratch_state, "on")
        self.host.available = (48 + 3) * GIB - 1
        self.assertEqual((await self.vm_of(await self.create())).scratch_state, "off:available_memory")

    async def test_what_the_granted_vms_have_yet_to_fill_is_reserved_once(self):
        client = await self.client()
        self.host.available = 56 * GIB  # 8 above the floor: room for two small VMs' 3 GiB, not three
        first = await self.vm_of(await self.create(client))
        second = await self.vm_of(await self.create(client))
        self.assertEqual((first.scratch_state, second.scratch_state), ("on", "on"))
        self.assertEqual(self.fcd._scratch_owed(), 6 * GIB)
        third = await self.vm_of(await self.create(client))
        self.assertEqual(third.scratch_state, "off:available_memory")  # 56 - 48 - 6 - 3 < 0
        # The first VM fills its 3 GiB. The host's own reading falls by what it wrote, and what it still owes by the
        # same: its bytes count once, as MemAvailable, and no longer as owed.
        self.host.files[first.id] = 3 * GIB
        self.assertEqual(self.fcd._scratch_owed(), 3 * GIB)
        self.host.available = 53 * GIB
        self.assertEqual((await self.vm_of(await self.create(client))).scratch_state, "off:available_memory")
        self.host.available = 54 * GIB  # 54 - 48 - 3 (the second's) - 3 (this one's) = 0
        await client.call(op="destroy", vm=third.id)
        self.assertEqual((await self.vm_of(await self.create(client))).scratch_state, "on")

    async def test_a_vm_past_its_expected_use_owes_nothing_and_a_dead_one_nothing_at_all(self):
        client = await self.client()
        vm = await self.vm_of(await self.create(client))
        self.host.files[vm.id] = 5 * GIB  # more than the 3 GiB expected
        self.assertEqual(self.fcd._scratch_owed(), 0)
        self.host.files[vm.id] = 0
        self.assertEqual(self.fcd._scratch_owed(), 3 * GIB)
        await client.call(op="destroy", vm=vm.id)
        self.assertEqual(self.fcd._scratch_owed(), 0)

    async def test_a_vm_booting_reserves_its_boot_allowance_like_the_admission_it_mirrors(self):
        gate = asyncio.Event()
        self.host.gates["clone"] = gate
        client = await self.client()
        client.send(op="create", **{"class": "small"})
        await self.host.reached("clone", 1)
        # the first VM is still creating: it is owed 3 GiB and holds a 1 GiB boot allowance
        self.host.available = (48 + 3 + 1 + 3) * GIB - 1
        late = await self.client()
        late.send(op="create", **{"class": "small"})
        await self.host.reached("clone", 2)
        gate.set()
        replies = [await client.reply(), await late.reply()]
        states = sorted(self.fcd.vms[r["vm"]].scratch_state for r in replies)
        self.assertEqual(states, ["off:available_memory", "on"])


class LedgerTest(ScratchCase):
    """The tmpfs is charged what each granted VM is expected to write, not the drive: a drive's capacity is
    baked into the snapshot (medium 12 GiB) and a job fills about a tenth of it."""

    cfg_overrides = {"scratch": True, "slots": 32, "warm_headroom": 0, "scratch_tmpfs_floor_gib": 0}  # the floor has its own test

    async def grant(self, client, klass="small"):
        return await self.vm_of(await client.call(op="create", **{"class": klass}))

    async def test_a_tmpfs_holds_the_expected_use_of_each_vm_not_its_drive(self):
        client = await self.client()
        self.host.free = 12 * GIB  # a small VM's drive is 6 GiB, its expected use 3: four fit, not two
        granted = [await self.grant(client) for _ in range(4)]
        self.assertEqual([v.scratch_state for v in granted], ["on"] * 4)  # 12 - 0 - 3, 12 - 3 - 3, ... 12 - 9 - 3 = 0
        self.assertEqual(self.ledger(), (12 * GIB, 24 * GIB, 12 * GIB))  # the drives promise twice the tmpfs
        fifth = await self.grant(client)
        self.assertEqual(fifth.scratch_state, "off:scratch_full")  # 12 - 12 - 3 < 0
        await client.call(op="destroy", vm=fifth.id)  # it is a VM like any other, on its image disk; free its slot
        # What a guest has written has left the tmpfs's free space, so it no longer counts twice.
        self.host.files[granted[0].id] = 3 * GIB
        self.host.free = 9 * GIB
        self.assertEqual(self.ledger(), (12 * GIB, 24 * GIB, 9 * GIB))
        sixth = await self.grant(client)
        self.assertEqual(sixth.scratch_state, "off:scratch_full")  # 9 - 9 - 3 < 0
        await client.call(op="destroy", vm=sixth.id)
        # A guest that goes past its expectation is charged what it holds: it adds to what is committed, and nothing
        # more to what is unwritten, so its bytes are in the tmpfs's free space once and not twice.
        self.host.files[granted[0].id] = 5 * GIB
        self.host.free = 7 * GIB
        self.assertEqual(self.ledger(), (14 * GIB, 24 * GIB, 9 * GIB))
        # Its file goes with the VM, and the room it held can be granted again.
        await client.call(op="destroy", vm=granted[0].id)
        self.host.free = 12 * GIB
        self.assertEqual(self.ledger(), (9 * GIB, 18 * GIB, 9 * GIB))
        self.assertEqual((await self.grant(client)).scratch_state, "on")  # 12 - 9 - 3 = 0
        report = (await self.metrics(client))["scratch"]
        self.assertEqual((report["committed_bytes"], report["capacity_bytes"]), (12 * GIB, 24 * GIB))

    async def test_twenty_five_medium_vms_and_a_twenty_sixth_fit_a_192_gib_pool(self):
        """A recorded burst: 20 busy VMs and 5 idle warm standbys held 300 GiB of drives in a 192 GiB pool,
        which refused the next VM; the jobs had written 1.3 GB each."""
        self.cfg.scratch_tmpfs_floor_gib = 16  # the default, which the other ledger tests turn off
        self.host.pool = 192 * GIB
        client = await self.client()
        busy = [await self.grant(client, "medium") for _ in range(20)]
        standbys = [await self.fcd._provision("medium", warm=True) for _ in range(5)]
        for vm in busy:
            self.host.files[vm.id] = 1_300_000_000
        self.assertEqual({v.scratch_state for v in [*busy, *standbys]}, {"on"})
        report = (await self.metrics(client))["scratch"]
        self.assertEqual(report["capacity_bytes"], 25 * 12 * GIB)  # 300 GiB of drives on a 192 GiB tmpfs
        self.assertEqual(report["committed_bytes"], 25 * 5 * GIB)  # of which the jobs are expected to write 125
        self.assertLess(report["committed_bytes"], report["total_bytes"])
        self.assertGreater(report["capacity_bytes"], report["total_bytes"])
        # Memory is what is left to refuse on, exactly as it was: the same state, a MemAvailable one byte short of
        # the floor with everyone's owed use and this VM's expected use, and then a PSI at the limit.
        self.assertGreaterEqual(report["free_bytes"] - self.fcd._scratch_ledger().unwritten - 5 * GIB, 16 * GIB)  # the floor's margin holds
        owed = self.fcd._scratch_owed()
        self.host.available = (48 + 5) * GIB + owed - 1
        short = await self.grant(client, "medium")
        self.assertEqual(short.scratch_state, "off:available_memory")
        await client.call(op="destroy", vm=short.id)
        self.host.available, self.host.pressure = 300 * GIB, 20.0
        pressed = await self.grant(client, "medium")
        self.assertEqual(pressed.scratch_state, "off:memory_pressure")
        await client.call(op="destroy", vm=pressed.id)
        self.host.pressure, self.host.available = 0.0, (48 + 5) * GIB + owed
        twenty_sixth = await self.grant(client, "medium")
        self.assertEqual((twenty_sixth.scratch_state, twenty_sixth.scratch_size), ("on", 12 * GIB))

    def test_a_vm_is_charged_what_it_is_expected_to_write_or_what_it_holds_if_that_is_more_up_to_its_drive(self):
        cfg = self.cfg
        vm = fcd.VM(cfg, "medium", fcd.build_slots(cfg)[0], 0.0)
        vm.scratch_want = 12 * GIB
        for used, charge in (
            (0, 5 * GIB),
            (1_360_000_000, 5 * GIB),  # the most a medium job has used
            (5 * GIB, 5 * GIB),
            (8 * GIB, 8 * GIB),
            (12 * GIB, 12 * GIB),
            (13 * GIB, 12 * GIB),  # never more than the drive
        ):
            with self.subTest(used=used):
                self.assertEqual(self.fcd._scratch_charge(vm, used), charge)
        vm.scratch_want = 2 * GIB  # a restore's drive is the snapshot's, and smaller than the expectation here
        self.assertEqual(self.fcd._scratch_charge(vm, 0), 2 * GIB)

    async def test_a_vm_past_its_expected_use_takes_that_much_of_the_pool(self):
        """40 GiB of medium VMs expected to write 5: one holds 8, so six more fit beside it, not seven."""
        self.host.pool = 40 * GIB
        client = await self.client()
        first = await self.grant(client, "medium")
        self.host.files[first.id] = 8 * GIB
        self.assertEqual(self.ledger(), (8 * GIB, 12 * GIB, 0))  # charged what it holds, which is not free any more
        states = []
        for _ in range(7):
            states.append((await self.grant(client, "medium")).scratch_state)
        self.assertEqual(states, ["on"] * 6 + ["off:scratch_full"])  # 32 - 25 - 5 = 2, then 32 - 30 - 5 < 0

    async def test_the_health_and_metrics_say_what_is_committed_and_what_the_drives_add_up_to(self):
        client = await self.client()
        self.host.pool = 20 * GIB
        first, second = await self.grant(client), await self.grant(client, "medium")
        self.host.files[first.id] = 2 * GIB  # under its 3 GiB expectation: charged 3
        self.host.files[second.id] = 7 * GIB  # past its 5: charged 7
        for report in ((await self.metrics(client))["scratch"], (await client.call(op="health"))["scratch"]):
            self.assertEqual(report["committed_bytes"], 10 * GIB)
            self.assertEqual(report["capacity_bytes"], (6 + 12) * GIB)
            self.assertEqual((report["used_bytes"], report["total_bytes"], report["free_bytes"]), (9 * GIB, 20 * GIB, 11 * GIB))
        await client.call(op="destroy", vm=second.id)
        report = (await self.metrics(client))["scratch"]
        self.assertEqual((report["committed_bytes"], report["capacity_bytes"]), (3 * GIB, 6 * GIB))

    async def test_a_destroying_vm_commits_until_its_file_is_gone_and_not_until_its_directory_is(self):
        """The VMM can write until it is proved gone; the file goes then, minutes before the disk's extents do."""
        client = await self.client()
        self.host.free = 12 * GIB
        first, *_ = [await self.grant(client) for _ in range(4)]  # 12 GiB charged
        self.host.gates["destroy"], self.host.gates["rmtree"] = asyncio.Event(), asyncio.Event()
        destroyer = await self.client()
        try:
            destroyer.send(op="destroy", vm=first.id)
            await self.host.reached("destroy", 1)  # the stop is in flight: the guest can still write its drive
            self.assertEqual(self.ledger(), (12 * GIB, 24 * GIB, 12 * GIB))
            self.assertEqual(self.fcd._scratch_decide("small", None, None), (0, "scratch_full"))  # 12 - 12 - 3
            self.assertEqual(self.fcd._scratch_owed(), 9 * GIB)  # the three others, 3 GiB each: not the one being destroyed
            self.host.gates["destroy"].set()
            await self.host.reached("rmtree", 1)  # the file is gone; the directory is being removed
            self.assertNotIn(first.id, self.host.files)
            self.assertEqual(self.ledger(), (9 * GIB, 18 * GIB, 9 * GIB))
            self.assertEqual(self.fcd._scratch_decide("small", None, None), (6 * GIB, None))  # 12 - 9 - 3
        finally:
            self.host.gates["destroy"].set()
            self.host.gates["rmtree"].set()
        self.assertTrue((await destroyer.reply())["gone"])
        self.assertEqual(self.ledger(), (9 * GIB, 18 * GIB, 9 * GIB))


class TmpfsFloorTest(ScratchCase):
    """A grant leaves FCD_SCRATCH_TMPFS_FLOOR_GIB (16) of the tmpfs free once every granted VM, itself included, has
    written what it is expected to: `free - unwritten - expected >= floor`."""

    cfg_overrides = {"scratch": True, "slots": 32, "warm_headroom": 0}

    async def test_a_vm_that_would_leave_less_than_the_floor_free_starts_without_scratch_and_is_created_all_the_same(self):
        client = await self.client()
        self.host.free = 19 * GIB - 1  # a small VM is expected to write 3: 19 - 3 = 16 is the floor, one byte short
        created = await self.create(client)
        self.assertTrue(created["ok"], created)  # the job still gets its VM
        vm = await self.vm_of(created)
        self.assertEqual((vm.scratch_state, vm.scratch_size, vm.scratch_want), ("off:scratch_full", 0, 0))
        self.assertNotIn(vm.id, self.host.files)
        self.assertEqual(self.host.told[-1], (vm.id, 0))  # and the job's log says why
        self.assertEqual(self.fcd.counters["scratch"]["off"], {"scratch_full": 1})
        await client.call(op="destroy", vm=vm.id)
        self.host.free = 19 * GIB  # the boundary is inclusive, like the memory floor's
        self.assertEqual((await self.vm_of(await self.create(client))).scratch_state, "on")

    async def test_the_floor_is_margin_on_top_of_what_the_granted_vms_are_still_charged(self):
        """The ledger alone would carry 13 small VMs in 40 GiB; the floor stops it at 8, where 16 GiB would be
        left after all of them, and the one being granted, wrote their 3."""
        client = await self.client()
        self.host.free = 40 * GIB
        granted = [await self.vm_of(await self.create(client)) for _ in range(8)]  # 40 - 3k - 3 >= 16 for k = 0..7
        self.assertEqual([v.scratch_state for v in granted], ["on"] * 8)
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (0, "scratch_full"))  # 40 - 24 - 3 = 13 < 16
        self.assertEqual(self.ledger(), (24 * GIB, 48 * GIB, 24 * GIB))
        # Writing what they are expected to moves free space and the charge together: the margin is where it was.
        for vm in granted:
            self.host.files[vm.id] = 3 * GIB
        self.host.free = 16 * GIB
        self.assertEqual(self.ledger(), (24 * GIB, 48 * GIB, 0))
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (0, "scratch_full"))  # 16 - 0 - 3 = 13 < 16
        # Room is given back as a VM goes, charge and pages together.
        await client.call(op="destroy", vm=granted[0].id)
        self.host.free = 19 * GIB
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (6 * GIB, None))  # 19 - 0 - 3 = 16
        # With no floor the same pool is the plain ledger.
        self.cfg.scratch_tmpfs_floor_gib = 0
        self.host.free = 16 * GIB
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (6 * GIB, None))  # 16 - 0 - 3 = 13 >= 0

    async def test_a_grant_the_ledger_alone_would_take_is_refused_when_free_space_after_the_charges_is_under_the_floor(self):
        client = await self.client()
        self.host.free = 40 * GIB
        for _ in range(8):  # 24 GiB charged and unwritten
            await self.create(client)
        # Real free space is 40 GiB, far over the floor, and the ledger takes the next VM: 40 - 24 - 3 = 13 >= 0.
        self.cfg.scratch_tmpfs_floor_gib = 0
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (6 * GIB, None))
        # But once everyone has written what they are expected to, 13 GiB would be free, not 16: refused.
        self.cfg.scratch_tmpfs_floor_gib = 16
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (0, "scratch_full"))
        created = await self.create(client)  # the VM itself is still created, on its image disk
        self.assertEqual((created["ok"], (await self.vm_of(created)).scratch_state), (True, "off:scratch_full"))

    async def test_with_nobody_granted_the_floor_is_judged_on_the_free_space_alone(self):
        self.host.free = 18 * GIB  # 18 - 0 - 3 = 15 < 16
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (0, "scratch_full"))
        self.host.free = 19 * GIB
        self.assertEqual(self.fcd._scratch_decide("small", None, None), (6 * GIB, None))

    async def test_a_smaller_floor_is_a_setting(self):
        client = await self.client()
        self.cfg.scratch_tmpfs_floor_gib = 2
        self.host.free = 5 * GIB
        first = await self.vm_of(await self.create(client))
        self.assertEqual(first.scratch_state, "on")  # 5 - 0 - 3 = 2
        await client.call(op="destroy", vm=first.id)
        self.host.free = 5 * GIB - 1
        self.assertEqual((await self.vm_of(await self.create(client))).scratch_state, "off:scratch_full")


class RestoreScratchTest(ScratchCase):
    cfg_overrides = {"scratch": True, "restore": True, "restore_deadline": 0.05, "scratch_tmpfs_floor_gib": 0}

    def snapshot(self, scratch_bytes):
        return dataclasses.replace(base.a_snapshot("small"), scratch_bytes=scratch_bytes)

    async def test_a_restore_uses_the_drive_baked_into_its_snapshot_whatever_the_configured_size(self):
        self.host.snapshots["small"] = self.snapshot(4 * GIB)
        created = await self.create()
        vm = await self.vm_of(created)
        self.assertEqual(created["boot"], "restore")
        self.assertEqual((vm.scratch_state, vm.scratch_size), ("on", 4 * GIB))  # not the configured 6

    async def test_a_restore_is_charged_at_most_the_drive_its_snapshot_has_not_the_configured_size(self):
        """A drive smaller than the 3 GiB a small VM is expected to write can only be charged its own size."""
        self.host.snapshots["small"] = self.snapshot(2 * GIB)
        self.host.free = 5 * GIB
        first = await self.vm_of(await self.create())
        self.assertEqual((first.scratch_state, self.ledger()), ("on", (2 * GIB, 2 * GIB, 2 * GIB)))  # not the configured 3
        second = await self.vm_of(await self.create())  # 5 - 2 - 2 = 1
        self.assertEqual(second.scratch_state, "on")
        self.assertEqual(self.ledger(), (4 * GIB, 4 * GIB, 4 * GIB))
        third = await self.vm_of(await self.create())  # 5 - 4 - 2 < 0
        self.assertEqual(third.scratch_state, "off:scratch_full")

    async def test_a_fallback_to_a_cold_boot_is_granted_its_larger_drive_afresh_or_goes_without(self):
        """A snapshot's drive was 2 GiB and the room for it was checked; the cold boot's is the configured 6, charged
        the 3 GiB it is expected to write, and a tmpfs with 4 GiB free that holds the first VM's 2 and a second 2 has
        no room for a 3."""
        self.host.snapshots["small"] = self.snapshot(2 * GIB)
        self.host.free = 4 * GIB
        first = await self.vm_of(await self.create())  # a restore: 4 - 0 - 2
        self.host.fail_once["load"] = [fcd.HostError("api_400:/snapshot/load:no")]
        created = await self.create()  # granted 2 for the restore (4 - 2 - 2); the restore fails
        second = await self.vm_of(created)
        self.assertEqual(created["boot"], "cold")
        self.assertEqual((second.scratch_state, second.scratch_want), ("off:scratch_full", 0))  # 4 - 2 - 3 < 0
        self.assertEqual(list(self.host.files), [first.id])  # no file for the second
        self.assertEqual(self.host.told[-1], (second.id, 0))  # the guest is told, so the job log says why
        self.assertEqual(self.ledger(), (2 * GIB, 2 * GIB, 2 * GIB))  # the invariant: what is unwritten fits what was free

    async def test_a_vm_granted_scratch_but_destroyed_before_its_file_was_made_commits_nothing_once_its_vmm_is_gone(self):
        self.host.free = 20 * GIB
        self.host.fail_once["clone"] = [fcd.HostError("reflink_failed")]  # after the grant, before any attach
        self.host.gates["destroy"], self.host.gates["rmtree"] = asyncio.Event(), asyncio.Event()
        creator = await self.client()
        try:
            creator.send(op="create", **{"class": "small"})
            await self.host.reached("destroy", 1)  # the VMM is not proved gone yet: it still counts
            (vm,) = self.fcd.vms.values()
            self.assertEqual((vm.scratch_want, vm.scratch_tmpfs), (6 * GIB, False))
            self.assertEqual(self.ledger(), (3 * GIB, 6 * GIB, 3 * GIB))
            self.host.gates["destroy"].set()
            await self.host.reached("rmtree", 1)  # gone, and the directory is being removed
            self.assertEqual(self.ledger(), (0, 0, 0))
            self.assertEqual(self.fcd._scratch_owed(), 0)
        finally:
            self.host.gates["destroy"].set()
            self.host.gates["rmtree"].set()
        self.assertFalse((await creator.reply())["ok"])

    async def test_a_fallback_vm_holds_no_room_and_owes_nothing_while_its_failed_attempt_is_cleaned_up(self):
        self.host.snapshots["small"] = self.snapshot(2 * GIB)
        first = await self.vm_of(await self.create())  # a restore, 2 GiB
        self.host.fail_once["load"] = [fcd.HostError("api_400:/snapshot/load:no")]
        self.host.gates["rmtree"] = asyncio.Event()
        creator = await self.client()
        try:
            creator.send(op="create", **{"class": "small"})
            await self.host.reached("rmtree", 1)  # its failed attempt: the file is gone, the directory is being removed
            (second,) = [v for v in self.fcd.vms.values() if v is not first]
            self.assertTrue(second.scratch_released)
            self.assertEqual(self.ledger(), (2 * GIB, 2 * GIB, 2 * GIB))  # the first only
            self.assertEqual(self.fcd._scratch_owed(), 2 * GIB)  # the first's expected use, nothing for the second
        finally:
            self.host.gates["rmtree"].set()
        self.assertTrue((await creator.reply())["ok"])
        self.assertEqual(self.ledger(), (2 * GIB + 3 * GIB, 2 * GIB + 6 * GIB, 2 * GIB + 3 * GIB))  # now the cold boot's own drive counts

    async def test_a_snapshot_without_the_drive_restores_without_scratch_and_says_why(self):
        self.host.snapshots["small"] = self.snapshot(0)
        created = await self.create()
        vm = await self.vm_of(created)
        self.assertEqual((created["boot"], vm.scratch_state), ("restore", "off:snapshot_without_scratch_drive"))
        self.assertEqual(self.host.files, {})
        self.assertEqual(self.host.told, [(vm.id, 0)])

    async def test_a_failed_restore_cold_boots_with_the_configured_drive(self):
        self.host.snapshots["small"] = self.snapshot(2 * GIB)
        self.host.fail_once["load"] = [fcd.HostError("api_400:/snapshot/load:no")]
        created = await self.create()
        vm = await self.vm_of(created)
        self.assertEqual(created["boot"], "cold")
        self.assertEqual((vm.scratch_state, vm.scratch_size), ("on", 6 * GIB))
        self.assertEqual(list(self.host.files), [vm.id])  # the failed attempt's file went with its VMM
        self.assertFalse(vm.scratch_released)
        self.assertEqual(self.ledger(), (3 * GIB, 6 * GIB, 3 * GIB))  # the new drive counts: the old file's release is over


class ScratchOffTest(base.DaemonCase):
    """FCD_SCRATCH unset: nothing about scratch is asked, done or reported."""

    async def test_a_daemon_without_scratch_never_reads_a_scratch_setting_and_reports_none(self):
        # FakeHost has no scratch methods at all: any call would be an AttributeError
        client = await self.client()
        created = await self.create(client, id="c1")
        self.assertTrue(created["ok"])
        self.assertEqual(
            set(created),
            {"ok", "id", "vm", "class", "shape", "slot", "guest_ip", "runner_name", "boot", "warm", "phases_ms"},
        )
        metrics = await client.call(op="metrics")
        self.assertNotIn("scratch", metrics)
        self.assertNotIn("scratch", metrics["vms"][0])
        self.assertNotIn("scratch", metrics["counters"])
        self.assertNotIn("scratch", await client.call(op="health"))
        vm = self.fcd.vms[created["vm"]]
        self.assertEqual((vm.scratch_want, vm.scratch_size, vm.scratch_state), (0, 0, None))

    async def test_a_create_that_declines_scratch_is_accepted_and_changes_nothing(self):
        reply = await (await self.client()).call(op="create", scratch=False, **{"class": "small"})
        self.assertTrue(reply["ok"])

    def test_the_boot_configuration_has_the_one_drive_it_always_had(self):
        cfg = base.config(base.tmpdir(self))
        vm = fcd.VM(cfg, "small", fcd.build_slots(cfg)[0], 0.0)
        drives = fcd.vm_config(cfg, vm, Path("/k"), Path("/i"))["drives"]
        self.assertEqual([d["drive_id"] for d in drives], ["rootfs"])


# ---------------------------------------------------------------- the real host, on temporary directories


class HostCase(unittest.IsolatedAsyncioTestCase):
    cfg_overrides = {}

    async def asyncSetUp(self):
        self.root = base.tmpdir(self)
        self.cgroups = self.root / "cgroup"
        (self.cgroups / fcd.NAMES.slice).mkdir(parents=True)
        self.cfg = base.config(self.root / "fcd", slots=2, **{"scratch": True, **self.cfg_overrides})
        (self.cfg.root / "vms").mkdir(parents=True)
        self.proc = self.root / "proc"
        (self.proc / "pressure").mkdir(parents=True)
        self.runner = base.FakeRunner()
        self.host = fcd.SystemHost(self.cfg, self.runner, self.cgroups, self.proc)
        self.host.loop = asyncio.get_running_loop()
        self.host.uid, self.host.gid = os.getuid(), os.getgid()
        self.addAsyncCleanup(self.host.close)
        patcher = patch.object(self.host, "_bin", side_effect=lambda name: "/usr/bin/" + name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logs = []
        logger = patch.object(fcd, "log", lambda event, **f: self.logs.append((event, f)))
        logger.start()
        self.addCleanup(logger.stop)
        self.scratch = Path(self.cfg.scratch_dir)

    def events(self, name):
        return [f for event, f in self.logs if event == name]

    def vm(self, klass="small", index=0, snapshot=None):
        return fcd.VM(self.cfg, klass, fcd.build_slots(self.cfg)[index], 0.0, snapshot)

    def mounts(self, kind, marked=True):
        """The mount table says `kind` is mounted at the scratch directory; a tmpfs is one fcd prepared (it holds
        the marker) unless `marked` is False: a tmpfs someone else mounted."""
        (self.proc / "mounts").write_text(f"fcd-scratch {self.scratch} {kind} rw 0 0\n")
        self.scratch.mkdir(parents=True, exist_ok=True)
        if kind == "tmpfs" and marked:
            (self.scratch / fcd.SCRATCH_MARK).write_text("x")

    def held(self):
        """The names in the scratch directory other than fcd's own marker."""
        return sorted(p.name for p in self.scratch.iterdir() if p.name != fcd.SCRATCH_MARK)

    def mounting(self, kind="tmpfs"):
        """The fake `mount` leaves the mount table the way the real one would."""
        self.runner.answers = {kind: lambda argv: self.mounts(kind) or ""}

    def spare_host(self):
        golden = self.root / "golden.ext4"
        golden.write_bytes(b"golden")
        (self.cfg.root / "spare").mkdir(exist_ok=True)
        self.host.shards = [golden]
        patcher = patch.object(fcd, "ficlone", lambda src, dst, mode=0o600: shutil.copyfile(src, dst))
        patcher.start()
        self.addCleanup(patcher.stop)

    def plant(self, name, data=b""):
        self.scratch.mkdir(parents=True, exist_ok=True)
        (self.scratch / name).write_bytes(data)
        return self.scratch / name


class MountTest(HostCase):
    async def test_a_missing_tmpfs_is_mounted_with_the_total_as_its_ceiling(self):
        self.mounting()
        await self.host._scratch_prepare()
        self.assertTrue(self.host.scratch_ok)
        (mount,) = self.runner.commands("mount")
        size = int(self.cfg.scratch_total_gib * GIB)
        self.assertEqual(
            mount[1:],
            ["-t", "tmpfs", "-o", f"size={size},mode=0711,nosuid,nodev,noexec", "fcd-scratch", str(self.scratch)],
        )
        self.assertEqual(self.events("scratch_ready")[0]["dir"], str(self.scratch))
        self.assertIsNotNone(self.host.scratch_task)

    async def test_a_tmpfs_that_is_already_there_is_remounted_to_the_configured_size(self):
        self.mounts("tmpfs")
        await self.host._scratch_prepare()
        (mount,) = self.runner.commands("mount")
        self.assertEqual(mount[1], "-o")
        self.assertTrue(mount[2].startswith("remount,size="))
        self.assertNotIn("-t", mount)
        self.assertTrue(self.host.scratch_ok)

    async def test_another_filesystem_at_the_path_is_never_touched(self):
        self.mounts("ext4")
        await self.host._scratch_prepare()
        self.assertEqual(self.runner.commands("mount"), [])
        self.assertEqual((self.host.scratch_ok, self.host.scratch_error), (False, "scratch_dir_is_a_ext4_mount"))
        self.assertEqual(self.events("scratch_unavailable")[0]["error"], "scratch_dir_is_a_ext4_mount")
        self.assertIsNone(self.host.scratch_task)

    async def test_a_mount_that_fails_makes_scratch_unavailable_and_not_the_daemon(self):
        async def failing(argv, **kwargs):
            raise fcd.CommandError("failed:mount:32:no")

        self.host.run = failing
        await self.host._scratch_prepare()  # does not raise
        self.assertEqual((self.host.scratch_ok, self.host.scratch_error), (False, "failed:mount:32:no"))
        self.assertFalse(self.host.scratch_usable())

    async def test_an_operator_provided_mount_is_used_as_it_is_and_must_be_a_tmpfs(self):
        self.cfg.scratch_mount = False
        self.mounts("tmpfs")
        await self.host._scratch_prepare()
        self.assertEqual(self.runner.commands("mount"), [])
        self.assertTrue(self.host.scratch_ok)
        for kind, error in ((None, "scratch_dir_not_mounted"), ("ext4", "scratch_dir_is_a_ext4_mount")):
            with self.subTest(kind):
                (self.proc / "mounts").write_text("" if kind is None else f"x {self.scratch} {kind} rw 0 0\n")
                self.host.scratch_ok = True
                await self.host._scratch_prepare()
                self.assertEqual((self.host.scratch_ok, self.host.scratch_error), (False, error))

    async def test_a_total_of_zero_is_never_mounted_because_tmpfs_reads_size_zero_as_unlimited(self):
        self.cfg.scratch_total_gib = 0
        await self.host._scratch_prepare()
        self.assertEqual(self.runner.commands("mount"), [])
        self.assertEqual((self.host.scratch_ok, self.host.scratch_error), (False, "scratch_total_gib_must_be_positive"))

    async def test_nothing_is_mounted_or_scheduled_when_scratch_is_off(self):
        self.cfg.scratch = False
        self.spare_host()
        self.host.refill_wake = asyncio.Event()
        self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
        await self.host.sweep()
        self.assertEqual(self.runner.commands("mount"), [])
        self.assertFalse(self.scratch.exists())
        self.assertIsNone(self.host.scratch_task)


class AttachTest(HostCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mounting()
        await self.host._scratch_prepare()
        self.spare_host()

    def attach(self, size=GIB, **kw):
        vm = self.vm(**kw)
        vm.scratch_want = size
        self.host._clone_into(vm, self.host.shards[0])
        return vm

    async def test_a_released_vm_that_is_given_a_file_again_commits_again(self):
        vm = self.attach(GIB)
        self.host._scratch_remove(vm)
        self.assertTrue(vm.scratch_released)
        self.host._scratch_attach(vm, GIB)
        self.assertFalse(vm.scratch_released)

    async def test_a_cold_boots_drive_is_a_sparse_file_owned_by_the_vm_user_that_takes_no_memory(self):
        vm = self.attach(GIB)
        info = vm.scratch_file.stat()
        self.assertEqual(vm.scratch_file, self.scratch / vm.id)
        self.assertEqual((info.st_size, stat.S_IMODE(info.st_mode), info.st_uid), (GIB, 0o600, os.getuid()))
        self.assertEqual(self.host.scratch_used(vm), 0)  # nothing written, nothing held
        self.assertEqual((vm.scratch_tmpfs, vm.scratch_size), (True, GIB))
        self.assertIn(vm.id, self.host.scratch_owned)

    async def test_the_guest_writing_is_what_the_file_holds(self):
        vm = self.attach(GIB)
        with open(vm.scratch_file, "r+b") as f:
            f.seek(100 * 4096)
            f.write(b"x" * 8192)
        used = self.host.scratch_used(vm)
        self.assertGreaterEqual(used, 8192)
        self.assertLess(used, 1 << 20)  # the pages written, not the 1 GiB capacity
        self.assertEqual(self.host.stats(vm).get("scratch_bytes"), None)  # stats are unchanged; metrics carries it

    async def test_the_boot_configuration_adds_the_drive_second_so_the_root_device_stays_vda(self):
        vm = self.attach(GIB)
        drives = fcd.vm_config(self.cfg, vm, Path("/k"), Path("/i"))["drives"]
        self.assertEqual([d["drive_id"] for d in drives], ["rootfs", "scratch"])
        self.assertEqual(
            drives[1],
            {"drive_id": "scratch", "path_on_host": str(vm.scratch_file), "is_root_device": False, "is_read_only": False},
        )
        self.assertTrue(drives[0]["is_root_device"])

    async def test_the_vmm_may_hold_its_scratch_and_may_write_only_its_own(self):
        vm, plain = self.attach(GIB), self.vm(index=1)
        props = dict(a[len("--property="):].split("=", 1) for a in self.host.systemd_run_argv(vm) if a.startswith("--property="))
        self.assertEqual(props["MemoryMax"], str(10 * GIB + GIB))  # guest + overhead + the drive's capacity
        self.assertEqual(props["ReadWritePaths"], f"{vm.dir} {vm.scratch_file}")
        props = dict(a[len("--property="):].split("=", 1) for a in self.host.systemd_run_argv(plain) if a.startswith("--property="))
        self.assertEqual((props["MemoryMax"], props["ReadWritePaths"]), (str(10 * GIB), str(plain.dir)))

    async def test_a_file_that_cannot_be_made_is_a_vm_without_scratch_not_a_failed_create(self):
        with patch.object(self.host, "_scratch_make", side_effect=PermissionError("denied")):
            vm = self.attach(GIB)
        self.assertEqual((vm.scratch_want, vm.scratch_size, vm.scratch_tmpfs), (0, 0, False))
        self.assertEqual(vm.scratch_state, "off:attach_failed")
        self.assertNotIn(vm.id, self.host.scratch_owned)
        self.assertEqual(self.events("scratch_attach_failed")[0]["vm"], vm.id)
        self.assertTrue(vm.disk.exists())  # the VM is otherwise made

    async def test_a_vm_without_a_grant_gets_no_file_and_no_memory_limit_change(self):
        vm = self.attach(0)
        self.assertFalse(vm.scratch_file.exists())
        self.assertEqual(self.held(), [])
        props = [a for a in self.host.systemd_run_argv(vm) if a.startswith("--property=MemoryMax")]
        self.assertEqual(props, [f"--property=MemoryMax={10 * GIB}"])


class DestroyTest(HostCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mounting()
        await self.host._scratch_prepare()
        self.spare_host()
        self.vm_ = self.vm()
        self.vm_.scratch_want = GIB
        self.host._clone_into(self.vm_, self.host.shards[0])
        (self.cgroups / fcd.NAMES.slice / self.vm_.unit).mkdir()

        async def stop(argv, **kwargs):
            if argv[1:3] == ["stop", self.vm_.unit]:
                (self.cgroups / fcd.NAMES.slice / self.vm_.unit).rmdir()
            return 0, "", ""

        async def tolerant(argv, **kwargs):  # a retry finds the cgroup already gone, as systemd leaves it
            try:
                return await stop(argv, **kwargs)
            except FileNotFoundError:
                return 0, "", ""

        self.host.run = tolerant

    async def test_destroy_removes_the_file_and_proves_it_gone(self):
        self.assertEqual(self.host.scratch_status()["owned"], 1)
        self.assertFalse(self.vm_.scratch_released)
        await self.host.destroy(self.vm_)
        self.assertFalse(self.vm_.scratch_file.exists())
        self.assertTrue(self.vm_.scratch_released)  # the admission figures stop counting it once its file is gone
        self.assertNotIn(self.vm_.id, self.host.scratch_owned)
        self.assertEqual(self.host.scratch_status()["owned"], 0)  # every removal path reaches the forget
        self.assertFalse(self.vm_.dir.exists())

    async def test_the_memory_is_not_given_back_while_the_vmm_may_still_be_writing(self):
        (self.cgroups / fcd.NAMES.slice / self.vm_.unit).mkdir(exist_ok=True)

        async def stuck(argv, **kwargs):
            return 0, "", ""  # systemd never removes the cgroup

        self.host.run = stuck
        with self.assertRaisesRegex(fcd.HostError, "still_present"):
            await self.host.destroy(self.vm_)
        self.assertTrue(self.vm_.scratch_file.exists())
        self.assertFalse(self.vm_.scratch_released)  # the VMM may still write: it still commits
        self.assertIn(self.vm_.id, self.host.scratch_owned)

    async def test_a_file_that_cannot_be_removed_fails_the_destroy_so_it_is_retried_and_stays_owned(self):
        real = os.unlink

        def failing(path, *args, **kwargs):
            if str(path) == str(self.vm_.scratch_file):
                raise PermissionError("busy")
            return real(path, *args, **kwargs)

        with patch.object(fcd.os, "unlink", failing):
            with self.assertRaises(PermissionError):
                await self.host.destroy(self.vm_)
        self.assertIn(self.vm_.id, self.host.scratch_owned)  # the sweep must not take it from a destroy that is retrying
        self.assertFalse(self.vm_.scratch_released)  # and it still holds RAM, so it still commits
        self.assertEqual(self.host.scratch_sweep(), [])
        await self.host.destroy(self.vm_)  # the retry
        self.assertFalse(self.vm_.scratch_file.exists())
        self.assertTrue(self.vm_.scratch_released)

    async def test_a_vm_that_was_granted_scratch_but_never_attached_is_released_once_its_vmm_is_gone(self):
        granted = self.vm(index=1)
        granted.scratch_want = GIB  # decided, then the clone failed before any attach
        granted.dir.mkdir()  # never started: no VMM, no cgroup
        self.assertFalse(granted.scratch_released)
        await self.host.destroy(granted)
        self.assertTrue(granted.scratch_released)
        self.assertFalse(granted.scratch_tmpfs)

    async def test_destroying_a_vm_that_never_had_scratch_touches_no_scratch(self):
        plain = self.vm(index=1)
        plain.dir.mkdir()
        before = sorted(p.name for p in self.scratch.iterdir())
        (self.cgroups / fcd.NAMES.slice / plain.unit).mkdir()

        async def stop(argv, **kwargs):
            if argv[1:3] == ["stop", plain.unit]:
                (self.cgroups / fcd.NAMES.slice / plain.unit).rmdir()
            return 0, "", ""

        self.host.run = stop
        await self.host.destroy(plain)
        self.assertEqual(sorted(p.name for p in self.scratch.iterdir()), before)


class OrphanSweepTest(HostCase):
    ORPHAN, OWNED = "a" * 32, "b" * 32

    async def test_only_files_nobody_owns_are_removed_and_only_the_daemons_own_names(self):
        self.mounting()
        await self.host._scratch_prepare()
        orphan = self.plant(self.ORPHAN, b"x" * 4096)
        owned = self.plant(self.OWNED, b"y")
        self.host.scratch_owned.add(self.OWNED)
        stranger = self.plant("not-a-vm-file", b"z")
        (self.scratch / ("c" * 32 + ".d")).mkdir()
        directory = self.scratch / ("d" * 32)
        directory.mkdir()
        self.assertEqual(self.host.scratch_sweep(), [self.ORPHAN])
        self.assertFalse(orphan.exists())
        self.assertTrue(owned.exists() and stranger.exists() and directory.is_dir())
        self.assertEqual(self.events("scratch_orphan_removed"), [{"file": self.ORPHAN}])

    async def test_a_file_in_the_middle_of_being_created_is_owned_before_it_exists(self):
        self.mounting()
        await self.host._scratch_prepare()
        self.spare_host()
        vm = self.vm()
        vm.scratch_want = GIB
        seen = []
        real = self.host._scratch_make

        def make(path, size):
            seen.append(vm.id in self.host.scratch_owned)  # a sweep now would find it owned
            return real(path, size)

        with patch.object(self.host, "_scratch_make", make):
            self.host._clone_into(vm, self.host.shards[0])
        self.assertEqual(seen, [True])

    async def test_the_sweep_runs_on_its_own_and_removes_a_leftover_within_its_interval(self):
        self.cfg.scratch_sweep_s = 0.001  # the production value is a setting; a test compresses it
        self.mounting()
        swept = asyncio.Event()
        real = self.host.scratch_sweep

        def watched():
            removed = real()
            if removed:
                self.host.loop.call_soon_threadsafe(swept.set)
            return removed

        self.host.scratch_sweep = watched
        orphan = self.plant(self.ORPHAN)
        await self.host._scratch_prepare()
        await asyncio.wait_for(swept.wait(), GENEROUS)
        self.assertFalse(orphan.exists())
        # and it keeps going: a file that appears later goes too
        swept.clear()
        later = self.plant("e" * 32)
        await asyncio.wait_for(swept.wait(), GENEROUS)
        self.assertFalse(later.exists())

    async def test_a_failing_sweep_is_logged_and_tried_again(self):
        self.cfg.scratch_sweep_s = 0.001
        self.mounting()
        calls, again = [], asyncio.Event()

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise OSError("EIO")
            self.host.loop.call_soon_threadsafe(again.set)
            return []

        self.host.scratch_sweep = flaky
        await self.host._scratch_prepare()
        await asyncio.wait_for(again.wait(), GENEROUS)
        self.assertEqual(self.events("scratch_sweep_failed")[0]["error"], "EIO")

    async def test_a_directory_that_is_not_a_tmpfs_is_never_swept_with_scratch_on_or_off(self):
        for scratch in (True, False):
            for kind in (None, "ext4", "xfs"):
                with self.subTest(scratch=scratch, mounted=kind):
                    self.cfg.scratch = scratch
                    if kind is None:
                        (self.proc / "mounts").write_text("")
                    else:
                        self.mounts(kind)
                    stranger = self.plant(self.ORPHAN, b"someone else's file with a name like ours")
                    marker = self.scratch / fcd.SCRATCH_MARK
                    marker.write_text("x")  # the marker alone is not enough: the directory has to be a tmpfs as well
                    self.assertEqual(self.host.scratch_sweep(), [])
                    self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
                    self.host.refill_wake = asyncio.Event()
                    (self.cfg.root / "spare").mkdir(exist_ok=True)
                    await self.host.sweep()
                    self.assertTrue(stranger.exists())
                    stranger.unlink()
                    marker.unlink()
        self.mounts("tmpfs")  # the same file in the same place, now on the tmpfs: that one is ours
        ours = self.plant(self.ORPHAN, b"x")
        self.assertEqual(self.host.scratch_sweep(), [self.ORPHAN])
        self.assertFalse(ours.exists())

    async def test_a_tmpfs_that_fcd_did_not_prepare_is_never_swept_and_the_mount_marks_the_one_it_did(self):
        self.mounts("tmpfs", marked=False)  # e.g. /dev/shm with someone's 32-hex files in it
        for scratch in (True, False):
            with self.subTest(scratch=scratch):
                self.cfg.scratch = scratch
                stranger = self.plant(self.ORPHAN, b"not ours")
                self.assertEqual(self.host.scratch_sweep(), [])
                self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
                self.host.refill_wake = asyncio.Event()
                (self.cfg.root / "spare").mkdir(exist_ok=True)
                await self.host.sweep()  # the startup sweep
                self.assertTrue(stranger.exists())
        (self.scratch / fcd.SCRATCH_MARK).symlink_to(stranger)  # a marker that is a link is no marker
        self.assertEqual(self.host.scratch_sweep(), [])
        (self.scratch / fcd.SCRATCH_MARK).unlink()
        self.mounting()  # fcd mounts the tmpfs itself: that one it marks, and from then on it sweeps it
        self.host._mount_type = lambda path: "tmpfs"
        await self.host._scratch_mount()
        mark = self.scratch / fcd.SCRATCH_MARK
        self.assertTrue(mark.is_file() and not mark.is_symlink())
        self.assertEqual(stat.S_IMODE(mark.stat().st_mode), 0o600)
        self.assertEqual(self.host.scratch_sweep(), [self.ORPHAN])

    async def test_a_directory_set_with_a_trailing_slash_is_still_the_mount_that_is_swept(self):
        self.mounts("tmpfs")  # /proc/mounts never has the slash; FCD_SCRATCH_DIR=/run/fcd-scratch/ is a valid setting
        link = self.root / "link-to-scratch"
        link.symlink_to(self.scratch)
        for spelling in (f"{self.scratch}/", f"{self.scratch}//", f"{self.scratch}/../{self.scratch.name}", str(link)):
            with self.subTest(spelling):
                self.cfg.scratch_dir = spelling
                planted = self.plant(self.ORPHAN, b"x")
                self.assertEqual(self.host.scratch_sweep(), [self.ORPHAN])
                self.assertFalse(planted.exists())

    async def test_a_restart_starts_from_nothing_whether_or_not_scratch_is_still_on(self):
        for scratch in (True, False):
            with self.subTest(scratch=scratch):
                self.mounts("tmpfs")  # the tmpfs outlives the daemon, so a restart finds it mounted
                self.cfg.scratch = scratch  # FCD_SCRATCH=0 and a restart is the rollback: it must leave no RAM behind
                left = [self.plant(self.ORPHAN, b"x" * 4096), self.plant(self.OWNED, b"y")]
                self.host.scratch_owned.add(self.OWNED)  # a VM of the daemon that died: ownership does not survive
                self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
                self.host.refill_wake = asyncio.Event()
                (self.cfg.root / "spare").mkdir(exist_ok=True)
                await self.host.sweep()
                self.assertEqual([p.exists() for p in left], [False, False])
                self.assertEqual(self.host.scratch_owned, set())


class RestoreAttachTest(base.RestoreHostCase):
    cfg_overrides = {"scratch": True}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.scratch = Path(self.cfg.scratch_dir)
        self.scratch.mkdir(parents=True)
        self.copy_reflink()

    async def snapshot(self, size):
        extra = {"scratch": {"kind": "blk", "bytes": size}} if size else {}
        base.write_snapshot(self.snapshots, "small", **extra)
        if size:
            path = self.snapshots / "small" / "manifest.json"
            manifest = json.loads(path.read_text())
            manifest["paths_baked_into_vmstate"]["scratch_drive_path_on_host"] = "scratch.img"
            path.write_text(json.dumps(manifest))
        await self.host._discover_snapshots()
        await self.host.verify_task
        return self.host.snapshots["small"]

    async def test_the_baked_drive_is_the_vms_tmpfs_file_under_the_name_vmstate_recorded(self):
        self.host.scratch_ok = True
        snapshot = await self.snapshot(64 * 1024 * 1024)
        vm = self.vm(snapshot=snapshot)
        self.host._restore_clone_into(vm)
        link = vm.dir / "scratch.img"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(vm.scratch_file))
        self.assertEqual(vm.scratch_file.stat().st_size, 64 * 1024 * 1024)
        self.assertEqual((vm.scratch_tmpfs, vm.scratch_size), (True, 64 * 1024 * 1024))
        props = dict(a[len("--property="):].split("=", 1) for a in self.host.systemd_run_argv(vm) if a.startswith("--property="))
        self.assertEqual(props["ReadWritePaths"], f"{vm.dir} {vm.scratch_file}")
        self.assertEqual(int(props["MemoryMax"]), 10 * GIB + 64 * 1024 * 1024)
        self.assertEqual(self.host.scratch_used(vm), 0)  # granted or not, an unused drive holds nothing

    async def test_without_tmpfs_the_baked_drive_is_a_sparse_file_in_the_vms_directory(self):
        self.host.scratch_ok = False  # or FCD_SCRATCH is off: the load still needs a file at that path
        snapshot = await self.snapshot(64 * 1024 * 1024)
        vm = self.vm(snapshot=snapshot)
        self.host._restore_clone_into(vm)
        placeholder = vm.dir / "scratch.img"
        self.assertTrue(placeholder.is_file() and not placeholder.is_symlink())
        self.assertEqual(placeholder.stat().st_size, 64 * 1024 * 1024)
        self.assertEqual((vm.scratch_tmpfs, vm.scratch_size), (False, 64 * 1024 * 1024))
        self.assertEqual(list(self.scratch.iterdir()), [])
        props = dict(a[len("--property="):].split("=", 1) for a in self.host.systemd_run_argv(vm) if a.startswith("--property="))
        self.assertEqual(props["ReadWritePaths"], str(vm.dir))

    async def test_a_snapshot_without_the_drive_gets_no_file_at_all(self):
        self.host.scratch_ok = True
        vm = self.vm(snapshot=await self.snapshot(0))
        self.host._restore_clone_into(vm)
        self.assertEqual(sorted(p.name for p in vm.dir.iterdir()), ["disk.ext4", "memory", "vmstate"])
        self.assertEqual(list(self.scratch.iterdir()), [])

    async def test_a_drive_that_cannot_be_made_fails_the_restore_so_the_vm_cold_boots(self):
        self.host.scratch_ok = True
        vm = self.vm(snapshot=await self.snapshot(64 * 1024 * 1024))
        with patch.object(self.host, "_scratch_make", side_effect=OSError(28, "No space left")):
            with self.assertRaisesRegex(fcd.HostError, "scratch_attach_failed"):
                self.host._restore_clone_into(vm)

    async def test_a_cold_boot_after_a_failed_restore_starts_with_no_trace_of_the_restores_drive(self):
        self.host.scratch_ok = True
        vm = self.vm(snapshot=await self.snapshot(64 * 1024 * 1024))
        self.host._restore_clone_into(vm)
        vm.use_snapshot(None)
        self.assertEqual((vm.scratch_size, vm.scratch_tmpfs, vm.scratch_done), (0, False, False))


class ReadingsTest(HostCase):
    def test_memory_and_pressure_are_the_hosts_own_readings(self):
        (self.proc / "meminfo").write_text("MemTotal: 999 kB\nMemAvailable:   2048 kB\nBuffers: 1 kB\n")
        (self.proc / "pressure" / "memory").write_text(
            "some avg10=12.50 avg60=1.00 avg300=0.50 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
        )
        self.assertEqual(self.host.mem_available(), 2048 * 1024)
        self.assertEqual(self.host.memory_pressure(), 12.5)

    def test_a_reading_that_is_not_there_is_an_error_not_a_zero(self):
        with self.assertRaisesRegex(fcd.HostError, "meminfo_unreadable"):
            self.host.mem_available()
        (self.proc / "meminfo").write_text("MemTotal: 1 kB\n")
        with self.assertRaisesRegex(fcd.HostError, "meminfo_unreadable"):
            self.host.mem_available()
        with self.assertRaisesRegex(fcd.HostError, "pressure_unreadable"):
            self.host.memory_pressure()
        with self.assertRaisesRegex(fcd.HostError, "scratch_unreadable"):
            self.host.scratch_free()

    async def test_the_status_says_what_the_tmpfs_has(self):
        self.scratch.mkdir(parents=True)
        self.host.scratch_ok = True
        status = self.host.scratch_status()
        self.assertTrue(status["ready"])
        self.assertGreater(status["total_bytes"], 0)
        self.assertLessEqual(status["free_bytes"], status["total_bytes"])
        self.assertEqual(status["caps_bytes"], {"small": 6 * GIB, "medium": 12 * GIB, "large": 24 * GIB, "medium-lite": 6 * GIB,
                                                "fast": 6 * GIB, "medium-4c": 12 * GIB})
        self.assertEqual(status["owned"], 0)
        self.host.scratch_ok, self.host.scratch_error = False, "scratch_dir_not_mounted"
        status = self.host.scratch_status()
        self.assertEqual((status["ready"], status["error"], status["total_bytes"]), (False, "scratch_dir_not_mounted", None))


class GuestCallTest(base.VsockCase):
    """What the host says to the guest agent about scratch, over the real vsock framing."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.host.cfg.scratch = True
        self.vm.scratch_size = 64 * 1024 * 1024

    def scratch_op(self):
        return [r for r in self.requests if r["op"] == "scratch"]

    async def test_a_granted_vm_is_told_the_size_to_format_before_it_is_asked_if_it_is_ready(self):
        self.vm.scratch_want, self.vm.scratch_state = self.vm.scratch_size, "pending"
        self.results["scratch"] = {"state": "on", "bytes": self.vm.scratch_size}
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["scratch", "ready"])
        (request,) = self.scratch_op()
        self.assertEqual((request["bytes"], "reason" in request), (64 * 1024 * 1024, False))
        self.assertEqual((self.vm.scratch_state, self.vm.scratch_done), ("on", True))

    async def test_a_vm_without_a_grant_is_told_there_is_none_and_why(self):
        self.vm.scratch_state = "off:available_memory"
        self.results["scratch"] = {"state": "off", "reason": "available_memory"}
        await self.host.probe(self.vm, 2)
        (request,) = self.scratch_op()
        self.assertEqual((request["bytes"], request["reason"]), (0, "available_memory"))
        self.assertEqual(self.vm.scratch_state, "off:available_memory")

    async def test_the_guest_is_told_once_however_often_readiness_is_probed(self):
        self.vm.scratch_want = self.vm.scratch_size
        self.results["scratch"] = {"state": "on", "bytes": self.vm.scratch_size}
        self.results["ready"] = {"ready": False, "docker_ready": False}
        for _ in range(3):
            with self.assertRaises(fcd.HostError):
                await self.host.probe(self.vm, 2)  # not ready yet: the loop asks again
        self.assertEqual(len(self.scratch_op()), 1)

    async def test_a_restored_guest_is_told_after_it_has_its_own_identity(self):
        self.vm.use_snapshot(base.a_snapshot())
        self.vm.vsock = self.root / "v.sock"
        self.vm.scratch_size = 64 * 1024 * 1024
        self.vm.scratch_want = self.vm.scratch_size
        self.results["scratch"] = {"state": "on", "bytes": self.vm.scratch_size}

        def agent(request):
            if request["op"] == "reidentify":
                return {
                    **{k: request[k] for k in ("v", "id", "request_id")},
                    "op": "reidentify",
                    "ok": True,
                    "result": {
                        "id": request["new_id"], "hostname": request["hostname"], "machine_id": request["machine_id"],
                        "address": request["address"], "mac": request["mac"],
                    },
                }
            return base.VsockCase.agent(self, request)

        self.respond = agent
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["reidentify", "scratch", "ready"])
        self.assertEqual(self.scratch_op()[0]["id"], self.vm.id)

    async def test_an_agent_from_before_scratch_leaves_the_vm_on_its_image_disk(self):
        self.vm.scratch_want = self.vm.scratch_size
        self.unknown_ops = {"scratch"}
        await self.host.probe(self.vm, 2)
        self.assertEqual((self.vm.scratch_state, self.vm.scratch_want), ("off:agent_without_scratch", 0))
        self.assertEqual(self.ops(), ["scratch", "ready"])  # and the VM is ready all the same

    async def test_a_refusal_or_an_answer_that_is_not_a_mount_is_off_with_the_agents_reason(self):
        self.vm.scratch_want = self.vm.scratch_size
        self.results["scratch"] = {"state": "off", "reason": "no_drive", "bytes": self.vm.scratch_size}
        await self.host.probe(self.vm, 2)
        self.assertEqual((self.vm.scratch_state, self.vm.scratch_want), ("off:no_drive", 0))

    async def test_a_size_the_guest_did_not_confirm_is_not_a_grant(self):
        self.vm.scratch_want = self.vm.scratch_size
        self.results["scratch"] = {"state": "on", "bytes": 1}
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.vm.scratch_want, 0)
        self.assertTrue(self.vm.scratch_state.startswith("off:"))

    async def test_a_guest_that_does_not_answer_yet_is_a_failed_attempt_to_retry_not_a_decision(self):
        self.vm.scratch_want = self.vm.scratch_size
        self.respond = lambda request: None  # the connection closes without a reply
        with self.assertRaises(fcd.HostError):
            await self.host.probe(self.vm, 2)
        self.assertFalse(self.vm.scratch_done)

    async def test_with_scratch_off_the_guest_is_never_told_anything(self):
        self.host.cfg.scratch = False
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["ready"])


if __name__ == "__main__":
    unittest.main()
