#!/usr/bin/env python3
"""fcd tests: Firecracker, systemd, the network and XFS are all faked; no KVM, root or sleeps."""

import asyncio
import collections
import contextlib
import ctypes
import dataclasses
import errno
import grp
import hashlib
import importlib.util
import ipaddress
import json
import re
import os
from pathlib import Path
import shlex
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def module(name):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(name + ".py")
    )
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


fcd = module("fcd")
checks = module("live_checks")
GIB = 1024**3
GENEROUS = 20  # seconds; only bounds a hang, never a happy path
# The host's own public address in network setup tests. fcd refuses a policy whose /32 is not global, so this
# cannot be a documentation address; a public resolver's address stands in for it.
HOST_PUBLIC_IP = "1.1.1.1"


class NamesTest(unittest.TestCase):
    """fcd takes its host names from ci_names: the names.json install-fcd.sh writes beside it, else the defaults."""

    def load_copy(self, names_json=None):
        directory = tmpdir(self)
        shutil.copyfile(Path(__file__).with_name("fcd.py"), directory / "fcd.py")
        shutil.copyfile(Path(__file__).resolve().parent.parent / "ci_names.py", directory / "ci_names.py")
        if names_json is not None:
            (directory / "names.json").write_text(names_json)
        spec = importlib.util.spec_from_file_location("fcd_names_copy", directory / "fcd.py")
        copy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(copy)
        return copy

    def test_names_json_beside_it_names_the_tag_group_user_slice_and_firecracker(self):
        names = fcd.ci_names.derive("acme", {"title": "Acme"})
        copy = self.load_copy(json.dumps(names.dump()))
        self.assertEqual(copy.NAMES.dump(), names.dump())
        self.assertEqual((copy.TAP_ALIAS, copy.FW_TAG), ("acme-fcd", "acme-fcd"))
        cfg = copy.Config()
        self.assertEqual((cfg.group, cfg.vm_user, cfg.slice, cfg.firecracker),
                         ("acme", "acme", "acmeci.slice", "/usr/local/libexec/acme-fcd/firecracker"))

    def test_a_refused_names_json_stops_it_from_loading(self):
        for text in ("not json", json.dumps({"prefix": "acme"})):
            with self.subTest(text=text):
                with self.assertRaises(ValueError) as caught:
                    self.load_copy(text)
                self.assertEqual(caught.exception.code, "invalid_names_file")


def tmpdir(test, short=False):
    # Honor TMPDIR while keeping Unix sockets below 107 bytes, even for deep project scratch paths.
    path = tempfile.mkdtemp(prefix="fcd-")
    test.addCleanup(shutil.rmtree, path, True)
    if not short:
        return Path(path)
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    test.addCleanup(os.close, directory)
    return Path(f"/proc/self/fd/{directory}")


def config(root, **overrides):
    values = dict(
        root=root,
        socket=str(root / "fcd.sock"),
        group=grp.getgrgid(os.getgid()).gr_name,
        slots=4,
        # timers compressed so failure paths finish at once
        ready_deadline=5.0,
        probe_timeout=1.0,
        probe_interval=0.0,
        destroy_retry=0.0,
        destroy_reply=GENEROUS,
        stop_deadline=0.2,
        poll_interval=0.001,
        # most restore tests exercise the per-VM memory clone; the default (share) has its own
        snapshot_memory="clone",
        # never the host's /run/fcd-scratch: a sweep in a test must not reach a real daemon's files
        scratch_dir=str(root / "scratch"),
    )
    values.update(overrides)
    return fcd.Config(**values)


class FakeHost:
    """The Host interface with every effect replaced by bookkeeping.

    A step blocks on its gate when the test installs one, and `entered` lets the
    test wait for N concurrent callers without sleeping.
    """

    def __init__(self, slots_usable=None):
        self.disks, self.running, self.callbacks = set(), {}, {}
        self.memory_now = (GIB, 100 * GIB)
        self.memory_stat_now = None  # the slice's memory.stat text; read only on the working_set basis
        self.gates, self.fail_once, self.fail_always = {}, {}, {}
        self.entered, self.cond = {}, asyncio.Condition()
        self.calls, self.assigned = [], []
        self.leftover = set()
        self.inflight = {}
        self.statuses = asyncio.Queue()
        self.ready_reply = {"boot_id": "fake"}
        self.pids = iter(range(1000, 10**6))
        self.usable = slots_usable
        self.setups = 0
        # Snapshot restore: classes with a usable snapshot (class -> Snapshot) and the
        # status reported for the others.
        self.snapshots, self.restore_states = {}, {}
        self.refused = []
        self.settled = True
        self.loads = 0
        self.standbys = {}
        self.guest_memories = {}

    async def _step(self, name, vm):
        self.calls.append((name, vm.id))
        async with self.cond:
            self.entered[name] = self.entered.get(name, 0) + 1
            self.cond.notify_all()
        gate = self.gates.get(name)
        if gate is not None:
            await gate.wait()
        queue = self.fail_once.get(name)
        if queue:
            error = queue.pop(0)
            if error is not None:
                raise error
        if name in self.fail_always:
            raise self.fail_always[name]

    async def reached(self, name, count):
        async with self.cond:
            await asyncio.wait_for(
                self.cond.wait_for(lambda: self.entered.get(name, 0) >= count), GENEROUS
            )

    async def setup(self, slots):
        self.setups += 1
        self.leftover.clear()  # SystemHost.setup sweeps first
        self.disks.clear()
        self.running.clear()
        return list(slots if self.usable is None else slots[: self.usable])

    async def _in_flight(self, vm, work):
        """Like the real host: work already begun keeps running if its awaiter is
        cancelled, and destroy() waits for it before tearing the VM down."""
        worker = asyncio.ensure_future(work)
        self.inflight.setdefault(vm.id, []).append(worker)
        await asyncio.shield(worker)

    async def clone(self, vm):
        async def work():
            await self._step("clone", vm)
            self.disks.add(vm.id)

        await self._in_flight(vm, work())

    async def start(self, vm):
        async def work():
            await self._step("start", vm)
            vm.pid = next(self.pids)
            self.running[vm.id] = vm.pid

        await self._in_flight(vm, work())
        return vm.pid

    def watch(self, vm, callback):
        self.callbacks[vm.id] = callback

    def unwatch(self, vm):
        self.callbacks.pop(vm.id, None)

    async def probe(self, vm, timeout):
        await self._step("probe", vm)
        if vm.snapshot is not None and not vm.reidentified:
            vm.guest_id, vm.reidentified = vm.id, True
            vm.identity = {
                "hostname": "fc-" + vm.id[:12],
                "machine_id": vm.id,
                "address": vm.slot.guest_ip + "/30",
                "mac": vm.slot.mac,
                "urandom_first_8": vm.id[:16],
                "clock_step_ms": 5000.0,
                "vmgenid": False,
            }
        return self.ready_reply

    async def assign(self, vm, jit_config, runner_name, timeout):
        await self._step("assign", vm)
        self.assigned.append((vm.id, runner_name))
        return {"state": "starting"}

    async def status(self, vm, timeout):
        await self._step("status", vm)
        item = await self.statuses.get()  # the test decides what the runner reports
        if isinstance(item, Exception):
            raise item
        return item

    def clone_pool(self):
        return {"ready": 0, "target": 0}

    def snapshot_for(self, klass):
        return self.snapshots.get(klass)

    def restore_status(self, klass):
        if klass in self.snapshots:
            return {"state": "ready", "error": None}
        return self.restore_states.get(klass, {"state": "off", "error": None})

    def restore_settled(self):
        return self.settled

    def restore_pool(self):
        return {k: 0 for k in self.snapshots}

    def refuse_snapshot(self, klass, reason):
        self.refused.append((klass, reason))
        self.snapshots.pop(klass, None)
        self.restore_states[klass] = {"state": "refused", "error": reason}

    def take_standby(self, klass, snapshot):
        """A VMM that was started ahead of time, if the test prepared one."""
        pool = self.standbys.get(klass)
        if not pool:
            return None
        vm = pool.pop(0)
        self.watch(vm, lambda: None)
        return vm

    def standby_status(self):
        return {
            k: [{"vm": v.id, "age_s": 0.0} for v in pool]
            for k, pool in self.standbys.items()
        }

    def prepare_standby(self, cfg, klass="small"):
        """What SystemHost._make_standby leaves: a VM with its files and VMM, and no slot."""
        vm = fcd.VM(cfg, klass, None, 0.0, self.snapshots[klass])
        vm.standby, vm.pid, vm.disk_source = True, next(self.pids), "standby"
        self.disks.add(vm.id)
        self.running[vm.id] = vm.pid
        self.standbys.setdefault(klass, []).append(vm)
        return vm

    async def diagnose(self, vm):
        return {"vmm": "Running", "vcpu_states": "DD", "vcpu_major_faults": 7}

    async def load(self, vm):
        await self._step("load", vm)
        self.loads += 1

    async def destroy(self, vm):
        await asyncio.gather(*self.inflight.pop(vm.id, []), return_exceptions=True)
        await self._step("destroy", vm)
        self.running.pop(vm.id, None)
        self.disks.discard(vm.id)
        self.unwatch(vm)

    def kill(self, vm_id):
        """SIGKILL of the VMM: the pidfd watcher fires."""
        self.running.pop(vm_id)
        self.callbacks.pop(vm_id)()

    def memory(self):
        return self.memory_now

    def memory_stat(self):
        if isinstance(self.memory_stat_now, Exception):
            raise self.memory_stat_now
        return self.memory_stat_now

    def stats(self, vm):
        return {"rss_bytes": 123, "memory_current_bytes": 456, "cpu_usec": 789}

    async def guest_memory(self, vm):
        """What the guest's balloon last reported: a dict a test sets per VM, or an Exception to raise."""
        reply = self.guest_memories.get(vm.id)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def console_tail(self, vm):
        return "console tail"


class Present:
    """A client that is still connected."""

    def lost(self):
        return False


class Client:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    @classmethod
    async def open(cls, path):
        return cls(*await asyncio.open_unix_connection(path))

    def send(self, **request):
        self.writer.write(json.dumps(request).encode() + b"\n")

    async def reply(self):
        line = await asyncio.wait_for(self.reader.readline(), GENEROUS)
        return json.loads(line) if line else None

    async def call(self, **request):
        self.send(**request)
        return await self.reply()

    def close(self):
        self.writer.close()


class DaemonCase(unittest.IsolatedAsyncioTestCase):
    cfg_overrides = {}

    async def asyncSetUp(self):
        self.root = tmpdir(self)
        marker = patch.object(fcd, "RUNNER_PHASE_MARKER", self.root / "fcd-runner-phases")
        marker.start()
        self.addCleanup(marker.stop)
        self.cfg = config(self.root, **self.cfg_overrides)
        self.host = FakeHost()
        self.logs = []
        self.fcd = fcd.Fcd(
            self.cfg, self.host, logger=lambda event, **f: self.logs.append((event, f))
        )
        await self.fcd.start()
        await self.fcd.bind()
        self.addAsyncCleanup(self.fcd.shutdown)

    async def client(self):
        client = await Client.open(self.cfg.socket)
        self.addCleanup(client.close)
        return client

    async def create(self, client=None, **extra):
        client = client or await self.client()
        return await client.call(op="create", **{"class": "small"}, **extra)

    async def settled(self, vm_id):
        vm = self.fcd.vms.get(vm_id)
        if vm is not None:
            await asyncio.wait_for(vm.gone.wait(), GENEROUS)

    def assert_pool_clean(self):
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(self.fcd.free, set(self.fcd.slots))
        self.assertEqual((self.host.disks, self.host.running), (set(), {}))


class LifecycleTest(DaemonCase):
    async def test_create_assign_destroy_round_trip(self):
        client = await self.client()
        created = await self.create(client, id="c1")
        self.assertTrue(created["ok"])
        self.assertEqual(created["id"], "c1")
        self.assertEqual(created["shape"], {"vcpus": 2, "memory_gib": 8})
        vm = created["vm"]
        self.assertEqual(created["runner_name"], "fc-ci-" + vm)
        self.assertEqual(
            sorted(created["phases_ms"]), ["clone", "ready", "spawn", "total"]
        )
        listed = await client.call(op="list")
        self.assertEqual([v["state"] for v in listed["vms"]], ["ready"])

        assigned = await client.call(op="assign", vm=vm, jit_config="SECRET-JIT")
        self.assertEqual(assigned["state"], "assigned")
        self.assertEqual(self.host.assigned, [(vm, "fc-ci-" + vm)])
        again = await client.call(op="assign", vm=vm, jit_config="SECRET-JIT")
        self.assertEqual(again["error"], "bad_state")

        destroyed = await client.call(op="destroy", vm=vm)
        self.assertEqual(destroyed, {"ok": True, "vm": vm, "gone": True})
        self.assert_pool_clean()
        self.assertNotIn("SECRET-JIT", json.dumps(self.logs))

    async def test_health_and_metrics_report_per_vm_numbers(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        health = await client.call(op="health")
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["slots"], {"total": 4, "free": 3, "in_use": 1})
        self.assertEqual(health["clone_pool"], {"ready": 0, "target": 0})
        with patch.dict(fcd.CLASSES, {"small": (6, 24)}):
            metrics = await client.call(op="metrics")
        (entry,) = metrics["vms"]
        self.assertEqual(entry["vm"], vm)
        self.assertEqual((entry["rss_bytes"], entry["cpu_usec"]), (123, 789))
        self.assertEqual(entry["shape"], {"vcpus": 2, "memory_gib": 8})
        self.assertEqual(metrics["shapes"]["small"], {"vcpus": 6, "memory_gib": 24})
        self.assertEqual(metrics["shapes"]["medium"], {"vcpus": 4, "memory_gib": 16})
        self.assertIn("clone", entry["phases_ms"])
        await client.call(op="destroy", vm=vm)
        metrics = await client.call(op="metrics")
        self.assertEqual(metrics["clone_ms"]["count"], 1)
        self.assertEqual(metrics["recent"][-1]["reason"], "requested")

    async def test_metrics_carry_the_guest_memory_of_a_vm_running_a_job_and_never_fail_on_it(self):
        client = await self.client()
        running = (await self.create(client))["vm"]
        idle = (await self.create(client))["vm"]
        await client.call(op="assign", vm=running, jit_config="SECRET-JIT")
        report = {"total_bytes": 8 * GIB, "anon_bytes": 2 * GIB, "cache_bytes": 3 * GIB, "available_bytes": 6 * GIB}
        self.host.guest_memories = {running: report, idle: report}
        by_vm = {v["vm"]: v for v in (await client.call(op="metrics"))["vms"]}
        self.assertEqual(by_vm[running]["guest"], report)
        self.assertNotIn("guest", by_vm[idle])  # a VM with no job is not read
        self.assertEqual(by_vm[running]["rss_bytes"], 123)  # the rest of the entry is as it was
        for unreadable in (None, RuntimeError("balloon gone")):
            with self.subTest(unreadable=repr(unreadable)):
                self.host.guest_memories = {running: unreadable}
                reply = await client.call(op="metrics")
                self.assertTrue(reply["ok"])
                self.assertNotIn("guest", {v["vm"]: v for v in reply["vms"]}[running])

    async def test_destroy_of_unknown_vm_is_a_no_op(self):
        reply = await (await self.client()).call(op="destroy", vm="0" * 32)
        self.assertEqual(reply, {"ok": True, "vm": "0" * 32, "gone": True})

    async def test_slot_is_reused_after_destroy(self):
        client = await self.client()
        first = await self.create(client)
        await client.call(op="destroy", vm=first["vm"])
        second = await self.create(client)
        self.assertEqual(second["slot"], first["slot"])
        self.assertEqual(second["guest_ip"], first["guest_ip"])

    async def test_assign_failure_destroys_the_vm(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        self.host.fail_once["assign"] = [fcd.HostError("guest_refused:launch")]
        reply = await client.call(op="assign", vm=vm, jit_config="SECRET-JIT")
        self.assertEqual(reply["error"], "assign_failed")
        self.assert_pool_clean()
        self.assertNotIn("SECRET-JIT", json.dumps(self.logs))

    async def test_assign_validates_its_input(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        for fields, error in (
            ({"vm": "nope", "jit_config": "x"}, "bad_request"),
            ({"vm": vm, "jit_config": ""}, "bad_request"),
            (
                {"vm": vm, "jit_config": "x", "runner_name": "fc-ci-other"},
                "bad_request",
            ),
            ({"vm": "1" * 32, "jit_config": "x"}, "unknown_vm"),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(
                    (await client.call(op="assign", **fields))["error"], error
                )
        self.assertEqual(self.host.assigned, [])


class LifecycleOwnerTest(DaemonCase):
    """Each VM has one creator; a destroy cancels it and waits for work in flight."""

    async def destroy_during(self, step):
        self.host.gates[step] = asyncio.Event()
        creator, destroyer = await self.client(), await self.client()
        creator.send(op="create", **{"class": "small"})
        await self.host.reached(step, 1)
        (vm,) = self.fcd.vms.values()
        self.assertEqual(vm.state, "creating")  # visible in `list`, so destroyable
        destroyer.send(op="destroy", vm=vm.id)
        created = await creator.reply()
        self.assertEqual((created["ok"], created["error"]), (False, "destroyed"))
        # The destroy cannot finish while the clone/start is still in flight;
        # releasing it must not leave a disk or a VMM behind.
        self.host.gates[step].set()
        self.assertEqual((await destroyer.reply())["gone"], True)
        self.assert_pool_clean()
        return vm

    async def test_destroy_while_cloning(self):
        await self.destroy_during("clone")
        self.assertNotIn("start", self.host.entered)  # no VMM after the destroy

    async def test_destroy_while_starting(self):
        await self.destroy_during("start")

    async def test_destroy_while_waiting_for_the_guest(self):
        await self.destroy_during("probe")

    async def test_a_freed_slot_is_not_reused_until_the_old_vmm_is_gone(self):
        vm = await self.destroy_during("start")
        self.assertIn(vm.slot.index, self.fcd.free)
        self.assertEqual(self.host.running, {})
        self.assertTrue((await self.create())["ok"])

    async def test_a_create_destroyed_by_its_lifetime_reports_the_failure(self):
        self.host.gates["clone"] = asyncio.Event()
        client = await self.client()
        client.send(op="create", **{"class": "small"})
        await self.host.reached("clone", 1)
        (vm,) = self.fcd.vms.values()
        self.fcd._expired(vm)
        self.assertEqual((await client.reply())["error"], "destroyed")
        self.host.gates["clone"].set()
        await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        self.assert_pool_clean()
        self.assertEqual(self.fcd.recent[-1]["reason"], "max_lifetime")


class UnassignedTest(DaemonCase):
    async def test_a_ready_vm_nobody_assigns_is_destroyed(self):
        vm = self.fcd.vms[(await self.create())["vm"]]
        self.assertFalse(vm.idle_timer.cancelled())  # armed once the VM is ready
        self.fcd._unassigned(vm)
        await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        self.assert_pool_clean()
        self.assertEqual(self.fcd.recent[-1]["reason"], "unassigned_timeout")
        self.assertEqual(self.fcd.counters["failed"], {"unassigned_timeout": 1})

    async def test_assign_cancels_the_deadline(self):
        client = await self.client()
        vm = self.fcd.vms[(await self.create(client))["vm"]]
        await client.call(op="assign", vm=vm.id, jit_config="x")
        self.assertTrue(vm.idle_timer.cancelled())
        self.fcd._unassigned(vm)  # a stale firing is harmless
        self.assertIsNone(vm.destroy_task)

    async def test_the_deadline_is_cancelled_with_the_vm(self):
        client = await self.client()
        vm = self.fcd.vms[(await self.create(client))["vm"]]
        await client.call(op="destroy", vm=vm.id)
        self.assertTrue(vm.idle_timer.cancelled())


def cached_marker_problem(path, expected):
    # Probe the kernel independently of fcd. lstat alone can succeed even
    # when openat2 refuses a cached walk (including a same-device bind mount).
    syscall = ctypes.CDLL(None, use_errno=True).syscall
    resolve = 0x01 | 0x04 | 0x20  # NO_XDEV | NO_SYMLINKS | CACHED
    how = (ctypes.c_uint64 * 3)(os.O_PATH | os.O_CLOEXEC, 0, resolve)
    fd = syscall(437, -100, os.fsencode(path), how, ctypes.sizeof(how))
    if fd < 0:
        return "openat2 " + errno.errorcode.get(ctypes.get_errno(), "unknown errno")
    try:
        statx = {"x86_64": 332, "aarch64": 291}[os.uname().machine]
        data = ctypes.create_string_buffer(256)
        mask = 0x18f  # TYPE | MODE | NLINK | UID | CTIME | INO
        if syscall(statx, fd, b"", 0x1000 | 0x4000, mask, data):  # EMPTY_PATH | DONT_SYNC
            return "statx " + errno.errorcode.get(ctypes.get_errno(), "unknown errno")
        missing = mask & ~struct.unpack_from("=I", data)[0]
        if missing:
            return f"statx missing={missing:#x}"
        device = os.makedev(*struct.unpack_from("=II", data, 136))
        ino, = struct.unpack_from("=Q", data, 32)
        sec, ns = struct.unpack_from("=qI", data, 96)
        if (device, ino, sec * 10**9 + ns) != (expected.st_dev, expected.st_ino, expected.st_ctime_ns):
            return "statx identity changed"
        mode, = struct.unpack_from("=H", data, 28)
        nlink, uid = struct.unpack_from("=II", data, 16)
        if (mode, nlink, uid) != (expected.st_mode, expected.st_nlink, expected.st_uid):
            return "statx permissions or link count changed"
    finally:
        os.close(fd)
    return None


BASE_FILES_MARKER = Path("/var/lib/dpkg/info/base-files.md5sums")


def linux_marker_fixture(modules=(unittest, dataclasses, json), probe=cached_marker_problem):
    # Choose once, before assignment, so a daemon failure can never trigger a retry or a skip.
    failures = []
    trusted_source = False
    for module in (*modules, None):
        if module is None:
            if not trusted_source:
                return None  # e.g. a user-owned Python installation
            # The loaded sources can all share an uncached ancestor. Borrow only
            # metadata of the distribution's base-files package on Debian systems.
            name, marker = "base-files", BASE_FILES_MARKER
        else:
            name = module.__name__
            marker = Path(getattr(module, "__file__", None) or "")
        if not marker.is_absolute() or (module is not None and marker.suffix != ".py"):
            failures.append(f"{name} no source path")
            continue
        parents = list(reversed(marker.parents))
        metadata = {}
        try:
            for path in [*parents, marker]:
                metadata[path] = path.lstat()
        except OSError as exc:
            stage = "leaf" if path == marker else f"parent[{parents.index(path)}]"
            failures.append(f"{name} {stage} lstat {errno.errorcode.get(exc.errno, 'unknown errno')}")
            continue
        info = metadata[marker]
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and all(stat.S_ISDIR(metadata[p].st_mode) for p in parents)
                and all(m.st_dev == info.st_dev and m.st_uid == 0 and not m.st_mode & 0o022
                        for m in metadata.values())):
            failures.append(f"{name} untrusted metadata")
            continue

        trusted_source = True
        # Check both directory walks against the same independent snapshot.
        before = [(f"before[{i}]", p) for i, p in enumerate(parents)]
        after = [(f"after[{i}]", p) for i, p in enumerate(parents)]
        for stage, path in [*before, ("leaf", marker), *after]:
            problem = probe(path, metadata[path])
            if problem:
                failures.append(f"{name} {stage} {problem}")
                break
        else:
            return marker, (info.st_dev, info.st_ino, info.st_ctime_ns), failures
    raise AssertionError("no cached Linux marker fixture: " + ", ".join(failures))


class MarkerFixtureTest(unittest.TestCase):
    def test_marker_fixture_requires_a_cached_leaf_and_stable_parents(self):
        modules = [SimpleNamespace(__name__=name, __file__=f"/{name}.py") for name in ("first", "second")]
        directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_dev=1)
        file = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0, st_dev=1,
                               st_nlink=1, st_ino=2, st_ctime_ns=3)

        def probe(path, info):
            if path == Path("/first.py"):
                return "openat2 EAGAIN"
            return None

        with patch.object(Path, "lstat", lambda path: directory if path == Path("/") else file):
            self.assertEqual(linux_marker_fixture(modules, probe),
                             (Path("/second.py"), (1, 2, 3), ["first leaf openat2 EAGAIN"]))
            with self.assertRaisesRegex(AssertionError, r"first leaf openat2 EAGAIN, second after\[0\]"):
                results = iter([None, "openat2 EAGAIN", None, None, "statx identity changed"])
                linux_marker_fixture(modules, lambda path, info: next(results))
            file.st_uid = 1
            self.assertIsNone(linux_marker_fixture(modules, lambda *_: self.fail("untrusted fixture probed")))

    def test_shared_uncached_parent_requires_an_independently_cached_marker(self):
        shared = Path("/usr")
        modules = [SimpleNamespace(__name__=m.__name__, __file__=shared / f"{m.__name__}.py")
                   for m in (unittest, dataclasses, json)]
        failures = [f"{m.__name__} before[1] openat2 EAGAIN" for m in modules]
        marker = BASE_FILES_MARKER
        parents = list(reversed(marker.parents))
        directory = dict(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_dev=1)
        regular = dict(st_mode=stat.S_IFREG | 0o644, st_uid=0, st_dev=1, st_nlink=1)
        source = SimpleNamespace(**regular, st_ino=2, st_ctime_ns=3)
        leaf = SimpleNamespace(**regular, st_ino=4, st_ctime_ns=5)
        metadata = {p: SimpleNamespace(**directory) for p in [shared, *parents]}
        metadata.update({m.__file__: source for m in modules})
        metadata[marker] = leaf
        calls = []

        def lstat(path):
            if path not in metadata:
                raise FileNotFoundError(errno.ENOENT, "missing")
            return metadata[path]

        def probe(path, expected):
            calls.append(path)
            self.assertIs(expected, metadata[path])
            if path == shared:
                return "openat2 EAGAIN"

        with patch.object(Path, "lstat", lstat):
            with patch.object(source, "st_uid", 1):
                self.assertIsNone(linux_marker_fixture(modules, probe))
                self.assertEqual(calls, [])
            self.assertEqual(linux_marker_fixture(modules, probe), (marker, (1, 4, 5), failures))
            self.assertEqual(calls, [Path("/"), shared] * 3 + [*parents, marker, *parents])

            def unavailable(reason, check=probe):
                calls.clear()
                with self.assertRaises(AssertionError) as caught:
                    linux_marker_fixture(modules, check)
                self.assertEqual(str(caught.exception), "no cached Linux marker fixture: "
                                 + ", ".join([*failures, f"base-files {reason}"]))

            unavailable("before[1] openat2 EAGAIN",
                        lambda p, info: "openat2 EAGAIN" if p == parents[1] else probe(p, info))
            unavailable("leaf statx identity changed",
                        lambda p, info: "statx identity changed" if p == marker else probe(p, info))
            unavailable("after[1] statx identity changed",
                        lambda p, info: "statx identity changed" if p == parents[1] and marker in calls
                        else probe(p, info))
            for path, field, value in (
                (marker, "st_nlink", 2),
                (marker, "st_uid", 1),
                (marker, "st_mode", stat.S_IFLNK | 0o644),
                (parents[1], "st_mode", stat.S_IFDIR | 0o775),
                (parents[1], "st_mode", stat.S_IFLNK | 0o755),
                (parents[1], "st_dev", 2),
            ):
                with self.subTest(path=path, field=field, value=value), patch.object(metadata[path], field, value):
                    unavailable("untrusted metadata")
                    self.assertEqual(calls, [Path("/"), shared] * 3)
            del metadata[marker]
            unavailable("leaf lstat ENOENT")


class RunnerExitTest(DaemonCase):
    cfg_overrides = {"status_interval": 0.0}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.host.ready_reply.update(ready=True, runner_phases=True)
        if not hasattr(socket, "SO_PEERCRED"):
            self.fcd.peer_allowed = lambda sock: True  # Linux peer credentials are unavailable here

    async def assigned_vm(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        await client.call(op="assign", vm=vm, jit_config="x")
        return client, self.fcd.vms[vm]

    epoch_ms = 1_704_067_200_000

    def recording(self):
        # Use a private directory and simulate the trusted settings hierarchy.
        marker = fcd.RUNNER_PHASE_MARKER

        def root_metadata(path):
            if path in marker.parent.parents:
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0,
                                       st_dev=1, st_ino=1, st_ctime_ns=1)
            info = path.lstat()
            if path in (marker, marker.parent):
                return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink,
                                       st_dev=info.st_dev, st_ino=info.st_ino, st_ctime_ns=info.st_ctime_ns)
            return info

        for p in (patch.object(fcd, "_phase_metadata", root_metadata),
                  patch.object(fcd.time, "time", return_value=self.epoch_ms // 1000)):
            p.start()
            self.addCleanup(p.stop)
        marker.touch(mode=0o600)
        return marker

    def events(self):
        return [data for name, data in self.logs if name == "runner_phases"]

    async def test_marker_created_under_a_newly_writable_directory_cannot_enroll(self):
        marker = self.recording()
        marker.unlink()
        original = marker.parent.stat().st_mode
        before = fcd._phase_metadata
        changed = False

        def intervening_creation(path):
            nonlocal changed
            info = before(path)
            if path == marker.parent and not changed:
                changed = True
                path.chmod(0o770)
                marker.touch(mode=0o600)
            return info

        try:
            with patch.object(fcd, "_phase_metadata", intervening_creation):
                _, vm = await self.assigned_vm()
        finally:
            marker.parent.chmod(original)
        self.assertTrue(changed)
        self.assertIsNone(vm.runner_phase_marker)
        self.host.statuses.put_nowait({"state": "terminal", "exit_code": 0})
        await self.settled(vm.id)
        self.assertEqual(self.events(), [])

    async def test_cached_metadata_matches_the_real_linux_root_or_fails_closed_on_other_targets(self):
        root = Path("/")
        if fcd.sys.platform == "linux" and os.uname().machine in ("x86_64", "aarch64"):
            expected = root.stat()
            actual = fcd._phase_metadata(root)
            self.assertTrue(os.path.samestat(expected, actual))
            for field in ("st_mode", "st_uid", "st_nlink", "st_ctime_ns"):
                self.assertEqual(getattr(actual, field), getattr(expected, field), field)
            if Path("/proc").stat().st_dev != expected.st_dev:
                with self.assertRaises(OSError):
                    fcd._phase_metadata(Path("/proc"))
        else:
            with self.assertRaises(OSError):
                fcd._phase_metadata(root)

    @unittest.skipUnless(fcd.sys.platform == "linux" and os.uname().machine in ("x86_64", "aarch64"),
                         "requires native Linux marker metadata")
    async def test_linux_marker_enrollment_and_revocation_through_the_control_socket(self):
        fixture = linux_marker_fixture()
        if fixture is None:
            print("fcd Linux marker socket check unavailable without a trusted stdlib fixture", flush=True)
            self.skipTest("no trusted stdlib fixture")
        marker, identity, failures = fixture
        kind = "base-files" if marker == BASE_FILES_MARKER else "stdlib"
        print(f"fcd Linux marker cached leaf and {len(marker.parents)} parents stable, source={kind}, "
              f"rejected={len(failures)} ({', '.join(failures) or 'none'})", flush=True)
        missing = marker.with_name(".missing-fcd-runner-phases-test")
        with self.assertRaises(FileNotFoundError):
            missing.lstat()

        expected = []
        for revoke in (False, True):
            count = self.host.entered.get("status", 0)
            with patch.object(fcd, "RUNNER_PHASE_MARKER", marker):
                client, vm = await self.assigned_vm()
                self.assertEqual(vm.state, "assigned")
                self.assertEqual(vm.runner_phase_marker, identity)
                sample = [["worker_exit", int(fcd.time.time()) * 1000]]
                self.host.statuses.put_nowait({"state": "running", "phases": sample})
                await self.host.reached("status", count + 2)
                self.assertEqual(vm.runner_phases, sample)
                self.assertEqual(self.events(), expected)
                with patch.object(fcd, "RUNNER_PHASE_MARKER", missing if revoke else marker):
                    self.assertTrue((await client.call(op="destroy", vm=vm.id))["gone"])
            if not revoke:
                expected.append({"vm": vm.id, "phases": sample, "truncated": False})
            self.assertEqual(self.events(), expected)
            self.assertEqual((vm.runner_phase_marker, vm.runner_phases), (None, []))
            self.assertEqual([op for op, _ in self.host.calls][-3:], ["status", "status", "destroy"])
            self.assert_pool_clean()
        print("fcd Linux marker socket identity matched, enabled events=1, revoked events=0, cleanup passed",
              flush=True)

    async def test_marker_on_a_separate_mount_fails_closed_without_a_blocking_fallback(self):
        calls = []

        def lookup(number, parent, path, how, size):
            calls.append((number, tuple(how)))
            return -1  # openat2 refuses a mount crossing or uncached lookup

        with patch.object(fcd, "sys", SimpleNamespace(platform="linux")), \
                patch.object(os, "uname", return_value=SimpleNamespace(machine="x86_64")), \
                patch.object(os, "O_PATH", 0o10000000, create=True), \
                patch.object(fcd.ctypes, "CDLL", return_value=SimpleNamespace(syscall=lookup)), \
                patch.object(Path, "lstat", side_effect=AssertionError) as fallback:
            self.assertIsNone(fcd.runner_phase_marker())
            self.assertEqual(calls, [(437, (os.O_PATH | os.O_CLOEXEC, 0, 0x01 | 0x04 | 0x20))])
            fallback.assert_not_called()

    async def test_cached_path_must_not_trigger_a_synchronous_attribute_refresh(self):
        # A cached path need not have cached attributes. Only statx with
        # AT_STATX_DONT_SYNC can use this fixture without entering the refresh.
        closed, refresh = [], []
        local = SimpleNamespace(**vars(os))
        local.O_PATH, local.close = 0o10000000, closed.append
        local.uname = lambda: SimpleNamespace(machine="x86_64")
        local.fstat = lambda fd: refresh.append(fd)

        def syscall(number, *args):
            if number == 437:
                return 123
            fd, name, flags, mask, data = args
            self.assertEqual((number, fd, name), (332, 123, b""))
            if flags != 0x1000 | 0x4000:
                refresh.append(fd)
                return -1
            if not available:
                return -1
            fcd.struct.pack_into("=I", data, 0, 0x18f)
            fcd.struct.pack_into("=II", data, 16, 1, 0)
            fcd.struct.pack_into("=H", data, 28, stat.S_IFREG | 0o600)
            fcd.struct.pack_into("=Q", data, 32, 77)
            fcd.struct.pack_into("=qI", data, 96, 1234, 567)
            return 0

        with patch.object(fcd, "sys", SimpleNamespace(platform="linux")), patch.object(fcd, "os", local), \
                patch.object(fcd.ctypes, "CDLL", return_value=SimpleNamespace(syscall=syscall)):
            available = False
            self.assertIsNone(fcd.runner_phase_marker())
            self.assertEqual(refresh, [])
            available = True
            info = fcd._phase_metadata(fcd.RUNNER_PHASE_MARKER)
            self.assertEqual(refresh, [])
            self.assertEqual(closed, [123, 123])
            self.assertEqual((info.st_ino, info.st_ctime_ns), (77, 1234000000567))

    async def test_only_safe_marker_metadata_enables_recording(self):
        self.assertIsNone(fcd.runner_phase_marker())
        marker = self.recording()
        self.assertIsNotNone(fcd.runner_phase_marker())
        with patch.object(fcd, "_phase_metadata", return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=1)):
            self.assertIsNone(fcd.runner_phase_marker())
        parent = fcd._phase_metadata(marker.parent)
        untrusted = SimpleNamespace(st_uid=1, st_nlink=1, st_mode=stat.S_IFREG | 0o600,
                                    st_dev=1, st_ino=2, st_ctime_ns=3)
        with patch.object(fcd, "_phase_metadata", side_effect=[parent] * len(marker.parents) + [untrusted]):
            self.assertIsNone(fcd.runner_phase_marker())
        for kind in (stat.S_IFDIR | 0o777, stat.S_IFLNK | 0o755):
            with patch.object(fcd, "_phase_metadata", side_effect=[parent, SimpleNamespace(st_uid=0, st_mode=kind)]):
                self.assertIsNone(fcd.runner_phase_marker())
        marker.chmod(0o620)
        self.assertIsNone(fcd.runner_phase_marker())
        marker.chmod(0o600)
        os.link(marker, self.root / "other")
        self.assertIsNone(fcd.runner_phase_marker())
        marker.unlink()
        marker.symlink_to(self.root / "other")
        self.assertIsNone(fcd.runner_phase_marker())
        marker.unlink()
        os.mkfifo(marker)
        with patch("builtins.open", side_effect=AssertionError), patch.object(os, "open", side_effect=AssertionError):
            self.assertIsNone(fcd.runner_phase_marker())
        marker.unlink()
        marker.mkdir()
        self.assertIsNone(fcd.runner_phase_marker())

    async def test_invalidation_in_flight_discards_evidence_and_a_new_marker_cannot_reenroll(self):
        marker = self.recording()
        _, vm = await self.assigned_vm()
        sample = [["queue_shutdown", self.epoch_ms]]
        self.host.statuses.put_nowait({"state": "running", "phases": sample})
        await self.host.reached("status", 2)
        self.assertEqual(vm.runner_phases, sample)
        marker.chmod(0o622)
        self.host.statuses.put_nowait({"state": "running", "phases": sample})
        await self.host.reached("status", 3)
        self.assertEqual(vm.runner_phases, [])
        self.assertIsNone(vm.runner_phase_marker)
        marker.chmod(0o600)
        with patch.object(fcd, "runner_phase_marker") as check:
            self.host.statuses.put_nowait({"state": "terminal", "phases": sample})
            await self.settled(vm.id)
            check.assert_not_called()
        self.assertEqual(self.events(), [])
        self.assert_pool_clean()

    async def test_terminal_trace_is_separate_from_status_exit_and_recent(self):
        self.recording()
        client, vm = await self.assigned_vm()
        sample = [["queue_shutdown", self.epoch_ms], ["completion_attempt", self.epoch_ms]]
        self.host.statuses.put_nowait({"state": "running", "phases": sample})
        await self.host.reached("status", 2)
        self.assertEqual(vm.runner_phases, sample)
        for op in ("list", "metrics", "health"):
            reply = await client.call(op=op)
            self.assertTrue(reply["ok"])
            self.assertNotIn("queue_shutdown", json.dumps(reply))
        final = sample + [["run_service_retry_error", self.epoch_ms], ["worker_exit", self.epoch_ms]]
        status = {"state": "terminal", "exit_code": 1, "signal": None, "result": "exit-code"}
        self.host.statuses.put_nowait({**status, "vm": "guest-id", "phases": final})
        await self.settled(vm.id)
        self.assertEqual(self.events(), [{"vm": vm.id, "phases": final, "truncated": False}])
        self.assertEqual(vm.runner_phases, [])
        self.assertIn(("runner_exited", {"vm": vm.id, **status}), self.logs)
        recent = (await client.call(op="metrics"))["recent"]
        self.assertEqual(recent[-1]["runner"], status)
        self.assertNotIn("worker_exit", json.dumps(recent))
        self.assertEqual([op for op, _ in self.host.calls][-3:], ["status", "status", "destroy"])
        self.assert_pool_clean()

    async def test_recording_off_and_removal_between_status_and_destroy(self):
        sample = [["worker_exit", self.epoch_ms]]
        for enabled in (False, True):
            marker = self.recording() if enabled else None
            count = self.host.entered.get("status", 0)
            client, vm = await self.assigned_vm()
            self.host.statuses.put_nowait({"state": "running", "phases": sample})
            await self.host.reached("status", count + 2)
            self.assertEqual(vm.runner_phases, sample if enabled else [])
            if marker:
                marker.unlink()
            self.assertTrue((await client.call(op="destroy", vm=vm.id))["gone"])
            self.assertEqual(vm.runner_phases, [])
            self.assertEqual(self.events(), [])
            self.assert_pool_clean()

    async def test_reenabled_marker_does_not_publish_an_old_recording(self):
        marker = self.recording()
        client, vm = await self.assigned_vm()
        self.host.statuses.put_nowait({"state": "running", "phases": [["worker_exit", self.epoch_ms]]})
        await self.host.reached("status", 2)
        marker.rename(self.root / "retired")
        marker.touch(mode=0o600)
        await client.call(op="destroy", vm=vm.id)
        self.assertEqual(self.events(), [])
        self.assertEqual(vm.runner_phases, [])

    async def test_off_or_incapable_jobs_never_check_again_or_accept_unsolicited_phases(self):
        for fields in ({"runner_phases": True}, {}, *({"runner_phases": x} for x in (False, 1, "true", [], None))):
            self.host.ready_reply = {"ready": True, **fields}
            with patch.object(fcd, "runner_phase_marker", return_value=None) as marker:
                _, vm = await self.assigned_vm()
                expected = int(fields.get("runner_phases") is True)
                self.assertEqual(marker.call_count, expected)
                marker.return_value = (1, 2, 3)
                self.host.statuses.put_nowait({"state": "running"})
                self.host.statuses.put_nowait({"state": "terminal", "exit_code": 0,
                                               "phases": [["worker_exit", int(fcd.time.time()) * 1000]]})
                await self.settled(vm.id)
                self.assertEqual(marker.call_count, expected)
                self.assertEqual((self.events(), vm.runner_phases), ([], []))
                self.assertEqual(self.fcd.recent[-1]["reason"], "runner_exited")
                self.assert_pool_clean()

    async def test_missing_and_invalid_batches_preserve_status_and_last_valid_sample(self):
        self.recording()
        client, vm = await self.assigned_vm()
        self.host.statuses.put_nowait({"state": "terminal", "exit_code": 0})
        await self.settled(vm.id)
        self.assertEqual(self.events(), [{"vm": vm.id, "phases": [], "truncated": True}])
        client, vm = await self.assigned_vm()
        t = self.epoch_ms
        sample = [["files_drained", t]]
        self.host.statuses.put_nowait({"state": "running", "phases": sample})
        secret = "https://example.com/fake-secret"
        bad = [
            None, {}, secret, [], [secret], [{"worker_exit": t}], [[[], t]], [["worker_exit"]],
            [["worker_exit", t, secret]], [[secret, t]], [["worker_exit", t]] * 33,
            [["worker_exit", t], ["console_drained", t - 1000]], [["ack", t]],
            *[[["worker_exit", value]] for value in (True, False, 0, 10**100, -1, t - 86400000,
                                                     t + 6000, t + 1, float(t), str(t), [t], {}, secret)],
        ]
        for raw in bad:
            self.assertIsNone(fcd.validated_runner_phases(raw, 1))
            self.host.statuses.put_nowait({"state": "running", "phases": raw})
        self.host.statuses.put_nowait({"state": "terminal", "result": "timeout", "phases": [
            ["worker_exit", t], [secret, t]]})
        await self.settled(vm.id)
        self.assertEqual(self.events()[-1], {"vm": vm.id, "phases": sample, "truncated": True})
        self.assertEqual(self.fcd.recent[-1]["runner"]["result"], "timeout")
        self.assertNotIn(secret, json.dumps([self.logs, await client.call(op="metrics")]))
        self.assertEqual(self.host.entered["status"], len(bad) + 3)
        self.assert_pool_clean()

    async def test_late_exit_after_concurrent_destroy_cannot_replace_the_last_sample(self):
        self.recording()
        sample = [["timeline_drained", self.epoch_ms]]
        status = self.host.status

        async def late(vm, timeout):
            self.assertEqual(timeout, self.cfg.probe_timeout)
            try:
                return await status(vm, timeout)
            except asyncio.CancelledError:
                return {"state": "terminal", "phases": sample + [["worker_exit", self.epoch_ms]]}

        self.host.status = late
        client, vm = await self.assigned_vm()
        self.host.statuses.put_nowait({"state": "running", "phases": sample})
        self.host.statuses.put_nowait(fcd.HostError("guest_unreachable:TimeoutError"))
        await self.host.reached("status", 3)
        self.host.fail_once["destroy"] = [fcd.HostError("busy")]
        self.host.gates["destroy"] = asyncio.Event()
        client.send(op="destroy", vm=vm.id)
        await self.host.reached("destroy", 1)
        task = vm.destroy_task
        self.assertIs(self.fcd._start_destroy(vm, "max_lifetime"), task)
        self.host.gates["destroy"].set()
        self.assertTrue((await client.reply())["gone"])
        self.assertTrue((await client.call(op="destroy", vm=vm.id))["gone"])
        self.assertEqual(self.events(), [{"vm": vm.id, "phases": sample, "truncated": True}])
        self.assertEqual((vm.runner["state"], vm.runner_phases), ("running", []))
        self.assertNotIn("runner_exited", [name for name, _ in self.logs])
        self.assertEqual([op for op, _ in self.host.calls][-5:], ["status"] * 3 + ["destroy"] * 2)
        self.assert_pool_clean()

    async def test_observation_and_log_failures_do_not_change_cleanup(self):
        self.recording()
        _, vm = await self.assigned_vm()
        log = self.fcd.log

        def broken(event, **fields):
            if event == "runner_phases":
                raise OSError("fake-secret")
            log(event, **fields)

        self.fcd.log = broken
        with patch.object(fcd, "validated_runner_phases", side_effect=ValueError("fake-secret")):
            self.host.statuses.put_nowait({"state": "terminal", "result": "timeout"})
            await self.settled(vm.id)
        self.assertEqual(self.fcd.recent[-1]["reason"], "runner_exited")
        self.assertEqual([op for op, _ in self.host.calls][-2:], ["status", "destroy"])
        self.assertNotIn("fake-secret", json.dumps(self.logs))
        self.assert_pool_clean()

    async def test_vm_is_destroyed_when_its_runner_exits(self):
        client, vm = await self.assigned_vm()
        self.host.statuses.put_nowait({"state": "running", "pid": 7})
        await self.host.reached("status", 2)  # polled again after "running"
        self.assertEqual((await client.call(op="list"))["vms"][0]["runner"], "running")
        self.host.statuses.put_nowait(
            {"state": "terminal", "exit_code": 0, "signal": None, "result": "success"}
        )
        await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        self.assert_pool_clean()
        recent = self.fcd.recent[-1]
        self.assertEqual(recent["reason"], "runner_exited")
        self.assertEqual(
            (recent["runner"]["exit_code"], recent["runner"]["result"]), (0, "success")
        )

    async def test_an_unreachable_or_uncertain_agent_is_not_a_dead_runner(self):
        client, vm = await self.assigned_vm()
        self.host.statuses.put_nowait(fcd.HostError("guest_unreachable:TimeoutError"))
        self.host.statuses.put_nowait({"state": "uncertain"})
        await self.host.reached("status", 3)
        self.assertIsNone(vm.destroy_task)
        self.assertEqual(vm.state, "assigned")
        self.assertEqual((await client.call(op="destroy", vm=vm.id))["gone"], True)
        self.assertTrue(vm.monitor.done())  # polling stops with the VM


class ConcurrencyTest(DaemonCase):
    cfg_overrides = {"slots": 128}

    async def test_seventy_creates_run_in_parallel_then_seventy_destroys(self):
        # Every create must be inside start() at once before any may finish; a
        # serial implementation would never get 70 callers there.
        self.host.gates["start"] = asyncio.Event()
        clients = [await self.client() for _ in range(70)]
        creates = [asyncio.ensure_future(self.create(c)) for c in clients]
        await self.host.reached("start", 70)
        self.host.gates["start"].set()
        replies = await asyncio.gather(*creates)

        self.assertTrue(all(r["ok"] for r in replies), replies)
        self.assertEqual(len({r["vm"] for r in replies}), 70)
        self.assertEqual(len({r["slot"] for r in replies}), 70)
        self.assertEqual(len({r["guest_ip"] for r in replies}), 70)
        self.assertEqual(len(self.host.running), 70)

        self.host.gates["destroy"] = asyncio.Event()
        destroys = [
            asyncio.ensure_future(c.call(op="destroy", vm=r["vm"]))
            for c, r in zip(clients, replies, strict=True)
        ]
        await self.host.reached("destroy", 70)
        self.host.gates["destroy"].set()
        results = await asyncio.gather(*destroys)
        self.assertTrue(all(r["gone"] for r in results))
        self.assert_pool_clean()

    async def test_one_connection_can_pipeline_requests(self):
        client = await self.client()
        for n in range(5):
            client.send(op="create", id=n, **{"class": "small"})
        replies = [await client.reply() for _ in range(5)]
        self.assertEqual(sorted(r["id"] for r in replies), list(range(5)))
        self.assertTrue(all(r["ok"] for r in replies))


def memory_stat(inactive_gib, dirty_gib=0, writeback_gib=0):
    return (
        f"anon {50 * GIB}\nfile {80 * GIB}\nactive_file {GIB}\ninactive_file {int(inactive_gib * GIB)}\n"
        f"file_dirty {int(dirty_gib * GIB)}\nfile_writeback {int(writeback_gib * GIB)}\n"
    )


class AdmitMemoryBasisTest(DaemonCase):
    """The memory half of _admit on each FCD_ADMIT_MEMORY_BASIS, read from a fixture cgroup through
    SystemHost's own readers, for a real create and for a warm build."""

    cfg_overrides = {"slots": 24, "warm_headroom": 4}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cgroups = tmpdir(self) / "cgroup"
        self.slice = self.cgroups / self.cfg.slice
        self.slice.mkdir(parents=True)
        reader = fcd.SystemHost(self.cfg, FakeRunner(), self.cgroups, self.root)
        self.host.memory, self.host.memory_stat = reader.memory, reader.memory_stat
        self.addCleanup(self.fcd.vms.clear)

    def cgroup(self, current_gib, high_gib=100, stat=None):
        (self.slice / "memory.current").write_text(f"{int(current_gib * GIB)}\n")
        (self.slice / "memory.high").write_text(f"{int(high_gib * GIB)}\n")
        if stat is None:
            (self.slice / "memory.stat").unlink(missing_ok=True)
        else:
            (self.slice / "memory.stat").write_text(stat)

    def decide(self, basis, warm):
        """(admitted, refusal detail) for the next create on `basis`."""
        self.started_on(basis)
        try:
            self.fcd._admit("small", warm)
        except fcd.ApiError as e:
            self.assertEqual(e.code, "capacity")
            return False, e.detail
        return True, None

    def started_on(self, basis):
        """As if fcd had started with FCD_ADMIT_MEMORY_BASIS=basis (it is read once, at startup)."""
        self.fcd.cfg.admit_memory_basis = self.fcd.counters["admit_memory"]["basis"] = basis

    def creating(self, n):
        """n VMs still booting, each holding a boot allowance."""
        self.fcd.vms.clear()
        for i in range(n):
            self.fcd.vms[f"booting-{i}"] = type("Booting", (), {"state": "creating"})()

    def test_current_basis_decides_exactly_as_before_and_never_reads_memory_stat(self):
        reads = []
        stat_reader = self.host.memory_stat
        self.host.memory_stat = lambda: reads.append(1) or stat_reader()
        reserve = int(self.cfg.boot_reserve_gib * GIB)
        for current_gib in (1, 60, 90, 94, 94.5, 95, 98, 99, 100, 120):
            for pending in (0, 3):
                for warm in (False, True):
                    with self.subTest(current=current_gib, pending=pending, warm=warm):
                        self.cgroup(current_gib, stat=memory_stat(inactive_gib=80))
                        self.creating(pending)
                        current, limit = int(current_gib * GIB), 100 * GIB
                        # the check as it was before the knob, written out
                        headroom = self.cfg.warm_headroom if warm else 0
                        before = current + (pending + 1 + headroom) * reserve <= limit
                        admitted, detail = self.decide("current", warm)
                        self.assertEqual(admitted, before)
                        if not admitted:
                            self.assertEqual(
                                detail, f"slice memory {current} + boot reserve exceeds {limit}"
                            )
        self.assertEqual(reads, [])
        self.assertEqual(self.fcd.counters["admit_memory"]["fallbacks"], 0)

    def test_working_set_admits_when_memory_current_is_over_the_limit_but_the_working_set_is_not(self):
        # 105 GiB in the slice, 60 GiB of it clean inactive cache: a working set of 45 GiB
        self.cgroup(105, stat=memory_stat(inactive_gib=62, dirty_gib=1.5, writeback_gib=0.5))
        for warm in (False, True):
            with self.subTest(warm=warm):
                self.assertEqual(self.decide("current", warm)[0], False)
                self.assertEqual(self.decide("working_set", warm), (True, None))
        counts = self.fcd.counters["admit_memory"]
        self.assertEqual(
            (counts["refused"], counts["warm_refused"], counts["fallbacks"]),
            ({"current": 1, "working_set": 0}, {"current": 1, "working_set": 0}, 0),
        )
        self.assertEqual(self.fcd.counters["refused_capacity"], 1)  # the real create only, as before

    def test_working_set_refuses_when_the_working_set_itself_is_over_the_limit(self):
        # 110 GiB in the slice, 8 GiB of cache: the working set alone is 102 GiB of a 100 GiB limit
        self.cgroup(110, stat=memory_stat(inactive_gib=8))
        working = 102 * GIB
        for warm in (False, True):
            with self.subTest(warm=warm):
                self.assertEqual(
                    self.decide("working_set", warm),
                    (False, f"slice working set {working} (memory {110 * GIB}) + boot reserve exceeds {100 * GIB}"),
                )
        # inside the limit, but not with the boot allowance of a warm build's headroom
        self.cgroup(100, stat=memory_stat(inactive_gib=4))  # working set 96 GiB: 97 with a create, 101 with 4 more
        self.assertEqual(self.decide("working_set", False)[0], True)
        self.assertEqual(self.decide("working_set", True)[0], False)
        counts = self.fcd.counters["admit_memory"]
        self.assertEqual(
            (counts["basis"], counts["refused"], counts["warm_refused"]),
            ("working_set", {"current": 0, "working_set": 1}, {"current": 0, "working_set": 2}),
        )

    def test_unreadable_or_malformed_memory_stat_falls_back_to_memory_current_and_is_counted(self):
        bad = (
            None,  # no memory.stat file
            "",  # empty
            "anon 1\nfile 2\n",  # no inactive_file line
            "inactive_file lots\n",  # not a number
            "total_inactive_file 1024\n",  # only a field whose name ends in it
        )
        for n, stat in enumerate(bad, start=1):
            for current_gib in (50, 105):  # once admitted, once refused, exactly as on `current`
                with self.subTest(stat=stat, current=current_gib):
                    self.cgroup(current_gib, stat=stat)
                    self.assertEqual(self.decide("working_set", False), self.decide("current", False))
            self.assertEqual(self.fcd.counters["admit_memory"]["fallbacks"], 2 * n)
        self.host.memory_stat = lambda: (_ for _ in ()).throw(fcd.HostError("slice_memory_unreadable"))
        self.cgroup(50)
        self.assertEqual(self.decide("working_set", False), (True, None))
        counts = self.fcd.counters["admit_memory"]
        self.assertEqual(counts["fallbacks"], 2 * len(bad) + 1)
        # a refusal during a fallback was decided on memory.current and is counted there (as are the comparisons on `current`)
        self.assertEqual(counts["refused"], {"current": 2 * len(bad), "working_set": 0})

    def test_working_set_matches_the_schedulers_definition(self):
        import importlib, sys

        here = str(Path(__file__).resolve().parent.parent)
        sys.path.insert(0, here)
        self.addCleanup(sys.path.remove, here)
        scheduler = importlib.import_module("scheduler")
        cfg = type("Cfg", (), {"slice": self.cfg.slice, "agent_ceiling_cgroup": ""})()
        theirs = scheduler.Host(cfg, proc=str(self.root), cgroup=str(self.cgroups))
        for current_gib, stat in (
            (105, memory_stat(inactive_gib=62, dirty_gib=1.5, writeback_gib=0.5)),
            (10, memory_stat(inactive_gib=40)),  # more cache than memory: clamped at 0
            (50, memory_stat(inactive_gib=2, dirty_gib=5)),  # more dirty than inactive
            (50, "anon 1\n"),
            (50, None),
        ):
            with self.subTest(current=current_gib, stat=stat):
                self.cgroup(current_gib, stat=stat)
                current = int(current_gib * GIB)
                ours = fcd.working_set(current, self.host.memory_stat())
                self.assertEqual(ours if ours is not None else current, theirs.working_set())

    def test_the_knob_is_read_from_the_environment_and_an_unknown_value_stops_startup(self):
        self.assertEqual(fcd.Config().admit_memory_basis, "current")
        with patch.dict(os.environ, {"FCD_ADMIT_MEMORY_BASIS": "working_set"}):
            self.assertEqual(fcd.Config.from_env().admit_memory_basis, "working_set")
        for bad in ("workingset", "raw", "Current", " working_set"):
            with self.subTest(bad=bad), patch.dict(os.environ, {"FCD_ADMIT_MEMORY_BASIS": bad}):
                with self.assertRaisesRegex(ValueError, "FCD_ADMIT_MEMORY_BASIS"):
                    fcd.Config.from_env()


class BackgroundWorkYieldsTest(DaemonCase):
    async def test_the_host_is_told_whether_a_create_is_in_flight(self):
        self.assertFalse(self.host.busy())
        self.host.gates["start"] = asyncio.Event()
        create = asyncio.ensure_future(self.create())
        await self.host.reached("start", 1)
        self.assertTrue(self.host.busy())  # background refills wait
        self.host.gates["start"].set()
        reply = await create
        self.assertTrue(reply["ok"])
        self.assertFalse(self.host.busy())  # a ready VM is not a create in flight


class CapacityTest(DaemonCase):
    cfg_overrides = {"slots": 2}

    async def test_slice_at_memory_high_refuses_without_hanging(self):
        self.host.memory_now = (100 * GIB, 100 * GIB)
        reply = await self.create()
        self.assertEqual(reply["error"], "capacity")
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.fcd.counters["refused_capacity"], 1)
        self.host.memory_now = (GIB, 100 * GIB)  # memory is freed: admitted again
        self.assertTrue((await self.create())["ok"])

    async def test_refusal_does_not_disturb_creates_already_in_flight(self):
        # Room for exactly one unfinished boot: current + 2 reserves > limit.
        self.host.memory_now = (100 * GIB - int(1.5 * GIB), 100 * GIB)
        self.host.gates["probe"] = asyncio.Event()
        first = asyncio.ensure_future(self.create())
        await self.host.reached("probe", 1)
        refused = await self.create()
        self.assertEqual(refused["error"], "capacity")
        self.host.gates["probe"].set()
        self.assertTrue((await first)["ok"])

    async def test_no_free_slot_is_capacity(self):
        client = await self.client()
        replies = [await self.create(client) for _ in range(3)]
        self.assertEqual([r.get("error") for r in replies], [None, None, "capacity"])
        self.assertIn("slot", replies[2]["detail"])
        await client.call(op="destroy", vm=replies[0]["vm"])
        self.assertTrue((await self.create(client))["ok"])

    async def test_unreadable_slice_memory_fails_closed(self):
        def broken():
            raise fcd.HostError("slice_memory_unreadable")

        self.host.memory = broken
        self.assertEqual((await self.create())["error"], "capacity")


class FailureSemanticsTest(DaemonCase):
    async def assert_create_fails(self, error):
        reply = await self.create()
        self.assertEqual((reply["ok"], reply["error"]), (False, error), reply)
        self.assert_pool_clean()
        self.assertEqual(self.fcd.counters["failed"][error], 1)

    async def test_failed_clone_step(self):
        self.host.fail_always["clone"] = fcd.HostError("reflink_failed:EOPNOTSUPP")
        await self.assert_create_fails("clone_failed")

    async def test_failed_start_step(self):
        self.host.fail_always["start"] = fcd.HostError("failed:systemd-run:1")
        await self.assert_create_fails("start_failed")

    async def test_probe_that_never_answers_misses_the_deadline(self):
        self.fcd.cfg.ready_deadline = 0.05
        self.host.fail_always["probe"] = fcd.HostError("guest_unreachable:OSError")
        reply = await self.create()
        self.assertEqual(reply["error"], "ready_timeout")
        self.assertIn("guest_unreachable", reply["detail"])
        self.assertIn("console tail", reply["detail"])
        self.assert_pool_clean()

    async def test_hung_probe_is_cut_off_by_the_daemon_itself(self):
        self.fcd.cfg.ready_deadline = 0.05
        self.fcd.cfg.probe_timeout = 0.01
        self.host.gates["probe"] = asyncio.Event()  # never set: probe() blocks forever
        self.assertEqual((await self.create())["error"], "ready_timeout")
        self.assert_pool_clean()

    async def test_vmm_exit_during_boot_fails_the_create(self):
        calls = []

        async def probe_then_die(vm, timeout):
            calls.append(vm.id)
            self.host.kill(vm.id)
            raise fcd.HostError("guest_unreachable:EOFError")

        self.host.probe = probe_then_die
        await self.assert_create_fails("vm_exited")
        self.assertEqual(len(calls), 1)

    async def test_lost_socket_mid_create_destroys_the_vm(self):
        self.host.gates["clone"] = asyncio.Event()
        client = await self.client()
        client.send(op="create", **{"class": "small"})
        await self.host.reached("clone", 1)
        (vm,) = self.fcd.vms.values()
        client.close()
        self.host.gates[
            "clone"
        ].set()  # the clone in flight finishes; destroy waits for it
        await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        self.assert_pool_clean()
        self.assertEqual(self.fcd.counters["failed"], {"cancelled": 1})

    async def test_lost_socket_mid_assign_destroys_the_vm(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        self.host.gates["assign"] = asyncio.Event()
        client.send(op="assign", vm=vm, jit_config="x")
        await self.host.reached("assign", 1)
        client.close()
        await self.settled(vm)
        self.assert_pool_clean()

    async def test_client_gone_by_the_time_create_finishes(self):
        class Gone:
            def lost(self):
                return True

        with self.assertRaises(fcd.ApiError) as raised:
            await self.fcd.op_create({"class": "small"}, Gone())
        self.assertEqual(raised.exception.code, "lost_socket")
        (vm,) = self.fcd.vms.values()
        await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        self.assert_pool_clean()

    async def test_destroy_survives_the_requesting_socket_closing(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        self.host.gates["destroy"] = asyncio.Event()
        client.send(op="destroy", vm=vm)
        await self.host.reached("destroy", 1)
        client.close()
        self.host.gates["destroy"].set()
        await self.settled(vm)
        self.assert_pool_clean()

    async def test_destroy_is_retried_until_the_host_proves_it(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        self.host.fail_once["destroy"] = [fcd.HostError("busy"), fcd.HostError("busy")]
        self.assertEqual((await client.call(op="destroy", vm=vm))["gone"], True)
        self.assertEqual(self.host.calls.count(("destroy", vm)), 3)
        self.assert_pool_clean()

    async def test_stuck_destroy_keeps_its_slot_and_reports_degraded(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        self.fcd.cfg.destroy_reply = 0.05
        self.host.fail_always["destroy"] = fcd.HostError("vmm_still_present")
        reply = await client.call(op="destroy", vm=vm)
        self.assertEqual(reply["error"], "destroy_incomplete")
        health = await client.call(op="health")
        self.assertEqual(health["status"], "degraded")
        self.assertEqual(health["slots"]["in_use"], 1)  # never reused while unproven
        del self.host.fail_always["destroy"]
        await self.settled(vm)
        self.assert_pool_clean()

    async def test_sigkill_of_a_vmm_frees_the_slot(self):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        gone = self.fcd.vms[vm].gone
        self.host.kill(vm)
        await asyncio.wait_for(gone.wait(), GENEROUS)
        self.assertEqual((await client.call(op="list"))["vms"], [])
        self.assert_pool_clean()
        self.assertEqual(self.fcd.recent[-1]["reason"], "vm_exited")
        self.assertEqual(self.fcd.counters["vm_exits"], 1)

    async def test_vm_past_its_lifetime_is_destroyed(self):
        vm = self.fcd.vms[(await self.create())["vm"]]
        self.assertFalse(vm.timer.cancelled())
        self.fcd._expired(vm)
        await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        self.assertTrue(vm.timer.cancelled())
        self.assert_pool_clean()
        self.assertEqual(self.fcd.recent[-1]["reason"], "max_lifetime")

    async def test_shutdown_destroys_every_vm_and_refuses_new_ones(self):
        client = await self.client()
        for _ in range(3):
            await self.create(client)
        await self.fcd.shutdown()
        self.assert_pool_clean()
        with self.assertRaises(fcd.ApiError) as raised:
            await self.fcd.op_create({"class": "small"}, Present())
        self.assertEqual(raised.exception.code, "shutting_down")


class RestartTest(unittest.IsolatedAsyncioTestCase):
    async def test_startup_sweeps_what_a_killed_daemon_left_and_admits_again(self):
        root = tmpdir(self)
        host = FakeHost()
        host.disks.add("a" * 32)  # a clone and VMM left by a SIGKILLed fcd
        host.running["a" * 32] = 4242
        daemon = fcd.Fcd(config(root), host, logger=lambda *a, **k: None)
        await daemon.start()
        self.assertEqual((host.setups, host.disks, host.running), (1, set(), {}))
        self.assertEqual(daemon.free, {0, 1, 2, 3})
        reply = await daemon.op_create({"class": "small"}, Present())
        self.assertEqual(reply["slot"], 0)

    async def test_slots_the_host_cannot_use_are_not_offered(self):
        root = tmpdir(self)
        daemon = fcd.Fcd(
            config(root), FakeHost(slots_usable=2), logger=lambda *a, **k: None
        )
        await daemon.start()
        self.assertEqual(daemon.free, {0, 1})


class ProtocolTest(DaemonCase):
    async def test_malformed_requests_get_errors_and_the_connection_survives(self):
        client = await self.client()
        client.writer.write(b"not json\n[]\n")
        self.assertEqual((await client.reply())["error"], "bad_request")
        self.assertEqual((await client.reply())["error"], "bad_request")
        for request, error in (
            ({"op": "nope"}, "bad_request"),
            ({"op": "list", "extra": 1}, "bad_request"),
            ({"op": "create", "class": "huge"}, "bad_class"),
            # medium-lite and fast are the only class names added: near misses are still refused.
            ({"op": "create", "class": "medium_lite"}, "bad_class"),
            ({"op": "create", "class": "Medium-Lite"}, "bad_class"),
            ({"op": "create", "class": "medium-lite-x"}, "bad_class"),
            ({"op": "create", "class": "Fast"}, "bad_class"),
            ({"op": "create", "class": "fast-lane"}, "bad_class"),
            ({"op": "create"}, "bad_class"),
            ({"op": "destroy"}, "bad_request"),
        ):
            with self.subTest(request=request):
                self.assertEqual((await client.call(**request))["error"], error)
        self.assertEqual((await client.call(op="health"))["status"], "ok")

    async def test_oversized_request_closes_the_connection(self):
        client = await self.client()
        client.writer.write(b"x" * (fcd.API_LINE_LIMIT + 10) + b"\n")
        self.assertEqual((await client.reply())["error"], "request_too_large")
        self.assertIsNone(await client.reply())


class AccessTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, group):
        root = tmpdir(self)
        daemon = fcd.Fcd(
            config(root, group=group), FakeHost(), logger=lambda *a, **k: None
        )
        await daemon.start()
        self.addAsyncCleanup(daemon.shutdown)
        return daemon

    async def test_socket_is_0660_root_group(self):
        group = grp.getgrgid(os.getgid()).gr_name
        daemon = await self.start(group)
        await daemon.bind()
        info = os.stat(daemon.cfg.socket)
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o660)  # no access for others
        self.assertEqual(info.st_gid, os.getgid())

    async def test_a_member_of_the_group_is_served(self):
        daemon = await self.start(grp.getgrgid(os.getgid()).gr_name)
        await daemon.bind()
        client = await Client.open(daemon.cfg.socket)
        self.addCleanup(client.close)
        self.assertEqual((await client.call(op="health"))["status"], "ok")

    @unittest.skipIf(os.geteuid() == 0, "root is always allowed")
    async def test_a_caller_outside_the_group_is_denied(self):
        # The file mode already stops such a caller at connect(); this proves
        # the daemon's own check by letting the connect through (chown to a
        # group the test user is not in needs root).
        daemon = await self.start("root")
        with patch.object(fcd.os, "chown"):
            await daemon.bind()
        client = await Client.open(daemon.cfg.socket)
        self.addCleanup(client.close)
        self.assertEqual(
            await client.call(op="health"), {"ok": False, "error": "forbidden"}
        )
        self.assertIsNone(await client.reply())


class FakeRunner:
    """Records commands and answers the few the code reads."""

    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    async def __call__(self, argv, *, input=None, timeout=60, check=True):
        self.calls.append((list(argv), input))
        for key, answer in self.answers.items():
            if key in argv or key in " ".join(map(str, argv)):
                result = answer(argv) if callable(answer) else answer
                if isinstance(result, int):
                    return result, "", ""
                return 0, result, ""
        return 0, "", ""

    def commands(self, name):
        return [a for a, _ in self.calls if Path(a[0]).name == name]


class FirecrackerMinimumVersionTest(unittest.IsolatedAsyncioTestCase):
    """#25509: fcd refuses a Firecracker older than the release fixing GHSA-48ww-rqpp-2mgm."""

    def test_versions_from_the_fix_on_are_accepted(self):
        for banner, version in (
            ("Firecracker v1.16.2\n", "v1.16.2"),
            ("Firecracker v1.17.0\n\nSupported snapshot data format versions: 5.0.0\n", "v1.17.0"),
            ("Firecracker v1.17.1-dev\n", "v1.17.1-dev"),
            ("Firecracker v2.0.0\n", "v2.0.0"),
        ):
            with self.subTest(banner=banner):
                self.assertEqual(fcd.firecracker_version(banner), version)

    def test_older_versions_are_refused_naming_the_version_and_the_advisory(self):
        for version in ("v1.16.1", "v1.16.0", "v1.15.0", "v1.7.0", "v0.25.2"):
            with self.subTest(version=version), self.assertRaises(fcd.HostError) as caught:
                fcd.firecracker_version(f"Firecracker {version}\n")
            message = str(caught.exception)
            self.assertTrue(message.startswith(f"firecracker_too_old:{version}<v1.16.2"), message)
            self.assertIn("GHSA-48ww-rqpp-2mgm", message)

    def test_an_unreadable_banner_or_version_is_refused(self):
        for banner in ("", "garbage", "Firecracker", "Firecracker 1.17.0", "Firecracker vX.Y.Z",
                       "Firecracker v1.17", "firecracker v1.17.0", "Cloud Hypervisor v1.17.0"):
            with self.subTest(banner=banner), self.assertRaises(fcd.HostError):
                fcd.firecracker_version(banner)

    async def test_setup_refuses_to_start_below_the_minimum_before_any_network_or_vm_work(self):
        root = tmpdir(self)
        cfg = config(root / "fcd", slots=2)
        runner = FakeRunner({"--version": "Firecracker v1.16.1\n"})
        host = fcd.SystemHost(cfg, runner, root / "cgroup", root / "proc")
        self.addCleanup(host.pool.shutdown)
        with (
            patch.object(host, "sweep"),
            patch.object(host, "_preflight"),
            patch.object(host, "_bin", side_effect=lambda name: "/usr/bin/" + name),
            patch.object(host, "_network_policy", side_effect=AssertionError("network")),
            patch.object(host, "_discover_snapshots", side_effect=AssertionError("restore")),
            self.assertRaises(fcd.HostError) as caught,
        ):
            await host.setup(fcd.build_slots(cfg))
        self.assertIn("firecracker_too_old:v1.16.1<v1.16.2", str(caught.exception))
        self.assertIn("GHSA-48ww-rqpp-2mgm", str(caught.exception))
        self.assertEqual([argv for argv, _ in runner.calls], [[cfg.firecracker, "--version"]])


class SystemHostTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = tmpdir(self)
        self.cgroups = self.root / "cgroup"
        (self.cgroups / fcd.NAMES.slice).mkdir(parents=True)
        self.cfg = config(self.root / "fcd", slots=2)
        (self.cfg.root / "vms").mkdir(parents=True)
        self.proc = self.root / "proc"
        self.proc.mkdir()
        self.runner = FakeRunner()
        self.host = fcd.SystemHost(self.cfg, self.runner, self.cgroups, self.proc)
        patcher = patch.object(
            self.host, "_bin", side_effect=lambda name: "/usr/bin/" + name
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def vm(self, klass="small", index=0):
        return fcd.VM(self.cfg, klass, fcd.build_slots(self.cfg)[index], 0.0)

    def test_pool_addressing_skips_the_legacy_pools_first_slash_24(self):
        slots = fcd.build_slots(fcd.Config())
        self.assertEqual(
            (slots[0].gateway, slots[0].guest_ip), ("172.31.241.1", "172.31.241.2")
        )
        self.assertEqual(slots[0].tap, "fcdt000")
        self.assertEqual(slots[0].mac, "02:fc:ac:1f:f1:02")
        self.assertEqual(slots[1].gateway, "172.31.241.5")
        self.assertEqual(len({s.mac for s in slots}), len(slots))
        self.assertEqual(len({s.cid for s in slots}), len(slots))
        with self.assertRaises(ValueError):
            fcd.build_slots(fcd.Config(slots=200))  # would run off the /22

    def test_vmm_unit_is_in_the_ci_slice_with_memory_cap_and_weight_but_no_cpu_quota(
        self,
    ):
        vms = {k: self.vm(k) for k in ("small", "medium", "large")}
        vm_dir = {k: v.dir for k, v in vms.items()}
        for klass, memory, weight in (
            ("small", 10, 100),
            ("medium", 18, 200),
            ("large", 34, 400),
        ):
            argv = self.host.systemd_run_argv(vms[klass])
            props = dict(
                a[len("--property=") :].split("=", 1)
                for a in argv
                if a.startswith("--property=")
            )
            self.assertEqual(
                props["MemoryMax"], str(memory * GIB), klass
            )  # guest + 2 GiB
            self.assertEqual(props["CPUWeight"], str(weight))
            self.assertNotIn("CPUQuota", props)
            self.assertEqual(props["MemorySwapMax"], "0")
            self.assertEqual(props["KillSignal"], "SIGKILL")
            self.assertEqual(props["WorkingDirectory"], str(vm_dir[klass]))
            self.assertIn(f"--slice={fcd.NAMES.slice}", argv)
            self.assertIn(f"--description={fcd.NAMES.title} fcd VM {vms[klass].id}", argv)
            self.assertIn("--collect", argv)
        vm = self.vm()
        self.assertEqual(argv[argv.index("--id") - 1], self.cfg.firecracker)
        self.assertIn(
            "--unit=fcd-vm-" + vm.id + ".service", self.host.systemd_run_argv(vm)
        )
        self.assertNotIn("--no-api", argv)
        self.assertEqual(
            argv[argv.index("--id") + 2 :],
            ["--api-sock", "api.sock", "--config-file", str(vms["large"].config)],
        )

    def test_vm_config_matches_the_current_image_contract(self):
        vm = self.vm()
        config = fcd.vm_config(self.cfg, vm, Path("/k/vmlinux"), Path("/k/initrd"))
        self.assertEqual(
            config["machine-config"],
            {"vcpu_count": 2, "mem_size_mib": 8192, "smt": False},
        )
        self.assertEqual(
            config["vsock"], {"guest_cid": vm.slot.cid, "uds_path": str(vm.vsock)}
        )
        self.assertEqual(config["network-interfaces"][0]["host_dev_name"], "fcdt000")
        self.assertEqual(config["network-interfaces"][0]["guest_mac"], vm.slot.mac)
        self.assertEqual(config["boot-source"]["initrd_path"], "/k/initrd")
        args = dict(
            p.split("=", 1)
            for p in config["boot-source"]["boot_args"].split()
            if "=" in p
        )
        self.assertEqual(args["ci.fc_id"], vm.id)
        self.assertEqual(args["ci.fc_ip"], vm.slot.guest_ip + "/30")
        self.assertEqual(args["ci.fc_gateway"], vm.slot.gateway)
        # relative to the VMM's cwd (vm.dir): snapshots record this path
        self.assertEqual(config["drives"][0]["path_on_host"], "disk.ext4")
        self.assertEqual(vm.disk, vm.dir / "disk.ext4")
        self.assertEqual(
            config["balloon"],
            {
                "amount_mib": 0,
                "deflate_on_oom": True,
                "free_page_reporting": True,
                "stats_polling_interval_s": 5,
            },
        )
        # a snapshot-restored guest keeps its template's id, so the id is per VM
        vm.guest_id = "7" * 32
        restored = fcd.vm_config(self.cfg, vm, Path("/k/vmlinux"))
        self.assertIn("ci.fc_id=" + "7" * 32, restored["boot-source"]["boot_args"])
        self.assertNotIn(vm.id, restored["boot-source"]["boot_args"])
        self.assertNotIn(
            "initrd_path",
            fcd.vm_config(self.cfg, vm, Path("/k/vmlinux"))["boot-source"],
        )

    def test_firewall_denies_before_it_allows_and_pins_each_slot_to_its_ip_and_mac(
        self,
    ):
        slots = fcd.build_slots(self.cfg)
        denied = [
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "100.64.0.0/10",
            "203.0.113.141/32",
        ]
        text = fcd.render_firewall(
            slots, denied, [str(s.network) for s in slots]
        )
        # Captured before the NAT change: the entire filter table stays byte-identical.
        self.assertEqual(
            text.split("*nat")[0],
            """*filter
:FCD-INPUT - [0:0]
:FCD-FORWARD - [0:0]
:FCD-FROM-VM - [0:0]
:FCD-EGRESS - [0:0]
-A FCD-EGRESS -d 10.0.0.0/8 -j DROP
-A FCD-EGRESS -d 172.16.0.0/12 -j DROP
-A FCD-EGRESS -d 192.168.0.0/16 -j DROP
-A FCD-EGRESS -d 100.64.0.0/10 -j DROP
-A FCD-EGRESS -d 203.0.113.141/32 -j DROP
-A FCD-EGRESS -d 1.1.1.1/32 -p udp --dport 53 -j ACCEPT
-A FCD-EGRESS -d 1.1.1.1/32 -p tcp --dport 53 -j ACCEPT
-A FCD-EGRESS -d 9.9.9.9/32 -p udp --dport 53 -j ACCEPT
-A FCD-EGRESS -d 9.9.9.9/32 -p tcp --dport 53 -j ACCEPT
-A FCD-EGRESS -p tcp -m multiport --dports 80,443 -j ACCEPT
-A FCD-EGRESS -j DROP
-A FCD-FROM-VM -i fcdt000 ! -s 172.31.241.2/32 -j DROP
-A FCD-FROM-VM -i fcdt000 -m mac ! --mac-source 02:fc:ac:1f:f1:02 -j DROP
-A FCD-FROM-VM -i fcdt001 ! -s 172.31.241.6/32 -j DROP
-A FCD-FROM-VM -i fcdt001 -m mac ! --mac-source 02:fc:ac:1f:f1:06 -j DROP
-A FCD-FROM-VM -j FCD-EGRESS
-A FCD-INPUT -i fcdt+ -j DROP
-A FCD-FORWARD -i fcdt+ -j FCD-FROM-VM
-A FCD-FORWARD -o fcdt+ -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
-A FCD-FORWARD -o fcdt+ -j DROP
COMMIT
""",
        )
        sections = {}
        chain = None
        for line in text.splitlines():
            if line.startswith("-A "):
                chain = line.split()[1]
                sections.setdefault(chain, []).append(line)
        egress = sections["FCD-EGRESS"]
        drops = [
            i for i, l in enumerate(egress) if "-d " in l and l.endswith("-j DROP")
        ]
        accepts = [i for i, l in enumerate(egress) if l.endswith("-j ACCEPT")]
        self.assertEqual(len(drops), len(denied))
        self.assertLess(max(drops), min(accepts))
        self.assertTrue(any("--dports 80,443" in egress[i] for i in accepts))
        self.assertTrue(
            any("-d 1.1.1.1/32 -p udp --dport 53" in egress[i] for i in accepts)
        )
        self.assertEqual(egress[-1], "-A FCD-EGRESS -j DROP")
        from_vm = sections["FCD-FROM-VM"]
        for s in slots:
            self.assertIn(
                f"-A FCD-FROM-VM -i {s.tap} ! -s {s.guest_ip}/32 -j DROP", from_vm
            )
            self.assertIn(
                f"-A FCD-FROM-VM -i {s.tap} -m mac ! --mac-source {s.mac} -j DROP",
                from_vm,
            )
        self.assertEqual(from_vm[-1], "-A FCD-FROM-VM -j FCD-EGRESS")
        self.assertIn("-A FCD-INPUT -i fcdt+ -j DROP", sections["FCD-INPUT"])
        self.assertEqual(sections["FCD-FORWARD"][-1], "-A FCD-FORWARD -o fcdt+ -j DROP")
        self.assertEqual(
            sections["FCD-POSTROUTING"],
            [
                "-A FCD-POSTROUTING -s 172.31.241.0/30 ! -o fcdt+ -j MASQUERADE",
                "-A FCD-POSTROUTING -s 172.31.241.4/30 ! -o fcdt+ -j MASQUERADE",
            ],
        )
        self.assertEqual(text.count("COMMIT"), 2)

    async def test_the_host_policy_needs_a_global_address_unless_it_says_otherwise(self):
        private = "192.0.2.10"  # a NAT'd host's own address (documentation range)
        self.runner.answers = {
            "addr show": json.dumps([{"addr_info": [{"local": private, "prefixlen": 24}]}]),
            "route show": json.dumps([]),
            "route get": json.dumps([{"dev": "eth0"}]),
        }
        policy = self.cfg.root / "host-policy.json"
        for row, refused in (
            ({"denied_cidrs": [f"{private}/32"]}, "host_public_address_policy_required"),
            ({"denied_cidrs": [f"{private}/32"], "require_global_host_cidr": True}, "host_public_address_policy_required"),
            ({"denied_cidrs": ["192.0.2.0/24"], "require_global_host_cidr": False}, "host_address_policy_required"),
            ({"denied_cidrs": [f"{private}/32"], "require_global_host_cidr": "no"}, "host_policy_invalid"),
            ({"denied_cidrs": [f"{private}/32"], "require_global_host_cidr": False}, None),
        ):
            with self.subTest(row=row):
                policy.write_text(json.dumps(row))
                if refused:
                    with self.assertRaisesRegex(fcd.HostError, "^" + refused + "$"):
                        await self.host._network_policy()
                else:
                    denied, egress, _ = await self.host._network_policy()
                    self.assertIn("192.0.2.0/24", denied)
                    self.assertEqual(egress, "eth0")

    async def setup_network(self, route_answer):
        (self.cfg.root / "host-policy.json").write_text(
            json.dumps({"denied_cidrs": [f"{HOST_PUBLIC_IP}/32"]})
        )
        self.runner.answers = {
            "addr show": json.dumps(
                [{"addr_info": [{"local": HOST_PUBLIC_IP, "prefixlen": 32}]}]
            ),
            "route show": json.dumps([{"dst": "198.51.100.0/24"}]),
            "route get": route_answer,
            "--version": "Firecracker v1.17.0\n",
        }
        self.addCleanup(self.host.pool.shutdown)
        self.addAsyncCleanup(self.host.close)
        # Exercise real network setup; unrelated disk, identity and sweep effects are faked.
        with (
            patch.object(self.host, "sweep"),
            patch.object(self.host, "_preflight"),
            patch.object(
                fcd.pwd, "getpwnam", return_value=fcd.pwd.getpwuid(os.getuid())
            ),
            patch.object(self.host, "_make_shards"),
            patch.object(self.host, "_refill_loop"),
        ):
            return await self.host.setup(fcd.build_slots(self.cfg))

    async def test_installed_nat_follows_uplink_change_without_restart_and_excludes_taps(
        self,
    ):
        uplink = "eth1"
        slots = await self.setup_network(lambda argv: json.dumps([{"dev": uplink}]))
        (installed,) = [data for _, data in self.runner.calls if data and b"*nat" in data]
        rules = [
            shlex.split(line)
            for line in installed.decode().splitlines()
            if line.startswith("-A FCD-POSTROUTING ")
        ]

        def masquerades(source, device):
            for rule in rules:
                network = ipaddress.ip_network(rule[rule.index("-s") + 1])
                if ipaddress.ip_address(source) not in network:
                    continue
                out = rule.index("-o")
                interface = rule[out + 1]
                matches = (
                    device.startswith(interface[:-1])
                    if interface.endswith("+")
                    else device == interface
                )
                if rule[out - 1] == "!":
                    matches = not matches
                if matches and rule[-2:] == ["-j", "MASQUERADE"]:
                    return True
            return False

        for uplink in ("eth1", "eth0"):
            _, route, _ = await self.runner(
                ["/usr/bin/ip", "-j", "-4", "route", "get", "1.1.1.1"]
            )
            device = json.loads(route)[0]["dev"]
            for slot in slots:
                self.assertTrue(masquerades(slot.guest_ip, device), device)
                for tap in ("fcdt000", "fcdt001", "fcdt099"):
                    self.assertFalse(masquerades(slot.guest_ip, tap), tap)
            self.assertFalse(masquerades("198.51.100.2", device))
        # The one startup install covers both uplinks; no daemon restart or rule refresh.
        self.assertEqual(len(self.runner.commands("iptables-restore")), 1)

    async def test_setup_succeeds_without_a_default_route(self):
        with patch.object(fcd, "log") as logger:
            slots = await self.setup_network(2)  # ip route get: network unreachable
        self.assertEqual(slots, fcd.build_slots(self.cfg))
        ready = next(
            fields for (event,), fields in logger.call_args_list if event == "pool_ready"
        )
        self.assertIsNone(ready["egress"])
        (restore,) = [data for _, data in self.runner.calls if data and b"*nat" in data]
        self.assertIn(b"-s 172.31.241.0/29 ! -o fcdt+ -j MASQUERADE", restore)
        for cidr in (
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
            "100.64.0.0/10", f"{HOST_PUBLIC_IP}/32",
        ):
            self.assertIn(f"-A FCD-EGRESS -d {cidr} -j DROP\n".encode(), restore)
        # ip can also return an empty result or time out; neither is a NAT dependency.
        def timeout(argv):
            raise fcd.CommandError("timeout:ip")

        for answer in ("[]", "[{}]", timeout):
            with self.subTest(route_answer=answer):
                self.runner.answers["route get"] = answer
                _, egress, _ = await self.host._network_policy()
                self.assertIsNone(egress)

    def test_firewall_opens_only_the_configured_host_service_ahead_of_the_input_drop(self):
        slots = fcd.build_slots(self.cfg)
        plain = fcd.render_firewall(slots, ["10.0.0.0/8"], ["172.31.241.0/29"])
        self.assertNotIn("172.31.250.1", plain)
        text = fcd.render_firewall(
            slots, ["10.0.0.0/8"], ["172.31.241.0/29"], ("172.31.250.1", [8801, 8802])
        )
        rules = [l for l in text.splitlines() if l.startswith("-A FCD-INPUT")]
        self.assertEqual(
            rules,
            [
                "-A FCD-INPUT -i fcdt+ -d 172.31.250.1/32 -p tcp -m multiport --dports 8801,8802 -j ACCEPT",
                "-A FCD-INPUT -i fcdt+ -j DROP",
            ],
        )

    def test_host_service_config_is_validated(self):
        base = fcd.Config()
        self.assertIsNone(base.host_service)
        ok = dataclasses.replace(base, host_service_addr="172.31.250.1", host_service_ports="8801, 8802")
        self.assertEqual(ok.host_service, ("172.31.250.1", [8801, 8802]))
        for addr, ports in (("not-an-ip", "8801"), ("172.31.250.1", ""), ("172.31.250.1", "0"), ("172.31.250.1", "99999")):
            with self.assertRaises(ValueError):
                dataclasses.replace(base, host_service_addr=addr, host_service_ports=ports).host_service

    async def test_sweep_touches_only_what_fcd_owns(self):
        mine, legacy = "a" * 32, "b" * 32
        units = [
            {"unit": f"fcd-vm-{mine}.service"},
            {"unit": f"{fcd.NAMES.firecracker_unit_prefix}{legacy}.service"},  # the live legacy pool
        ]
        links = [
            {"ifname": "fcdt000", "ifalias": fcd.TAP_ALIAS},
            {"ifname": "fcdt001", "ifalias": "somebody-else"},
            {"ifname": "fc20d664667d35", "ifalias": fcd.NAMES.firecracker_tag + "-pool:o:i"},
            {"ifname": "eth2"},
        ]
        self.runner.answers = {
            "list-units": json.dumps(units),
            "link": json.dumps(links),
            "-S": 1,  # every fcd chain is absent once swept
        }
        (self.cfg.root / "vms" / mine).mkdir()
        (self.cfg.root / "vms" / "not-a-vm").mkdir()
        (self.cgroups / fcd.NAMES.slice / f"{fcd.NAMES.firecracker_unit_prefix}{legacy}.service").mkdir()
        await self.host.sweep()

        (stop,) = [c for c in self.runner.commands("systemctl") if c[1] == "stop"]
        self.assertEqual(stop[2:], [f"fcd-vm-{mine}.service"])
        (_, batch) = [(a, i) for a, i in self.runner.calls if a[1:] == ["-batch", "-"]][
            0
        ]
        self.assertEqual(batch.decode().split("\n")[:-1], ["link delete dev fcdt000"])
        remaining = sorted(p.name for p in (self.cfg.root / "vms").iterdir())
        self.assertEqual(remaining, ["not-a-vm"])  # only VM-id directories go
        self.assertTrue(
            (
                self.cgroups / fcd.NAMES.slice / f"{fcd.NAMES.firecracker_unit_prefix}{legacy}.service"
            ).exists()
        )
        flushed = {c[-1] for c in self.runner.commands("iptables") if "-F" in c}
        self.assertEqual(
            flushed,
            {
                "FCD-INPUT",
                "FCD-FORWARD",
                "FCD-FROM-VM",
                "FCD-EGRESS",
                "FCD-POSTROUTING",
            },
        )

    async def test_sweep_fails_loudly_when_a_chain_survives(self):
        self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 0}
        with self.assertRaisesRegex(fcd.HostError, "sweep_incomplete:chain"):
            await self.host.sweep()

    async def test_destroy_proves_cgroup_and_directory_gone(self):
        vm = self.vm()
        cgroup = self.cgroups / fcd.NAMES.slice / vm.unit
        cgroup.mkdir()
        vm.dir.mkdir()
        (vm.dir / "disk.ext4").write_text("clone")

        async def stop(argv, **kwargs):
            if argv[1:3] == ["stop", vm.unit]:
                cgroup.rmdir()  # systemd removes the cgroup once the unit stops
            return 0, "", ""

        self.host.run = stop
        await self.host.destroy(vm)
        self.assertFalse(vm.dir.exists())
        self.assertFalse(cgroup.exists())

    async def test_destroy_does_not_claim_success_while_the_cgroup_remains(self):
        vm = self.vm()
        (self.cgroups / fcd.NAMES.slice / vm.unit).mkdir()
        vm.dir.mkdir()
        with self.assertRaisesRegex(fcd.HostError, "still_present"):
            await self.host.destroy(vm)
        self.assertTrue(
            vm.dir.exists()
        )  # the disk is only removed once the VMM is gone

    def test_vmm_pid_is_found_by_its_cgroup_and_command_line(self):
        vm = self.vm()
        cgroup = self.cgroups / fcd.NAMES.slice / vm.unit
        cgroup.mkdir()
        self.assertIsNone(self.host._main_pid(vm))
        for pid, argv in (
            (11, ["/usr/bin/other"]),
            (12, [self.cfg.firecracker, "--id", vm.id, "--no-api"]),
            (13, [self.cfg.firecracker, "--id", "f" * 32]),
        ):
            (self.proc / str(pid)).mkdir()
            (self.proc / str(pid) / "cmdline").write_bytes(
                "\0".join(argv).encode() + b"\0"
            )
        (cgroup / "cgroup.procs").write_text("11\n13\n12\n")
        self.assertEqual(self.host._main_pid(vm), 12)

    async def test_watch_fires_the_moment_the_vmm_process_exits(self):
        vm = self.vm()
        child = subprocess.Popen(["sleep", "300"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        vm.pid = child.pid
        (self.proc / str(child.pid)).mkdir()
        (self.proc / str(child.pid) / "cmdline").write_bytes(
            "\0".join([self.cfg.firecracker, "--id", vm.id]).encode() + b"\0"
        )
        exited = asyncio.Event()
        self.host.watch(vm, exited.set)
        self.assertFalse(exited.is_set())
        child.kill()
        await asyncio.wait_for(exited.wait(), GENEROUS)
        self.assertNotIn(vm.id, self.host.watchers)  # fd released
        # a pid that is no longer the VMM (reused) counts as already exited
        (self.proc / str(child.pid) / "cmdline").write_bytes(b"/usr/bin/other\0")
        late = asyncio.Event()
        self.host.watch(vm, late.set)
        await asyncio.wait_for(late.wait(), GENEROUS)

    async def test_destroy_waits_for_a_clone_thread_that_is_still_running(self):
        vm, order = self.vm(), []
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def slow_clone(
            vm_, shard, pool=None
        ):  # runs in the pool; cancelling the await cannot stop it
            os.mkdir(vm_.dir)
            loop.call_soon_threadsafe(started.set)
            release.wait()
            vm_.disk.write_text("late disk")
            order.append("clone finished")

        self.host._clone_into = slow_clone
        self.host.shards = [Path("unused")]
        clone = asyncio.ensure_future(self.host.clone(vm))
        await started.wait()
        clone.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await clone
        real_rmtree = shutil.rmtree

        def recording_rmtree(path, ignore_errors):
            order.append("rmtree")
            real_rmtree(path, ignore_errors)

        with patch.object(fcd.shutil, "rmtree", recording_rmtree):
            destroying = asyncio.ensure_future(self.host.destroy(vm))
            release.set()
            await destroying
        self.assertEqual(order, ["clone finished", "rmtree"])
        self.assertFalse(vm.dir.exists())

    async def test_destroy_waits_for_a_systemd_run_already_sent(self):
        vm, events = self.vm(), []
        begun, gate = asyncio.Event(), asyncio.Event()

        async def runner(argv, **kwargs):
            if Path(argv[0]).name == "systemd-run":
                events.append("systemd-run begun")
                begun.set()
                await gate.wait()
                events.append("systemd-run finished")
            else:
                events.append(" ".join(argv[1:3]))
            return 0, "", ""

        self.host.run = runner
        vm.dir.mkdir()
        start = asyncio.ensure_future(self.host.start(vm))
        await begun.wait()
        start.cancel()  # the build is cancelled; the unit may still come up
        with self.assertRaises(asyncio.CancelledError):
            await start
        destroying = asyncio.ensure_future(self.host.destroy(vm))
        gate.set()
        await destroying
        self.assertEqual(
            events,
            ["systemd-run begun", "systemd-run finished", "stop " + vm.unit],
        )

    async def test_destroy_flushes_conntrack_for_the_guest_ip_of_a_started_vm(self):
        vm = self.vm()
        vm.pid = 4242  # the VMM ran (no such pid exists in the fake /proc)
        with patch.object(fcd.shutil, "which", return_value="/usr/sbin/conntrack"):
            await self.host.destroy(vm)
        self.assertEqual(
            self.runner.commands("conntrack"),
            [["/usr/sbin/conntrack", "-D", "-s", vm.slot.guest_ip]],
        )

    async def test_conntrack_is_best_effort_and_skipped_for_a_vm_that_never_ran(self):
        started, never_ran = self.vm(index=0), self.vm(index=1)
        started.pid = 4242
        with patch.object(fcd.shutil, "which", return_value=None):
            await self.host.destroy(started)  # no conntrack tool: still destroyed
        with patch.object(fcd.shutil, "which", return_value="/usr/sbin/conntrack"):
            await self.host.destroy(never_ran)
        self.assertEqual(self.runner.commands("conntrack"), [])

    def spare_host(self, golden_bytes=b"golden"):
        golden = self.root / "golden.ext4"
        golden.write_bytes(golden_bytes)
        (self.cfg.root / "spare").mkdir()
        self.host.shards = [golden]
        self.host.uid, self.host.gid = os.getuid(), os.getgid()
        copy = lambda src, dst, mode=0o600: shutil.copyfile(src, dst)  # noqa: E731
        patcher = patch.object(fcd, "ficlone", copy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return golden

    async def test_pool_of_spare_clones_is_filled_and_refilled_one_at_a_time(self):
        self.spare_host()
        self.cfg.clone_pool = 3
        await self.host.refill()
        self.assertEqual(self.host.clone_pool(), {"ready": 3, "target": 3})
        self.assertEqual(len(list((self.cfg.root / "spare").iterdir())), 3)
        vm = self.vm()
        self.host._clone_into(vm, self.host.shards[0])
        self.assertEqual(self.host.clone_pool()["ready"], 2)
        await self.host.refill()
        self.assertEqual(self.host.clone_pool()["ready"], 3)

    def test_a_create_takes_a_spare_by_rename_else_clones_on_demand(self):
        self.spare_host(b"image bytes")
        self.host._make_spare()
        first, second = self.vm(index=0), self.vm(index=1)
        self.host._clone_into(first, self.host.shards[0])
        self.assertEqual(first.disk_source, "spare")
        self.assertEqual(first.disk.read_bytes(), b"image bytes")
        self.assertEqual(list((self.cfg.root / "spare").iterdir()), [])
        self.host._clone_into(second, self.host.shards[0])  # pool empty
        self.assertEqual(second.disk_source, "reflink")
        self.assertEqual(second.disk.read_bytes(), b"image bytes")

    async def test_sweep_removes_the_spare_pool(self):
        self.spare_host()
        self.host._make_spare()
        self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
        await self.host.sweep()
        self.assertFalse((self.cfg.root / "spare").exists())
        self.assertEqual(self.host.clone_pool()["ready"], 0)

    def test_clone_failure_leaves_no_partial_disk_and_never_copies(self):
        src, dst = self.root / "src", self.root / "dst"
        src.write_bytes(b"image")
        with patch.object(
            fcd.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "no reflink")
        ):
            with self.assertRaises(OSError):
                fcd.ficlone(src, dst)
        self.assertFalse(dst.exists())

    def test_clone_into_reports_reflink_failure_as_a_host_error(self):
        vm = self.vm()
        shard = self.root / "shard"
        shard.write_bytes(b"image")
        with patch.object(
            fcd.fcntl, "ioctl", side_effect=OSError(errno.EXDEV, "cross-device")
        ):
            with self.assertRaisesRegex(fcd.HostError, "reflink_failed"):
                self.host._clone_into(vm, shard)
        self.assertFalse(vm.disk.exists())

    def test_admission_limit_is_memory_high_else_a_ratio_of_memory_max(self):
        slice_dir = self.cgroups / fcd.NAMES.slice
        (slice_dir / "memory.current").write_text("1000\n")
        (slice_dir / "memory.max").write_text("2000\n")
        (slice_dir / "memory.high").write_text("max\n")
        self.assertEqual(self.host.memory(), (1000, 1800))
        (slice_dir / "memory.high").write_text("1500\n")
        self.assertEqual(self.host.memory(), (1000, 1500))
        (slice_dir / "memory.current").write_text("garbage")
        with self.assertRaises(fcd.HostError):
            self.host.memory()

    def test_stats_read_rss_cpu_and_cgroup_memory(self):
        vm = self.vm()
        vm.pid = 77
        (self.proc / "77").mkdir()
        (self.proc / "77" / "status").write_text(
            "Name:\tfirecracker\nVmRSS:\t   2048 kB\n"
        )
        cgroup = self.cgroups / fcd.NAMES.slice / vm.unit
        cgroup.mkdir()
        (cgroup / "memory.current").write_text("4096\n")
        (cgroup / "cpu.stat").write_text("usage_usec 5000\nuser_usec 1\n")
        self.assertEqual(
            self.host.stats(vm),
            {"rss_bytes": 2048 * 1024, "memory_current_bytes": 4096, "cpu_usec": 5000},
        )


class VsockCase(unittest.IsolatedAsyncioTestCase):
    """SystemHost.guest() against a fake Firecracker vsock UDS and guest agent."""

    async def asyncSetUp(self):
        self.root = tmpdir(self)
        cfg = config(self.root / "fcd")
        self.host = fcd.SystemHost(cfg, FakeRunner(), self.root, self.root)
        self.vm = fcd.VM(cfg, "small", fcd.build_slots(cfg)[0], 0.0)
        self.vm.vsock = self.root / "v.sock"
        self.requests = []
        self.raw_requests = []
        self.handshake = b"OK 1073741824\n"
        self.respond = self.agent
        self.unknown_ops = set()  # ops the fake agent predates
        self.results = {"ready": {"ready": True, "docker_ready": True}}
        self.server = await asyncio.start_unix_server(
            self.serve, path=str(self.vm.vsock)
        )
        self.addAsyncCleanup(self.close_server)

    async def close_server(self):
        self.server.close()
        await self.server.wait_closed()

    def agent(self, request):
        identity = {k: request[k] for k in ("v", "id", "request_id")}
        if request["op"] in self.unknown_ops:
            # the current agent cannot echo an op it does not know
            return {**identity, "op": None, "ok": False, "error": "unknown_operation"}
        return {
            **identity,
            "op": request["op"],
            "ok": True,
            "result": self.results.get(request["op"], {"op": request["op"]}),
        }

    async def serve(self, reader, writer):
        self.connect = await reader.readline()
        writer.write(self.handshake)
        if self.handshake.startswith(b"OK"):
            self.raw_requests.append(await reader.readline())
            request = json.loads(self.raw_requests[-1])
            self.requests.append(request)
            reply = self.respond(request)
            if reply is not None:
                raw = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                writer.write(raw + b"\n")
        writer.close()

    def ops(self):
        return [r["op"] for r in self.requests]

    async def ready_and_assign(self, vm):
        daemon = fcd.Fcd(self.host.cfg, self.host)
        await daemon._wait_ready(vm)
        vm.state = "ready"
        daemon.vms[vm.id] = vm
        await daemon.op_assign({"vm": vm.id, "jit_config": "JIT"}, SimpleNamespace(lost=lambda: False))
        # The fixture drives the same SystemHost.status directly without waiting for a timer.
        vm.monitor.cancel()
        await asyncio.gather(vm.monitor, return_exceptions=True)

    def assert_original_status(self, index):
        request = self.requests[index]
        expected = {"v": 1, "id": request["id"], "request_id": request["request_id"], "op": "status"}
        self.assertEqual(self.raw_requests[index], json.dumps(expected, separators=(",", ":")).encode() + b"\n")


class VsockTest(VsockCase):
    async def test_cold_job_checks_only_at_assignment_when_off_and_never_opts_in_later(self):
        self.assertEqual(fcd.RUNNER_PHASE_MARKER, Path(fcd.NAMES.fcd_env_file + ".runner-phases"))
        self.results["ready"]["runner_phases"] = True
        with patch.object(fcd, "runner_phase_marker", return_value=None) as marker:
            await self.ready_and_assign(self.vm)
            self.assertTrue(self.vm.runner_phases_capable)
            marker.return_value = (1, 2, 3)
            await self.host.status(self.vm, 2)
            marker.assert_called_once_with()
        self.assertEqual(self.ops(), ["ready", "start_runner", "status"])
        self.assert_original_status(-1)

    async def test_info_fallback_cannot_opt_in_even_if_it_claims_support(self):
        self.unknown_ops = {"ready"}
        self.results["info"] = {"ready": True, "runner_phases": True}
        with patch.object(fcd, "runner_phase_marker") as marker:
            await self.ready_and_assign(self.vm)
            await self.host.status(self.vm, 2)
            marker.assert_not_called()
        self.assertEqual(self.ops(), ["ready", "info", "start_runner", "status"])
        self.assert_original_status(-1)

    async def test_revocation_before_poll_is_permanent_and_discards_the_buffer(self):
        self.results["ready"]["runner_phases"] = True
        with patch.object(fcd, "runner_phase_marker", return_value=(1, 2, 3)) as marker:
            await self.ready_and_assign(self.vm)
            await self.host.status(self.vm, 2)
            self.assertIs(self.requests[-1]["runner_phases"], True)
            self.vm.runner_phases = [["worker_exit", 1704067200000]]
            marker.return_value = None
            await self.host.status(self.vm, 2)
            self.assert_original_status(-1)
            self.assertEqual(self.vm.runner_phases, [])
            marker.reset_mock()
            marker.return_value = (1, 2, 4)
            await self.host.status(self.vm, 2)
            self.assert_original_status(-1)
            marker.assert_not_called()
        self.assertEqual(self.ops(), ["ready", "start_runner", "status", "status", "status"])

    async def test_probe_speaks_connect_9000_then_one_json_line_with_the_guest_id(self):
        result = await self.host.probe(self.vm, 2)
        self.assertEqual(result, {"ready": True, "docker_ready": True})
        self.assertEqual(self.connect, b"CONNECT 9000\n")
        (request,) = self.requests
        self.assertEqual((request["v"], request["op"]), (1, "ready"))
        self.assertEqual(request["id"], self.vm.id)

    async def test_request_id_is_per_vm(self):
        self.vm.guest_id = "9" * 32  # a restored guest keeps its template id
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.requests[0]["id"], "9" * 32)

    async def test_agent_that_predates_ready_is_probed_with_info_from_then_on(self):
        self.unknown_ops = {"ready"}
        self.assertEqual(await self.host.probe(self.vm, 2), {"op": "info"})
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["ready", "info", "info"])

    async def test_agent_that_is_up_but_not_ready_is_a_failed_attempt(self):
        self.results["ready"] = {"ready": False, "docker_ready": False}
        with self.assertRaisesRegex(fcd.HostError, "not_ready:docker_ready=False"):
            await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["ready"])  # no fallback to info

    async def test_start_runner_needs_no_prepare(self):
        self.results["start_runner"] = {"state": "running", "pid": 9}
        result = await self.host.assign(self.vm, "JIT", "fc-ci-x", 2)
        self.assertEqual(result["state"], "running")
        (request,) = self.requests
        self.assertEqual(
            {k: request[k] for k in ("op", "jit_config", "runner_name", "job_seconds")},
            {
                "op": "start_runner",
                "jit_config": "JIT",
                "runner_name": "fc-ci-x",
                "job_seconds": 21600,
            },
        )

    async def test_agent_without_start_runner_gets_prepare_then_launch(self):
        # today's agent rejects unknown fields before it looks at the op
        def old_agent(request):
            if request["op"] == "start_runner":
                return {
                    **{k: request[k] for k in ("v", "id", "request_id")},
                    "op": None,
                    "ok": False,
                    "error": "unknown_request_fields",
                }
            return self.agent(request)

        self.respond = old_agent
        await self.host.assign(self.vm, "JIT", "fc-ci-" + self.vm.id, 2)
        await self.host.assign(self.vm, "JIT", "fc-ci-" + self.vm.id, 2)
        self.assertEqual(
            self.ops(),
            ["start_runner", "prepare", "launch", "prepare", "launch"],
        )  # the second assign skips the op the agent has shown it lacks
        launch = self.requests[2]
        self.assertEqual(
            (launch["jit_config"], launch["runner_name"]),
            ("JIT", "fc-ci-" + self.vm.id),
        )

    async def test_an_old_agent_in_a_cold_boot_does_not_make_restored_guests_prepare(
        self,
    ):
        # The installed image and a snapshot are different builds: what one agent lacks says
        # nothing about the other (a restored guest that `prepare`s starts Docker for ~4 s).
        cold = self.vm
        restored = fcd.VM(
            self.host.cfg, "small", fcd.build_slots(self.host.cfg)[1], 0.0, a_snapshot()
        )
        restored.vsock, restored.guest_id = cold.vsock, restored.id

        def old_agent(request):
            if request["op"] == "start_runner" and request["id"] == cold.id:
                return {
                    **{k: request[k] for k in ("v", "id", "request_id")},
                    "op": None,
                    "ok": False,
                    "error": "unknown_request_fields",
                }
            return self.agent(request)

        self.respond = old_agent
        await self.host.assign(cold, "JIT", "fc-ci-" + cold.id, 2)
        await self.host.assign(restored, "JIT", "fc-ci-" + restored.id, 2)
        self.assertEqual(
            self.ops(), ["start_runner", "prepare", "launch", "start_runner"]
        )

    async def test_an_old_agent_in_a_cold_boot_does_not_make_restored_guests_use_info(
        self,
    ):
        restored = fcd.VM(
            self.host.cfg, "small", fcd.build_slots(self.host.cfg)[1], 0.0, a_snapshot()
        )
        restored.vsock, restored.guest_id, restored.reidentified = (
            self.vm.vsock,
            restored.id,
            True,
        )
        self.unknown_ops = {"ready"}
        await self.host.probe(self.vm, 2)  # the cold boot learns `ready` is not there
        self.unknown_ops = set()
        await self.host.probe(restored, 2)
        self.assertEqual(self.ops(), ["ready", "info", "ready"])

    async def test_start_runner_refusal_is_not_retried_as_launch(self):
        self.respond = lambda request: {
            **self.agent(request),
            "ok": False,
            "error": "launch_already_attempted_use_status",
        }
        with self.assertRaisesRegex(
            fcd.GuestRefused, "launch_already_attempted_use_status"
        ):
            await self.host.assign(self.vm, "JIT", "fc-ci-x", 2)
        self.assertEqual(self.ops(), ["start_runner"])

    async def test_undecodable_phase_depth_does_not_hide_terminal_status(self):
        def nested(request):
            raw = json.dumps(self.agent(request)).encode()
            return raw.replace(b'"phases": null', b'"phases": ' + payload)

        self.results["status"] = {"state": "terminal", "exit_code": 0, "phases": None,
                                  "result": 'literal "phases": [ and ]'}
        self.respond = nested
        deep = b"[" * 12000 + b'{"nested":"[]"}' + b"]" * 12000
        for payload in (deep, b'[["worker_exit",' + b"9" * 5000 + b']]', b"9" * 5000,
                        b'null,"phases":' + deep, deep + b',"phases":' + deep):
            status = await self.host.status(self.vm, 2)
            self.assertEqual(status["state"], "terminal")
            self.assertEqual(status["exit_code"], 0)
            self.assertIsNone(fcd.validated_runner_phases(status.get("phases"), 1))
        self.assertEqual(self.ops(), ["status"] * 5)
        self.assertEqual(set(self.requests[0]), {"v", "id", "request_id", "op"})
        for payload in (deep[:-1], deep.replace(b'"nested"', b'invalid'), deep + b',BAD'):
            with self.assertRaises(fcd.HostError):
                await self.host.status(self.vm, 2)
        payload = deep
        self.respond = lambda req: nested({**req, "request_id": "0" * 32})
        with self.assertRaisesRegex(fcd.HostError, "reply_identity"):
            await self.host.status(self.vm, 2)

    async def test_a_reply_for_another_request_is_refused(self):
        self.respond = lambda request: {
            **self.agent(request),
            "request_id": "0" * 32,
        }
        with self.assertRaisesRegex(fcd.HostError, "reply_identity"):
            await self.host.probe(self.vm, 2)

    async def test_a_reply_for_another_op_is_refused(self):
        self.respond = lambda request: {**self.agent(request), "op": "status"}
        with self.assertRaisesRegex(fcd.HostError, "reply_identity"):
            await self.host.probe(self.vm, 2)

    async def test_guest_refusal_carries_only_the_error_code(self):
        self.respond = lambda request: {
            **self.agent(request),
            "ok": False,
            "error": "job_already_started",
        }
        with self.assertRaisesRegex(fcd.HostError, "guest_refused:job_already_started"):
            await self.host.probe(self.vm, 2)

    async def test_no_agent_listening_yet_is_a_failed_attempt(self):
        self.handshake = b""  # Firecracker closes the UDS when nothing listens
        with self.assertRaisesRegex(fcd.HostError, "vsock_handshake"):
            await self.host.probe(self.vm, 2)

    async def test_silent_agent_times_out_the_attempt(self):
        self.respond = lambda request: None
        with self.assertRaisesRegex(fcd.HostError, "guest_unreachable"):
            await self.host.probe(self.vm, 0.05)

    async def test_missing_socket_is_a_failed_attempt(self):
        self.vm.vsock = self.root / "absent.sock"
        with self.assertRaisesRegex(
            fcd.HostError, "guest_unreachable:FileNotFoundError"
        ):
            await self.host.probe(self.vm, 2)


# ------------------------------------------------------------------ snapshot restore


def copy_clone(src, dst, mode=0o600):
    """fcd.ficlone's stand-in where there is no reflink: a new file `dst` made like ficlone makes it (O_EXCL,
    never through a link, `mode`) holding a copy of `src`, a path or an open descriptor (left open)."""
    if isinstance(src, int):
        data = os.pread(src, os.fstat(src).st_size, 0)
    else:
        data = Path(src).read_bytes()
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def sha(data):
    return hashlib.sha256(data).hexdigest()


TEMPLATE = "7" * 32
FILES = {
    "vmstate": b"vmstate bytes",
    "memory": b"memory bytes",
    "disk.ext4": b"disk bytes",
}


def write_snapshot(root, klass="small", version="v1.17.0", files=None, **manifest):
    """A class snapshot directory shaped like firecracker_image_snapshot.py writes it."""
    directory = Path(root) / klass
    directory.mkdir(parents=True)
    files = files or FILES
    for name, data in files.items():
        (directory / name).write_bytes(data)
    vcpu, gib = fcd.CLASSES[klass]
    value = {
        "schema": 1,
        "kind": "firecracker-snapshot",
        "class": klass,
        "vcpu_count": vcpu,
        "mem_size_mib": gib * 1024,
        "firecracker": {"version": version, "sha256": "f" * 64},
        "template": {"id": TEMPLATE, "tap": "fciabc", "mac": "02:fc:00:00:00:01"},
        "paths_baked_into_vmstate": {
            "drive_path_on_host": "disk.ext4",
            "vsock_uds_path": "vsock.sock",
        },
        "files": {
            key: {
                "file": name,
                "sha256": sha(FILES[name]),
                "logical_bytes": len(FILES[name]),
            }
            for key, name in (
                ("vmstate", "vmstate"),
                ("memory", "memory"),
                ("disk", "disk.ext4"),
            )
        },
    }
    value.update(manifest)
    (directory / "manifest.json").write_text(json.dumps(value))
    return directory


def a_snapshot(klass="small", root="/snap"):
    return fcd.Snapshot(
        klass,
        Path(root) / klass,
        TEMPLATE,
        "vsock.sock",
        "v1.17.0",
        {n: (sha(FILES[f]), len(FILES[f])) for n, f in fcd.SNAPSHOT_FILES.items()},
    )


class FakeLibc:
    """libc's mmap, mlock and munmap, answering what the test sets up."""

    class Fn:
        def __init__(self, result):
            self.result, self.calls = result, []

        def __call__(self, *args):
            self.calls.append(args)
            return self.result

    def __init__(self, address=0x7F0000000000, mlock=0):
        self.mmap, self.mlock, self.munmap = (
            self.Fn(address),
            self.Fn(mlock),
            self.Fn(0),
        )


class PinnedFileTest(unittest.TestCase):
    def setUp(self):
        self.path = tmpdir(self) / "memory"
        self.path.write_bytes(b"m" * 8192)

    def pin(self, libc):
        with (
            patch.object(fcd.ctypes, "CDLL", return_value=libc),
            patch.object(fcd.ctypes, "get_errno", return_value=errno.ENOMEM),
        ):
            return fcd.PinnedFile(self.path)

    def test_a_locked_file_is_mapped_read_only_shared_and_unmapped_on_close(self):
        libc = FakeLibc()
        pinned = self.pin(libc)
        self.assertEqual((pinned.locked, pinned.error, pinned.size), (True, None, 8192))
        ((_, size, prot, flags, _fd, offset),) = libc.mmap.calls
        self.assertEqual(
            (size, prot, flags, offset), (8192, 1, 1, 0)
        )  # PROT_READ, MAP_SHARED
        self.assertEqual(libc.mlock.calls, [(0x7F0000000000, 8192)])
        self.assertEqual(libc.munmap.calls, [])
        pinned.close()
        pinned.close()  # idempotent
        self.assertEqual(libc.munmap.calls, [(0x7F0000000000, 8192)])
        self.assertFalse(pinned.locked)

    def test_a_refused_lock_still_reads_the_file_in_and_says_why(self):
        libc = FakeLibc(mlock=-1)
        with patch.object(fcd, "hash_file") as read:
            pinned = self.pin(libc)
        read.assert_called_once_with(self.path)
        self.assertEqual(
            (pinned.locked, pinned.error), (False, os.strerror(errno.ENOMEM))
        )
        self.assertEqual(libc.munmap.calls, [(0x7F0000000000, 8192)])  # nothing held

    def test_a_failed_mapping_is_an_error(self):
        with self.assertRaises(OSError):
            self.pin(FakeLibc(address=ctypes_failed()))

    def test_the_real_syscalls_read_the_file_in_and_lock_it_where_allowed(self):
        pinned = fcd.PinnedFile(self.path)
        self.addCleanup(pinned.close)
        self.assertEqual(pinned.size, 8192)
        self.assertEqual(
            pinned.locked, pinned.error is None
        )  # a sandbox may refuse the lock


def ctypes_failed():
    return (1 << 64) - 1  # MAP_FAILED


class SnapshotManifestTest(unittest.TestCase):
    def setUp(self):
        self.root = tmpdir(self)

    def test_a_coherent_snapshot_is_read(self):
        write_snapshot(self.root)
        snapshot = fcd.read_snapshot(self.root / "small", "small", "v1.17.0")
        self.assertEqual(
            (snapshot.template_id, snapshot.vsock_name, snapshot.firecracker),
            (TEMPLATE, "vsock.sock", "v1.17.0"),
        )
        self.assertEqual(
            snapshot.files["memory"], (sha(FILES["memory"]), len(FILES["memory"]))
        )
        self.assertEqual(snapshot.path("disk"), self.root / "small" / "disk.ext4")

    def test_the_template_resolvers_are_read_from_its_boot_arguments(self):
        boot = (
            "console=ttyS0 ci.fc_id="
            + TEMPLATE
            + " ci.fc_ip=172.31.254.2/30 ci.fc_dns=1.1.1.1,9.9.9.9 ci.fc_job_seconds=21600"
        )
        write_snapshot(self.root, template={"id": TEMPLATE, "boot_args": boot})
        snapshot = fcd.read_snapshot(self.root / "small", "small", "v1.17.0")
        self.assertEqual(snapshot.dns, ("1.1.1.1", "9.9.9.9"))

    def test_a_manifest_that_does_not_say_has_no_template_resolvers(self):
        write_snapshot(self.root)
        self.assertEqual(
            fcd.read_snapshot(self.root / "small", "small", "v1.17.0").dns, ()
        )

    def test_each_incoherence_is_refused_with_its_reason(self):
        def edit(path, value):
            def apply(manifest):
                node = manifest
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = value

            return apply

        def drop(*path):
            def apply(manifest):
                node = manifest
                for key in path[:-1]:
                    node = node[key]
                del node[path[-1]]

            return apply

        cases = (
            (
                edit(["firecracker", "version"], "v1.16.0"),
                "firecracker_version_mismatch:v1.16.0!=v1.17.0",
            ),
            (edit(["kind"], "other"), "manifest_unexpected"),
            (edit(["class"], "large"), "manifest_unexpected"),
            (edit(["schema"], 2), "manifest_unexpected"),
            (edit(["vcpu_count"], 8), "manifest_class_shape_mismatch"),
            (edit(["mem_size_mib"], 1), "manifest_class_shape_mismatch"),
            (
                edit(["paths_baked_into_vmstate", "drive_path_on_host"], "other.ext4"),
                "baked_paths_unsupported",
            ),
            (
                edit(["paths_baked_into_vmstate", "vsock_uds_path"], "/abs/vsock"),
                "baked_paths_unsupported",
            ),
            (
                edit(["paths_baked_into_vmstate", "vsock_uds_path"], "../v"),
                "baked_paths_unsupported",
            ),
            (edit(["template", "id"], "short"), "template_id_unexpected"),
            (edit(["files", "memory", "sha256"], "nothex"), "manifest_unexpected"),
            (edit(["files", "memory", "file"], "elsewhere"), "manifest_unexpected"),
            (edit(["files", "memory", "logical_bytes"], 7), "memory_size_mismatch"),
            (drop("files", "disk"), "manifest_unexpected"),
            (drop("template"), "manifest_unexpected"),
        )
        for index, (mutate, reason) in enumerate(cases):
            with self.subTest(reason=reason, index=index):
                directory = write_snapshot(self.root / str(index))
                manifest = json.loads((directory / "manifest.json").read_text())
                mutate(manifest)
                (directory / "manifest.json").write_text(json.dumps(manifest))
                with self.assertRaises(fcd.SnapshotRefused) as caught:
                    fcd.read_snapshot(directory, "small", "v1.17.0")
                self.assertEqual(str(caught.exception), reason)

    def test_missing_files_and_manifests_are_named(self):
        with self.assertRaises(fcd.SnapshotRefused) as caught:
            fcd.read_snapshot(self.root / "none", "small", "v1.17.0")
        self.assertEqual(str(caught.exception), "snapshot_missing")
        directory = write_snapshot(self.root / "a")
        (directory / "memory").unlink()
        with self.assertRaises(fcd.SnapshotRefused) as caught:
            fcd.read_snapshot(directory, "small", "v1.17.0")
        self.assertEqual(str(caught.exception), "memory_missing")
        directory = write_snapshot(self.root / "b")
        (directory / "manifest.json").write_text("{not json")
        with self.assertRaises(fcd.SnapshotRefused) as caught:
            fcd.read_snapshot(directory, "small", "v1.17.0")
        self.assertEqual(str(caught.exception), "manifest_unreadable")

    def test_hash_file_matches_sha256_across_chunk_boundaries(self):
        data = os.urandom(5000)
        path = self.root / "blob"
        path.write_bytes(data)
        with patch.object(fcd, "HASH_CHUNK", 1024):
            self.assertEqual(fcd.hash_file(path), sha(data))
        path.write_bytes(b"")
        self.assertEqual(fcd.hash_file(path), sha(b""))


class RestoreHostCase(unittest.IsolatedAsyncioTestCase):
    """A SystemHost with commands faked and a snapshot directory on disk."""

    cfg_overrides = {}
    short_paths = False

    async def asyncSetUp(self):
        self.root = tmpdir(self, short=self.short_paths)
        self.cgroups = self.root / "cgroup"
        (self.cgroups / fcd.NAMES.slice).mkdir(parents=True)
        self.cfg = config(
            self.root / "fcd",
            **{"slots": 2, "restore": True, "standby_pool": 0, **self.cfg_overrides},
        )
        (self.cfg.root / "vms").mkdir(parents=True)
        (self.cfg.root / "spare").mkdir()
        self.runner = FakeRunner(
            {
                "--version": "Firecracker v1.17.0\n\nSupported snapshot data format versions: 5.0.0\n"
            }
        )
        self.host = fcd.SystemHost(
            self.cfg, self.runner, self.cgroups, self.root / "proc"
        )
        self.host.loop = asyncio.get_running_loop()
        self.host.uid, self.host.gid = os.getuid(), os.getgid()
        self.host.refill_wake = asyncio.Event()
        self.addAsyncCleanup(self.host.close)
        patcher = patch.object(
            self.host, "_bin", side_effect=lambda name: "/usr/bin/" + name
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.snapshots = self.cfg.snapshot_root
        self.logs = []
        logger = patch.object(
            fcd, "log", lambda event, **f: self.logs.append((event, f))
        )
        logger.start()
        self.addCleanup(logger.stop)

    def vm(self, klass="small", index=0, snapshot=None):
        return fcd.VM(self.cfg, klass, fcd.build_slots(self.cfg)[index], 0.0, snapshot)

    def copy_reflink(self):
        patcher = patch.object(fcd, "ficlone", copy_clone)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def verified(self, klass="small"):
        write_snapshot(self.snapshots, klass)
        await self.host._discover_snapshots()
        await self.host.verify_task
        return self.host.snapshots[klass]


class SnapshotDiscoveryTest(RestoreHostCase):
    async def test_a_snapshot_is_usable_only_after_its_hashes_match(self):
        write_snapshot(self.snapshots, "small")
        started, release = threading.Event(), threading.Event()
        real = fcd.hash_file

        def gated(path, stop=None):
            started.set()
            release.wait()
            return real(path, stop)

        with patch.object(fcd, "hash_file", gated):
            await self.host._discover_snapshots()
            await asyncio.get_running_loop().run_in_executor(None, started.wait)
            # hashing is in flight: the daemon would be serving, and this class cold boots
            self.assertEqual(self.host.restore_status("small")["state"], "verifying")
            self.assertIsNone(self.host.snapshot_for("small"))
            self.assertFalse(self.host.restore_settled())
            release.set()
            await self.host.verify_task
        self.assertEqual(self.host.restore_status("small")["state"], "ready")
        self.assertEqual(self.host.snapshot_for("small").template_id, TEMPLATE)
        self.assertTrue(self.host.restore_settled())

    async def test_restore_off_never_uses_a_snapshot(self):
        await self.verified()
        self.cfg.restore = False
        self.assertIsNone(self.host.snapshot_for("small"))
        self.assertEqual(
            self.host.restore_status("small"), {"state": "off", "error": None}
        )

    async def test_a_corrupted_memory_file_is_refused_by_name(self):
        directory = write_snapshot(self.snapshots, "small")
        with open(directory / "memory", "r+b") as f:  # same size, one byte flipped
            f.write(b"X")
        await self.host._discover_snapshots()
        await self.host.verify_task
        status = self.host.restore_status("small")
        self.assertEqual(status, {"state": "refused", "error": "memory_hash_mismatch"})
        self.assertIsNone(self.host.snapshot_for("small"))
        self.assertTrue(self.host.restore_settled())

    async def test_every_corrupt_file_is_named_and_classes_are_judged_alone(self):
        write_snapshot(self.snapshots, "small")
        bad = write_snapshot(self.snapshots, "medium")
        (bad / "vmstate").write_bytes(b"Xmstate bytes"[: len(FILES["vmstate"])])
        (bad / "disk.ext4").write_bytes(b"X" * len(FILES["disk.ext4"]))
        await self.host._discover_snapshots()
        await self.host.verify_task
        self.assertEqual(self.host.restore_status("small")["state"], "ready")
        self.assertEqual(
            self.host.restore_status("medium")["error"],
            "vmstate_hash_mismatch,disk_hash_mismatch",
        )
        self.assertEqual(self.host.restore_status("large")["error"], "snapshot_missing")
        self.assertEqual(sorted(self.host.snapshots), ["small"])

    async def test_a_firecracker_version_mismatch_is_refused_without_hashing(self):
        write_snapshot(self.snapshots, "small", version="v1.16.2")
        with patch.object(fcd, "hash_file", side_effect=AssertionError("hashed")):
            await self.host._discover_snapshots()
        self.assertIsNone(self.host.verify_task)
        self.assertEqual(
            self.host.restore_status("small")["error"],
            "firecracker_version_mismatch:v1.16.2!=v1.17.0",
        )

    async def test_a_firecracker_below_the_advisory_fix_refuses_every_class(self):
        # No restore on a Firecracker affected by GHSA-48ww-rqpp-2mgm, even with a matching manifest.
        write_snapshot(self.snapshots, "small", version="v1.16.1")
        self.runner.answers = {"--version": "Firecracker v1.16.1\n"}
        with patch.object(fcd, "hash_file", side_effect=AssertionError("hashed")):
            await self.host._discover_snapshots()
        for klass in fcd.CLASSES:
            error = self.host.restore_status(klass)["error"]
            self.assertTrue(error.startswith("firecracker_too_old:v1.16.1<v1.16.2"), error)
            self.assertIn("GHSA-48ww-rqpp-2mgm", error)
        self.assertIsNone(self.host.verify_task)
        self.assertEqual(self.host.snapshots, {})

    async def test_an_unreadable_firecracker_version_refuses_every_class(self):
        write_snapshot(self.snapshots, "small")
        self.runner.answers = {"--version": "garbage"}
        await self.host._discover_snapshots()
        for klass in fcd.CLASSES:
            self.assertTrue(
                self.host.restore_status(klass)["error"].startswith(
                    "firecracker_version_unreadable"
                )
            )
        self.assertIsNone(self.host.verify_task)

    async def test_an_unreadable_file_is_refused_not_raised(self):
        write_snapshot(self.snapshots, "small")
        with patch.object(
            fcd, "hash_file", side_effect=OSError(errno.EIO, "Input/output error")
        ):
            await self.host._discover_snapshots()
            await self.host.verify_task
        self.assertEqual(
            self.host.restore_status("small")["error"],
            "snapshot_unreadable:Input/output error",
        )

    async def test_an_unexpected_error_while_hashing_still_settles_the_class(self):
        write_snapshot(self.snapshots, "small")
        with patch.object(fcd, "hash_file", side_effect=RuntimeError("boom")):
            await self.host._discover_snapshots()
            await self.host.verify_task
        self.assertEqual(
            self.host.restore_status("small")["error"],
            "snapshot_verify_error:RuntimeError",
        )
        self.assertTrue(
            self.host.restore_settled()
        )  # a warm pool waiting on it can go on

    async def test_a_refusal_is_logged_and_drops_the_classes_spare_files(self):
        self.copy_reflink()
        snapshot = await self.verified()
        self.host._make_restore_spare(snapshot)
        (spare,) = self.host.restore_spare["small"]
        self.host.refuse_snapshot("small", "restore_unsupported: no reidentify")
        self.assertEqual(self.host.restore_status("small")["state"], "refused")
        self.assertIsNone(self.host.snapshot_for("small"))
        self.assertFalse(spare.exists())  # set aside for the purge
        self.assertEqual(len(list((self.cfg.root / "trash").iterdir())), 1)
        self.host.refuse_snapshot(
            "large", "unknown"
        )  # a class that was never usable: no-op
        self.assertEqual(self.host.restore_status("large")["error"], "snapshot_missing")


class FakePin:
    def __init__(self, path, locked=True):
        self.path, self.size, self.locked, self.error = (
            path,
            8 * GIB,
            locked,
            None if locked else "Cannot allocate memory",
        )
        self.closed = 0

    def close(self):
        self.closed += 1


class SnapshotPinTest(RestoreHostCase):
    """A class is ready only once its memory file is resident and locked."""

    cfg_overrides = {"snapshot_memory": "share"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pins = []

        def pin(path):
            self.pins.append(FakePin(path))
            return self.pins[-1]

        self.host.pin = pin

    async def test_the_memory_file_is_pinned_before_the_class_is_ready(self):
        write_snapshot(self.snapshots, "small")
        started, release = threading.Event(), threading.Event()

        def gated(path):
            started.set()
            release.wait()
            return FakePin(path)

        self.host.pin = gated
        await self.host._discover_snapshots()
        await asyncio.get_running_loop().run_in_executor(None, started.wait)
        # hashed and now being read in: the class still cold boots
        self.assertEqual(self.host.restore_status("small")["state"], "verifying")
        self.assertIsNone(self.host.snapshot_for("small"))
        release.set()
        await self.host.verify_task
        self.assertEqual(self.host.restore_status("small")["state"], "ready")
        self.assertEqual(
            self.host.pinned_status(),
            {"small": {"gib": 8.0, "locked": True, "error": None}},
        )
        event, fields = next(e for e in self.logs if e[0] == "snapshot_pinned")
        self.assertEqual(
            (fields["class"], fields["locked"], fields["gib"]), ("small", True, 8.0)
        )

    async def test_a_file_that_could_not_be_locked_still_restores_and_the_health_says_so(
        self,
    ):
        self.host.pin = lambda path: FakePin(path, locked=False)
        await self.verified()
        self.assertEqual(self.host.restore_status("small")["state"], "ready")
        self.assertEqual(
            self.host.pinned_status()["small"],
            {"gib": 8.0, "locked": False, "error": "Cannot allocate memory"},
        )

    async def test_a_pin_that_fails_is_logged_and_does_not_refuse_the_class(self):
        def broken(path):
            raise OSError(errno.EIO, "Input/output error")

        self.host.pin = broken
        await self.verified()
        self.assertEqual(self.host.restore_status("small")["state"], "ready")
        self.assertEqual(self.host.pinned_status(), {})
        self.assertIn(
            ("snapshot_pin_failed", {"class": "small", "error": "Input/output error"}),
            self.logs,
        )

    async def test_a_cloned_memory_file_or_pinning_switched_off_pins_nothing(self):
        for name, value in (("snapshot_memory", "clone"), ("pin_memory", False)):
            with self.subTest(**{name: value}):
                setattr(self.cfg, name, value)
                self.host.snapshots.clear()
                await self.host._verify_class(
                    fcd.read_snapshot(
                        write_snapshot(tmpdir(self), "small"), "small", "v1.17.0"
                    )
                )
                self.assertEqual(self.pins, [])
                setattr(
                    self.cfg,
                    name,
                    {"snapshot_memory": "share", "pin_memory": True}[name],
                )

    async def test_only_the_classes_named_in_pin_classes_are_locked_and_the_rest_still_restore(self):
        self.cfg.pin_classes = "medium"
        for klass in ("small", "medium"):
            write_snapshot(self.snapshots, klass)
        await self.host._discover_snapshots()
        await self.host.verify_task
        self.assertEqual(
            {k: self.host.restore_status(k)["state"] for k in ("small", "medium")},
            {"small": "ready", "medium": "ready"},
        )
        self.assertEqual([p.path for p in self.pins], [self.snapshots / "medium" / "memory"])
        self.assertEqual(list(self.host.pinned_status()), ["medium"])

    def test_pin_classes_defaults_to_every_class_and_a_bad_list_is_an_error_at_start(self):
        base = fcd.Config()
        self.assertEqual(base.pinned_classes, frozenset({"small", "medium", "large"}))  # medium-lite has no snapshot to pin
        self.assertEqual(dataclasses.replace(base, pin_classes="small, medium").pinned_classes, {"small", "medium"})
        for bad in ("huge", "small,xl", ",,"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dataclasses.replace(base, pin_classes=bad).pinned_classes
        with patch.dict(os.environ, {"FCD_PIN_CLASSES": "small,medium"}):
            self.assertEqual(fcd.Config.from_env().pinned_classes, {"small", "medium"})
        with patch.dict(os.environ, {"FCD_PIN_CLASSES": "huge"}), self.assertRaises(ValueError):
            fcd.Config.from_env()

    async def test_a_refused_class_gives_its_pin_back(self):
        await self.verified()
        (pinned,) = self.pins
        self.host.refuse_snapshot("small", "restore_unsupported: no reidentify")
        self.assertEqual(pinned.closed, 1)
        self.assertEqual(self.host.pinned_status(), {})

    async def test_closing_the_host_unlocks_every_pin(self):
        await self.verified()
        (pinned,) = self.pins
        await self.host.close()
        self.assertEqual((pinned.closed, self.host.pinned_status()), (1, {}))


class RestoreFilesTest(RestoreHostCase):
    async def test_restore_files_are_reflinks_of_disk_and_memory_owned_by_the_vm_user(
        self,
    ):
        self.copy_reflink()
        snapshot = await self.verified()
        vm = self.vm(snapshot=snapshot)
        self.host._restore_clone_into(vm)
        self.assertEqual(vm.disk_source, "reflink")  # nothing pre-made yet
        self.assertEqual(vm.disk.read_bytes(), FILES["disk.ext4"])
        self.assertEqual((vm.dir / "memory").read_bytes(), FILES["memory"])
        self.assertEqual(vm.disk_source, "reflink")
        self.assertEqual((vm.dir / "vmstate").read_bytes(), FILES["vmstate"])
        self.assertEqual(
            sorted(p.name for p in vm.dir.iterdir()), ["disk.ext4", "memory", "vmstate"]
        )

    async def test_a_snapshot_replaced_under_the_daemon_is_refused_not_mixed(self):
        self.copy_reflink()
        snapshot = await self.verified()
        self.host._make_restore_spare(snapshot)
        self.assertTrue(snapshot.unchanged())
        # an installer swaps the class directory: new files at the same paths
        new = self.snapshots / "small.new"
        write_snapshot(
            self.snapshots / "new", "small", files={**FILES, "memory": b"memory bytes"}
        )
        (self.snapshots / "small").rename(self.snapshots / "small.old")
        (self.snapshots / "new" / "small").rename(self.snapshots / "small")
        self.assertFalse(snapshot.unchanged())
        self.assertIsNone(
            self.host.snapshot_for("small")
        )  # refused: the next create cold boots
        status = self.host.restore_status("small")
        self.assertEqual(status["state"], "refused")
        self.assertTrue(status["error"].startswith("snapshot_replaced"))
        self.assertEqual(self.host.restore_pool(), {})
        self.assertEqual(
            list((self.cfg.root / "spare").iterdir()), []
        )  # the old pairs are set aside
        self.assertFalse(new.exists())

    async def test_a_swap_in_the_middle_of_a_clone_leaves_nothing_behind(self):
        snapshot = await self.verified()
        vm = self.vm(snapshot=snapshot)
        copies = []

        def swapping_clone(src, dst, mode=0o600):
            shutil.copyfile(src, dst)
            copies.append(dst)
            if len(copies) == 2:  # after vmstate and disk, before memory
                os.replace(
                    self.snapshots / "small" / "memory",
                    self.snapshots / "small" / "memory.old",
                )
                (self.snapshots / "small" / "memory").write_bytes(b"another build")

        with patch.object(fcd, "ficlone", swapping_clone):
            with self.assertRaisesRegex(fcd.HostError, "snapshot_replaced"):
                self.host._restore_clone_into(vm)
            with self.assertRaisesRegex(fcd.HostError, "snapshot_replaced"):
                self.host._make_restore_files(snapshot, self.cfg.root / "spare" / "x")
        self.assertFalse(vm.dir.exists())
        self.assertEqual(list((self.cfg.root / "spare").iterdir()), [])

    async def test_restore_files_are_handed_over_before_their_folder_never_through_a_link(self):
        self.copy_reflink()
        snapshot = await self.verified()
        target = self.cfg.root / "spare" / "x"
        sentinel = self.cfg.root / "root-only"
        sentinel.write_bytes(b"root\n")
        chowned = []

        def chown(path, uid, gid, follow_symlinks=True):
            chowned.append((Path(path), os.path.islink(path), follow_symlinks))
            if Path(path) == target:
                # The folder's new owner puts a link where the vmstate was.
                (target / "vmstate").unlink()
                (target / "vmstate").symlink_to(sentinel)

        with patch.object(fcd.os, "chown", side_effect=chown):
            self.host._make_restore_files(snapshot, target)
        self.assertEqual(chowned[-1], (target, False, False))
        self.assertEqual(
            sorted(chowned[:-1]),
            sorted((target / name, False, False) for name in ("vmstate", fcd.DRIVE_NAME, "memory")),
        )
        self.assertEqual(sentinel.read_bytes(), b"root\n")

    async def test_a_pair_made_before_a_swap_is_not_used_after_it(self):
        self.copy_reflink()
        snapshot = await self.verified()
        self.host._make_restore_spare(snapshot)
        (self.snapshots / "small" / "vmstate").write_bytes(b"replaced")
        vm = self.vm(snapshot=snapshot)
        with self.assertRaisesRegex(fcd.HostError, "snapshot_replaced"):
            self.host._restore_clone_into(vm)
        self.assertFalse(vm.dir.exists())

    async def test_a_spare_finished_after_a_swap_is_dropped_not_pooled(self):
        self.copy_reflink()
        snapshot = await self.verified()
        (self.snapshots / "small" / "memory").write_bytes(b"replaced")
        self.host._make_restore_spare(snapshot)
        self.assertEqual(len(self.host.restore_spare["small"]), 0)
        self.assertEqual(list((self.cfg.root / "spare").iterdir()), [])

    async def test_refusing_a_class_never_iterates_a_pool_the_clone_threads_use(self):
        self.copy_reflink()
        snapshot = await self.verified()
        self.host._make_restore_spare(snapshot)

        class Pool(collections.deque):
            def __iter__(self):
                raise RuntimeError("deque mutated during iteration")

        self.host.restore_spare["small"] = Pool(self.host.restore_spare["small"])
        self.host.refuse_snapshot("small", "restore_unsupported: no reidentify")
        self.assertEqual(len(self.host.restore_spare["small"]), 0)
        self.assertEqual(list((self.cfg.root / "spare").iterdir()), [])

    async def test_a_create_renames_a_pre_made_pair_into_place(self):
        self.copy_reflink()
        snapshot = await self.verified()
        self.host._make_restore_spare(snapshot)
        self.assertEqual(self.host.restore_pool(), {"small": 1})
        vm = self.vm(snapshot=snapshot)
        self.host._restore_clone_into(vm)
        self.assertEqual(vm.disk_source, "spare")
        self.assertEqual((vm.dir / "memory").read_bytes(), FILES["memory"])
        self.assertEqual(list((self.cfg.root / "spare").iterdir()), [])
        self.assertEqual(self.host.restore_pool(), {"small": 0})

    async def test_the_pool_is_refilled_per_verified_class_to_its_target(self):
        self.copy_reflink()
        self.cfg.restore_pool, self.cfg.clone_pool = 3, 0
        await self.verified("small")
        await self.host.refill()
        self.assertEqual(self.host.restore_pool(), {"small": 3})
        self.assertEqual(len(list((self.cfg.root / "spare").iterdir())), 3)

    async def test_shared_memory_clones_only_the_disk(self):
        self.copy_reflink()
        self.cfg.snapshot_memory = "share"
        snapshot = await self.verified()
        vm = self.vm(snapshot=snapshot)
        self.host._restore_clone_into(vm)
        self.assertEqual(
            sorted(p.name for p in vm.dir.iterdir()), ["disk.ext4", "vmstate"]
        )

    async def test_a_clone_that_cannot_reflink_fails_and_leaves_nothing(self):
        snapshot = await self.verified()
        vm = self.vm(snapshot=snapshot)
        with patch.object(
            fcd.fcntl, "ioctl", side_effect=OSError(errno.EOPNOTSUPP, "no reflink")
        ):
            with self.assertRaisesRegex(fcd.HostError, "reflink_failed"):
                self.host._restore_clone_into(vm)
            with self.assertRaisesRegex(fcd.HostError, "reflink_failed"):
                self.host._make_restore_spare(snapshot)
        self.assertFalse(vm.dir.exists())
        self.assertEqual(list((self.cfg.root / "spare").iterdir()), [])

    async def test_clone_step_picks_the_restore_files_for_a_restoring_vm(self):
        self.copy_reflink()
        snapshot = await self.verified()
        self.host.shards = [self.root / "unused"]
        vm = self.vm(snapshot=snapshot)
        await self.host.clone(vm)
        self.assertTrue((vm.dir / "memory").exists())


class RestoreVmmTest(RestoreHostCase):
    def test_a_restore_runs_firecracker_with_an_api_socket_and_no_config(self):
        snapshot = a_snapshot()
        restored, cold = self.vm(snapshot=snapshot), self.vm(index=1)
        argv = self.host.systemd_run_argv(restored)
        self.assertEqual(argv[argv.index("--id") - 1], self.cfg.firecracker)
        self.assertEqual(argv[argv.index("--id") + 2 :], ["--api-sock", "api.sock"])
        self.assertNotIn("--no-api", argv)
        self.assertNotIn("--config-file", argv)
        self.assertIn("--property=WorkingDirectory=" + str(restored.dir), argv)
        cold_argv = self.host.systemd_run_argv(cold)
        self.assertNotIn("--no-api", cold_argv)
        self.assertEqual(
            cold_argv[cold_argv.index("--id") + 2 :],
            ["--api-sock", "api.sock", "--config-file", str(cold.config)],
        )

    async def test_start_unlinks_stale_api_socket_before_cold_boot_spawn(self):
        cold = self.vm(klass="medium-4c")
        cold.dir.mkdir()
        stale = cold.dir / fcd.API_SOCKET
        stale.write_text("stale")
        seen = {}

        async def fake_run(argv, timeout=None):
            seen["argv"] = argv
            seen["stale_present_at_spawn"] = stale.exists()
            seen["config_present_at_spawn"] = cold.config.exists()
            return b""

        self.host.run = fake_run
        self.host._main_pid = lambda v: 4242
        await self.host.start(cold)
        self.assertFalse(seen["stale_present_at_spawn"])
        self.assertTrue(seen["config_present_at_spawn"])
        self.assertEqual(
            seen["argv"][seen["argv"].index("--id") + 2 :],
            ["--api-sock", "api.sock", "--config-file", str(cold.config)],
        )

    async def test_start_writes_no_boot_config_for_a_restore(self):
        vm = self.vm(snapshot=a_snapshot())
        vm.dir.mkdir()
        self.host._main_pid = lambda v: 4242
        await self.host.start(vm)
        self.assertFalse(vm.config.exists())

    def sentinel(self, data=b"root-only secret\n"):
        """A file only root may read, standing in for any root file the VM user would like to see."""
        path = self.root / "sentinel"
        path.write_bytes(data)
        path.chmod(0o600)
        return path, data

    async def cold_started(self, plant=None):
        """A cold VM started with its VMM faked; `plant(vm)` runs first, as the VM user could have."""
        vm = self.vm(klass="medium-4c")
        vm.dir.mkdir()

        async def fake_run(argv, **kwargs):
            return 0, "", ""

        self.host.run = fake_run
        self.host._main_pid = lambda v: 4242
        if plant is not None:
            plant(vm)
        await self.host.start(vm)
        return vm

    async def test_console_tail_never_reads_a_root_file_through_a_link(self):
        sentinel, secret = self.sentinel()
        # The VM's own folder is the VM user's: a console.log link there is not what fcd reads or systemd appends to.
        vm = await self.cold_started(lambda vm: os.symlink(sentinel, vm.dir / "console.log"))
        argv = self.host.systemd_run_argv(vm)
        self.assertIn("--property=StandardOutput=append:" + str(vm.console), argv)
        self.assertEqual(vm.console.parent, self.cfg.root / fcd.VM_HOST_DIR / vm.id)
        info = os.lstat(vm.console)
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.geteuid(), 0o600))
        self.assertEqual(stat.S_IMODE(os.stat(vm.host_dir).st_mode), 0o711)
        self.assertEqual(self.host.console_tail(vm), "")
        with open(vm.console, "ab") as console:
            console.write(b"x" * 5000 + b"guest said goodbye\n")
        tail = self.host.console_tail(vm)
        self.assertEqual(len(tail), fcd.CONSOLE_TAIL_BYTES)
        self.assertTrue(tail.endswith("guest said goodbye\n"))
        # Even a link or another file put in its place in fcd's own folder is never read.
        for swap in (os.symlink, os.link):
            vm.console.unlink()
            swap(sentinel, vm.console)
            self.assertNotIn("secret", self.host.console_tail(vm))
        self.assertEqual(sentinel.read_bytes(), secret)

    async def test_a_failed_create_reports_no_byte_of_a_linked_root_file(self):
        sentinel, secret = self.sentinel()
        vm = await self.cold_started(lambda vm: os.symlink(sentinel, vm.dir / "console.log"))
        daemon = fcd.Fcd(self.cfg, self.host, logger=lambda *a, **k: None)
        daemon.loop = asyncio.get_running_loop()
        vm.exited.set()
        vm.console.write_bytes(b"kernel panic\n")
        with self.assertRaises(fcd.ApiError) as error:
            await daemon._wait_ready(vm)
        self.assertEqual((error.exception.code, error.exception.detail), ("vm_exited", "kernel panic\n"))
        vm.console.unlink()
        os.symlink(sentinel, vm.console)
        with self.assertRaises(fcd.ApiError) as error:
            await daemon._wait_ready(vm)
        self.assertEqual(error.exception.code, "vm_exited")
        self.assertEqual(error.exception.detail, "")

    async def test_a_linked_config_json_is_never_written_or_chmodded(self):
        sentinel, secret = self.sentinel()

        def plant(vm):
            os.symlink(sentinel, vm.dir / "config.json")
            # Even one already in fcd's own folder (a stale name) is replaced, never followed.
            for directory in (vm.host_dir.parent, vm.host_dir):
                directory.mkdir(0o711)
                directory.chmod(0o711)
            os.symlink(sentinel, vm.config)

        vm = await self.cold_started(plant)
        self.assertEqual(sentinel.read_bytes(), secret)
        self.assertEqual(stat.S_IMODE(os.stat(sentinel).st_mode), 0o600)
        info = os.lstat(vm.config)
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual((info.st_uid, stat.S_IMODE(info.st_mode)), (os.geteuid(), 0o444))
        self.assertIn("boot-source", json.loads(vm.config.read_text()))
        self.assertTrue(os.path.islink(vm.dir / "config.json"))  # the VM user's link, left alone

    async def test_destroy_removes_the_vms_root_owned_folder(self):
        vm = await self.cold_started()
        self.host.proc = self.root / "proc"
        vm.pid = None
        await self.host.destroy(vm)
        self.assertFalse(os.path.lexists(vm.host_dir))
        self.assertFalse(vm.dir.exists())

    async def test_vm_sockets_are_never_reached_through_a_link(self):
        directory = Path(tempfile.mkdtemp(prefix="fcs", dir="/tmp"))
        self.addCleanup(shutil.rmtree, directory, True)
        served = []

        async def serve(reader, writer):
            served.append(True)
            writer.close()

        other = directory / "other.sock"
        server = await asyncio.start_unix_server(serve, path=str(other))
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        link = directory / "api.sock"
        os.symlink(other, link)
        with self.assertRaises(ConnectionRefusedError):
            await fcd.open_vm_socket(link)
        regular = directory / "v.sock"
        regular.write_text("not a socket")
        with self.assertRaises(ConnectionRefusedError):
            await fcd.open_vm_socket(regular)
        with self.assertRaises(FileNotFoundError):
            await fcd.open_vm_socket(directory / "missing.sock")
        self.assertEqual(served, [])
        reader, writer = await fcd.open_vm_socket(other)
        writer.close()
        await writer.wait_closed()

    def test_a_restored_vm_keeps_its_templates_id_and_vsock_path_until_reidentified(
        self,
    ):
        vm = self.vm(snapshot=a_snapshot())
        self.assertEqual(vm.guest_id, TEMPLATE)
        self.assertEqual(vm.vsock, vm.dir / "vsock.sock")
        self.assertEqual(vm.disk, vm.dir / "disk.ext4")
        cold = self.vm(index=1)
        self.assertEqual((cold.guest_id, cold.vsock), (cold.id, cold.dir / "v.sock"))
        vm.use_snapshot(None)  # falling back to a cold boot
        self.assertEqual(
            (vm.guest_id, vm.vsock, vm.reidentified), (vm.id, vm.dir / "v.sock", False)
        )


class FakeFirecrackerApi:
    """A Firecracker API socket that records requests and answers with a canned status."""

    def __init__(self, path):
        self.path, self.requests = path, []
        self.status, self.reply, self.hang = b"204 ", b"", None

    async def start(self):
        self.server = await asyncio.start_unix_server(self.serve, path=str(self.path))

    async def serve(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = int(
            next(
                l.split(b":")[1]
                for l in head.split(b"\r\n")
                if l.lower().startswith(b"content-length")
            )
        )
        body = await reader.readexactly(length)
        self.requests.append(
            (head.split(b"\r\n")[0].decode(), json.loads(body) if body else None)
        )
        if self.hang is not None:
            await self.hang.wait()
        writer.write(
            b"HTTP/1.1 "
            + self.status
            + b"\r\nServer: Firecracker API\r\nContent-Length: "
            + str(len(self.reply)).encode()
            + b"\r\n\r\n"
            + self.reply
        )
        with contextlib.suppress(
            ConnectionError
        ):  # the client gave up (a timeout test)
            await writer.drain()
        writer.close()

    async def close(self):
        self.server.close()
        await self.server.wait_closed()


class GuestMemoryTest(RestoreHostCase):
    """SystemHost.guest_memory() against a fake Firecracker API socket."""

    short_paths = True

    # A real reading of a medium guest, from /balloon/statistics.
    STATISTICS = {
        "target_pages": 0, "actual_pages": 0, "target_mib": 0, "actual_mib": 0, "swap_in": 0, "swap_out": 0,
        "major_faults": 5939, "minor_faults": 32615483, "free_memory": 10851901440, "total_memory": 16770224128,
        "available_memory": 14315683840, "disk_caches": 3386011648,
    }  # fmt: skip

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.vm_ = self.vm(snapshot=a_snapshot(root=str(self.snapshots)))
        self.vm_.dir.mkdir()
        self.api = FakeFirecrackerApi(self.vm_.dir / "api.sock")
        self.api.status = b"200 "
        await self.api.start()
        self.addAsyncCleanup(self.api.close)

    async def test_the_guests_anon_memory_is_total_less_free_less_disk_caches(self):
        self.api.reply = json.dumps(self.STATISTICS).encode()
        self.assertEqual(
            await self.host.guest_memory(self.vm_),
            {
                "total_bytes": 16770224128,
                "anon_bytes": 16770224128 - 10851901440 - 3386011648,
                "cache_bytes": 3386011648,
                "available_bytes": 14315683840,
            },
        )
        self.assertEqual(self.api.requests, [("GET /balloon/statistics HTTP/1.1", None)])

    async def test_a_guest_that_has_not_reported_gives_nothing_rather_than_an_error(self):
        self.api.status = b"400 "
        self.api.reply = json.dumps({"fault_message": "Statistics for the balloon device are not enabled"}).encode()
        self.assertIsNone(await self.host.guest_memory(self.vm_))
        for reply in ({}, {**self.STATISTICS, "disk_caches": "n/a"}, [1]):  # missing, not a number, not an object
            with self.subTest(reply=reply):
                self.api.status, self.api.reply = b"200 ", json.dumps(reply).encode()
                self.assertIsNone(await self.host.guest_memory(self.vm_))

    async def test_a_report_that_adds_up_to_more_than_the_total_is_clamped_at_zero(self):
        self.api.reply = json.dumps({**self.STATISTICS, "free_memory": 16 << 30, "disk_caches": 2 << 30}).encode()
        self.assertEqual((await self.host.guest_memory(self.vm_))["anon_bytes"], 0)

    async def test_a_vmm_without_an_api_socket_is_not_waited_for(self):
        other = self.vm(index=1, snapshot=a_snapshot(root=str(self.snapshots)))
        other.dir.mkdir()  # the directory, but the VMM never made a socket
        self.assertIsNone(await self.host.guest_memory(other))

    async def test_a_cold_boot_vm_reports_balloon_memory_and_handles_missing_or_refused_socket(
        self,
    ):
        for klass in ("medium-lite", "medium-4c"):
            with self.subTest(klass=klass):
                cold = self.vm(klass=klass, index=1)
                self.assertIsNone(cold.snapshot)
                cold.dir.mkdir(exist_ok=True)
                # Missing api.sock (e.g. Firecracker exited before creating it): returns None.
                self.assertIsNone(await self.host.guest_memory(cold))
                # Live api.sock on cold-boot VM: returns parsed balloon statistics.
                api = FakeFirecrackerApi(cold.dir / fcd.API_SOCKET)
                api.status = b"200 "
                api.reply = json.dumps(self.STATISTICS).encode()
                await api.start()
                try:
                    self.assertEqual(
                        await self.host.guest_memory(cold),
                        {
                            "total_bytes": 16770224128,
                            "anon_bytes": 16770224128 - 10851901440 - 3386011648,
                            "cache_bytes": 3386011648,
                            "available_bytes": 14315683840,
                        },
                    )
                    self.assertEqual(
                        api.requests, [("GET /balloon/statistics HTTP/1.1", None)]
                    )
                finally:
                    await api.close()
                # Stale api.sock refusing connections (VMM exited early): returns None without raising.
                (cold.dir / fcd.API_SOCKET).unlink(missing_ok=True)
                dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                dead.bind(str(cold.dir / fcd.API_SOCKET))
                dead.close()
                self.assertTrue((cold.dir / fcd.API_SOCKET).exists())
                self.assertIsNone(await self.host.guest_memory(cold, timeout=0.05))
                (cold.dir / fcd.API_SOCKET).unlink(missing_ok=True)


class SnapshotLoadTest(RestoreHostCase):
    short_paths = True

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.vm_ = self.vm(snapshot=a_snapshot(root=str(self.snapshots)))
        self.vm_.dir.mkdir()
        self.api = FakeFirecrackerApi(self.vm_.dir / "api.sock")
        await self.api.start()
        self.addAsyncCleanup(self.api.close)

    async def test_load_names_the_snapshot_clones_memory_and_the_slots_tap_and_resumes(
        self,
    ):
        await self.host.load(self.vm_)
        ((line, body),) = self.api.requests
        self.assertEqual(line, "PUT /snapshot/load HTTP/1.1")
        self.assertEqual(
            body,
            {
                "snapshot_path": str(self.vm_.dir / "vmstate"),
                "mem_backend": {
                    "backend_path": str(self.vm_.dir / "memory"),
                    "backend_type": "File",
                },
                "network_overrides": [{"iface_id": "eth0", "host_dev_name": "fcdt000"}],
                "resume_vm": True,
            },
        )

    async def test_load_refuses_a_snapshot_replaced_since_it_was_verified(self):
        self.vm_.snapshot = self.vm_.snapshot.__class__(
            *dataclasses.astuple(self.vm_.snapshot)[:6], {"vmstate": (0, 0, 0, 0)}
        )
        with self.assertRaisesRegex(fcd.HostError, "snapshot_replaced"):
            await self.host.load(self.vm_)
        self.assertEqual(self.api.requests, [])

    async def test_shared_memory_maps_the_snapshots_own_file(self):
        self.cfg.snapshot_memory = "share"
        await self.host.load(self.vm_)
        self.assertEqual(
            self.api.requests[0][1]["mem_backend"]["backend_path"],
            str(self.snapshots / "small" / "memory"),
        )

    async def test_the_slot_decides_the_tap(self):
        other = self.vm(index=1, snapshot=a_snapshot(root=str(self.snapshots)))
        other.dir.mkdir()
        api = FakeFirecrackerApi(other.dir / "api.sock")
        await api.start()
        self.addAsyncCleanup(api.close)
        await self.host.load(other)
        self.assertEqual(
            api.requests[0][1]["network_overrides"][0]["host_dev_name"], "fcdt001"
        )

    async def test_a_refusal_carries_firecrackers_fault_message(self):
        self.api.status, self.api.reply = (
            b"400 ",
            json.dumps({"fault_message": "bad snapshot: " + "x" * 400}).encode(),
        )
        with self.assertRaisesRegex(
            fcd.HostError, r"api_400:/snapshot/load:bad snapshot: x+"
        ) as caught:
            await self.host.load(self.vm_)
        self.assertLess(len(str(caught.exception)), 400)

    async def test_a_reply_that_is_not_json_is_still_an_error(self):
        self.api.status, self.api.reply = b"500 ", b"<html>"
        with self.assertRaisesRegex(fcd.HostError, "api_500"):
            await self.host.load(self.vm_)

    async def test_a_vmm_that_never_answers_is_cut_off(self):
        self.api.hang = asyncio.Event()
        self.cfg.load_timeout = 0.05
        with self.assertRaisesRegex(fcd.HostError, "api_timeout"):
            await self.host.load(self.vm_)
        self.api.hang.set()

    async def test_a_vmm_whose_socket_never_appears_is_cut_off(self):
        gone = self.vm(index=1, snapshot=a_snapshot())
        gone.dir.mkdir()
        self.cfg.load_timeout = 0.05
        with self.assertRaisesRegex(fcd.HostError, "api_timeout"):
            await self.host.load(gone)


class ReidentifyVsockTest(VsockCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.vm.use_snapshot(a_snapshot())
        self.vm.vsock = self.root / "v.sock"
        self.applied = None

        def agent(request):
            if request["op"] == "reidentify":
                self.applied = request
                result = {
                    "id": request["new_id"],
                    "hostname": request["hostname"],
                    "machine_id": request["machine_id"],
                    "address": request["address"],
                    "mac": request["mac"],
                    "urandom_first_8": "0011223344556677",
                    "clock_step_ms": 123456.7,
                    "vmgenid": True,
                }
                return {
                    **{k: request[k] for k in ("v", "id", "request_id")},
                    "op": "reidentify",
                    "ok": True,
                    "result": result,
                }
            return VsockCase.agent(self, request)

        self.respond = agent

    async def test_mixed_restores_after_rollback_negotiate_per_vm_after_reidentify(self):
        current = self.vm
        old = fcd.VM(self.host.cfg, "small", fcd.build_slots(self.host.cfg)[1], 0.0, a_snapshot())
        old.vsock = current.vsock
        agent = self.respond

        def strict(request):
            reply = agent(request)
            if request["op"] == "ready":
                reply["result"] = {"ready": True}
                if request["id"] == current.id:
                    reply["result"]["runner_phases"] = True
            if request["id"] == old.id and "runner_phases" in request:
                return {**reply, "ok": False, "error": "unknown_request_fields"}
            return reply

        self.respond = strict
        with patch.object(fcd, "runner_phase_marker", return_value=(1, 2, 3)) as marker:
            await self.ready_and_assign(current)
            await self.ready_and_assign(old)  # same class, now starting the rolled-back snapshot
            marker.assert_called_once_with()
            await asyncio.gather(self.host.status(current, 2), self.host.status(old, 2))
        self.assertEqual(self.ops(), ["reidentify", "ready", "start_runner"] * 2 + ["status"] * 2)
        for i, vm in ((0, current), (3, old)):
            self.assertEqual(self.requests[i]["id"], TEMPLATE)
            self.assertEqual(self.requests[i+1]["id"], vm.id)
            self.assertEqual(set(self.requests[i+2]), {"v", "id", "request_id", "op",
                                                       "jit_config", "runner_name", "job_seconds"})
        by_id = {self.requests[i]["id"]: i for i in (-2, -1)}
        self.assert_original_status(by_id[old.id])
        self.assertIs(self.requests[by_id[current.id]]["runner_phases"], True)
        current.use_snapshot(None)
        self.assertFalse(current.runner_phases_capable)
        self.assertIsNone(current.runner_phase_marker)

    async def test_probe_reidentifies_before_asking_whether_the_guest_is_ready(self):
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["reidentify", "ready"])
        self.assertEqual(self.requests[0]["id"], TEMPLATE)  # addressed as the template
        self.assertEqual(
            self.requests[1]["id"], self.vm.id
        )  # and as itself from then on
        self.assertEqual(self.vm.guest_id, self.vm.id)
        self.assertTrue(self.vm.reidentified)

    async def test_the_guest_gets_this_slots_identity_and_fresh_secrets(self):
        await self.host.probe(self.vm, 2)
        request, slot = self.applied, self.vm.slot
        self.assertEqual(request["new_id"], self.vm.id)
        self.assertEqual(request["address"], slot.guest_ip + "/30")
        self.assertEqual((request["gateway"], request["mac"]), (slot.gateway, slot.mac))
        self.assertEqual(request["dns"], list(fcd.DNS))
        self.assertEqual(request["hostname"], "fc-" + self.vm.id[:12])
        self.assertRegex(request["machine_id"], r"[a-f0-9]{32}\Z")
        self.assertNotEqual(request["machine_id"], self.vm.id)
        self.assertEqual(len(bytes.fromhex(request["seed"])), 64)
        self.assertAlmostEqual(
            request["time_ns"] / 1e9, __import__("time").time(), delta=60
        )
        self.assertEqual(self.vm.identity["urandom_first_8"], "0011223344556677")
        self.assertEqual(self.vm.identity["hostname"], "fc-" + self.vm.id[:12])

    async def test_resolvers_the_template_already_has_are_not_sent_again(self):
        # The agent rewrites a resolver it is given; the template's is already right.
        self.vm.use_snapshot(dataclasses.replace(a_snapshot(), dns=fcd.DNS))
        self.vm.vsock = self.root / "v.sock"
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.applied["dns"], [])

    async def test_a_different_resolver_pair_is_sent(self):
        self.vm.use_snapshot(dataclasses.replace(a_snapshot(), dns=("8.8.8.8",)))
        self.vm.vsock = self.root / "v.sock"
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.applied["dns"], list(fcd.DNS))

    async def test_two_vms_never_get_the_same_secrets(self):
        first = dict(await self._apply())
        other = fcd.VM(
            self.host.cfg, "small", fcd.build_slots(self.host.cfg)[1], 0.0, a_snapshot()
        )
        other.vsock = self.root / "v.sock"
        await self.host.probe(other, 2)
        second = self.applied
        for key in ("new_id", "address", "mac", "hostname", "machine_id", "seed"):
            self.assertNotEqual(first[key], second[key], key)

    async def _apply(self):
        await self.host.probe(self.vm, 2)
        return self.applied

    async def test_unique_identity_does_not_depend_on_how_the_memory_is_mapped(self):
        # Shared and cloned memory both start every guest with the same random state, clock and
        # names; what makes them different is what the host tells each guest, per VM, afterwards.
        applied = []
        for mode, slots in (
            ("clone", (0, 1)),
            ("share", (2, 3)),
        ):  # four VMs on four slots
            self.host.cfg.snapshot_memory = mode
            for index in slots:
                vm = fcd.VM(
                    self.host.cfg,
                    "small",
                    fcd.build_slots(self.host.cfg)[index],
                    0.0,
                    a_snapshot(),
                )
                vm.vsock = self.root / "v.sock"
                await self.host.probe(vm, 2)
                applied.append(dict(self.applied))
        for key in ("new_id", "address", "mac", "hostname", "machine_id", "seed"):
            values = [a[key] for a in applied]
            self.assertEqual(
                len(set(values)), len(values), key
            )  # four VMs, four values
        self.assertTrue(all(a["time_ns"] > 0 for a in applied))

    async def test_reidentify_happens_once(self):
        await self.host.probe(self.vm, 2)
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["reidentify", "ready", "ready"])

    async def test_a_cold_booted_vm_is_never_reidentified(self):
        cold = fcd.VM(self.host.cfg, "small", fcd.build_slots(self.host.cfg)[1], 0.0)
        cold.vsock = self.root / "v.sock"
        await self.host.probe(cold, 2)
        self.assertEqual(self.ops(), ["ready"])

    async def test_an_agent_without_reidentify_makes_the_restore_unsupported(self):
        for error in ("unknown_operation", "unknown_request_fields"):
            self.requests.clear()
            self.respond = lambda request, error=error: {
                **{k: request[k] for k in ("v", "id", "request_id")},
                "op": None,
                "ok": False,
                "error": error,
            }
            with (
                self.subTest(error=error),
                self.assertRaises(fcd.RestoreFailed) as caught,
            ):
                await self.host.probe(self.vm, 2)
            self.assertEqual(caught.exception.code, "restore_unsupported")
            self.assertEqual(
                self.ops(), ["reidentify"]
            )  # never asked whether it is ready

    async def test_any_other_refusal_is_final_too(self):
        self.respond = lambda request: {
            **{k: request[k] for k in ("v", "id", "request_id")},
            "op": "reidentify",
            "ok": False,
            "error": "entropy_reseed_failed",
        }
        with self.assertRaises(fcd.RestoreFailed) as caught:
            await self.host.probe(self.vm, 2)
        self.assertEqual(
            (caught.exception.code, caught.exception.detail),
            ("reidentify_refused", "entropy_reseed_failed"),
        )

    async def test_a_guest_that_applied_something_else_is_refused(self):
        def wrong(request):
            reply = VsockCase.agent(self, request)
            reply["result"] = {
                "id": request["new_id"],
                "hostname": "other",
                "machine_id": request["machine_id"],
                "mac": request["mac"],
                "address": request["address"],
            }
            return reply

        self.respond = wrong
        with self.assertRaises(fcd.RestoreFailed) as caught:
            await self.host.probe(self.vm, 2)
        self.assertEqual(
            (caught.exception.code, caught.exception.detail),
            ("reidentify_mismatch", "hostname"),
        )
        self.assertFalse(self.vm.reidentified)

    async def test_a_guest_that_is_not_answering_yet_is_a_retryable_failure(self):
        self.handshake = b""
        with self.assertRaisesRegex(fcd.HostError, "vsock_handshake") as caught:
            await self.host.probe(self.vm, 2)
        self.assertNotIsInstance(caught.exception, fcd.RestoreFailed)
        self.assertFalse(self.vm.reidentified)


class RestoreLifecycleTest(DaemonCase):
    cfg_overrides = {"restore": True, "restore_deadline": 0.05}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.host.snapshots["small"] = a_snapshot("small")

    def steps(self, vm_id):
        return [name for name, vm in self.host.calls if vm == vm_id]

    async def test_a_create_restores_the_class_snapshot_and_reidentifies_the_guest(
        self,
    ):
        client = await self.client()
        created = await self.create(client)
        self.assertTrue(created["ok"])
        self.assertEqual((created["boot"], created["warm"]), ("restore", False))
        self.assertNotIn("restore_error", created)
        self.assertEqual(
            sorted(created["phases_ms"]), ["clone", "load", "ready", "spawn", "total"]
        )
        vm = self.fcd.vms[created["vm"]]
        # clone the files, start the VMM, load the snapshot, then talk to the guest
        self.assertEqual(self.steps(vm.id), ["clone", "start", "load", "probe"])
        self.assertEqual((vm.guest_id, vm.reidentified), (vm.id, True))
        self.assertEqual(self.fcd.counters["restored"], 1)
        metrics = (await client.call(op="metrics"))["vms"][0]
        self.assertEqual(metrics["boot"], "restore")
        self.assertEqual(metrics["identity"]["hostname"], "fc-" + vm.id[:12])
        self.assertEqual(
            (await client.call(op="metrics"))["restore"]["classes"]["small"],
            {"state": "ready", "error": None},
        )

    async def test_a_class_without_a_usable_snapshot_cold_boots_and_says_why(self):
        self.host.restore_states["medium"] = {
            "state": "refused",
            "error": "memory_hash_mismatch",
        }
        client = await self.client()
        reply = await client.call(op="create", **{"class": "medium"})
        self.assertTrue(reply["ok"])
        self.assertEqual(
            (reply["boot"], reply["restore_error"]), ("cold", "memory_hash_mismatch")
        )
        self.assertEqual(
            sorted(reply["phases_ms"]), ["clone", "ready", "spawn", "total"]
        )
        self.assertNotIn("load", self.host.entered)
        self.assertEqual(self.fcd.counters["cold_booted"], 1)
        verifying = {"state": "verifying", "error": None}
        self.host.restore_states["large"] = verifying
        reply = await client.call(op="create", **{"class": "large"})
        self.assertEqual(
            (reply["boot"], reply["restore_error"]), ("cold", "snapshot_verifying")
        )

    async def test_restore_off_is_a_plain_cold_boot_with_nothing_to_report(self):
        self.host.snapshots.clear()
        reply = await self.create()
        self.assertEqual(reply["boot"], "cold")
        self.assertNotIn("restore_error", reply)

    async def test_a_failed_restore_step_cold_boots_the_same_vm(self):
        for step, code, error in (
            ("clone", "clone_failed", fcd.HostError("reflink_failed:EOPNOTSUPP")),
            ("start", "start_failed", fcd.HostError("failed:systemd-run:1")),
            (
                "load",
                "load_failed",
                fcd.HostError("api_400:/snapshot/load:bad snapshot"),
            ),
        ):
            with self.subTest(step=step):
                self.host.calls.clear()
                self.host.fail_once[step] = [error]
                reply = await self.create()
                self.assertTrue(reply["ok"], reply)
                self.assertEqual(reply["boot"], "cold")
                self.assertTrue(
                    reply["restore_error"].startswith(code), reply["restore_error"]
                )
                self.assertIn("restore_attempt", reply["phases_ms"])
                vm_id = reply["vm"]
                # the failed attempt was torn down, then the same VM cold booted on the same slot
                steps = self.steps(vm_id)
                self.assertEqual(steps.count("destroy"), 1)
                self.assertEqual(
                    steps[steps.index("destroy") + 1 :], ["clone", "start", "probe"]
                )
                self.assertEqual(self.host.running, {vm_id: self.fcd.vms[vm_id].pid})
                self.assertEqual(self.host.disks, {vm_id})
                self.assertEqual(self.fcd.vms[vm_id].guest_id, vm_id)
                await (await self.client()).call(op="destroy", vm=vm_id)
        self.assertEqual(
            self.fcd.counters["restore_fallbacks"],
            {"clone_failed": 1, "start_failed": 1, "load_failed": 1},
        )
        self.assertEqual(self.host.refused, [])  # transient: the class keeps restoring
        self.assert_pool_clean()

    async def test_a_restored_guest_that_never_answers_falls_back_at_the_restore_deadline(
        self,
    ):
        async def probe(vm, timeout):
            if vm.snapshot is not None:
                raise fcd.HostError("guest_unreachable:OSError")
            return {"boot_id": "fake"}

        self.host.probe = probe
        # the deadline is the restore's own (0.05 s here), not the cold boot's (5 s)
        reply = await self.create()
        self.assertEqual(reply["boot"], "cold")
        self.assertTrue(
            reply["restore_error"].startswith("ready_timeout"), reply["restore_error"]
        )
        self.assertIn("guest_unreachable", reply["restore_error"])
        self.assertEqual(self.fcd.counters["restore_fallbacks"], {"ready_timeout": 1})

    async def test_a_failure_of_the_cold_boot_after_a_fallback_is_a_real_failure(self):
        self.host.fail_once["load"] = [fcd.HostError("api_400")]

        async def cold_clone_fails(vm):
            if vm.snapshot is None:
                raise fcd.HostError("reflink_failed:ENOSPC")
            await FakeHost.clone(self.host, vm)

        self.host.clone = cold_clone_fails
        reply = await self.create()
        self.assertEqual((reply["ok"], reply["error"]), (False, "clone_failed"))
        self.assert_pool_clean()
        self.assertEqual(self.fcd.counters["restore_fallbacks"], {"load_failed": 1})

    async def test_a_snapshot_whose_agent_cannot_reidentify_is_given_up_not_retried(
        self,
    ):
        self.host.fail_once["probe"] = [
            fcd.RestoreFailed("restore_unsupported", "rebuild the image")
        ]
        client = await self.client()
        first = await self.create(client)
        self.assertTrue(first["ok"])
        self.assertEqual(first["boot"], "cold")
        self.assertIn("restore_unsupported", first["restore_error"])
        self.assertEqual([k for k, _ in self.host.refused], ["small"])
        second = await self.create(client)
        self.assertEqual(second["boot"], "cold")
        self.assertIn("restore_unsupported", second["restore_error"])
        self.assertEqual(self.host.loads, 1)  # the second create never tried a restore
        self.assertEqual(
            self.fcd.counters["restore_fallbacks"], {"restore_unsupported": 1}
        )
        self.assertIn("restore_failed", [event for event, _ in self.logs])

    async def test_a_refused_reidentify_falls_back_without_giving_up_the_class(self):
        self.host.fail_once["probe"] = [
            fcd.RestoreFailed("reidentify_refused", "entropy_reseed_failed")
        ]
        reply = await self.create()
        self.assertEqual(reply["boot"], "cold")
        self.assertTrue(
            reply["restore_error"].startswith(
                "reidentify_refused: entropy_reseed_failed"
            )
        )
        self.assertEqual(self.host.refused, [])
        self.assertEqual((await self.create())["boot"], "restore")

    async def test_the_vmm_dying_during_the_load_falls_back_at_once(self):
        self.host.gates["load"] = asyncio.Event()
        client = await self.client()
        client.send(op="create", **{"class": "small"})
        await self.host.reached("load", 1)
        (vm,) = self.fcd.vms.values()
        self.host.kill(vm.id)  # SIGKILL of the VMM while the snapshot loads
        reply = await client.reply()
        self.assertEqual(reply["boot"], "cold")
        self.assertTrue(reply["restore_error"].startswith("vm_exited"))
        self.assertEqual(self.fcd.counters["restore_fallbacks"], {"vm_exited": 1})
        self.host.gates["load"].set()

    async def test_destroy_during_a_load_cancels_the_restore_without_a_fallback(self):
        self.host.gates["load"] = asyncio.Event()
        creator, destroyer = await self.client(), await self.client()
        creator.send(op="create", **{"class": "small"})
        await self.host.reached("load", 1)
        (vm,) = self.fcd.vms.values()
        destroyer.send(op="destroy", vm=vm.id)
        self.assertEqual((await creator.reply())["error"], "destroyed")
        self.host.gates["load"].set()
        self.assertTrue((await destroyer.reply())["gone"])
        self.assert_pool_clean()
        self.assertEqual(self.fcd.counters["restore_fallbacks"], {})
        self.assertEqual(self.steps(vm.id).count("clone"), 1)

    async def test_seventy_restores_run_in_parallel(self):
        self.fcd.cfg.slots = 70
        self.host.gates["load"] = asyncio.Event()
        daemon = fcd.Fcd(
            config(self.root / "many", slots=70, restore=True),
            self.host,
            logger=lambda *a, **k: None,
        )
        await daemon.start()
        self.host.entered.clear()
        creates = [
            asyncio.ensure_future(daemon.op_create({"class": "small"}, Present()))
            for _ in range(70)
        ]
        await self.host.reached("load", 70)  # every restore is inside the load at once
        self.host.gates["load"].set()
        replies = await asyncio.gather(*creates)
        self.assertEqual({r["boot"] for r in replies}, {"restore"})
        self.assertEqual(len({r["slot"] for r in replies}), 70)
        self.assertEqual(len({r["vm"] for r in replies}), 70)
        await daemon.shutdown()


class CorruptSnapshotNegativeTest(RestoreHostCase):
    """A snapshot that fails its hash is refused, a cold boot is used, the error is
    reported, and nothing hangs. Real discovery and verification, faked VM effects."""

    class Effects(FakeHost):
        def __init__(self, real):
            super().__init__()
            self.real = real

        def snapshot_for(self, klass):
            return self.real.snapshot_for(klass)

        def restore_status(self, klass):
            return self.real.restore_status(klass)

        def restore_settled(self):
            return self.real.restore_settled()

        def restore_pool(self):
            return self.real.restore_pool()

        def refuse_snapshot(self, klass, reason):
            self.real.refuse_snapshot(klass, reason)

        def take_standby(self, klass, snapshot):
            return self.real.take_standby(klass, snapshot)

    async def test_corrupted_memory_refused_then_cold_boot_with_the_error_reported(
        self,
    ):
        directory = write_snapshot(self.snapshots, "small")
        with open(directory / "memory", "r+b") as f:
            f.write(b"X")  # one flipped byte; size and mtime-class metadata look fine
        write_snapshot(self.snapshots, "medium")
        await self.host._discover_snapshots()
        await self.host.verify_task
        effects = self.Effects(self.host)
        daemon = fcd.Fcd(self.cfg, effects, logger=lambda *a, **k: None)
        await daemon.start()
        self.addAsyncCleanup(daemon.shutdown)
        refused = await daemon.op_create({"class": "small"}, Present())
        self.assertEqual(refused["boot"], "cold")
        self.assertEqual(refused["restore_error"], "memory_hash_mismatch")
        self.assertNotIn(("load", refused["vm"]), effects.calls)
        restored = await daemon.op_create(
            {"class": "medium"}, Present()
        )  # an intact class still restores
        self.assertEqual(
            (restored["boot"], "load" in restored["phases_ms"]), ("restore", True)
        )
        health = await daemon.op_health({}, Present())
        self.assertEqual(
            health["restore"]["classes"]["small"],
            {"state": "refused", "error": "memory_hash_mismatch"},
        )
        self.assertEqual(health["restore"]["classes"]["medium"]["state"], "ready")
        self.assertEqual(health["status"], "ok")  # cold boots still serve


class SharedMemoryRestoreTest(RestoreHostCase):
    """The default: every VM of a class maps the one verified memory file, read-only."""

    short_paths = True
    cfg_overrides = {"snapshot_memory": "share"}

    async def test_vms_get_their_own_vmstate_and_disk_and_share_the_one_memory_file(
        self,
    ):
        self.copy_reflink()
        snapshot = await self.verified()
        before = fcd.hash_file(snapshot.path("memory"))
        vms = [self.vm(index=i, snapshot=snapshot) for i in range(2)]
        apis = []
        for vm in vms:
            self.host._restore_clone_into(vm)
            self.assertEqual(
                sorted(p.name for p in vm.dir.iterdir()), ["disk.ext4", "vmstate"]
            )
            api = FakeFirecrackerApi(vm.dir / "api.sock")
            await api.start()
            self.addAsyncCleanup(api.close)
            apis.append(api)
            await self.host.load(vm)
        paths = {a.requests[0][1]["mem_backend"]["backend_path"] for a in apis}
        self.assertEqual(
            paths, {str(snapshot.path("memory"))}
        )  # the one file, for both
        for api, vm in zip(apis, vms):
            self.assertEqual(
                api.requests[0][1]["snapshot_path"], str(vm.dir / "vmstate")
            )
        self.assertEqual(
            fcd.hash_file(snapshot.path("memory")), before
        )  # nothing wrote to it

    async def test_a_standby_in_this_mode_holds_no_memory_clone(self):
        self.copy_reflink()
        self.cfg.standby_pool = 1
        self.host.watch = lambda vm, callback: None
        self.host._main_pid = lambda vm: 4242
        snapshot = await self.verified()
        await self.host._make_standby(snapshot)
        (vm,) = self.host.standby["small"]
        self.assertEqual(
            sorted(p.name for p in vm.dir.iterdir()), ["disk.ext4", "vmstate"]
        )

    async def test_a_replaced_memory_file_is_still_caught_when_it_is_not_cloned(self):
        snapshot = await self.verified()
        self.assertTrue(snapshot.unchanged())
        (self.snapshots / "small" / "memory").write_bytes(b"another build")
        self.assertFalse(snapshot.unchanged())
        self.assertIsNone(self.host.snapshot_for("small"))


class StandbyHostTest(RestoreHostCase):
    """VMMs started ahead of time, so a restore does not start a unit inside the create."""

    short_paths = True
    cfg_overrides = {"standby_pool": 2}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.copy_reflink()
        self.watched = []
        self.host.watch = lambda vm, callback: self.watched.append((vm.id, callback))
        self.host.unwatch = lambda vm: self.watched.append((vm.id, "unwatched"))
        self.pids = iter(range(5000, 6000))
        self.host._main_pid = lambda vm: next(self.pids)
        self.snapshot = await self.verified()

    def systemd_runs(self):
        return [c for c in self.runner.commands("systemd-run")]

    async def test_a_standby_is_a_directory_with_its_files_and_a_vmm_waiting_on_its_api_socket(
        self,
    ):
        await self.host._make_standby(self.snapshot)
        (vm,) = self.host.standby["small"]
        self.assertEqual(
            sorted(p.name for p in vm.dir.iterdir()), ["disk.ext4", "memory", "vmstate"]
        )
        (argv,) = self.systemd_runs()
        self.assertEqual(
            argv[argv.index("--id") + 1 :], [vm.id, "--api-sock", "api.sock"]
        )
        self.assertIn("--property=WorkingDirectory=" + str(vm.dir), argv)
        self.assertEqual(
            (vm.standby, vm.slot, vm.disk_source, vm.pid), (True, None, "standby", 5000)
        )
        self.assertEqual(
            [w[0] for w in self.watched], [vm.id]
        )  # a standby that dies is noticed
        self.assertEqual(self.host.restore_pool(), {"small": 1})

    async def test_the_pool_is_refilled_one_unit_at_a_time_to_its_target(self):
        self.cfg.restore_pool = self.cfg.clone_pool = 0
        await self.host.refill()
        self.assertEqual(len(self.host.standby["small"]), 2)
        self.assertEqual(len(self.systemd_runs()), 2)
        self.assertEqual(self.host.restore_pool(), {"small": 2})
        self.cfg.standby_pool = 0  # off: the pool reports the file pairs instead
        self.assertEqual(self.host.restore_pool(), {"small": 0})

    async def test_the_refill_waits_while_creates_are_in_flight_then_carries_on(self):
        self.cfg.restore_pool = self.cfg.clone_pool = 0
        self.cfg.standby_pause = 0
        busy = [True]
        self.host.busy = lambda: busy[0]
        refill = asyncio.ensure_future(self.host.refill())
        for _ in range(50):
            await asyncio.sleep(0)
        self.assertEqual(
            (self.host.standby["small"], self.systemd_runs()), (collections.deque(), [])
        )
        busy[0] = False
        await refill
        self.assertEqual(len(self.host.standby["small"]), 2)

    async def test_the_file_pairs_wait_for_creates_too(self):
        self.cfg.clone_pool = self.cfg.standby_pool = 0
        self.cfg.restore_pool, self.cfg.standby_pause = 2, 0
        busy = [True]
        self.host.busy = lambda: busy[0]
        refill = asyncio.ensure_future(self.host.refill())
        for _ in range(50):
            await asyncio.sleep(0)
        self.assertEqual(len(self.host.restore_spare["small"]), 0)
        busy[0] = False
        await refill
        self.assertEqual(len(self.host.restore_spare["small"]), 2)

    async def test_taking_one_hands_over_a_running_vmm_the_host_no_longer_watches(self):
        await self.host._make_standby(self.snapshot)
        (made,) = self.host.standby["small"]
        self.host._main_pid_alive = lambda vm: True
        taken = self.host.take_standby("small", self.snapshot)
        self.assertIs(taken, made)
        self.assertEqual(self.host.standby["small"], collections.deque())
        self.assertIn((made.id, "unwatched"), self.watched)  # the caller watches it now
        self.assertIsNone(self.host.take_standby("small", self.snapshot))

    async def test_a_dead_standby_is_dropped_and_the_next_live_one_is_handed_out(self):
        for _ in range(2):
            await self.host._make_standby(self.snapshot)
        dead, live = self.host.standby["small"]
        self.host._main_pid_alive = lambda vm: vm is not dead
        self.assertIs(self.host.take_standby("small", self.snapshot), live)
        await asyncio.gather(*list(self.host.background))
        stopped = [c[2] for c in self.runner.commands("systemctl") if c[1] == "stop"]
        self.assertEqual(stopped, [dead.unit])
        self.assertFalse(dead.dir.exists())
        self.assertTrue(live.dir.exists())

    async def test_a_standby_made_from_another_snapshot_is_never_handed_out(self):
        await self.host._make_standby(self.snapshot)
        (old,) = self.host.standby["small"]
        self.host._main_pid_alive = lambda vm: True
        other = dataclasses.replace(
            self.snapshot
        )  # the same class, read again: a different object
        self.assertIsNone(self.host.take_standby("small", other))
        await asyncio.gather(*list(self.host.background))
        self.assertFalse(old.dir.exists())

    async def test_a_standby_made_from_a_snapshot_that_was_replaced_meanwhile_is_dropped(
        self,
    ):
        started = self.host.start

        async def start_then_swap(vm):
            await started(vm)
            (self.snapshots / "small" / "memory").write_bytes(b"another build")

        self.host.start = start_then_swap
        await self.host._make_standby(self.snapshot)
        self.assertEqual(self.host.standby["small"], collections.deque())
        self.assertEqual(list((self.cfg.root / "vms").iterdir()), [])

    async def test_a_standby_whose_unit_fails_to_start_leaves_nothing(self):
        self.host._main_pid = lambda vm: None
        with self.assertRaisesRegex(fcd.HostError, "vmm_not_running"):
            await self.host._make_standby(self.snapshot)
        self.assertEqual(list((self.cfg.root / "vms").iterdir()), [])
        self.assertEqual(self.host.standby["small"], collections.deque())

    async def test_a_standby_whose_vmm_dies_is_removed_and_its_directory_cleaned(self):
        await self.host._make_standby(self.snapshot)
        (vm,) = self.host.standby["small"]
        self.host._standby_died(vm)
        await asyncio.gather(*list(self.host.background))
        self.assertEqual(self.host.standby["small"], collections.deque())
        self.assertFalse(vm.dir.exists())

    async def test_refusing_the_class_drops_its_standbys(self):
        for _ in range(2):
            await self.host._make_standby(self.snapshot)
        vms = list(self.host.standby["small"])
        self.host.refuse_snapshot("small", "restore_unsupported: no reidentify")
        await asyncio.gather(*list(self.host.background))
        self.assertEqual(self.host.standby["small"], collections.deque())
        self.assertTrue(all(not vm.dir.exists() for vm in vms))
        stopped = {c[2] for c in self.runner.commands("systemctl") if c[1] == "stop"}
        self.assertEqual(stopped, {vm.unit for vm in vms})

    def fail_the_next_stops(self, times=1):
        """`systemctl stop` times out `times` times, as it does when systemd is busy."""
        failures = [fcd.CommandError("timeout:systemctl")] * times

        def stop(argv):
            if failures:
                raise failures.pop()
            return 0

        self.runner.answers["systemctl stop"] = stop

    async def drained(self):
        """Wait for the background work, including the retries it schedules."""
        while self.host.background:
            await asyncio.gather(*list(self.host.background))

    def stops(self, vm):
        return [
            c[2]
            for c in self.runner.commands("systemctl")
            if c[1:2] == ["stop"] and c[2] == vm.unit
        ]

    def dropped(self, vm):
        return [
            (e, f["reason"], f["attempt"])
            for e, f in self.logs
            if e in ("standby_drop_failed", "standby_dropped") and f["vm"] == vm.id
        ]

    async def test_a_drop_that_fails_is_retried_until_the_unit_and_directory_are_gone(
        self,
    ):
        """Every way a pooled VMM is let go ends in one drop. A drop that fails must not
        leave a running, untracked VMM behind until the next daemon restart."""
        cases = {
            "vmm_died": lambda: self.host._standby_died(vm),
            "unusable": lambda: self.host.take_standby(
                "small", dataclasses.replace(self.snapshot)
            ),
            # last: it gives the class up, so later standbys would be refused
            "snapshot_refused": lambda: self.host.refuse_snapshot("small", "x: y"),
        }
        for reason, drop in cases.items():
            with self.subTest(reason):
                await self.host._make_standby(self.snapshot)
                vm = self.host.standby["small"][-1]
                self.host._main_pid_alive = lambda v: True
                self.fail_the_next_stops(2)
                drop()
                await self.drained()
                self.assertFalse(vm.dir.exists())
                self.assertEqual(self.stops(vm), [vm.unit] * 3)
                self.assertEqual(
                    self.dropped(vm),
                    [
                        ("standby_drop_failed", reason, 1),
                        ("standby_drop_failed", reason, 2),
                        ("standby_dropped", reason, 3),
                    ],
                )
                self.host.standby["small"].clear()

    async def test_a_standby_that_fails_to_start_is_retried_while_the_error_still_surfaces(
        self,
    ):
        self.host._main_pid = lambda vm: None
        self.fail_the_next_stops()
        with self.assertRaisesRegex(fcd.HostError, "vmm_not_running"):
            await self.host._make_standby(self.snapshot)
        await self.drained()
        self.assertEqual(list((self.cfg.root / "vms").iterdir()), [])
        self.assertEqual(self.host.standby["small"], collections.deque())
        self.assertEqual(
            [e for e, f in self.logs if e.startswith("standby_drop")],
            ["standby_drop_failed", "standby_dropped"],
        )

    async def test_a_drop_that_keeps_failing_never_stalls_the_refill_and_ends_when_it_works(
        self,
    ):
        started = self.host.start

        async def start_then_swap(vm):
            await started(vm)
            (self.snapshots / "small" / "memory").write_bytes(b"another build")

        self.host.start = start_then_swap
        self.fail_the_next_stops(10**6)
        # the replaced standby is dropped inside the refill: it must return, not wait
        await asyncio.wait_for(self.host._make_standby(self.snapshot), 30)
        (vm_dir,) = (self.cfg.root / "vms").iterdir()
        del self.runner.answers["systemctl stop"]  # systemd recovers
        await self.drained()
        self.assertFalse(vm_dir.exists())

    async def test_a_standby_has_no_slot_so_dropping_it_flushes_no_conntrack(self):
        await self.host._make_standby(self.snapshot)
        (vm,) = self.host.standby["small"]
        with patch.object(fcd.shutil, "which", return_value="/usr/sbin/conntrack"):
            await self.host.destroy(vm)
        self.assertEqual(self.runner.commands("conntrack"), [])

    async def test_sweep_forgets_the_pool_because_it_stopped_the_units(self):
        await self.host._make_standby(self.snapshot)
        self.runner.answers.update({"list-units": "[]", "link": "[]", "-S": 1})
        await self.host.sweep()
        self.assertEqual(self.host.standby["small"], collections.deque())

    async def test_diagnose_reports_the_vmm_state_and_what_the_vcpu_threads_do(self):
        vm = self.vm(snapshot=self.snapshot)
        vm.dir.mkdir()
        vm.pid = 321
        task = self.root / "proc" / "321" / "task"
        for tid, comm, state, majflt, utime, stime in (
            (321, "firecracker", "S", 1, 5, 5),
            (322, "fc_vcpu 0", "D", 40, 2, 1),
            (323, "fc_vcpu 1", "R", 2, 7, 3),
        ):
            (task / str(tid)).mkdir(parents=True)
            fields = ["0"] * 14
            fields[0], fields[7], fields[9], fields[11], fields[12] = (
                state,
                "9",
                str(majflt),
                str(utime),
                str(stime),
            )
            (task / str(tid) / "stat").write_text(
                f"{tid} ({comm}) " + " ".join(fields) + "\n"
            )
        api = FakeFirecrackerApi(vm.dir / "api.sock")
        api.reply = json.dumps({"id": vm.id, "state": "Running"}).encode()
        api.status = b"200 "
        await api.start()
        self.addAsyncCleanup(api.close)
        self.assertEqual(
            await self.host.diagnose(vm),
            {
                "vmm": "Running",
                "vcpu_states": "DR",
                "vcpu_major_faults": 42,
                "vcpu_cpu_ticks": 13,
            },
        )
        self.assertEqual(api.requests, [("GET / HTTP/1.1", None)])

    async def test_diagnose_survives_a_vmm_that_does_not_answer(self):
        vm = self.vm(snapshot=self.snapshot)
        vm.dir.mkdir()
        self.assertEqual(
            await self.host.diagnose(vm), {}
        )  # no socket, no pid: nothing to say, no error


class StandbyLifecycleTest(DaemonCase):
    cfg_overrides = {"restore": True, "restore_deadline": 0.05}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.host.snapshots["small"] = a_snapshot("small")

    def steps(self, vm_id):
        return [name for name, vm in self.host.calls if vm == vm_id]

    async def test_a_create_adopts_a_started_vmm_and_only_loads_and_waits_for_the_guest(
        self,
    ):
        standby = self.host.prepare_standby(self.cfg)
        reply = await self.create()
        self.assertTrue(reply["ok"], reply)
        self.assertEqual((reply["vm"], reply["boot"]), (standby.id, "restore"))
        self.assertEqual(
            self.steps(standby.id), ["load", "probe"]
        )  # no clone, no unit started
        self.assertEqual(sorted(reply["phases_ms"]), ["load", "ready", "total"])
        vm = self.fcd.vms[standby.id]
        self.assertEqual(
            (vm.slot.index, vm.state, vm.standby), (reply["slot"], "ready", True)
        )
        self.assertIn(standby.id, self.host.callbacks)  # watched by the daemon now
        self.assertEqual(self.fcd.counters["restored"], 1)

    async def test_a_pooled_standby_shows_in_metrics_not_in_list_until_a_create_adopts_it(
        self,
    ):
        standby = self.host.prepare_standby(self.cfg)
        client = await self.client()
        self.assertEqual(
            (await client.call(op="metrics"))["standby"],
            {"small": [{"vm": standby.id, "age_s": 0.0}]},
        )
        self.assertEqual((await client.call(op="list"))["vms"], [])  # not a tracked VM
        self.assertEqual((await self.create(client))["vm"], standby.id)
        self.assertEqual((await client.call(op="metrics"))["standby"], {"small": []})
        self.assertEqual(
            [v["vm"] for v in (await client.call(op="list"))["vms"]], [standby.id]
        )

    async def test_without_a_standby_the_create_starts_its_own_vmm_as_before(self):
        reply = await self.create()
        self.assertEqual(self.steps(reply["vm"]), ["clone", "start", "load", "probe"])

    async def test_a_standby_whose_load_fails_is_torn_down_and_the_same_vm_cold_boots(
        self,
    ):
        standby = self.host.prepare_standby(self.cfg)
        self.host.fail_once["load"] = [fcd.HostError("api_400:/snapshot/load:bad")]
        reply = await self.create()
        self.assertEqual((reply["vm"], reply["boot"]), (standby.id, "cold"))
        self.assertTrue(reply["restore_error"].startswith("load_failed"))
        steps = self.steps(standby.id)
        self.assertEqual(
            steps[steps.index("destroy") + 1 :], ["clone", "start", "probe"]
        )
        self.assertEqual(self.fcd.vms[standby.id].guest_id, standby.id)
        self.assertFalse(self.fcd.vms[standby.id].standby)

    async def test_a_standby_that_dies_during_the_load_falls_back_too(self):
        standby = self.host.prepare_standby(self.cfg)
        self.host.gates["load"] = asyncio.Event()
        client = await self.client()
        client.send(op="create", **{"class": "small"})
        await self.host.reached("load", 1)
        self.host.kill(standby.id)
        reply = await client.reply()
        self.assertEqual(reply["boot"], "cold")
        self.assertTrue(reply["restore_error"].startswith("vm_exited"))
        self.host.gates["load"].set()

    async def test_a_diagnosis_that_fails_never_blocks_the_fallback(self):
        async def broken(vm):
            raise RuntimeError("no /proc")

        self.host.diagnose = broken
        self.host.fail_once["load"] = [fcd.HostError("api_400")]
        reply = await self.create()
        self.assertEqual(reply["boot"], "cold")
        (event,) = [f for e, f in self.logs if e == "restore_failed"]
        self.assertIsNone(event["diag"])

    async def test_a_standby_is_destroyed_like_any_vm(self):
        standby = self.host.prepare_standby(self.cfg)
        client = await self.client()
        vm = (await self.create(client))["vm"]
        self.assertEqual(vm, standby.id)
        self.assertTrue((await client.call(op="destroy", vm=vm))["gone"])
        self.assert_pool_clean()


class WarmPoolTest(DaemonCase):
    cfg_overrides = {
        "restore": True,
        "slots": 24,
        "warm_headroom": 0,  # the headroom has its own tests
        "warm_reconcile_seconds": 3600.0,  # only explicit wakes matter in a test
        "warm_idle_seconds": 3600.0,
    }

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.host.snapshots["small"] = a_snapshot("small")
        # Started without the pool's own loop: tests drive each reconcile round with fill().
        self.fcd.cfg.warm_pool = True

    async def test_the_loop_stocks_the_pool_and_restocks_it_after_a_take(self):
        self.fcd.warm_task = self.fcd.loop.create_task(self.fcd._warm_loop())
        async with self.fcd.warm_round:
            await asyncio.wait_for(
                self.fcd.warm_round.wait_for(lambda: self.fcd.warm_rounds >= 1),
                GENEROUS,
            )
        await asyncio.gather(*list(self.fcd.warm_builds))
        self.assertEqual(self.ready(), 2)
        rounds = self.fcd.warm_rounds
        self.assertTrue((await self.create())["warm"])  # wakes the loop at once
        async with self.fcd.warm_round:
            await asyncio.wait_for(
                self.fcd.warm_round.wait_for(lambda: self.fcd.warm_rounds > rounds),
                GENEROUS,
            )
        await asyncio.gather(*list(self.fcd.warm_builds))
        self.assertEqual(self.ready(), 2)

    async def fill(self):
        """Run one reconcile round now and wait for every build it started."""
        self.fcd._warm_fill()
        await asyncio.gather(*list(self.fcd.warm_builds))

    def ready(self, klass="small"):
        return len(self.fcd._warm_alive(klass))

    async def test_warm_jobs_enroll_at_assignment_not_pool_fill_or_take(self):
        if not hasattr(socket, "SO_PEERCRED"):
            self.fcd.peer_allowed = lambda sock: True
        self.host.ready_reply.update(ready=True, runner_phases=True)
        with patch.object(fcd, "runner_phase_marker", return_value=None) as marker:
            await self.fill()
            client = await self.client()
            taken = await self.create(client)
            self.assertTrue(taken["warm"])
            marker.assert_not_called()
            marker.return_value = (1, 2, 3)
            await client.call(op="assign", vm=taken["vm"], jit_config="x")
            marker.assert_called_once_with()
            self.assertEqual(self.fcd.vms[taken["vm"]].runner_phase_marker, (1, 2, 3))
            waiting = self.fcd._warm_alive("small")[0]
            marker.return_value = None
            await client.call(op="assign", vm=waiting.id, jit_config="x")
            self.assertEqual(marker.call_count, 2)
            self.assertIsNone(waiting.runner_phase_marker)
            await client.call(op="destroy", vm=taken["vm"])
            await client.call(op="destroy", vm=waiting.id)
            self.assertFalse(any(event == "runner_phases" for event, _ in self.logs))

    async def test_the_pool_is_stocked_to_the_defaults_per_class(self):
        await self.fill()
        self.assertEqual(
            {k: self.ready(k) for k in fcd.CLASSES},
            {"small": 2, "medium": 2, "large": 1, "medium-lite": 0, "fast": 0, "medium-4c": 0},
        )
        status = self.fcd.warm_status()
        self.assertEqual(status["small"], {"ready": 2, "building": 0, "target": 2})
        warm = [v for v in self.fcd.vms.values() if v.warm]
        self.assertEqual(len(warm), 5)
        self.assertTrue(
            all(
                v.state == "ready" and v.snapshot is None or v.klass == "small"
                for v in warm
            )
        )
        listed = (await (await self.client()).call(op="list"))["vms"]
        self.assertEqual(
            sum(v["warm"] for v in listed), 5
        )  # visible, and marked as fcd's own

    async def test_a_create_takes_a_warm_vm_without_building_one(self):
        await self.fill()
        before = len(self.host.calls)
        reply = await self.create()
        self.assertTrue(reply["ok"])
        self.assertEqual((reply["warm"], reply["boot"]), (True, "restore"))
        self.assertIn("warm_age", reply["phases_ms"])
        self.assertEqual(
            len(self.host.calls), before
        )  # no clone, start, load or probe for it
        vm = self.fcd.vms[reply["vm"]]
        self.assertEqual((vm.warm, vm.warm_hit, vm.state), (False, True, "ready"))
        self.assertEqual(self.fcd.counters["warm_hits"], 1)
        # the taken VM is an ordinary one: assignable, and with the normal unassigned deadline
        assigned = await (await self.client()).call(
            op="assign", vm=vm.id, jit_config="x"
        )
        self.assertEqual(assigned["state"], "assigned")
        self.assertTrue(vm.idle_timer.cancelled())

    async def test_a_burst_of_ten_gets_the_two_warm_vms_first_and_the_pool_refills(
        self,
    ):
        await self.fill()
        replies = []
        for _ in range(10):
            replies.append(await self.create())
        self.assertEqual([r["warm"] for r in replies], [True, True] + [False] * 8)
        self.assertEqual(sum(r["boot"] == "restore" for r in replies), 10)
        # ten creates inside the burst window raise the small target from 2 to 10
        self.assertEqual(self.fcd._warm_target("small"), 10)
        await self.fill()
        self.assertEqual(self.ready("small"), 10)

    async def test_demand_is_the_peak_burst_of_the_window_up_to_the_cap(self):
        clock = {"now": 1000.0}
        with patch.object(self.fcd.loop, "time", lambda: clock["now"]):
            self.assertEqual(self.fcd._warm_target("small"), 2)  # no demand: the base
            for _ in range(5):  # five creates within one burst window
                self.fcd._note_demand("small")
            self.assertEqual(self.fcd._warm_target("small"), 5)
            clock["now"] += 100  # a second burst, much later and larger
            for _ in range(30):
                self.fcd._note_demand("small")
            self.assertEqual(self.fcd._warm_target("small"), 10)  # capped by warm_max
            clock["now"] += self.fcd.cfg.warm_window_seconds + 1  # the window moves on
            self.fcd._note_demand("small")
            self.assertEqual(self.fcd._warm_target("small"), 2)
            self.assertEqual(len(self.fcd.demand["small"]), 1)
        self.assertEqual(self.fcd._warm_target("large"), 1)

    async def test_creates_spread_over_time_do_not_raise_the_target(self):
        clock = {"now": 0.0}
        with patch.object(self.fcd.loop, "time", lambda: clock["now"]):
            for _ in range(8):
                self.fcd._note_demand("medium")
                clock["now"] += self.fcd.cfg.warm_burst_seconds + 1
            self.assertEqual(self.fcd._warm_target("medium"), 2)

    async def test_an_idle_warm_vm_is_destroyed_and_replaced(self):
        await self.fill()
        vm = self.fcd._warm_alive("small")[0]
        self.assertFalse(vm.idle_timer.cancelled())
        self.fcd._warm_expired(vm)
        await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        self.assertEqual(self.fcd.recent[-1]["reason"], "warm_idle")
        self.assertEqual(self.fcd.counters["failed"], {})  # routine, not a failure
        self.assertEqual(self.ready(), 1)
        await self.fill()
        self.assertEqual(self.ready(), 2)

    async def test_a_taken_vm_starts_its_lifetime_when_it_is_taken(self):
        await self.fill()
        vm = self.fcd._warm_alive("small")[0]
        built_timer = vm.timer
        reply = await self.create()
        self.assertEqual(reply["vm"], vm.id)
        self.assertTrue(built_timer.cancelled())  # the clock that began at build time
        self.assertIsNot(vm.timer, built_timer)
        self.assertFalse(vm.timer.cancelled())
        self.assertAlmostEqual(
            vm.timer.when() - self.fcd.loop.time(),
            self.fcd.cfg.vm_max_seconds,
            delta=60,
        )

    async def test_a_real_create_refused_for_capacity_evicts_a_warm_vm(self):
        self.fcd.cfg.warm_small, self.fcd.cfg.warm_medium, self.fcd.cfg.warm_large = (
            1,
            0,
            0,
        )
        self.fcd.slots = {i: s for i, s in self.fcd.slots.items() if i < 2}  # two slots
        self.fcd.free = {0, 1}
        await self.fill()
        self.assertEqual((self.ready(), len(self.fcd.free)), (1, 1))
        client = await self.client()
        first = await client.call(
            op="create", **{"class": "medium"}
        )  # takes the last free slot
        self.assertTrue(first["ok"])
        self.assertEqual(len(self.fcd.free), 0)
        second = await client.call(
            op="create", **{"class": "medium"}
        )  # no slot: yields the warm VM
        self.assertTrue(second["ok"], second)
        self.assertEqual(self.fcd.counters["warm_yielded"], 1)
        self.assertEqual(self.fcd.recent[-1]["reason"], "warm_yield")
        self.assertEqual(self.ready(), 0)
        third = await client.call(
            op="create", **{"class": "medium"}
        )  # nothing left to yield
        self.assertEqual((third["ok"], third["error"]), (False, "capacity"))

    async def test_a_create_does_not_wait_on_a_warm_teardown_that_is_stuck(self):
        self.fcd.cfg.warm_small, self.fcd.cfg.warm_medium, self.fcd.cfg.warm_large = (
            1,
            0,
            0,
        )
        self.fcd.slots = {i: s for i, s in self.fcd.slots.items() if i < 2}
        self.fcd.free = {0, 1}
        await self.fill()
        client = await self.client()
        self.assertTrue((await client.call(op="create", **{"class": "medium"}))["ok"])
        warm = self.fcd._warm_alive("small")[0]
        # the warm VM's teardown never finishes (the cleanup frees it, even if this test fails)
        self.host.gates["destroy"] = asyncio.Event()
        self.addCleanup(self.host.gates["destroy"].set)
        self.fcd.cfg.destroy_reply = 0.05
        reply = await client.call(op="create", **{"class": "medium"})
        self.assertEqual(
            (reply["ok"], reply["error"]), (False, "capacity")
        )  # the original error
        self.assertEqual(self.fcd.counters["warm_yielded"], 1)
        self.assertEqual(
            self.fcd.counters["refused_capacity"], 1
        )  # the one refusal; no retry was made
        self.host.gates[
            "destroy"
        ].set()  # the destroy loop finishes it in the background
        await asyncio.wait_for(warm.gone.wait(), GENEROUS)
        self.assertTrue((await client.call(op="create", **{"class": "medium"}))["ok"])

    async def test_a_warm_vm_is_not_evicted_for_a_refusal_that_is_not_capacity(self):
        await self.fill()
        before = self.ready()
        self.assertEqual(
            (await (await self.client()).call(op="create", **{"class": "huge"}))[
                "error"
            ],
            "bad_class",
        )
        self.assertEqual((self.ready(), self.fcd.counters["warm_yielded"]), (before, 0))

    async def test_warm_builds_leave_headroom_for_real_creates(self):
        self.fcd.cfg.warm_headroom = 20  # of 24 slots: at most 4 warm VMs
        await self.fill()
        warm = [v for v in self.fcd.vms.values() if v.warm]
        self.assertEqual(len(warm), 4)
        self.assertEqual(len(self.fcd.free), 20)
        self.assertEqual(
            self.fcd.counters["refused_capacity"], 0
        )  # not a refused create
        client = await self.client()
        replies = [  # the headroom is exactly what real creates can still use
            await client.call(op="create", **{"class": "large"}) for _ in range(20)
        ]
        self.assertEqual([r["ok"] for r in replies], [True] * 20)
        self.assertEqual(
            (len(self.fcd.free), self.fcd.counters["refused_capacity"]), (0, 0)
        )

    async def test_warm_builds_also_keep_memory_headroom(self):
        self.fcd.cfg.warm_headroom = 4
        # a build plus four more, at a 1 GiB boot allowance each, would pass 100 GiB
        self.host.memory_now = (96 * GIB, 100 * GIB)
        await self.fill()
        self.assertEqual(len([v for v in self.fcd.vms.values() if v.warm]), 0)
        self.host.memory_now = (GIB, 100 * GIB)
        await self.fill()
        self.assertEqual(len([v for v in self.fcd.vms.values() if v.warm]), 5)

    async def test_a_warm_vm_assigned_straight_from_list_leaves_the_pool(self):
        await self.fill()
        vm = self.fcd._warm_alive("small")[0]
        assigned = await (await self.client()).call(
            op="assign", vm=vm.id, jit_config="x"
        )
        self.assertEqual(assigned["state"], "assigned")
        self.assertFalse(vm.warm)
        self.assertEqual(self.ready(), 1)
        self.fcd._warm_expired(vm)  # a stale timer does nothing to an assigned VM
        self.assertIsNone(vm.destroy_task)

    async def test_a_taken_vm_is_no_longer_expired_as_warm(self):
        await self.fill()
        reply = await self.create()
        vm = self.fcd.vms[reply["vm"]]
        self.fcd._warm_expired(vm)
        self.assertIsNone(vm.destroy_task)

    async def test_a_warm_vm_that_dies_is_replaced_and_never_handed_out(self):
        await self.fill()
        dead = self.fcd._warm_alive("small")[0]
        self.host.kill(dead.id)
        await asyncio.wait_for(dead.gone.wait(), GENEROUS)
        reply = await self.create()
        self.assertNotEqual(reply["vm"], dead.id)
        self.assertTrue(reply["warm"])

    async def test_an_empty_pool_builds_the_vm_the_ordinary_way(self):
        self.host.settled = False  # still verifying: nothing was stocked
        reply = await self.create()
        self.assertEqual(reply["warm"], False)
        self.assertEqual(self.fcd.counters["warm_misses"], 1)

    async def test_the_pool_waits_while_snapshots_are_being_verified(self):
        self.host.settled = False
        self.fcd._warm_fill()
        self.assertEqual(self.fcd.warm_builds, set())
        self.host.settled = True
        await self.fill()
        self.assertEqual(self.ready(), 2)

    async def test_a_build_the_host_refuses_is_retried_on_the_next_round(self):
        self.host.memory_now = (100 * GIB, 100 * GIB)  # no admission headroom
        await self.fill()
        self.assertEqual(self.ready(), 0)
        self.assertIn("warm_build_failed", [e for e, _ in self.logs])
        self.assertEqual(self.fcd.warm_building["small"], 0)
        self.host.memory_now = (GIB, 100 * GIB)
        await self.fill()
        self.assertEqual(self.ready(), 2)

    async def test_failed_warm_builds_leave_no_vm_behind(self):
        self.host.fail_always["clone"] = fcd.HostError("reflink_failed:EOPNOTSUPP")
        await self.fill()
        await asyncio.gather(*(v.gone.wait() for v in list(self.fcd.vms.values())))
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(self.ready(), 0)

    async def test_shutdown_destroys_the_warm_vms_and_builds_in_flight(self):
        await self.fill()
        self.host.gates["load"] = asyncio.Event()
        self.fcd.warm_task = self.fcd.loop.create_task(self.fcd._warm_loop())
        self.fcd._take_warm("small")
        self.fcd._take_warm("small")
        self.fcd._warm_fill()  # two replacements, now parked in the load
        await self.host.reached(
            "load", 2 + 2
        )  # the first two restores, then the replacements
        await self.fcd.shutdown()
        self.assertEqual(
            (self.fcd.vms, self.host.running, self.host.disks), ({}, {}, set())
        )
        self.assertTrue(self.fcd.warm_task.done())
        self.assertEqual(self.fcd.warm_builds, set())


class ConfigTest(unittest.TestCase):
    def test_restore_and_the_warm_pool_are_off_unless_turned_on(self):
        defaults = fcd.Config.from_env()
        self.assertEqual((defaults.restore, defaults.warm_pool), (False, False))
        with patch.dict(os.environ, {"FCD_RESTORE": "1", "FCD_WARM_POOL": "true"}):
            on = fcd.Config.from_env()
        self.assertEqual((on.restore, on.warm_pool), (True, True))
        with patch.dict(os.environ, {"FCD_RESTORE": "0", "FCD_WARM_POOL": "no"}):
            off = fcd.Config.from_env()
        self.assertEqual((off.restore, off.warm_pool), (False, False))


class TrashTest(SystemHostTest):
    """sweep sets old VMs, shards and spares aside by rename; the purge deletes them later."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(fcd, "log", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_sweep_renames_instead_of_deleting_and_the_purge_deletes(self):
        (self.cfg.root / "images" / "current" / "shards").mkdir(parents=True)
        (self.cfg.root / "images" / "current" / "shards" / "00.ext4").write_text(
            "shard"
        )
        (self.cfg.root / "spare").mkdir()
        (self.cfg.root / "spare" / "1-0.ext4").write_text("spare")
        old_vm = "a" * 32
        (self.cfg.root / "vms" / old_vm).mkdir()
        (self.cfg.root / "vms" / old_vm / "disk.ext4").write_text("disk")
        self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
        with patch.object(
            fcd.shutil, "rmtree", side_effect=AssertionError("deleted inline")
        ):
            await self.host.sweep()
        self.assertEqual(list((self.cfg.root / "vms").iterdir()), [])
        self.assertFalse((self.cfg.root / "spare").exists())
        self.assertFalse((self.cfg.root / "images" / "current" / "shards").exists())
        trash = sorted(
            p.name.split(".")[0] for p in (self.cfg.root / "trash").iterdir()
        )
        self.assertEqual(trash, [old_vm, "shards", "spare"])
        self.assertEqual(await self.host.purge_trash(), 3)
        self.assertEqual(list((self.cfg.root / "trash").iterdir()), [])

    async def test_a_sweep_with_nothing_to_set_aside_creates_no_trash_directory(self):
        self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
        await self.host.sweep()
        self.assertFalse((self.cfg.root / "trash").exists())
        self.assertEqual(await self.host.purge_trash(), 0)

    async def test_a_rename_that_fails_leaves_the_tree_and_never_deletes_it(self):
        (self.cfg.root / "spare").mkdir()
        (self.cfg.root / "spare" / "x").write_text("x")
        with patch.object(
            fcd, "rename_noreplace", side_effect=OSError(errno.EXDEV, "cross-device")
        ), patch.object(
            fcd.shutil, "rmtree", side_effect=AssertionError("deleted inline")
        ):
            self.assertEqual(self.host._trash(self.cfg.root / "spare"), "left")
        self.assertEqual((self.cfg.root / "spare" / "x").read_text(), "x")

    async def test_the_purge_stops_between_files_on_shutdown(self):
        tree = self.cfg.root / "trash" / ("b" * 32 + ".x")
        tree.mkdir(parents=True)
        for name in "abc":
            (tree / name).write_text(name)
        self.host.purge_stop.set()
        self.assertEqual(await self.host.purge_trash(), 0)
        self.assertEqual(len(list(tree.iterdir())), 3)  # left for the next start
        self.host.purge_stop.clear()
        self.assertEqual(await self.host.purge_trash(), 1)
        self.assertFalse(tree.exists())

    async def test_the_purge_removes_symlinks_without_following_them(self):
        outside = self.root / "outside"
        outside.write_text("keep")
        tree = self.cfg.root / "trash" / ("c" * 32 + ".y")
        (tree / "sub").mkdir(parents=True)
        (tree / "link").symlink_to(outside)
        (tree / "sub" / "dirlink").symlink_to(self.root)
        await self.host.purge_trash()
        self.assertFalse(tree.exists())
        self.assertEqual(outside.read_text(), "keep")
        self.assertTrue(self.root.exists())

    async def test_one_unremovable_tree_does_not_stop_the_rest(self):
        for name in ("d", "e"):
            (self.cfg.root / "trash" / (name * 32 + ".z")).mkdir(parents=True)
        real = os.rmdir

        def flaky(path, *a, **k):
            if str(path).startswith("d"):
                raise OSError(errno.EBUSY, "busy")
            return real(path, *a, **k)

        with patch.object(fcd.os, "rmdir", flaky):
            self.assertEqual(await self.host.purge_trash(), 1)


class TrashNoFollowTest(SystemHostTest):
    """The purge and _trash never follow a link, never cross a mount, and leave and report anything unclear."""

    def setUp(self):
        super().setUp()
        self.logs = []
        patcher = patch.object(fcd, "log", lambda event, **f: self.logs.append((event, f)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.trash = self.cfg.root / "trash"
        self.trash.mkdir(mode=0o700)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        for name in ("a", "b"):
            (self.outside / name).write_text("keep " + name)
        (self.outside / "sub").mkdir()
        (self.outside / "sub" / "c").write_text("keep c")

    def tree(self, path):
        out = {}
        for directory, dirs, files in os.walk(path):
            for name in dirs + files:
                full = os.path.join(directory, name)
                st = os.lstat(full)
                out[os.path.relpath(full, path)] = (
                    os.readlink(full) if stat.S_ISLNK(st.st_mode)
                    else None if stat.S_ISDIR(st.st_mode)
                    else (Path(full).read_bytes(), stat.S_IMODE(st.st_mode)),
                )
        return out

    def purge(self):
        return fcd.purge_trash_dir(self.cfg.root, threading.Event())

    def events(self, name):
        return [f for e, f in self.logs if e == name]

    def open_fds(self):
        return sorted(os.listdir("/proc/self/fd"))

    async def test_a_top_level_link_to_a_full_folder_removes_only_the_link(self):
        before = self.tree(self.outside)
        (self.trash / ("f" * 32 + ".1")).symlink_to(self.outside)
        self.assertEqual(await self.host.purge_trash(), 1)
        self.assertEqual(os.listdir(self.trash), [])
        self.assertEqual(self.tree(self.outside), before)
        self.assertEqual(self.events("trash_link_removed"), [{"name": "f" * 32 + ".1"}])
        summary = self.events("trash_purged")[0]
        self.assertEqual((summary["trees"], summary["removed"], summary["complete"]), (1, 1, True))
        self.assertNotIn(str(self.outside), json.dumps(self.logs), "no target path is logged")

    def test_a_missing_target_that_comes_back_is_never_reached(self):
        gone = self.root / "generation"
        for comes_back_before_purge in (True, False):
            with self.subTest(comes_back_before_purge=comes_back_before_purge):
                shutil.rmtree(gone, ignore_errors=True)
                (self.trash / "small.1").symlink_to(gone)
                if comes_back_before_purge:
                    gone.mkdir()
                    (gone / "memory").write_text("came back")
                self.assertTrue(self.purge().complete)
                if not comes_back_before_purge:
                    gone.mkdir()
                    (gone / "memory").write_text("came back")
                self.purge()
                self.assertEqual((gone / "memory").read_text(), "came back")
                self.assertEqual(os.listdir(self.trash), [])

    def test_links_to_files_links_the_trash_and_parents_remove_only_the_link(self):
        targets = {
            "file": lambda: self.outside / "a",
            "another link": lambda: self.root / "hop",
            "the trash": lambda: self.trash,
            "the root": lambda: self.cfg.root,
            "a parent": lambda: self.root,
            "itself": lambda: self.trash / "x" / "inner",
        }
        (self.root / "hop").symlink_to(self.outside)
        for label, target in targets.items():
            for inside_a_folder in (False, True):
                with self.subTest(label, inside_a_folder=inside_a_folder):
                    before = self.tree(self.root)
                    holder = self.trash / "x" if inside_a_folder else self.trash
                    holder.mkdir(exist_ok=True)
                    (holder / "inner").symlink_to(target())
                    purge = self.purge()
                    self.assertTrue(purge.complete, purge.summary())
                    self.assertEqual(os.listdir(self.trash), [])
                    after = self.tree(self.root)
                    self.assertEqual(
                        {k: v for k, v in after.items() if not k.startswith("fcd/trash")},
                        {k: v for k, v in before.items() if not k.startswith("fcd/trash")},
                    )

    def test_a_folder_swapped_for_a_link_between_the_check_and_the_open_is_left(self):
        before = self.tree(self.outside)
        item = self.trash / "vm.1"
        item.mkdir()
        (item / "disk").write_text("disk")
        real_open = os.open

        def swap_then_open(path, flags, *a, dir_fd=None, **k):
            if path == "vm.1" and dir_fd is not None and not item.is_symlink():
                os.rename(item, self.root / "moved")
                item.symlink_to(self.outside)
            return real_open(path, flags, *a, dir_fd=dir_fd, **k)

        with patch.object(fcd.os, "open", swap_then_open):
            purge = self.purge()
        self.assertEqual(purge.left, [("vm.1", "open:ENOTDIR")])
        self.assertFalse(purge.complete)
        self.assertEqual(self.tree(self.outside), before)
        self.assertTrue(item.is_symlink(), "the swapped-in link is left for the next purge")
        self.assertTrue(self.purge().complete)  # the next purge removes the link alone
        self.assertEqual(self.tree(self.outside), before)

    def test_a_folder_swapped_for_another_folder_before_the_open_is_left(self):
        item = self.trash / "vm.1"
        item.mkdir()
        real_open = os.open
        swapped = []

        def swap_then_open(path, flags, *a, dir_fd=None, **k):
            if path == "vm.1" and dir_fd is not None and not swapped:
                swapped.append(1)
                os.rename(item, self.root / "moved")
                item.mkdir()
                (item / "new").write_text("new")
            return real_open(path, flags, *a, dir_fd=dir_fd, **k)

        with patch.object(fcd.os, "open", swap_then_open):
            purge = self.purge()
        self.assertEqual(purge.left, [("vm.1", "replaced")])
        self.assertEqual((item / "new").read_text(), "new")

    def test_a_link_swapped_for_a_folder_before_the_unlink_is_not_emptied(self):
        item = self.trash / "spare.1"
        item.symlink_to(self.outside)
        real_unlink = os.unlink

        def swap_then_unlink(path, *a, dir_fd=None, **k):
            if path == "spare.1" and item.is_symlink():
                item.unlink()
                item.mkdir()
                (item / "data").write_text("data")
            return real_unlink(path, *a, dir_fd=dir_fd, **k)

        with patch.object(fcd.os, "unlink", swap_then_unlink):
            purge = self.purge()
        self.assertEqual(len(purge.failed), 1)
        self.assertEqual(purge.failed[0][0], "spare.1")
        self.assertEqual((item / "data").read_text(), "data")

    def test_a_mount_point_or_an_unreadable_mount_is_left_and_the_rest_goes_on(self):
        for label, fake in (("another mount", lambda real: real + 1000), ("unreadable", lambda real: None)):
            with self.subTest(label):
                (self.trash / "a.1" / "mounted").mkdir(parents=True)
                (self.trash / "a.1" / "mounted" / "data").write_text("data")
                (self.trash / "b.1").mkdir()
                (self.trash / "b.1" / "f").write_text("f")
                real = fcd.mount_id
                mounted = os.stat(self.trash / "a.1" / "mounted").st_ino

                def mount_id(fd):
                    value = real(fd)
                    return fake(value) if os.fstat(fd).st_ino == mounted else value

                with patch.object(fcd, "mount_id", mount_id):
                    purge = self.purge()
                self.assertEqual(
                    purge.left,
                    [("a.1/mounted", "mount_point" if label == "another mount" else "mount_unknown")],
                )
                self.assertEqual((self.trash / "a.1" / "mounted" / "data").read_text(), "data")
                self.assertFalse((self.trash / "b.1").exists())
                self.assertEqual((purge.trees, purge.complete), (1, False))
                shutil.rmtree(self.trash / "a.1")

    def test_a_permission_error_is_reported_and_the_purge_goes_on(self):
        for name in ("a.1", "b.1"):
            (self.trash / name).mkdir()
            (self.trash / name / "f").write_text("f")
        real = os.unlink

        def refuse(path, *a, dir_fd=None, **k):
            if path == "f" and dir_fd is not None and os.fstat(dir_fd).st_ino == os.stat(self.trash / "a.1").st_ino:
                raise PermissionError(errno.EACCES, "denied")
            return real(path, *a, dir_fd=dir_fd, **k)

        with patch.object(fcd.os, "unlink", refuse):
            purge = self.purge()
        self.assertEqual(purge.failed, [("a.1/f", "EACCES")])
        self.assertEqual((purge.trees, purge.complete), (1, False))
        self.assertTrue((self.trash / "a.1" / "f").exists())
        self.assertEqual(self.events("trash_purge_failed"), [{"path": "a.1/f", "reason": "EACCES"}])

    def test_sockets_fifos_hard_links_and_devices_match_the_table(self):
        import socket as socketlib

        keep = self.outside / "hard"
        keep.write_text("shared data")
        os.chmod(keep, 0o640)
        for holder in (self.trash, self.trash / "dir.1"):
            holder.mkdir(exist_ok=True)
            os.mkfifo(holder / "fifo")
            os.link(keep, holder / "hard")
            fd = os.open(holder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                sock = socketlib.socket(socketlib.AF_UNIX)
                sock.bind(f"/proc/self/fd/{fd}/sock")
                sock.close()
            finally:
                os.close(fd)
        purge = self.purge()  # a FIFO is never opened, so nothing blocks
        self.assertTrue(purge.complete, purge.summary())
        self.assertEqual(os.listdir(self.trash), [])
        self.assertEqual((keep.read_text(), stat.S_IMODE(keep.stat().st_mode)), ("shared data", 0o640))

        # A device or unknown type (faked: making one needs root) is left, at the top and inside a folder.
        (self.trash / "dev").write_text("")
        (self.trash / "d.1").mkdir()
        (self.trash / "d.1" / "dev").write_text("")
        real_stat = os.stat

        def as_device(path, *a, dir_fd=None, follow_symlinks=True, **k):
            st = real_stat(path, *a, dir_fd=dir_fd, follow_symlinks=follow_symlinks, **k)
            if path == "dev" and dir_fd is not None:
                fields = list(st)
                fields[0] = stat.S_IFCHR | 0o600
                return os.stat_result(fields)
            return st

        with patch.object(fcd.os, "stat", as_device):
            purge = self.purge()
        self.assertEqual(sorted(p for p, _ in purge.left), ["d.1/dev", "dev"])
        self.assertTrue(all(r == "type:%o" % stat.S_IFCHR for _, r in purge.left))
        self.assertTrue((self.trash / "dev").exists() and (self.trash / "d.1" / "dev").exists())

    def test_the_trash_as_a_link_a_file_or_with_a_bad_mode_is_never_used(self):
        before = self.tree(self.outside)
        spare = self.cfg.root / "spare"
        for label, arrange, reason in (
            ("a link", lambda: self.trash.symlink_to(self.outside), "not_a_folder:ENOTDIR"),
            ("a file", lambda: self.trash.write_text("x"), "not_a_folder:ENOTDIR"),
            ("writable by others", lambda: (self.trash.mkdir(), os.chmod(self.trash, 0o777)), "mode:777"),
        ):
            with self.subTest(label):
                if self.trash.is_symlink() or self.trash.is_file():
                    self.trash.unlink()
                elif self.trash.exists():
                    shutil.rmtree(self.trash)
                arrange()
                spare.mkdir(exist_ok=True)
                (spare / "1-0.ext4").write_text("spare")
                self.logs.clear()
                self.assertEqual(self.host._trash(spare), "left")
                self.assertEqual(self.events("trash_left"), [{"path": str(spare), "reason": "trash_unsafe:" + reason}])
                self.assertEqual((spare / "1-0.ext4").read_text(), "spare")
                purge = self.purge()
                self.assertEqual(purge.error, "trash_unsafe:" + reason)
                self.assertFalse(purge.complete)
                self.assertEqual(self.tree(self.outside), before)

    def test_listing_the_trash_fails_or_a_stop_is_never_reported_complete(self):
        for name in ("a.1", "b.1", "c.1"):
            (self.trash / name).mkdir()
            (self.trash / name / "f").write_text("f")
        real = os.listdir

        def fail_on_the_trash(path="."):
            if isinstance(path, int):
                raise OSError(errno.EIO, "io")
            return real(path)

        with patch.object(fcd.os, "listdir", fail_on_the_trash):
            purge = self.purge()
        self.assertEqual((purge.error, purge.complete), ("list_failed:EIO", False))
        stop = threading.Event()
        stop.set()
        purge = fcd.purge_trash_dir(self.cfg.root, stop)
        self.assertEqual((purge.trees, purge.not_reached, purge.complete), (0, 3, False))
        self.assertEqual(len(os.listdir(self.trash)), 3)

    def test_every_descriptor_is_closed_after_success_errors_and_a_stop(self):
        before = self.open_fds()
        (self.trash / "a.1" / "b" / "c").mkdir(parents=True)
        (self.trash / "a.1" / "b" / "c" / "f").write_text("f")
        (self.trash / "link").symlink_to(self.outside)
        stop = threading.Event()
        stop.set()
        fcd.purge_trash_dir(self.cfg.root, stop)
        self.assertEqual(self.open_fds(), before)
        with patch.object(fcd, "mount_id", lambda fd: None):
            self.assertFalse(self.purge().complete)
        self.assertEqual(self.open_fds(), before)
        self.assertTrue(self.purge().complete)
        self.assertEqual(self.open_fds(), before)

    async def test_a_left_spare_or_shards_is_never_reused_and_startup_still_makes_fresh_ones(self):
        image = self.cfg.root / "images" / self.cfg.image
        image.mkdir(parents=True)
        (image / "rootfs.ext4").write_text("rootfs")
        (image / "shards").mkdir()
        (image / "shards" / "00.ext4").write_text("old shard")
        (self.cfg.root / "spare").symlink_to(self.outside)  # a spare that is a link to a full folder
        self.runner.answers = {"list-units": "[]", "link": "[]", "-S": 1}
        with patch.object(fcd, "rename_noreplace", side_effect=OSError(errno.ENOSPC, "full")):
            await self.host.sweep()
        self.assertEqual(sorted(e["reason"] for e in self.events("trash_left")), ["rename:ENOSPC"] * 2)
        made = []
        # No saved image choice: fcd uses images/<FCD_IMAGE> (current) exactly as before, and saves nothing.
        self.assertEqual((self.host.image_name, self.host.image_previous, self.host.image_dir), ("current", None, image))
        with patch.object(fcd, "ficlone", lambda src, dst, mode=0o600: (made.append(dst), Path(dst).write_text("c"))):
            self.host._make_shards()
            self.host._make_spare()
        self.assertEqual(self.host.image_status(), {"current": "current", "previous": None, "staged": {}})
        self.assertFalse((self.cfg.root / fcd.IMAGE_STATE_FILE).exists())
        self.assertEqual((image / "shards" / "00.ext4").read_text(), "old shard")
        self.assertTrue((self.cfg.root / "spare").is_symlink())
        self.assertRegex(self.host.spare_dir.name, r"^spare\.[a-f0-9]{32}$")
        self.assertTrue(made and all(re.fullmatch(r"(shards|spare)\.[a-f0-9]{32}", Path(p).parent.name) for p in made), made)
        self.assertEqual(sorted(os.listdir(self.outside)), ["a", "b", "sub"], "nothing was written through the link")
        # The next sweep sets aside the fixed names and the fresh ones alike; the purge removes the link alone.
        await self.host.sweep()
        self.assertEqual(sorted(p.name for p in image.iterdir()), ["rootfs.ext4"])
        self.assertFalse(os.path.lexists(self.cfg.root / "spare"))
        before = self.tree(self.outside)
        self.assertTrue(self.purge().complete)
        self.assertEqual(self.tree(self.outside), before)
        self.assertEqual(sorted(self.tree(self.outside)), ["a", "b", "sub", "sub/c"])

    def test_a_path_that_comes_back_after_the_rename_misses_it_is_unknown(self):
        spare = self.cfg.root / "spare"
        spare.mkdir()

        def gone_then_back(*a):
            os.rmdir(spare)
            spare.mkdir()
            raise FileNotFoundError(errno.ENOENT, "gone")

        with patch.object(fcd, "rename_noreplace", gone_then_back):
            self.assertEqual(self.host._trash(spare), "unknown")
        self.assertTrue(spare.is_dir())
        self.assertEqual(self.host._trash(self.cfg.root / "never"), "gone")


class StartupTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_systemd_is_told_to_wait_longer_until_the_daemon_serves(self):
        sent, enough = [], asyncio.Event()

        def notifier(message):
            sent.append(message)
            if len(sent) == 3:
                enough.set()

        ticker = asyncio.ensure_future(fcd.extend_start_timeout(0.0, notifier))
        await asyncio.wait_for(enough.wait(), GENEROUS)
        ticker.cancel()
        self.assertEqual(
            sent[:3], ["EXTEND_TIMEOUT_USEC=3000000"] * 3
        )  # three intervals, floor 1 s

    async def test_a_notify_socket_that_fails_does_not_stop_the_ticker(self):
        sent, enough = [], asyncio.Event()

        def notifier(message):
            sent.append(message)
            if len(sent) == 2:
                enough.set()
            raise ConnectionRefusedError("systemd is gone")

        ticker = asyncio.ensure_future(fcd.extend_start_timeout(0.0, notifier))
        await asyncio.wait_for(enough.wait(), GENEROUS)
        ticker.cancel()
        self.assertGreaterEqual(len(sent), 2)


class LiveChecksTest(unittest.IsolatedAsyncioTestCase):
    """The judgments live_restore.py makes, run on what a daemon actually returns."""

    async def seventy_restores(self):
        root = tmpdir(self)
        host = FakeHost()
        host.snapshots["small"] = a_snapshot("small")
        daemon = fcd.Fcd(
            config(root, slots=70, restore=True), host, logger=lambda *a, **k: None
        )
        await daemon.start()
        self.addAsyncCleanup(daemon.shutdown)
        replies = await asyncio.gather(
            *(daemon.op_create({"class": "small"}, Present()) for _ in range(70))
        )
        for reply in replies:
            reply["ok"], reply["_client_s"] = True, 0.4
        return daemon, replies

    async def test_a_healthy_batch_of_restores_passes(self):
        daemon, replies = await self.seventy_restores()
        report = checks.create_report(replies, 70, "restore", 1.0)
        self.assertEqual(
            (report["ok"], report["problems"], report["created"]), (True, [], 70)
        )
        self.assertEqual(report["phases_ms"]["load"]["count"], 70)
        metrics = await daemon.op_metrics({}, Present())
        identity = checks.identity_report(metrics["vms"], 70)
        self.assertEqual((identity["ok"], identity["problems"]), (True, []))
        self.assertEqual(set(identity["unique"].values()), {70})

    async def test_slow_failed_or_cold_creates_fail_the_batch(self):
        _, replies = await self.seventy_restores()
        for reply in replies[:5]:
            reply["_client_s"] = 1.5  # 5 of 70 slow is above p95
        report = checks.create_report(replies, 70, "restore", 1.0)
        self.assertFalse(report["ok"])
        self.assertIn("p95 1.5 s exceeds 1.0 s", report["problems"][0])
        replies[0].update(ok=False, error="capacity", detail="no free slot")
        replies[1]["boot"] = "cold"
        report = checks.create_report(replies, 70, "restore", 9.0)
        self.assertEqual(report["errors"], {"capacity: no free slot": 1})
        self.assertEqual(
            report["problems"],
            ["69/70 creates succeeded", "booted as ['cold'], expected restore"],
        )

    async def test_a_restore_that_fell_back_is_visible_in_the_report(self):
        _, replies = await self.seventy_restores()
        replies[3].update(boot="cold", restore_error="load_failed: api_400")
        report = checks.create_report(replies, 70, "restore", 9.0)
        self.assertEqual(report["restore_errors"], ["load_failed: api_400"])
        self.assertFalse(report["ok"])

    async def test_two_vms_sharing_any_part_of_their_identity_fail(self):
        daemon, _ = await self.seventy_restores()
        vms = (await daemon.op_metrics({}, Present()))["vms"]
        for key in checks.IDENTITY_KEYS:
            with self.subTest(key=key):
                shared = [dict(v, identity=dict(v["identity"])) for v in vms]
                shared[1]["identity"][key] = shared[0]["identity"][key]
                report = checks.identity_report(shared, 70)
                self.assertFalse(report["ok"])
                self.assertEqual(list(report["duplicates"]), [key])
        template = [dict(v, identity=dict(v["identity"])) for v in vms]
        template[2]["identity"]["hostname"] = "ci-firecracker"
        self.assertIn(
            "a VM still has the template hostname",
            checks.identity_report(template, 70)["problems"],
        )
        missing = [dict(v) for v in vms]
        missing[0]["identity"] = None
        self.assertFalse(checks.identity_report(missing, 70)["ok"])
        self.assertFalse(checks.identity_report(vms[:69], 70)["ok"])

    def test_the_slot_mac_the_check_expects_is_the_one_fcd_gives_the_slot(self):
        for slot in fcd.build_slots(fcd.Config()):
            self.assertEqual(checks.slot_mac(slot.guest_ip), slot.mac)

    def test_network_check_needs_each_guest_answered_from_its_own_tap_with_its_slot_mac(
        self,
    ):
        slots = fcd.build_slots(fcd.Config())[:3]
        replies = [{"ok": True, "slot": s.index, "guest_ip": s.guest_ip} for s in slots]
        good = [
            {"dst": s.guest_ip, "dev": s.tap, "lladdr": s.mac, "state": ["REACHABLE"]}
            for s in slots
        ]
        report = checks.network_report(replies, good)
        self.assertEqual(
            (report["ok"], report["answered_with_slot_mac"], report["problems"]),
            (True, 3, []),
        )
        for name, mutate, expected in (
            (
                "template mac",
                lambda e: e.update(lladdr="02:fc:03:6d:56:da"),
                "answered as 02:fc:03:6d:56:da",
            ),
            ("failed", lambda e: e.update(state=["FAILED"]), "did not answer ARP"),
            ("other tap", lambda e: e.update(dev="fcdt099"), "did not answer ARP"),
            (
                "incomplete",
                lambda e: e.update(state=["INCOMPLETE"]),
                "did not answer ARP",
            ),
        ):
            with self.subTest(name):
                bad = [dict(e) for e in good]
                mutate(bad[1])
                report = checks.network_report(replies, bad)
                self.assertFalse(report["ok"])
                self.assertEqual(report["answered_with_slot_mac"], 2)
                self.assertIn(expected, report["problems"][0])
        # an entry a failed flush left behind could be an earlier VM's: the check cannot vouch for it
        report = checks.network_report(replies, good, flush_failed=["fcdt001"])
        self.assertFalse(report["ok"])
        self.assertEqual(
            report["problems"], ["could not clear the neighbour table of fcdt001"]
        )
        self.assertEqual(report["answered_with_slot_mac"], 3)
        self.assertFalse(checks.network_report(replies, good[:2])["ok"])  # one missing
        self.assertFalse(checks.network_report([], good)["ok"])

    def test_a_warm_burst_needs_the_first_replies_warm_assign_fast_and_a_quick_refill(
        self,
    ):
        replies = [
            {"ok": True, "warm": True, "_client_s": 0.01},
            {"ok": True, "warm": True, "_client_s": 0.02},
        ] + [{"ok": True, "warm": False, "_client_s": 1.0 + i / 10} for i in range(8)]
        good = checks.burst_report(replies, [0.4, 0.5], 6.5, 2, 4.0, 10.0)
        self.assertEqual((good["ok"], good["problems"]), (True, []))
        self.assertEqual(good["warm_replies_s"], [0.01, 0.02])
        for assign, refill, expected in (
            ([0.4, 4.5], 6.0, "assign took"),
            ([0.4], 6.0, "assign took"),
            ([0.4, 0.5], None, "not back to 2"),
            ([0.4, 0.5], 12.0, "not back to 2"),
        ):
            bad = checks.burst_report(replies, assign, refill, 2, 4.0, 10.0)
            self.assertFalse(bad["ok"])
            self.assertTrue(
                any(expected in p for p in bad["problems"]), bad["problems"]
            )
        late = [dict(r) for r in replies]
        late[0]["_client_s"] = 3.0  # a cold reply beat a warm one
        self.assertFalse(checks.burst_report(late, [0.4, 0.5], 6.0, 2, 4.0, 10.0)["ok"])
        late[1]["warm"] = False
        self.assertFalse(checks.burst_report(late, [0.4], 6.0, 2, 4.0, 10.0)["ok"])

    def test_percentile_matches_the_daemons(self):
        values = list(range(1, 101))
        self.assertEqual(
            (checks.percentile(values, 50), checks.percentile(values, 95)),
            (fcd.percentile(values, 50), fcd.percentile(values, 95)),
        )
        self.assertIsNone(checks.percentile([], 95))
        self.assertEqual(
            checks.spread([]), {"count": 0, "p50": None, "p95": None, "max": None}
        )


class PercentileTest(unittest.TestCase):
    def test_nearest_rank(self):
        self.assertIsNone(fcd.percentile([], 95))
        values = list(range(1, 101))
        self.assertEqual(
            (fcd.percentile(values, 50), fcd.percentile(values, 95)), (50, 95)
        )
        self.assertEqual(fcd.percentile([7], 95), 7)


if __name__ == "__main__":
    unittest.main()
