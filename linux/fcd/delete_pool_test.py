#!/usr/bin/env python3
"""Deletes kept off the clone path: the delete pool (FCD_DELETE_POOL, FCD_DELETE_WORKERS), the folder held open across
each rmtree, the clone timing in phases_ms, clone_slow, and the io_pool and delete_pool blocks of call metrics.

The real SystemHost runs its real pools, clone and destroy; only the work itself is faked, at the seams the other fcd
tests use: `_clone_into` makes the VM folder, and `shutil.rmtree` blocks on a threading.Event where a test hangs a
delete. No KVM, root, XFS or sleeps: every wait is on an event, and the hang soak's six minutes run on an injected
clock (one 10 s step per create and destroy round, 36 rounds)."""

import asyncio
import importlib.util
import os
from pathlib import Path
import shutil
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
GENEROUS = base.GENEROUS
DISK = b"d" * 65536  # a VM disk with blocks, so bytes_pending has something to count


def open_fds():
    return len(os.listdir("/proc/self/fd"))


def held_open(path):
    """Whether this process has `path` open."""
    for name in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{name}") == str(path):
                return True
        except OSError:
            continue
    return False


class Hangs:
    """shutil.rmtree, faked: a path in `hung` blocks until `release` (each entry is announced on the loop); every
    other path is removed for real. `held` records, per path, whether its folder was open while rmtree ran."""

    def __init__(self, loop):
        self.loop, self.real = loop, shutil.rmtree
        self.hung, self.release = set(), threading.Event()
        self.entered, self.held, self.threads = asyncio.Queue(), {}, {}
        self.lock = threading.Lock()

    def __call__(self, path, ignore_errors=False):
        with self.lock:
            self.held[str(path)] = held_open(path)
            self.threads[str(path)] = threading.current_thread().name
        if Path(path).name in self.hung:
            self.loop.call_soon_threadsafe(self.entered.put_nowait, Path(path).name)
            self.release.wait(GENEROUS)
        self.real(path, ignore_errors)


class HostCase(unittest.IsolatedAsyncioTestCase):
    """A real SystemHost on temporary folders, its clone writing a disk and its destroy reaching the real rmtree."""

    cfg_overrides = {}

    async def asyncSetUp(self):
        self.root = base.tmpdir(self)
        (self.root / "cgroup" / fcd.NAMES.slice).mkdir(parents=True)
        (self.root / "proc").mkdir()
        self.cfg = base.config(self.root / "fcd", slots=8, **self.cfg_overrides)
        (self.cfg.root / "vms").mkdir(parents=True)
        self.host = self.make_host()
        self.hangs = Hangs(asyncio.get_running_loop())
        self.addCleanup(self.hangs.release.set)  # before the pools are shut down, so nothing waits on a hang
        for patcher in (
            patch.object(fcd.shutil, "rmtree", self.hangs),
            patch.object(fcd, "log", lambda event, **f: self.logs.append((event, f))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.logs = []

    def make_host(self):
        host = fcd.SystemHost(self.cfg, base.FakeRunner(), self.root / "cgroup", self.root / "proc")
        self.addCleanup(host.pool.shutdown, wait=False, cancel_futures=True)
        self.addCleanup(host.deleter.shutdown, wait=False, cancel_futures=True)
        patcher = patch.object(host, "_bin", side_effect=lambda name: "/usr/bin/" + name)
        patcher.start()
        self.addCleanup(patcher.stop)
        host.shards = [Path("unused")]
        host._clone_into = self.fake_clone
        return host

    @staticmethod
    def fake_clone(vm, shard, pool=None):
        os.mkdir(vm.dir)
        (vm.dir / fcd.DRIVE_NAME).write_bytes(DISK)

    def vm(self, index=0):
        return fcd.VM(self.cfg, "small", fcd.build_slots(self.cfg)[index], 0.0)

    async def made(self, index=0):
        vm = self.vm(index)
        await self.host.clone(vm)
        return vm

    async def hang_destroys(self, n):
        """n VMs whose destroy is stuck in rmtree, each entered; (vms, destroy tasks)."""
        vms = [await self.made(i % self.cfg.slots) for i in range(n)]
        self.hangs.hung |= {v.id for v in vms}
        tasks = [asyncio.ensure_future(self.host.destroy(v)) for v in vms]
        for _ in vms:
            await asyncio.wait_for(self.hangs.entered.get(), GENEROUS)
        return vms, tasks


# ----------------------------------------------------------------------------- configuration


class ConfigTest(unittest.TestCase):
    def test_the_delete_pool_is_separate_with_todays_64_threads_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            cfg = fcd.Config.from_env()
        self.assertEqual((cfg.delete_pool, cfg.delete_workers), ("separate", 64))

    def test_shared_is_read_and_a_bad_pool_or_worker_count_stops_the_start(self):
        with patch.dict(os.environ, {"FCD_DELETE_POOL": "shared", "FCD_DELETE_WORKERS": "8"}, clear=True):
            cfg = fcd.Config.from_env()
        self.assertEqual((cfg.delete_pool, cfg.delete_workers), ("shared", 8))
        for env in ({"FCD_DELETE_WORKERS": "0"}, {"FCD_DELETE_WORKERS": "-3"}, {"FCD_DELETE_POOL": "own"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError):
                fcd.Config.from_env()


# ----------------------------------------------------------------------------- the delete pool


class DeletePoolTest(HostCase):
    async def test_a_clone_and_a_mkdir_into_vms_finish_while_every_delete_thread_is_stuck(self):
        _, stuck = await self.hang_destroys(self.cfg.delete_workers)  # all 64 delete threads held in rmtree
        self.assertEqual(self.host.deleter.depth(), (0, 64))
        vm = self.vm(1)
        await asyncio.wait_for(self.host.clone(vm), 1.0)
        os.mkdir(self.cfg.root / "vms" / ("f" * 32))
        self.assertTrue((vm.dir / fcd.DRIVE_NAME).exists())
        self.assertEqual(vm.phases["clone_depth"], 0)  # nothing was queued ahead of it
        self.assertEqual(self.host.pool.depth(), (0, 0))
        self.assertFalse(any(t.done() for t in stuck))  # the deletes are still stuck, and hold their destroys
        self.hangs.release.set()
        await asyncio.wait_for(asyncio.gather(*stuck), GENEROUS)
        self.assertEqual(sorted(p.name for p in (self.cfg.root / "vms").iterdir()), [vm.id, "f" * 32])

    async def test_a_destroy_queued_behind_a_full_delete_pool_does_not_hold_up_a_clone(self):
        _, stuck = await self.hang_destroys(self.cfg.delete_workers)
        late = await self.made(2)
        queued = asyncio.ensure_future(self.host.destroy(late))  # no delete thread left: it queues
        while self.host.deleter.depth() != (1, 64):
            await asyncio.sleep(0)
        vm = self.vm(3)
        await asyncio.wait_for(self.host.clone(vm), 1.0)  # nothing queued in the clone pool: it runs at once
        self.assertEqual((vm.phases["clone_depth"], vm.phases["clone_busy"]), (0, 0))
        self.assertTrue(vm.dir.exists())
        report = self.host.pool_report()["delete_pool"]
        self.assertEqual((report["backlog"]["running"], report["backlog"]["queued"]), (64, 1))
        self.assertEqual(report["backlog"]["bytes_pending"], 64 * os.stat(vm.disk).st_blocks * 512)  # queued: 0 bytes
        self.assertFalse(queued.done())
        self.hangs.release.set()
        await asyncio.wait_for(asyncio.gather(queued, *stuck), GENEROUS)
        self.assertFalse(late.dir.exists())

    async def test_deletes_run_on_delete_threads_and_clones_on_io_threads(self):
        vm = await self.made()
        vm.scratch_tmpfs = True  # its scratch file goes in the delete pool too
        with patch.object(self.host, "_scratch_remove", wraps=self.host._scratch_remove) as remove:
            await self.host.destroy(vm)
        remove.assert_called_once()
        self.assertTrue(self.hangs.threads[str(vm.dir)].startswith("fcd-delete"))
        self.assertEqual(self.host.pool.report()["busy"], 0)
        self.assertIsNot(self.host.deleter, self.host.pool)

    async def test_the_scratch_sweep_and_a_refused_import_delete_in_the_delete_pool(self):
        seen = []
        self.host.scratch_sweep = lambda: seen.append(threading.current_thread().name)
        self.host.loop = asyncio.get_running_loop()
        self.cfg.scratch_sweep_s = 0
        task = asyncio.ensure_future(self.host._scratch_loop())
        while not seen:
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        gen = self.cfg.root / "snapshots.gen" / "g1" / "small"
        gen.mkdir(parents=True)
        entry = {"pins": {}, "snapshots": {}}
        await self.host._discard_import(entry, "g1", "small")
        self.assertTrue(seen[0].startswith("fcd-delete"))
        self.assertTrue(self.hangs.threads[str(gen)].startswith("fcd-delete"))
        self.assertFalse(gen.exists())


class SharedPoolTest(HostCase):
    cfg_overrides = {"delete_pool": "shared"}

    async def test_with_the_pool_shared_a_clone_waits_behind_64_stuck_deletes_as_before(self):
        self.assertIs(self.host.deleter, self.host.pool)
        _, stuck = await self.hang_destroys(64)
        self.assertEqual(self.host.pool.depth(), (0, 64))
        self.assertTrue(self.hangs.threads[next(iter(self.hangs.threads))].startswith("fcd-io"))
        vm = self.vm(1)
        clone = asyncio.ensure_future(self.host.clone(vm))
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertFalse(clone.done())
        self.assertEqual(self.host.pool.depth(), (1, 64))  # queued behind the deletes, not started
        self.assertEqual(vm.phases["clone_busy"], 64)
        self.assertFalse(vm.dir.exists())
        self.hangs.release.set()
        await asyncio.wait_for(clone, GENEROUS)
        await asyncio.wait_for(asyncio.gather(*stuck), GENEROUS)
        self.assertTrue(vm.dir.exists())
        report = self.host.pool_report()
        self.assertTrue(report["delete_pool"]["shared"])
        self.assertEqual(report["delete_pool"]["workers"], 64)

    async def test_with_the_pool_shared_metrics_have_the_same_shape_with_shared_true(self):
        separate = fcd.SystemHost(
            base.config(self.root / "other", slots=8), base.FakeRunner(), self.root / "cgroup", self.root / "proc"
        )
        self.addCleanup(separate.deleter.shutdown)
        shared, apart = self.host.pool_report(), separate.pool_report()

        def shape(block):
            return {k: shape(v) if isinstance(v, dict) and k != "busy_by_kind" else type(v).__name__ for k, v in block.items()}

        self.assertEqual(shape(shared), shape(apart))
        self.assertEqual((shared["delete_pool"]["shared"], apart["delete_pool"]["shared"]), (True, False))
        _, stuck = await self.hang_destroys(2)
        report = self.host.pool_report()
        self.assertEqual(report["io_pool"]["busy_by_kind"], {"rmtree": 2})  # one pool, seen from both blocks
        self.assertEqual(report["delete_pool"]["busy_by_kind"], {"rmtree": 2})
        self.assertEqual(report["delete_pool"]["backlog"]["running"], 2)
        self.assertNotIn("backlog", report["io_pool"])
        self.hangs.release.set()
        await asyncio.wait_for(asyncio.gather(*stuck), GENEROUS)


# ----------------------------------------------------------------------------- the held folder


class HeldFolderTest(HostCase):
    async def test_destroy_holds_the_vm_folder_and_its_host_folder_open_across_each_rmtree(self):
        vm = await self.made()
        vm.host_dir.mkdir(parents=True)
        (vm.host_dir / "console.log").write_text("boot")
        before = open_fds()
        await self.host.destroy(vm)
        self.assertEqual(self.hangs.held, {str(vm.dir): True, str(vm.host_dir): True})
        self.assertFalse(vm.dir.exists() or vm.host_dir.exists())
        self.assertEqual(open_fds(), before)

    async def test_a_delete_that_raises_or_finds_nothing_closes_its_fd_and_repeats_leak_none(self):
        before = open_fds()

        def broken(path, ignore_errors=False):
            raise OSError(5, "rmtree failed")

        for attempt in range(50):
            vm = self.vm()
            vm.dir.mkdir(exist_ok=True)
            with patch.object(fcd.shutil, "rmtree", broken), self.assertRaises(OSError):
                await self.host.destroy(vm)
            with self.subTest(attempt=attempt):
                self.assertEqual(open_fds(), before)
        for _ in range(50):
            fcd.SystemHost._remove_tree(self.cfg.root / "vms" / ("0" * 32), True)  # a missing path
            fcd.SystemHost._remove_tree(self.root / "a-file-not-a-folder")
        (self.root / "link").symlink_to(self.cfg.root / "vms")
        fcd.SystemHost._remove_tree(self.root / "link")  # never opened through a link (O_NOFOLLOW)
        self.assertEqual(open_fds(), before)
        self.assertTrue((self.cfg.root / "vms").is_dir())

    async def test_the_trash_purge_holds_each_top_folder_open_across_its_rmdir(self):
        trash = self.cfg.root / fcd.TRASH
        for name in ("a" * 32 + ".1", "b" * 32 + ".2"):
            (trash / name / "sub").mkdir(parents=True)
            (trash / name / "sub" / "disk.ext4").write_bytes(DISK)
        real_rmdir, held, failures = os.rmdir, {}, []
        before = open_fds()

        def rmdir(name, *, dir_fd=None):
            if dir_fd is not None and name.endswith((".1", ".2")):
                held[name] = held_open(trash / name)
                if name.endswith(".2") and not failures:
                    failures.append(name)
                    raise OSError(16, "busy")  # a failed rmdir still closes the held fd
            return real_rmdir(name, dir_fd=dir_fd)

        with patch.object(fcd.os, "rmdir", rmdir):
            first = fcd.TrashPurge(threading.Event()).run(self.cfg.root)
        self.assertEqual(held, {"a" * 32 + ".1": True, "b" * 32 + ".2": True})
        self.assertEqual(len(first.failed), 1)
        self.assertEqual(open_fds(), before)
        self.assertTrue(fcd.TrashPurge(threading.Event()).run(self.cfg.root).complete)
        self.assertEqual(list(trash.iterdir()), [])

    async def test_a_restart_in_the_middle_of_a_delete_leaves_vms_and_trash_clean(self):
        vm = await self.made()
        (vm.dir / "memory").write_bytes(DISK)
        (vm.dir / "deep" / "er").mkdir(parents=True)
        vm.host_dir.mkdir(parents=True)
        (vm.host_dir / "console.log").write_text("boot")
        self.hangs.hung.add(vm.id)
        destroy = asyncio.ensure_future(self.host.destroy(vm))
        await asyncio.wait_for(self.hangs.entered.get(), GENEROUS)
        (vm.dir / fcd.DRIVE_NAME).unlink()  # the delete had got this far when the daemon stopped
        destroy.cancel()
        await asyncio.gather(destroy, return_exceptions=True)
        # A new daemon on the same root: the startup sweep sets the half-deleted folders aside, the purge deletes them.
        self.hangs.hung.clear()
        self.hangs.release.set()
        restarted = self.make_host()
        restarted.run.answers = {"list-units": "[]", "link": "[]", "-S": 1}
        await restarted.sweep()
        await restarted.purge_trash()
        self.assertEqual(list((self.cfg.root / "vms").iterdir()), [])
        self.assertEqual(list((self.cfg.root / fcd.VM_HOST_DIR).iterdir()), [])
        self.assertEqual(list((self.cfg.root / fcd.TRASH).iterdir()), [])


# ----------------------------------------------------------------------------- clone timing and clone_slow


class CloneSlowTest(HostCase):
    cfg_overrides = {"clone_workers": 2}

    def stub_task(self, tid, state, stack, wchan="0"):
        task = self.root / "proc" / "self" / "task" / str(tid)
        task.mkdir(parents=True, exist_ok=True)
        (task / "stat").write_text(f"{tid} (fcd io (x)) {state} 1 2 3\n")
        (task / "wchan").write_text(wchan)
        (task / "stack").write_text("".join(f"[<0>] {f}+0x10/0x20\n" for f in stack))

    async def background(self):
        await asyncio.wait_for(asyncio.gather(*list(self.host.background)), GENEROUS)

    def gate_reports(self, before=None):
        """Every clone_slow report sets self.reporting when it starts and self.reported when it ends, so a test waits on
        those instead of polling host.background (which a finished report has already left). With `before`, a report
        waits for that Event first: what it captures is then fixed, not a race with the clone's thread."""
        real = self.host._clone_slow_report
        self.reporting, self.reported = asyncio.Event(), asyncio.Event()

        async def report(*args):
            self.reporting.set()
            if before is not None:
                await before.wait()
            try:
                await real(*args)
            finally:
                self.reported.set()

        self.host._clone_slow_report = report

    async def test_a_started_clone_held_past_the_limit_logs_its_threads_state_wchan_and_stack_once(self):
        go, tid = threading.Event(), []
        loop, started = asyncio.get_running_loop(), asyncio.Event()

        def slow_clone(vm, shard, pool=None):
            tid.append(threading.get_native_id())
            self.stub_task(tid[0], "D", ["down_write", "filename_create", "do_mkdirat"], "rwsem_down_write_slowpath")
            loop.call_soon_threadsafe(started.set)
            go.wait(GENEROUS)
            self.fake_clone(vm, shard)

        self.host._clone_into = slow_clone
        self.gate_reports(before=started)  # the report reads procfs once the clone's thread has its stub
        with patch.object(fcd, "CLONE_SLOW_S", 0.0):
            vm = self.vm()
            clone = asyncio.ensure_future(self.host.clone(vm))
            await asyncio.wait_for(self.reported.wait(), GENEROUS)  # the limit (scaled from 5 s to 0) has passed
            self.assertFalse(clone.done())  # the event changed nothing: the clone is still awaited
            second = asyncio.ensure_future(self.host.clone(self.vm(1)))  # late too, inside the 30 s
            go.set()
            await asyncio.wait_for(asyncio.gather(clone, second), GENEROUS)
        (event,) = [f for e, f in self.logs if e == "clone_slow"]
        self.assertEqual((event["vm"], event["kind"], event["state"]), (vm.id, "clone", "working"))
        self.assertEqual(event["capture"]["state"], "D")
        self.assertEqual(event["capture"]["wchan"], "rwsem_down_write_slowpath")
        self.assertEqual(event["capture"]["stack"], ["down_write", "filename_create", "do_mkdirat"])
        self.assertEqual((event["depth"], event["busy"]), (0, 0))
        self.assertIn("working_s", event)
        self.assertTrue(vm.dir.exists())

    async def test_a_queued_clone_counts_the_workers_ahead_by_kind_and_state_with_d_stacks(self):
        go, loop, running = threading.Event(), asyncio.get_running_loop(), asyncio.Queue()

        def stuck():
            self.stub_task(threading.get_native_id(), "D", ["xfs_inodegc_queue", "flush_delayed_work", "iput", "x"])
            loop.call_soon_threadsafe(running.put_nowait, 1)
            go.wait(GENEROUS)

        blockers = [self.host.pool.track("rmtree", "old", stuck)[0] for _ in range(2)]
        for _ in blockers:
            await asyncio.wait_for(running.get(), GENEROUS)
        self.gate_reports()
        with patch.object(fcd, "CLONE_SLOW_S", 0.0):
            vm = self.vm()
            clone = asyncio.ensure_future(self.host.clone(vm))
            await asyncio.wait_for(self.reported.wait(), GENEROUS)
            go.set()
            await asyncio.wait_for(clone, GENEROUS)
        (event,) = [f for e, f in self.logs if e == "clone_slow"]
        self.assertEqual((event["state"], event["depth"], event["busy"]), ("queued", 0, 2))
        self.assertEqual(event["capture"]["workers"], {"rmtree:D": 2})
        self.assertEqual(
            event["capture"]["d_stacks"],
            [{"kind": "rmtree", "frames": "xfs_inodegc_queue < flush_delayed_work < iput", "count": 2}],
        )
        self.assertNotIn("working_s", event)
        self.assertGreater(vm.phases["clone_queue"], 0)

    async def fill_pool(self):
        """Both clone threads held; returns the Event that frees them."""
        go, loop, running = threading.Event(), asyncio.get_running_loop(), asyncio.Queue()
        self.addCleanup(go.set)

        def held():
            loop.call_soon_threadsafe(running.put_nowait, 1)
            go.wait(GENEROUS)

        for _ in range(2):
            self.host.pool.track("spare", None, held)
        for _ in range(2):
            await asyncio.wait_for(running.get(), GENEROUS)
        return go

    async def test_a_cancelled_queued_clone_never_runs_and_its_destroy_does_not_wait_for_the_pool(self):
        go = await self.fill_pool()
        ran = []
        self.host._clone_into = lambda vm, shard, pool=None: (ran.append(vm.id), self.fake_clone(vm, shard))
        vm = self.vm()
        clone = asyncio.ensure_future(self.host.clone(vm))
        while self.host.pool.depth() != (1, 2):
            await asyncio.sleep(0)
        clone.cancel()  # a lost requester or a destroy, inside the first 5 s
        await asyncio.gather(clone, return_exceptions=True)
        await asyncio.wait_for(self.host.destroy(vm), 1.0)  # with both clone threads still held
        go.set()
        self.host.pool.shutdown(wait=True)
        self.assertEqual(ran, [])
        self.assertFalse(vm.dir.exists())

    async def test_a_cancelled_queued_standby_clone_never_runs(self):
        go = await self.fill_pool()
        ran = []
        vm = self.vm()
        clone = asyncio.ensure_future(
            self.host._timed_clone(vm, "standby_clone", lambda v: ran.append(v.id), vm, track=False)
        )
        while self.host.pool.depth() != (1, 2):
            await asyncio.sleep(0)
        clone.cancel()  # close() cancelling the refill that makes it
        await asyncio.gather(clone, return_exceptions=True)
        go.set()
        self.host.pool.shutdown(wait=True)
        self.assertEqual(ran, [])
        self.assertNotIn("clone_queue", vm.phases)

    async def test_clone_slow_is_one_event_per_30_seconds(self):
        with patch.object(fcd, "CLONE_SLOW_S", 0.0), patch.object(fcd, "clone_wait_capture", lambda *a: {}):
            job = fcd.IoJob("clone", "v", 0.0)
            vm = self.vm()
            for _ in range(5):
                self.host._clone_slow(vm, job, 0, 0)
            await self.background()
            self.assertEqual(sum(1 for e, _ in self.logs if e == "clone_slow"), 1)
            self.host.clone_slow_at -= fcd.CLONE_SLOW_EVERY_S - 1  # 29 s later: still inside the window
            self.host._clone_slow(vm, job, 0, 0)
            self.host.clone_slow_at -= 1  # 30 s after the first: the next one is logged
            self.host._clone_slow(vm, job, 0, 0)
            await self.background()
        self.assertEqual(sum(1 for e, _ in self.logs if e == "clone_slow"), 2)

    async def test_a_capture_that_raises_or_hangs_never_delays_or_fails_the_clone(self):
        hang, go = threading.Event(), threading.Event()
        loop, started = asyncio.get_running_loop(), asyncio.Event()
        self.addCleanup(hang.set)

        def late_clone(vm, shard, pool=None):
            loop.call_soon_threadsafe(started.set)
            go.wait(GENEROUS)
            self.fake_clone(vm, shard)

        def raising(*args):
            raise RuntimeError("procfs broke")

        def hanging(*args):
            hang.wait(GENEROUS)
            return {}

        self.host._clone_into = late_clone
        for capture, error in ((raising, "RuntimeError:procfs broke"), (hanging, "timeout")):
            with self.subTest(capture=capture.__name__):
                self.logs.clear()
                self.host.clone_slow_at = None
                started.clear()
                go.clear()
                self.host.__dict__.pop("_clone_slow_report", None)
                self.gate_reports()
                with (
                    patch.object(fcd, "CLONE_SLOW_S", 0.0),
                    patch.object(fcd, "CLONE_SLOW_CAPTURE_S", GENEROUS),
                    patch.object(fcd, "clone_wait_capture", capture),
                ):
                    vm = self.vm()
                    clone = asyncio.ensure_future(self.host.clone(vm))
                    await started.wait()
                    await asyncio.wait_for(self.reporting.wait(), GENEROUS)
                    go.set()
                    await asyncio.wait_for(clone, GENEROUS)  # done while the capture still hangs
                    self.assertTrue(vm.dir.exists())
                    if capture is hanging:
                        self.assertFalse(self.reported.is_set())  # the capture is still waiting, the clone is not
                        hang.set()
                        for task in list(self.host.background):
                            task.cancel()
                    else:
                        await asyncio.wait_for(self.reported.wait(), GENEROUS)
                    await asyncio.gather(*list(self.host.background), return_exceptions=True)
                if capture is raising:
                    (event,) = [f for e, f in self.logs if e == "clone_slow"]
                    self.assertEqual(event["capture_error"], error)

    async def test_a_capture_reads_procfs_in_its_own_thread(self):
        seen = []
        real = fcd.clone_wait_capture

        def recording(*args):
            seen.append(threading.current_thread().name)
            return real(*args)

        job = fcd.IoJob("clone", "v", 0.0)
        with patch.object(fcd, "clone_wait_capture", recording):
            self.host._clone_slow(self.vm(), job, 0, 0)
            await self.background()
        self.assertEqual(seen, ["fcd-capture"])


# ----------------------------------------------------------------------------- the daemon: phases, metrics, hang soak


class SoakHost(base.FakeHost):
    """The fake host, with clone and destroy done by a real SystemHost: its pools, its folders and its rmtree."""

    def __init__(self, real):
        super().__init__()
        self.real = real

    async def clone(self, vm):
        await self.real.clone(vm)
        self.disks.add(vm.id)

    async def destroy(self, vm):
        await super().destroy(vm)
        await self.real.destroy(vm)

    def pool_report(self):
        return self.real.pool_report()


class DaemonTest(HostCase):
    cfg_overrides = {"delete_workers": 4}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        marker = patch.object(fcd, "RUNNER_PHASE_MARKER", self.root / "fcd-runner-phases")
        marker.start()
        self.addCleanup(marker.stop)
        self.cfg.socket = str(base.tmpdir(self, short=True) / "fcd.sock")
        self.soak = SoakHost(self.host)
        self.daemon_logs = []
        self.fcd = fcd.Fcd(self.cfg, self.soak, logger=lambda event, **f: self.daemon_logs.append((event, f)))
        await self.fcd.start()
        await self.fcd.bind()
        self.addAsyncCleanup(self.fcd.shutdown)
        self.client = await base.Client.open(self.cfg.socket)
        self.addCleanup(self.client.close)

    async def create(self):
        reply = await self.client.call(op="create", **{"class": "small"})
        self.assertTrue(reply.get("ok"), reply)
        return reply

    async def test_clone_queue_and_clone_work_are_in_phases_ms_and_add_up_to_clone(self):
        reply = await self.create()
        phases = reply["phases_ms"]
        self.assertLessEqual({"clone", "clone_queue", "clone_work", "clone_depth", "clone_busy"}, set(phases))
        self.assertLessEqual(abs(phases["clone"] - (phases["clone_queue"] + phases["clone_work"])), 5.0)
        self.assertEqual((phases["clone_depth"], phases["clone_busy"]), (0, 0))  # counts, not milliseconds

    async def test_metrics_has_an_io_pool_and_a_delete_pool_block(self):
        metrics = await self.client.call(op="metrics")
        self.assertEqual(
            metrics["io_pool"],
            {"workers": 64, "busy": 0, "busy_by_kind": {}, "queued": 0, "oldest_queued_s": 0.0},
        )
        self.assertEqual(
            metrics["delete_pool"],
            {
                "shared": False, "workers": 4, "busy": 0, "busy_by_kind": {}, "queued": 0, "oldest_queued_s": 0.0,
                "backlog": {"queued": 0, "running": 0, "oldest_s": 0.0, "bytes_pending": 0},
            },
        )

    async def test_six_minutes_of_hung_deletes_hold_only_their_own_slots(self):
        """36 rounds of 10 s on the pools' clock (6 simulated minutes). Each round creates a VM and destroys the
        oldest once four are up; the destroys in rounds 3, 15 and 27 hang in rmtree until all 36 are done, and then two more
        go past the pool's bound of 4 threads."""
        now = [0.0]
        self.host.pool.clock = self.host.deleter.clock = lambda: now[0]
        live, hung, samples = [], [], []
        for round_ in range(36):
            reply = await self.create()
            self.assertEqual(reply["phases_ms"]["clone_depth"], 0)  # no clone ever queued behind a delete
            self.assertLess(reply["phases_ms"]["clone_queue"], 1000)
            live.append(reply["vm"])
            if len(live) > 3:
                vm = self.fcd.vms[live.pop(0)]
                if round_ in (3, 15, 27):
                    self.hangs.hung.add(vm.id)
                    hung.append(vm)
                self.fcd._start_destroy(vm, "requested")
                if vm in hung:
                    await asyncio.wait_for(self.hangs.entered.get(), GENEROUS)
                else:
                    await asyncio.wait_for(vm.gone.wait(), GENEROUS)
            now[0] += 10.0
            metrics = await self.client.call(op="metrics")
            samples.append(metrics["delete_pool"])
            # the slots held are the live VMs' and the hung deletes', no others
            self.assertEqual(
                set(self.fcd.slots) - self.fcd.free,
                {self.fcd.vms[v].slot.index for v in live} | {v.slot.index for v in hung},
            )
            self.assertLessEqual(metrics["delete_pool"]["busy"], 4)
            self.assertLessEqual(
                sum(1 for t in threading.enumerate() if t.name.startswith("fcd-delete")), 4
            )
        self.assertEqual(len(hung), 3)
        backlog = [s["backlog"] for s in samples]  # backlog[r]: after round r
        disk = os.stat(self.fcd_disk_probe()).st_blocks * 512
        self.assertGreater(disk, 0)
        for r, count in ((2, 0), (3, 1), (14, 1), (15, 2), (27, 3), (35, 3)):  # it grows with each hang
            with self.subTest(round=r):
                self.assertEqual((backlog[r]["running"], backlog[r]["queued"]), (count, 0))
                self.assertEqual(backlog[r]["bytes_pending"], count * disk)
        self.assertEqual(backlog[3]["oldest_s"], 10.0)
        self.assertEqual(backlog[35]["oldest_s"], 330.0)  # the first hung delete, submitted at 30 s, now 360 s
        # Past the bound: a fourth hung delete takes the last delete thread and a fifth queues. The pool stays at 4
        # threads; the queued delete shows in `queued` and adds no bytes, since its files are read when it starts.
        for _ in range(2):
            vm = self.fcd.vms[live.pop(0)]
            self.hangs.hung.add(vm.id)
            hung.append(vm)
            self.fcd._start_destroy(vm, "requested")
        await asyncio.wait_for(self.hangs.entered.get(), GENEROUS)
        while self.host.deleter.depth() != (1, 4):
            await asyncio.sleep(0)
        full = (await self.client.call(op="metrics"))["delete_pool"]
        self.assertEqual((full["busy"], full["queued"]), (4, 1))
        self.assertEqual(
            (full["backlog"]["running"], full["backlog"]["queued"], full["backlog"]["bytes_pending"]), (4, 1, 4 * disk)
        )
        self.assertLessEqual(sum(1 for t in threading.enumerate() if t.name.startswith("fcd-delete")), 4)
        self.assertEqual(
            set(self.fcd.slots) - self.fcd.free,
            {self.fcd.vms[v].slot.index for v in live} | {v.slot.index for v in hung},
        )
        # the answer to a destroy of a hung VM waits for the delete: it says so instead of claiming it gone
        self.cfg.destroy_reply = 0
        answer = await self.client.call(op="destroy", vm=hung[0].id)
        self.assertEqual(answer.get("error"), "destroy_incomplete")
        self.cfg.destroy_reply = GENEROUS
        self.hangs.release.set()
        for vm in hung:
            await asyncio.wait_for(vm.gone.wait(), GENEROUS)
        drained = (await self.client.call(op="metrics"))["delete_pool"]
        self.assertEqual(drained["backlog"], {"queued": 0, "running": 0, "oldest_s": 0.0, "bytes_pending": 0})
        self.assertEqual(set(self.fcd.slots) - self.fcd.free, {self.fcd.vms[v].slot.index for v in live})

    def fcd_disk_probe(self):
        probe = self.root / "probe.ext4"
        if not probe.exists():
            probe.write_bytes(DISK)
        return probe


if __name__ == "__main__":
    unittest.main()
