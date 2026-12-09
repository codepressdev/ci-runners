"""io_probe against a fake /proc, /sys and cgroup tree: no root, devices or sleeping."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import io_probe  # noqa: E402

ROOT = "/var/lib/fcd"


def disk_line(name, wr_sec, wr_ios=10, wr_ticks=40, fl_ios=0, fl_ticks=0, rd_sec=0):
    # major minor name rd_ios rd_merges rd_sec rd_ticks wr_ios wr_merges wr_sec wr_ticks
    # inflight io_ticks q_ticks dc_ios dc_merges dc_sec dc_ticks fl_ios fl_ticks
    nums = [
        5,
        0,
        rd_sec,
        5,
        wr_ios,
        0,
        wr_sec,
        wr_ticks,
        0,
        100,
        100,
        0,
        0,
        0,
        0,
        fl_ios,
        fl_ticks,
    ]
    return f"   7 3 {name} " + " ".join(str(n) for n in nums)


class Tree:
    """A fake host: loop3 (xfs at ROOT) backed by an image on nvme0n1p2."""

    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.proc, self.sys, self.cg = (self.tmp / n for n in ("proc", "sys", "cg"))
        image = self.tmp / "fcd.img"
        image.write_bytes(b"")
        self.write(
            self.proc / "self" / "mountinfo",
            f"36 25 7:3 / {ROOT} rw,noatime - xfs /dev/loop3 rw\n",
        )
        self.write(self.sys / "block" / "loop3" / "loop" / "backing_file", f"{image}\n")
        self.write(self.sys / "block" / "loop3" / "dev", "7:3\n")
        self.write(self.sys / "block" / "nvme0n1" / "dev", "259:0\n")
        part = self.sys / "devices" / "pci0" / "nvme0n1" / "nvme0n1p2"
        part.mkdir(parents=True)
        (self.sys / "dev" / "block").mkdir(parents=True)
        (self.sys / "dev" / "block" / "259:2").symlink_to(part)
        self.write(
            self.sys / "fs" / "ext4" / "nvme0n1p2" / "session_write_kbytes", "1000\n"
        )
        self.fs = io_probe.Fs(
            proc=self.proc,
            sys=self.sys,
            cgroup=self.cg,
            root=ROOT,
            backing_dev=lambda path: os.makedev(259, 2),
        )
        self.state(loop_sec=0, disk_sec=0, tx=100, vmm_wchar=0, full=0.0, cpu=0.0)

    @staticmethod
    def write(path, text):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)

    def state(
        self,
        loop_sec,
        disk_sec,
        tx,
        vmm_wchar,
        full,
        cpu,
        dirty_kb=1000,
        slice_loop=0,
        slice_disk=0,
        loop_flushes=0,
    ):
        self.write(
            self.proc / "diskstats",
            disk_line(
                "loop3", loop_sec, fl_ios=loop_flushes, fl_ticks=loop_flushes * 100
            )
            + "\n"
            + disk_line("nvme0n1", disk_sec)
            + "\n"
            + disk_line("sda", 999)
            + "\n",
        )
        self.write(
            self.proc / "fs" / "xfs" / "stat", "rw 10 5\nxpc 1 2 3\nlog 7 8 9 10 11\n"
        )
        self.write(
            self.proc / "fs" / "jbd2" / "nvme0n1p2-8" / "info",
            f"{tx} transactions (200 requested), each up to 65536 blocks\naverage: \n"
            "  1ms waiting\n  34000us average transaction commit time\n",
        )
        self.write(
            self.proc / "meminfo",
            f"MemAvailable: 5000 kB\nDirty: {dirty_kb} kB\nWriteback: 20 kB\n",
        )
        self.write(
            self.proc / "vmstat", "nr_dirty_threshold 262144\nnr_written 1\nother 5\n"
        )
        self.write(
            self.proc / "pressure" / "io",
            f"some avg10={full} avg60=0 avg300=0 total=5\nfull avg10={full} avg60=0 avg300=0 total=4\n",
        )
        self.write(
            self.proc / "pressure" / "cpu",
            f"some avg10={cpu} avg60=0 avg300=0 total=3\n",
        )
        self.write(self.proc / "loadavg", "12.50 9.00 8.00 1/100 5\n")
        self.write(self.proc / "stat", "cpu 1 2 3\nprocs_blocked 3\n")
        self.write(
            self.cg / io_probe.NAMES.slice / "io.stat",
            f"7:3 rbytes=1 wbytes={slice_loop} rios=1 wios=1\n259:0 rbytes=1 wbytes={slice_disk} rios=1 wios=1\n",
        )
        self.write(self.proc / "4242" / "comm", "firecracker\n")
        self.write(
            self.proc / "4242" / "io", f"rchar: 7\nwchar: {vmm_wchar}\nwrite_bytes: 1\n"
        )
        self.write(self.proc / "9" / "comm", "bash\n")
        self.write(
            self.proc / "9" / "io", "rchar: 1\nwchar: 99999999999\nwrite_bytes: 1\n"
        )
        # task stat lines: comm may hold spaces and parentheses
        self.write(
            self.proc / "4242" / "task" / "4242" / "stat", "4242 (fc_vcpu 0) D 1 1\n"
        )
        self.write(
            self.proc / "4242" / "task" / "4243" / "stat",
            "4243 (xfs-conv/loop3) R 1 1\n",
        )
        self.write(
            self.proc / "77" / "task" / "77" / "stat", "77 (we (ird) name) D 1 1\n"
        )
        self.write(
            self.proc / "4242" / "task" / "4242" / "stack",
            "[<0>] balloon_dirty_pages+0x1\n",
        )


class StorageTests(unittest.TestCase):
    def test_follows_the_mount_to_its_loop_partition_and_disk(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            dev = io_probe.storage(Tree(tmp).fs)
            self.assertEqual(
                dev,
                {
                    "loop": "loop3",
                    "part": "nvme0n1p2",
                    "disk": "nvme0n1",
                    "majmin": {"loop3": "7:3", "nvme0n1": "259:0"},
                },
            )

    def test_an_unmounted_volume_is_reported_as_unknown(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            tree.write(
                tree.proc / "self" / "mountinfo",
                "36 25 8:1 / /other rw - ext4 /dev/sda1 rw\n",
            )
            self.assertEqual(io_probe.storage(tree.fs)["loop"], None)
            self.assertEqual(io_probe.sample(tree.fs)["disk"], {})


class SampleTests(unittest.TestCase):
    def test_a_sample_reads_every_layer(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            s = io_probe.sample(Tree(tmp).fs)
            self.assertEqual(sorted(s["disk"]), ["loop3", "nvme0n1"])  # not sda
            self.assertEqual((s["jbd2_tx"], s["jbd2_commit_us"]), (100, 34000))
            self.assertEqual(
                s["mem"], {"MemAvailable": 5000, "Dirty": 1000, "Writeback": 20}
            )
            self.assertEqual(s["vm"], {"nr_dirty_threshold": 262144, "nr_written": 1})
            self.assertEqual(list(s["vmm"]), ["4242"])  # only Firecracker processes
            self.assertEqual((s["blocked"], s["ext4_kb"]), (3, 1000))
            self.assertEqual(s["D"], {"fc_vcpu 0": 1, "we (ird) name": 1})  # R is not D

    def test_rates_turn_counter_deltas_into_per_second_figures(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            a = io_probe.sample(tree.fs, threads=False)
            tree.state(
                loop_sec=2_000_000,
                disk_sec=4_000_000,
                tx=140,
                vmm_wchar=5_000_000_000,
                full=31.5,
                cpu=2.0,
                slice_loop=1_000_000_000,
                slice_disk=2_000_000_000,
                loop_flushes=2,
                dirty_kb=3_145_728,
            )
            b = io_probe.sample(tree.fs, threads=False)
            a["t"], b["t"] = 100.0, 110.0
            r = io_probe.rates(a, b)
            self.assertAlmostEqual(r["loop"]["w_MBs"], 2_000_000 * 512 / 1e6 / 10)
            self.assertAlmostEqual(r["disk"]["w_MBs"], 4_000_000 * 512 / 1e6 / 10)
            self.assertAlmostEqual(r["vmm_write_MBs"], 500.0)
            self.assertAlmostEqual(r["slice_loop_MBs"], 100.0)
            self.assertAlmostEqual(r["slice_disk_MBs"], 200.0)
            self.assertAlmostEqual(r["jbd2_tx_s"], 4.0)
            self.assertAlmostEqual(r["loop"]["flush_s"], 0.2)
            self.assertAlmostEqual(r["loop"]["flush_ms"], 100.0)
            self.assertAlmostEqual(r["dirty_GB"], 3.145728)
            self.assertAlmostEqual(r["dirty_limit_GB"], 262144 * 4096 / 1e9)
            self.assertEqual((r["io_full10"], r["cpu_some10"]), (31.5, 2.0))
            self.assertEqual(r["vmm_active"], 1)

    def test_report_shapes_render_without_a_device_missing(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            a = io_probe.sample(tree.fs)
            tree.state(
                loop_sec=100_000,
                disk_sec=200_000,
                tx=101,
                vmm_wchar=10_000_000,
                full=0.0,
                cpu=0.0,
            )
            b = io_probe.sample(tree.fs)
            a["t"], b["t"] = 0.0, 5.0
            line = io_probe.series_line(a, b, a["t"])
            self.assertIn("5 |", line)
            text = io_probe.summary([a, b])
            self.assertIn("guest -> XFS", text)
            self.assertIn("D-state thread-samples", text)
            self.assertIn("loop -> disk", text)


class DirtiedWrittenTests(unittest.TestCase):
    def test_the_share_of_dirtied_pages_that_get_written_is_reported(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            tree.write(tree.proc / "vmstat", "nr_dirtied 1000\nnr_written 1000\n")
            a = io_probe.sample(tree.fs, threads=False)
            tree.write(tree.proc / "vmstat", "nr_dirtied 251000\nnr_written 151000\n")
            b = io_probe.sample(tree.fs, threads=False)
            a["t"], b["t"] = 0.0, 10.0
            r = io_probe.rates(a, b)
            self.assertAlmostEqual(r["dirtied_MBs"], 250000 * 4096 / 1e6 / 10)
            self.assertAlmostEqual(r["written_MBs"], 150000 * 4096 / 1e6 / 10)
            self.assertIn("60% of dirtied", io_probe.summary([a, b]))

    def test_samples_without_the_counters_still_summarise(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            a = io_probe.sample(tree.fs, threads=False)
            b = io_probe.sample(tree.fs, threads=False)
            a["t"], b["t"] = 0.0, 10.0
            self.assertNotIn("dirtied", io_probe.summary([a, b]))


class WatchTests(unittest.TestCase):
    def run_watch(self, tree, directory, ticks, **kw):
        clock = {"now": 1000.0}

        def sleep(seconds):
            clock["now"] += seconds

        return io_probe.watch(
            tree.fs,
            directory,
            interval=2.0,
            trigger=10.0,
            cooldown=60.0,
            keep=2,
            clock=lambda: clock["now"],
            sleep=sleep,
            ticks=ticks,
            **kw,
        )

    def test_a_stall_writes_a_capture_with_stacks_and_a_quiet_host_writes_none(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            out = Path(tmp) / "caps"
            self.assertEqual(self.run_watch(tree, out, ticks=3), [])  # full avg10 is 0
            tree.state(loop_sec=0, disk_sec=0, tx=100, vmm_wchar=0, full=42.0, cpu=0.0)
            written = self.run_watch(tree, out, ticks=1, snapshots=3, gap=0.1)
            self.assertEqual(len(written), 1)
            body = json.loads(Path(written[0]).read_text())
            self.assertEqual(
                body["trigger"], {"io_full_avg10": 42.0, "threshold": 10.0}
            )
            self.assertEqual(len(body["stacks"]), 3)
            self.assertIn("balloon_dirty_pages", body["stacks"][0]["4242 fc_vcpu 0"])
            self.assertEqual(oct(os.stat(written[0]).st_mode & 0o777), "0o600")

    def test_captures_are_rate_limited_and_pruned(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            tree.state(loop_sec=0, disk_sec=0, tx=100, vmm_wchar=0, full=42.0, cpu=0.0)
            out = Path(tmp) / "caps"
            # 10 ticks of 2 s: the 60 s cooldown allows one capture inside that window
            self.assertEqual(len(self.run_watch(tree, out, ticks=10, snapshots=1)), 1)
            for name in ("stall-1.json", "stall-2.json", "stall-3.json"):
                (out / name).write_text("{}")
            self.run_watch(tree, out, ticks=1, snapshots=1)  # writes stall-1000 again
            kept = sorted(p.name for p in out.glob("stall-*.json"))
            self.assertEqual(
                kept, ["stall-1000.json", "stall-3.json"]
            )  # keep=2, newest by number


GIB = 2**30


def add_vm(tree, vid, cur, mx, file, dirty, procs="123\n"):
    """A VM cgroup under the CI slice, as the kernel exposes it."""
    d = tree.cg / io_probe.NAMES.slice / f"fcd-vm-{vid}00000000000000000000000.service"
    tree.write(d / "cgroup.procs", procs)
    tree.write(d / "memory.current", f"{cur}\n")
    tree.write(d / "memory.max", f"{mx}\n")
    tree.write(d / "memory.high", "max\n")
    tree.write(d / "memory.stat", f"anon {cur - file}\nfile {file}\nfile_dirty {dirty}\nfile_writeback 0\npgscan 0\n")


def host_memory(tree):
    """The 02:3x numbers of the production host: ~235 GiB dirtyable, 32/64 GiB dirty bytes."""
    tree.write(
        tree.proc / "meminfo",
        "MemFree: 54313788 kB\nActive(file): 27164184 kB\nInactive(file): 165242704 kB\n"
        "Dirty: 1000 kB\nWriteback: 0 kB\nMemAvailable: 250660440 kB\n",
    )
    for key, value in (("dirty_bytes", 68719476736), ("dirty_background_bytes", 34359738368),
                       ("dirty_ratio", 0), ("dirty_background_ratio", 0)):
        tree.write(tree.proc / "sys" / "vm" / key, f"{value}\n")
    tree.write(tree.cg / io_probe.NAMES.slice / "memory.current", f"{34 * GIB}\n")
    tree.write(tree.cg / io_probe.NAMES.slice / "memory.high", f"{240 * GIB}\n")
    tree.write(tree.cg / io_probe.NAMES.slice / "memory.max", f"{280 * GIB}\n")


class MemcgTests(unittest.TestCase):
    def test_a_bytes_setting_becomes_a_ratio_of_each_cgroups_own_memory(self):
        # 32/64 GiB of vm.dirty_*_bytes over 61.7 M dirtyable pages: 13.6% and 27.2% (558/4096 and 1115/4096)
        self.assertEqual(
            io_probe.dirty_ratios({"dirty_background_bytes": 32 * GIB, "dirty_bytes": 64 * GIB}, 61_680_169),
            (558, 1115),
        )
        # ratio mode is just the percentage
        self.assertEqual(io_probe.dirty_ratios({"dirty_background_ratio": 10, "dirty_ratio": 20}, 1), (409, 819))

    def test_the_limit_matches_the_flush_seen_in_production(self):
        # VM 9a1e678c, small class, at the moment its 1.16 GB dirty set was written out in one go
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            host_memory(tree)
            add_vm(tree, "9a1e678c", cur=int(3.71 * GIB), mx=10 * GIB, file=1_410_000_000, dirty=1_159_000_000)
            view = io_probe.memcg_view(io_probe.sample(tree.fs, threads=False))
            self.assertEqual(len(view), 1)
            v = view[0]
            self.assertTrue(1.05e9 < v["bg"] < 1.18e9, v["bg"])  # kernel started writeback at ~1.11 GB
            self.assertGreater(v["dirty"] / v["bg"], 1.0)
            self.assertAlmostEqual(v["headroom"], 10 * GIB - int(3.71 * GIB), delta=GIB // 100)

    def test_lifting_memory_max_raises_the_limit_to_the_slice_headroom(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            host_memory(tree)
            add_vm(tree, "aaaaaaaa", cur=8 * GIB, mx=10 * GIB, file=GIB, dirty=0)
            s = io_probe.sample(tree.fs, threads=False)
            now = io_probe.memcg_view(s)[0]
            lifted = io_probe.memcg_view(s, assume_max="infinity")[0]
            self.assertLess(now["bg"], GIB)  # 2 GiB of headroom: a few hundred MB
            self.assertGreater(lifted["bg"], 20 * now["bg"])
            self.assertIn("bg if lifted", io_probe.memcg_table(s))

    def test_no_vm_cgroups_is_reported_not_crashed(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            self.assertEqual(io_probe.memcg_table(io_probe.sample(tree.fs, threads=False)), "no fcd VM cgroups found")

    def test_an_idle_cgroup_is_skipped(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            add_vm(tree, "bbbbbbbb", cur=0, mx=10 * GIB, file=0, dirty=0, procs="")
            self.assertEqual(io_probe.sample(tree.fs, threads=False)["vmcg"], {})


class FlushTests(unittest.TestCase):
    def rows(self, before, after):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            tree = Tree(tmp)
            host_memory(tree)
            for vid, cur, mx, file, dirty in before:
                add_vm(tree, vid, cur, mx, file, dirty)
            a = io_probe.sample(tree.fs, threads=False)
            for vid, cur, mx, file, dirty in after:
                add_vm(tree, vid, cur, mx, file, dirty)
            for vid, *_ in before:
                if vid not in [x[0] for x in after]:
                    for f in (tree.cg / io_probe.NAMES.slice).glob(f"fcd-vm-{vid}*"):
                        for g in f.iterdir():
                            g.unlink()
                        f.rmdir()
            b = io_probe.sample(tree.fs, threads=False)
        a["t"], b["t"] = 100.0, 103.0
        return [a, b]

    def test_flushes_are_split_by_whether_they_hit_the_per_cgroup_limit(self):
        rows = self.rows(
            before=[
                ("11111111", 4 * GIB, 10 * GIB, 1_400_000_000, 1_150_000_000),  # at its ~1.1 GB limit
                ("22222222", 7 * GIB, 10 * GIB, 2_900_000_000, 80_000_000),  # 80 MB, far below it
                ("33333333", 2 * GIB, 10 * GIB, 500_000_000, 500_000_000),  # destroyed with 500 MB dirty
                ("44444444", 2 * GIB, 10 * GIB, 100_000_000, 5_000_000),  # too small to count
            ],
            after=[
                ("11111111", 4 * GIB, 10 * GIB, 1_400_000_000, 10_000_000),
                ("22222222", 7 * GIB, 10 * GIB, 2_900_000_000, 2_000_000),
                ("44444444", 2 * GIB, 10 * GIB, 100_000_000, 0),
            ],
        )
        events, discarded = io_probe.flush_events(rows)
        self.assertEqual(sorted(e["vm"] for e in events), ["11111111", "22222222"])
        self.assertEqual(discarded, 500_000_000)
        by = {e["vm"]: e for e in events}
        self.assertGreater(by["11111111"]["ratio"], 0.75)
        self.assertLess(by["22222222"]["ratio"], 0.2)
        text = io_probe.flush_report(rows)
        self.assertIn("2 flushes", text)
        self.assertIn("500 MB of dirty data discarded", text)
        self.assertIn("below it", text)

    def test_runs_without_vm_data_are_left_alone(self):
        self.assertEqual(io_probe.flush_events([{"t": 0.0}, {"t": 1.0}]), ([], 0))
        self.assertIn("no VM flushed", io_probe.flush_report([{"t": 0.0}, {"t": 1.0}]))


TRACE = """\
    kworker/u385:5-4001  [017] .....  1000.000001: writeback_start: bdi 7:3: sb_dev 0:0 nr_pages=9223372036854775807 sync_mode=0 kupdate=0 range_cyclic=1 background=1 reason=background cgroup_ino=111
    kworker/u385:5-4001  [017] .....  1000.050000: writeback_pages_written: 20000
    kworker/u385:5-4001  [017] .....  1000.060000: writeback_start: bdi 7:3: sb_dev 0:0 nr_pages=9223372036854775807 sync_mode=0 kupdate=1 range_cyclic=1 background=0 reason=periodic cgroup_ino=222
    kworker/u385:5-4001  [017] .....  1000.070000: writeback_pages_written: 5000
    kworker/u385:6-4002  [003] .....  1001.000000: writeback_start: bdi 7:3: sb_dev 0:0 nr_pages=9223372036854775807 sync_mode=0 kupdate=0 range_cyclic=1 background=1 reason=background cgroup_ino=111
    kworker/u385:6-4002  [003] .....  1001.100000: writeback_pages_written: 10000
    firecracker-1632609  [004] .....  1001.200000: writeback_wake_background: bdi 7:3
    firecracker-1632609  [004] .....  1001.300000: flush_foreign: bdi 7:3: cgroup_ino=111 frn_bdi_id=1 frn_memcg_id=2
    bash-77  [001] .....  1002.000000: writeback_queue: bdi 8:0: sb_dev 0:0 nr_pages=5 sync_mode=0 kupdate=0 range_cyclic=0 background=0 reason=sync cgroup_ino=1
    not a trace line
"""


class TraceTests(unittest.TestCase):
    def test_the_kernels_line_format_is_parsed(self):
        e = io_probe.parse_trace_line(TRACE.splitlines()[0])
        self.assertEqual((e["ev"], e["reason"], e["background"], e["cgroup_ino"], e["bdi"]), ("writeback_start", "background", "1", "111", "7:3"))
        self.assertIsNone(io_probe.parse_trace_line("not a trace line"))

    def test_pages_are_attributed_to_the_run_that_wrote_them(self):
        t = io_probe.tally_trace(TRACE.splitlines())
        self.assertEqual(t["pages"][("background", "bg", "111")], 30000)
        self.assertEqual(t["pages"][("periodic", "kupdate", "222")], 5000)
        self.assertEqual(t["runs"][("background", "bg", "111")], 2)
        self.assertEqual((t["wake"]["7:3"], t["queue"]["sync"], t["foreign"]), (1, 1, 1))
        text = io_probe.trace_summary(t, {111: f"/{io_probe.NAMES.slice}/fcd-vm-aaa.service"}, 90)
        self.assertIn("background", text)
        self.assertIn("wrote 143 MB", text)  # 35000 pages x 4 KiB
        self.assertIn("fcd-vm-aaa", text)

    def test_trace_enables_reads_and_puts_tracefs_back(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            base = Path(tmp)
            for ev in io_probe.TRACE_EVENTS:
                (base / "events" / "writeback" / ev).mkdir(parents=True)
                (base / "events" / "writeback" / ev / "enable").write_text("0\n")
            (base / "tracing_on").write_text("0\n")
            (base / "trace_pipe").write_text(TRACE)
            lines = io_probe.trace(base, seconds=5.0)
            self.assertEqual(len([x for x in lines if "writeback_start" in x]), 3)
            for ev in io_probe.TRACE_EVENTS:
                self.assertEqual((base / "events" / "writeback" / ev / "enable").read_text(), "0\n")
            self.assertEqual((base / "tracing_on").read_text(), "0\n")

    def test_no_tracefs_is_an_error_not_a_hang(self):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            with self.assertRaises(SystemExit):
                io_probe.trace(tmp, seconds=1.0)


class WbtestTests(unittest.TestCase):
    def run_test(self, flush_after_polls):
        with tempfile.TemporaryDirectory(prefix="io-probe-") as tmp:
            stat = Path(tmp) / "memory.stat"
            stat.write_text(f"file_dirty {2 << 20}\n")  # 2 MiB dirty after a 2 MiB write
            polls = {"n": 0}

            def sleep(_):
                polls["n"] += 1
                if flush_after_polls is not None and polls["n"] >= flush_after_polls:
                    stat.write_text("file_dirty 0\n")

            now = {"t": 0.0}

            def clock():
                return now["t"] + polls["n"] * 0.5

            result = io_probe.wbtest(str(Path(tmp) / "scratch"), mb=2, watch_s=10.0, stat_path=str(stat), clock=clock, sleep=sleep)
            self.assertFalse((Path(tmp) / "scratch").exists())  # cleaned up
            return result

    def test_early_flush_and_retention_are_told_apart(self):
        early = self.run_test(flush_after_polls=4)
        self.assertAlmostEqual(early["flushed_after_s"], 2.0, delta=0.6)
        self.assertIn("FLUSHED EARLY", io_probe.wbtest_verdict(early, 2, 10.0, 600.0))
        kept = self.run_test(flush_after_polls=None)
        self.assertIsNone(kept["flushed_after_s"])
        self.assertIn("RETAINED", io_probe.wbtest_verdict(kept, 2, 10.0, 600.0))


if __name__ == "__main__":
    unittest.main()
