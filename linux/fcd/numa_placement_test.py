#!/usr/bin/env python3
"""NUMA placement (fcd.py, node-placement-share): the switch, the node choice, the launch command, what is counted, and
where a finished job's memory was. The real SystemHost launches with commands faked and a made-up /sys/devices/system/node."""

import asyncio
import collections
import importlib.util
import os
from pathlib import Path
import random
import shutil
import threading
import unittest
from unittest.mock import AsyncMock, patch


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


base = load("fcd_test")
fcd = base.fcd
GIB = fcd.GIB
CPUS = {0: "0-47,96-143", 1: "48-95,144-191"}  # the CI server's
PLACED = ("CPUAffinity", "NUMAPolicy", "NUMAMask")


def props(argv):
    return dict(a[len("--property="):].split("=", 1) for a in argv if a.startswith("--property="))


class PlacementCase(base.RestoreHostCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg.root.chmod(0o755)  # as install-fcd.sh makes it, whatever the umask here
        self.host.nodes = self.root / "nodes"
        self.host.rng = random.Random(7)
        self.host._main_pid = lambda vm: 4242
        self.host.unwatch = lambda vm: None
        for number in CPUS:
            self.node(number)

    def node(self, number, free_gib=200, cache_gib=0, cpus=None):
        folder = self.host.nodes / f"node{number}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cpulist").write_text((CPUS[number] if cpus is None else cpus) + "\n")
        values = {"MemTotal": 258 * GIB, "MemFree": free_gib * GIB, "Inactive(file)": cache_gib * GIB}
        (folder / "meminfo").write_text(
            "".join(f"Node {number} {name}: {value // 1024:>12} kB\n" for name, value in values.items()))

    def share(self, text, mode=0o644):
        path = self.cfg.root / fcd.PLACEMENT_SHARE_FILE
        path.unlink(missing_ok=True)
        path.write_text(text)
        path.chmod(mode)
        return path

    async def launch(self, klass="small", snapshot=None):
        """A VM through the real SystemHost.start; (VM, its systemd-run command)."""
        vm = self.vm(klass, snapshot=snapshot)
        vm.dir.mkdir()
        await self.host.start(vm)
        return vm, next(c for c in self.runner.commands("systemd-run") if vm.id in c)

    def vcpus(self):
        count = collections.Counter()
        for placed in self.host.placed.values():
            count[placed.node] += placed.vcpus
        return dict(count)


class CommandTest(PlacementCase):
    def todays_command(self, vm):
        """The whole launch command of a small VM before placement existed, written out."""
        unit = f"fcd-vm-{vm.id}.service"
        user, d, console = self.cfg.vm_user, vm.dir, self.cfg.root / "vm-host" / vm.id / "console.log"
        return [
            "/usr/bin/systemd-run", "--quiet", "--collect", "--service-type=exec", f"--unit={unit}",
            f"--slice={self.cfg.slice}", f"--description={fcd.NAMES.title} fcd VM {vm.id}",
            *("--property=" + p for p in (
                f"User={user}", f"Group={user}", "SupplementaryGroups=kvm", "CPUWeight=100", "CPUAccounting=yes",
                "MemoryAccounting=yes", f"MemoryMax={10 * GIB}", "MemorySwapMax=0", "TasksMax=64",
                "DevicePolicy=closed", "DeviceAllow=/dev/kvm rw", "DeviceAllow=/dev/net/tun rw",
                "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes",
                "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
                "RestrictSUIDSGID=yes", "CapabilityBoundingSet=", "UMask=0077", "KillMode=control-group",
                "KillSignal=SIGKILL", "TimeoutStopSec=5", f"WorkingDirectory={d}", f"ReadWritePaths={d}",
                f"StandardOutput=append:{console}", f"StandardError=append:{console}")),
            self.cfg.firecracker, "--id", vm.id, "--api-sock", "api.sock",
            *([] if vm.snapshot else ["--config-file", str(vm.config)]),
        ]

    async def assert_as_today(self, share):
        for snapshot in (None, base.a_snapshot()):
            vm, argv = await self.launch(snapshot=snapshot)
            self.assertEqual(argv, self.todays_command(vm))
            self.assertEqual(vm.placement, {"policy": "none", "node": None, "share": share})
        self.assertEqual(self.host.placed, {})

    async def test_without_a_valid_switch_the_command_is_byte_for_byte_todays(self):
        await self.assert_as_today(0.0)  # no file
        for text in ("0", "0.0\n", "", "\n", "on", "nan", "inf", "-1", "1.5", "2", "1e0", "0.5 0.5", "0,5", "١", "1\n1"):
            with self.subTest(text=text):
                self.share(text)
                await self.assert_as_today(0.0)

    async def test_a_switch_someone_else_could_write_is_not_read(self):
        for mode in (0o664, 0o646):
            with self.subTest(mode=oct(mode)):
                self.share("1", mode)
                await self.assert_as_today(0.0)
        path = self.share("1")
        with patch.object(fcd.os, "geteuid", return_value=os.geteuid() + 1):  # another user's root and file
            self.assertIsNone(fcd.placement_share(self.cfg.root))
        target = self.root / "elsewhere"
        path.rename(target)
        path.symlink_to(target)
        await self.assert_as_today(0.0)
        path.unlink()
        path.mkdir()
        await self.assert_as_today(0.0)
        path.rmdir()
        os.mkfifo(path)  # never blocks the launch
        await self.assert_as_today(0.0)
        path.unlink()
        self.share("1")
        self.cfg.root.chmod(0o775)
        self.addCleanup(self.cfg.root.chmod, 0o755)
        await self.assert_as_today(0.0)

    async def test_an_unreadable_switch_is_off(self):
        self.share("1")
        with patch.object(fcd.os, "pread", side_effect=OSError(5, "I/O error")):
            await self.assert_as_today(0.0)

    async def test_only_a_change_of_the_switch_is_logged(self):
        with patch.object(fcd, "log") as log:
            for text in (None, None, "0", "0.5", "0.5", ".5", ".5", "0.5", None, None):
                if text is None:
                    (self.cfg.root / fcd.PLACEMENT_SHARE_FILE).unlink(missing_ok=True)
                else:
                    self.share(text)
                self.host._place(self.vm())
        self.assertEqual([call.kwargs for call in log.call_args_list if call.args == ("placement_share",)], [
            {"share": 0.5, "refused": False}, {"share": 0.0, "refused": True}, {"share": 0.5, "refused": False},
            {"share": 0.0, "refused": False}])

    async def test_at_one_every_launch_is_kept_on_one_whole_node_and_never_bound_to_it(self):
        self.share("1\n")
        for snapshot in (None, base.a_snapshot(), None, base.a_snapshot()):
            vm, argv = await self.launch(snapshot=snapshot)
            node = vm.placement["node"]
            self.assertEqual(vm.placement, {"policy": "node", "node": node, "share": 1.0})
            added = {name: props(argv)[name] for name in PLACED}
            # The affinity is the node's whole CPU list, and the policy is never `bind`, which can kill a VM.
            self.assertEqual(added, {"CPUAffinity": CPUS[node], "NUMAPolicy": "preferred", "NUMAMask": str(node)})
            self.assertEqual([a for a in argv if not a.startswith(tuple("--property=" + p for p in PLACED))],
                             self.todays_command(vm))

    async def test_the_switch_is_read_at_each_launch(self):
        policies = []
        for text in ("0", "1", "0", "1"):
            self.share(text)
            vm, argv = await self.launch()
            policies.append(vm.placement["policy"])
            self.assertEqual("NUMAPolicy" in props(argv), text == "1")
        (self.cfg.root / fcd.PLACEMENT_SHARE_FILE).unlink()
        policies.append((await self.launch())[0].placement["policy"])
        self.assertEqual(policies, ["none", "node", "none", "node", "none"])

    async def test_a_host_with_one_node_or_nodes_it_cannot_read_launches_as_today(self):
        self.share("1")
        (self.host.nodes / "node1" / "meminfo").unlink()
        await self.assert_as_today(1.0)
        self.node(1, cpus="0-47;reboot")
        await self.assert_as_today(1.0)
        self.node(1, cpus="")  # a node of memory only
        await self.assert_as_today(1.0)
        self.host.nodes = self.root / "absent"
        await self.assert_as_today(1.0)

    async def test_the_draw_is_random_and_does_not_look_at_the_vm(self):
        self.share("0.5")
        drawn = collections.defaultdict(list)
        for i in range(400):
            klass = ("small", "large")[i % 2]
            vm = self.vm(klass, snapshot=base.a_snapshot(klass) if i % 4 < 2 else None)
            self.host._place(vm)
            drawn[klass, vm.snapshot is None].append(vm.placement["policy"] == "node")
            self.host.placed.clear()
        for kind, picks in drawn.items():
            self.assertTrue(35 <= sum(picks) <= 65, (kind, sum(picks)))  # of 100: within 3 standard deviations
        flat = [pick for picks in zip(*drawn.values()) for pick in picks]
        again = random.Random(7)
        self.assertEqual(collections.Counter(flat), collections.Counter(again.random() < 0.5 for _ in range(400)))


class NodeChoiceTest(PlacementCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.share("1")

    async def test_many_launches_spread_over_both_nodes_by_vcpus(self):
        for klass in ("large", "small", "small", "medium", "small", "small", "large", "small") * 4:
            await self.launch(klass)
        vcpus = self.vcpus()
        self.assertEqual(sum(vcpus.values()), 4 * 30)
        self.assertLessEqual(abs(vcpus[0] - vcpus[1]), 8 + 3)  # nearly equal, then one large VM

    async def test_between_nearly_equal_nodes_the_one_with_more_room_is_taken(self):
        self.node(0, free_gib=250)
        self.node(1, free_gib=100)
        nodes = [(await self.launch())[0].placement["node"] for _ in range(12)]
        self.assertEqual(nodes[:3], [0, 0, 1])  # two small VMs ahead is no longer nearly equal
        self.assertLessEqual(abs(nodes.count(0) - nodes.count(1)), 2)
        self.node(0, free_gib=100)
        self.node(1, free_gib=250)
        self.host.placed.clear()
        self.assertEqual((await self.launch())[0].placement["node"], 1)

    async def test_a_node_full_of_file_cache_is_avoided_only_up_to_the_gap(self):
        # The cache keeps node 0 short of free memory for good; every VM on node 1 would crowd its CPUs.
        self.node(0, free_gib=5, cache_gib=200)
        self.node(1, free_gib=250)
        gaps = []
        for klass in ("small", "small", "medium", "large", "small", "large", "medium", "small") * 6:
            await self.launch(klass)
            vcpus = self.vcpus()
            gaps.append(vcpus.get(1, 0) - vcpus.get(0, 0))
            self.assertLessEqual(abs(gaps[-1]), 16)
        self.assertEqual(gaps[:4], [2, 4, 8, 16])  # avoided while it may be
        self.assertGreater(self.vcpus()[0], 60)  # of 192: then it gets its part

    async def test_a_node_needs_room_for_the_vm_and_some_to_spare(self):
        for free_gib, node in ((15, 1), (16, 0)):  # a small VM is 8 GiB, and 8 more stay free
            with self.subTest(free_gib=free_gib):
                self.host.placed.clear()
                self.node(1, free_gib=200)
                await self.launch()
                self.host.placed.clear()
                self.host.placed["other"] = fcd.Placed(1, 6, 0, 0.0)  # node 0 is next by vCPUs
                self.node(0, free_gib=free_gib)
                self.assertEqual((await self.launch())[0].placement["node"], node)

    async def test_with_both_nodes_short_launches_still_spread_over_both(self):
        self.node(0, free_gib=3)
        self.node(1, free_gib=5)
        for _ in range(8):
            await self.launch()
        self.assertEqual(self.vcpus(), {0: 8, 1: 8})

    async def test_a_launch_counts_the_memory_just_promised_to_others(self):
        self.node(0, free_gib=32)
        self.node(1, free_gib=30)
        first = [(await self.launch())[0].placement["node"] for _ in range(2)]
        self.assertEqual(first, [0, 1])  # 24 GiB are left of the 32: meminfo has not moved yet
        with patch.object(fcd.time, "monotonic", return_value=fcd.time.monotonic() + fcd.PLACEMENT_SETTLE_S + 1):
            self.assertEqual((await self.launch())[0].placement["node"], 0)  # by now meminfo itself says what they took

    async def test_concurrent_launches_do_not_all_pick_the_same_node(self):
        hold = asyncio.Event()

        async def slow(argv, **_):
            await hold.wait()
            return 0, "", ""

        self.host.run = slow
        vms = [self.vm() for _ in range(20)]
        starts = []
        for vm in vms:
            vm.dir.mkdir()
            starts.append(asyncio.ensure_future(self.host.start(vm)))
        await asyncio.sleep(0)  # every launch is at systemd-run, none has finished
        self.assertEqual(self.vcpus(), {0: 20, 1: 20})
        hold.set()
        await asyncio.gather(*starts)

    async def test_an_ended_vms_vcpus_stop_counting(self):
        vms = [(await self.launch("large"))[0] for _ in range(4)]
        self.assertEqual(self.vcpus(), {0: 16, 1: 16})
        for vm in vms:
            if vm.placement["node"] == 0:
                await self.host.destroy(vm)
                await self.host.destroy(vm)  # again, as the destroy loop may
        self.assertEqual(self.vcpus(), {1: 16})
        self.assertEqual([(await self.launch("large"))[0].placement["node"] for _ in range(2)], [0, 0])

    async def test_a_failed_launch_stops_counting_and_a_vmm_still_there_does_not(self):
        self.runner.answers["systemd-run"] = lambda argv: (_ for _ in ()).throw(fcd.CommandError("failed"))
        vm = self.vm()
        vm.dir.mkdir()
        with self.assertRaises(fcd.HostError):
            await self.host.start(vm)
        self.assertEqual(len(self.host.placed), 1)  # until it is proved gone
        with patch.object(self.host, "_wait_absent", side_effect=fcd.HostError("cgroup_present")):
            with self.assertRaises(fcd.HostError):
                await self.host.destroy(vm)
        self.assertEqual(len(self.host.placed), 1)
        with patch.object(self.host, "_main_pid_alive", return_value=True):
            vm.pid = 4242
            (self.root / "proc" / "4242").mkdir(parents=True)
            with self.assertRaisesRegex(fcd.HostError, "vmm_still_present"):
                await self.host.destroy(vm)
        self.assertEqual(len(self.host.placed), 1)
        await self.host.destroy(vm)
        self.assertEqual(self.host.placed, {})

    async def test_a_vm_keeps_its_placement_when_a_failed_restore_cold_boots(self):
        vm, _ = await self.launch(snapshot=base.a_snapshot())
        first = vm.placement
        await self.host.destroy(vm)
        self.share("0")
        self.node(vm.placement["node"], free_gib=0)
        vm.use_snapshot(None)
        vm.dir.mkdir()
        await self.host.start(vm)
        self.assertIs(vm.placement, first)
        self.assertEqual(props(self.runner.commands("systemd-run")[-1])["NUMAMask"], str(first["node"]))
        self.assertEqual(self.vcpus(), {first["node"]: 2})  # counted once

        self.share("0")  # and one that drew `none` stays there although the switch goes on
        vm, _ = await self.launch(snapshot=base.a_snapshot())
        await self.host.destroy(vm)
        self.share("1")
        vm.use_snapshot(None)
        vm.dir.mkdir()
        await self.host.start(vm)
        self.assertEqual(vm.placement["policy"], "none")

    async def test_a_restart_destroys_every_vm_so_the_new_daemon_counts_from_zero(self):
        # fcd adopts nothing: ExecStopPost and setup() both sweep. The same host object swept counts nothing either.
        await self.launch("large")
        with patch.object(self.host, "_sweep_taps", AsyncMock()), \
                patch.object(self.host, "_sweep_firewall", AsyncMock()):
            left = self.host.cgroup_root / self.cfg.slice / (fcd.UNIT_PREFIX + "a" * 32 + ".service")
            left.mkdir(parents=True)
            with patch.object(self.host, "_wait_absent", side_effect=fcd.HostError("cgroup_present")):
                with self.assertRaises(fcd.HostError):
                    await self.host.sweep()
            self.assertEqual(self.vcpus(), {0: 8})  # a VM that may still run still counts
            shutil.rmtree(left)
            await self.host.sweep()
        self.assertEqual(self.host.placed, {})
        fresh = fcd.SystemHost(self.cfg, self.runner, self.cgroups, self.root / "proc", self.host.nodes)
        self.assertEqual(fresh.placed, {})
        with patch.object(fresh, "_bin", side_effect=lambda name: "/usr/bin/" + name):
            fresh._place(self.vm())
        self.assertEqual(sum(p.vcpus for p in fresh.placed.values()), 2)


class StandbyTest(PlacementCase):
    async def test_a_vmm_started_ahead_of_time_is_placed_and_counted_until_it_is_dropped(self):
        self.copy_reflink()
        self.host.watch = lambda vm, callback: None
        snapshot = await self.verified()
        self.share("1")
        await self.host._make_standby(snapshot)
        (vm,) = self.host.standby["small"]
        self.assertEqual(vm.placement["policy"], "node")
        self.assertEqual(self.vcpus(), {vm.placement["node"]: 2})
        await self.host._drop(vm, "unusable")
        self.assertEqual(self.host.placed, {})


NUMA_MAPS = """\
55d0c8a00000 prefer:0 file=/usr/local/libexec/fc/firecracker mapped=300 active=0 N0=100 N1=200 kernelpagesize_kB=4
7f0000000000 prefer:0 file=/var/lib/fcd/snapshots/small/N7=9 anon=1000 dirty=1000 mapped=3000 N0=1000 N1=2000 kernelpagesize_kB=4
7f1000000000 prefer:0 anon=3 dirty=3 N0=3 kernelpagesize_kB=2048
7f2000000000 prefer:0
"""


class MemoryNodesTest(PlacementCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.running = self.vm()
        self.running.pid = 4242
        self.process = self.root / "proc" / "4242"
        self.process.mkdir(parents=True)
        self.cmdline(self.running.id)
        (self.process / "numa_maps").write_text(NUMA_MAPS)

    def cmdline(self, vm_id):
        (self.process / "cmdline").write_bytes(b"\0".join([self.cfg.firecracker.encode(), b"--id", vm_id.encode()]))

    async def test_the_pages_of_every_mapping_are_added_up_by_node(self):
        self.assertEqual(await self.host.memory_nodes(self.running),
                         {"0": (1100 * 4 + 3 * 2048) * 1024, "1": 2200 * 4 * 1024})

    async def test_what_cannot_be_read_is_none(self):
        self.cmdline("f" * 32)  # another process has the pid by now
        self.assertIsNone(await self.host.memory_nodes(self.running))
        self.cmdline(self.running.id)
        for text in ("", "garbage\n", "7f00 default N0=x kernelpagesize_kB=4\n"):
            (self.process / "numa_maps").write_text(text)
            self.assertIsNone(await self.host.memory_nodes(self.running))
        (self.process / "numa_maps").unlink()
        self.assertIsNone(await self.host.memory_nodes(self.running))

    async def test_the_read_may_hold_up_a_jobs_end_for_a_quarter_second(self):
        with patch.object(fcd, "numa_read", AsyncMock(return_value={"0": 1})) as off_loop:
            await self.host.memory_nodes(self.running)
        self.assertEqual(off_loop.await_args.kwargs, {"timeout": 0.25})

    async def test_a_read_that_cannot_start_does_not_stop_later_ones(self):
        with patch.object(fcd.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            self.assertIsNone(await self.host.memory_nodes(self.running))
        with patch.object(fcd, "numa_bytes", side_effect=RuntimeError("in the thread")):
            self.assertIsNone(await self.host.memory_nodes(self.running))
        self.assertIsNotNone(await self.host.memory_nodes(self.running))

    async def test_a_destroy_looks_at_the_process_only_once_its_cgroup_is_gone(self):
        # /proc/<pid>/cmdline waits for the same lock as numa_maps while the process lives.
        order, vm = [], self.vm()
        vm.dir.mkdir()
        vm.pid = self.running.pid
        with patch.object(self.host, "_wait_absent", AsyncMock(side_effect=lambda *a, **k: order.append("gone"))), \
                patch.object(self.host, "_main_pid_alive", side_effect=lambda vm: order.append("looked")):
            await self.host.destroy(vm)
        self.assertEqual(order[:2], ["gone", "looked"])

    async def test_reads_stuck_in_the_kernel_hold_up_no_destroy_and_no_other_work(self):
        self.runner.answers["systemctl"] = (0, "", "")
        (self.process / "numa_maps").unlink()
        os.mkfifo(self.process / "numa_maps")  # opening it blocks the thread, as the kernel's lock does
        stuck = lambda: [t for t in threading.enumerate() if t.name == "fcd-capture"]  # noqa: E731
        before = len(stuck())
        with patch.object(fcd, "MEMORY_NODES_TIMEOUT_S", 0.01):
            for _ in range(3):
                vms = [self.vm() for _ in range(3)]  # jobs that end at the same moment, three times in a row
                for vm in vms:
                    vm.dir.mkdir()
                    vm.pid = self.running.pid
                self.assertEqual(await asyncio.gather(*map(self.host.memory_nodes, vms)), [None] * 3)
                await asyncio.gather(*map(self.host.destroy, vms))
                self.assertFalse(any(vm.dir.exists() for vm in vms))
            self.assertEqual(len(stuck()) - before, 1)  # one thread waits, however many jobs end
            self.assertEqual(await fcd.numa_read(lambda: "read", timeout=5), "read")
            self.assertEqual(await asyncio.get_running_loop().run_in_executor(None, lambda: "ran"), "ran")
        with open(self.process / "numa_maps", "w") as release:
            release.write(NUMA_MAPS)
        self.assertTrue(await asyncio.to_thread(self.host.memory_reading.acquire, timeout=5))
        self.host.memory_reading.release()
        (self.process / "numa_maps").unlink()
        (self.process / "numa_maps").write_text(NUMA_MAPS)
        self.assertIsNotNone(await self.host.memory_nodes(self.running))  # and reads go on once it is done


class JobEndTest(base.DaemonCase):
    cfg_overrides = {"status_interval": 0.0}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fcd.peer_allowed = lambda sock: True
        self.reads, self.answer = [], {"0": 5, "1": 7}

        async def memory_nodes(vm):
            self.reads.append(vm.id)
            if isinstance(self.answer, asyncio.Event):
                await self.answer.wait()
                return None
            return self.answer

        self.host.memory_nodes = memory_nodes

    async def assigned(self, share=0.5):
        client = await self.client()
        vm = (await self.create(client))["vm"]
        self.fcd.vms[vm].placement = {"policy": "none", "node": None, "share": share}
        self.assertIsNone((await client.call(op="memory_nodes", vm=vm))["memory_by_node"])  # no job yet: not read
        await client.call(op="assign", vm=vm, jit_config="x")
        return client, vm

    async def test_a_runner_that_exits_has_its_vms_memory_read_once_and_kept(self):
        client, vm = await self.assigned()
        await self.host.statuses.put({"state": "terminal", "exit_code": 0})
        await self.settled(vm)
        self.assertEqual(self.fcd.recent[-1]["memory_by_node"], self.answer)
        self.assertEqual((await client.call(op="memory_nodes", vm=vm))["memory_by_node"], self.answer)
        self.assertEqual(self.reads, [vm])

    async def test_the_scheduler_asking_first_and_twice_is_one_read(self):
        client, vm = await self.assigned()
        for _ in range(2):
            self.assertEqual((await client.call(op="memory_nodes", vm=vm))["memory_by_node"], self.answer)
        await client.call(op="destroy", vm=vm)
        self.assertEqual((self.reads, self.fcd.recent[-1]["memory_by_node"]), ([vm], self.answer))

    async def test_a_destroy_does_not_wait_for_a_read_under_way(self):
        self.answer = asyncio.Event()
        client, vm = await self.assigned()
        await self.host.statuses.put({"state": "terminal", "exit_code": 0})
        while not self.reads:
            await asyncio.sleep(0)
        self.assertTrue((await client.call(op="destroy", vm=vm))["gone"])
        self.assertIsNone(self.fcd.recent[-1]["memory_by_node"])
        self.answer.set()

    async def test_a_caller_waiting_for_the_same_read_is_answered_when_the_vm_goes(self):
        self.answer = asyncio.Event()
        client, vm = await self.assigned()
        await self.host.statuses.put({"state": "terminal", "exit_code": 0})
        while not self.reads:
            await asyncio.sleep(0)
        asked = asyncio.create_task((await self.client()).call(op="memory_nodes", vm=vm))
        await self.create(client)  # a round trip: the question is in too
        await client.call(op="destroy", vm=vm)
        self.answer.set()
        self.assertIsNone((await asked)["memory_by_node"])
        self.assertEqual(self.reads, [vm])

    async def test_a_vm_launched_with_the_switch_at_0_is_not_read(self):
        client, vm = await self.assigned(share=0.0)
        self.assertIsNone((await client.call(op="memory_nodes", vm=vm))["memory_by_node"])
        await self.host.statuses.put({"state": "terminal", "exit_code": 0})
        await self.settled(vm)
        self.assertEqual(self.reads, [])

    async def test_an_unknown_vm_has_none(self):
        client = await self.client()
        self.assertIsNone((await client.call(op="memory_nodes", vm="f" * 32))["memory_by_node"])


if __name__ == "__main__":
    unittest.main()
