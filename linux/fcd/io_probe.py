#!/usr/bin/env python3
"""Read-only I/O probe for the CI server: which layer writes how much, and who is stalled.

fcd's disk stack is guest -> Firecracker (write) -> XFS page cache -> loop device ->
ext4 page cache -> NVMe. This reads the counters of every layer at once (nothing is
written to the volume, no root needed) so a stall, or a tuning change, can be put in
numbers instead of guessed at.

    python3 -I io_probe.py sample 120 --interval 3 > run.jsonl   # one JSON object per tick
    python3 -I io_probe.py report run.jsonl                      # per-interval table + totals
    python3 -I io_probe.py report run.jsonl --summary            # totals only
    sudo python3 -I io_probe.py watch --dir /var/tmp/fcd-io      # writes stall-<time>.json on a stall
    python3 -I io_probe.py memcg                                 # each VM cgroup's writeback limits now
    python3 -I io_probe.py report run.jsonl --flushes            # what made each VM's dirty data go out
    python3 -I io_probe.py wbtest                                # does a fresh cgroup keep 100 MB dirty?
    sudo python3 -I io_probe.py trace 90                         # names the kernel's reason for each flush

`watch` benefits from root: a capture includes the kernel stack of every task in D state
(/proc/<pid>/stack is root-only), which says whether the VMMs wait on dirty-page throttling,
an XFS log or buffer lock, the ext4 journal or the device. `trace` needs root too (tracefs is
root-only); it only reads the writeback tracepoints and puts tracefs back as it found it.
"""

import argparse
import collections
import glob
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _ci_names():
    """ci_names from beside this file (installed, where the installer also writes names.json) or from the package
    directory above it (the source tree). `python3 -I` puts neither on sys.path; no other place is ever tried."""
    import importlib.util

    here = Path(__file__).resolve().parent
    for candidate in (here / "ci_names.py", here.parent / "ci_names.py"):
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("ci_names", candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ImportError(f"ci_names.py is neither beside {here} nor in its parent directory")


ci_names = _ci_names()
# The host's names: names.json the installer wrote beside this file, else the defaults.
NAMES = ci_names.installed(Path(__file__).resolve().parent)

MB = 1e6
PAGE = 4096
DISK_KEYS = (
    "rd_ios rd_merges rd_sec rd_ticks wr_ios wr_merges wr_sec wr_ticks inflight "
    "io_ticks q_ticks dc_ios dc_merges dc_sec dc_ticks fl_ios fl_ticks"
).split()
VM_COMM = "firecracker"


class Fs:
    """The roots every reading goes through, so tests can point them at a fake tree."""

    def __init__(
        self,
        proc="/proc",
        sys="/sys",
        cgroup="/sys/fs/cgroup",
        root="/var/lib/fcd",
        slice_name=NAMES.slice,
        backing_dev=lambda path: os.stat(path).st_dev,
    ):
        self.proc, self.sys, self.cgroup = Path(proc), Path(sys), Path(cgroup)
        self.root, self.slice = str(root), slice_name
        self.backing_dev = backing_dev

    def read(self, path):
        try:
            return Path(path).read_text()
        except (OSError, UnicodeDecodeError):
            return ""


def storage(fs):
    """Names of the fcd volume's loop device and of the partition and disk under its
    backing file, from the mount table: {"loop", "part", "disk", "majmin"} (None when
    unknown). "majmin" maps a device name to the key cgroup io.stat uses for it."""
    out = {"loop": None, "part": None, "disk": None, "majmin": {}}
    for line in fs.read(fs.proc / "self" / "mountinfo").splitlines():
        fields = line.split()
        if len(fields) > 9 and fields[4] == fs.root and "-" in fields:
            source = fields[fields.index("-") + 2]
            if source.startswith("/dev/loop"):
                out["loop"] = source.rsplit("/", 1)[1]
    if out["loop"]:
        backing = fs.read(
            fs.sys / "block" / out["loop"] / "loop" / "backing_file"
        ).strip()
        try:
            dev = fs.backing_dev(backing)
        except OSError:
            dev = None
        if dev is not None:
            link = fs.sys / "dev" / "block" / f"{os.major(dev)}:{os.minor(dev)}"
            try:
                real = Path(os.path.realpath(link))
            except OSError:
                real = None
            if real is not None and real.name:
                out["part"] = real.name
                parent = real.parent.name
                out["disk"] = (
                    parent if (fs.sys / "block" / parent).exists() else real.name
                )
    for name in (out["loop"], out["disk"]):
        value = fs.read(fs.sys / "block" / name / "dev").strip() if name else ""
        if value:
            out["majmin"][name] = value
    return out


def numbers(text):
    return [int(x) for x in text.split() if x.lstrip("-").isdigit()]


def read_diskstats(fs, names):
    out = {}
    for line in fs.read(fs.proc / "diskstats").splitlines():
        f = line.split()
        if len(f) >= 14 and f[2] in names:
            out[f[2]] = dict(
                zip(DISK_KEYS, (int(x) for x in f[3 : 3 + len(DISK_KEYS)]))
            )
    return out


def read_xfs(fs):
    out = {}
    for line in fs.read(fs.proc / "fs" / "xfs" / "stat").splitlines():
        f = line.split()
        if f:
            out[f[0]] = numbers(" ".join(f[1:]))
    return out


def read_jbd2(fs, part):
    """(transactions, EWMA of recent commit times in us) of the ext4 journal on `part`."""
    for path in glob.glob(str(fs.proc / "fs" / "jbd2" / f"{part}-*" / "info")):
        text = fs.read(path)
        tx = re.search(r"(\d+) transactions", text)
        commit = re.search(r"(\d+)us average transaction commit time", text)
        return (int(tx[1]) if tx else None, int(commit[1]) if commit else None)
    return (None, None)


def read_keyed(text, wanted):
    out = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        key = key.strip()
        if key in wanted and rest.split():
            out[key] = int(rest.split()[0])
    return out


def read_vmstat(fs):
    wanted = {
        "nr_dirty_threshold",
        "nr_dirty_background_threshold",
        "nr_dirtied",
        "nr_written",
    }
    out = {}
    for line in fs.read(fs.proc / "vmstat").splitlines():
        key, _, value = line.partition(" ")
        if key in wanted and value.strip().isdigit():
            out[key] = int(value)
    return out


def read_pressure(fs, resource):
    out = {}
    for line in fs.read(fs.proc / "pressure" / resource).splitlines():
        f = line.split()
        if f:
            kv = dict(x.split("=", 1) for x in f[1:] if "=" in x)
            out[f[0]] = {
                "avg10": float(kv.get("avg10", 0)),
                "total": int(kv.get("total", 0)),
            }
    return out


def read_io_stat(fs):
    out = {}
    for line in fs.read(fs.cgroup / fs.slice / "io.stat").splitlines():
        f = line.split()
        if f:
            out[f[0]] = {
                k: int(v) for k, v in (x.split("=", 1) for x in f[1:] if "=" in x)
            }
    return out


def split_stat(text):
    """(comm, state) of a /proc/<pid>/stat line; comm may hold spaces and parentheses."""
    try:
        return text[text.index("(") + 1 : text.rindex(")")], text[text.rindex(")") + 2]
    except ValueError:
        return None, None


def d_state(fs):
    """Threads in uninterruptible sleep, by name. Walks every thread: the heavy part."""
    out = collections.Counter()
    for path in glob.glob(str(fs.proc / "[0-9]*" / "task" / "[0-9]*" / "stat")):
        comm, state = split_stat(fs.read(path))
        if state == "D":
            out[comm] += 1
    return dict(out)


def vmm_io(fs):
    """{pid: [write_bytes, wchar, rchar]} of every Firecracker process we may read."""
    out = {}
    for path in glob.glob(str(fs.proc / "[0-9]*")):
        if not fs.read(Path(path) / "comm").startswith(VM_COMM):
            continue
        kv = dict(
            x.split(": ", 1)
            for x in fs.read(Path(path) / "io").splitlines()
            if ": " in x
        )
        if "write_bytes" in kv:
            out[os.path.basename(path)] = [
                int(kv["write_bytes"]),
                int(kv.get("wchar", 0)),
                int(kv.get("rchar", 0)),
            ]
    return out


def dirty_config(fs):
    """The vm.dirty_* settings the kernel is using (bytes win over ratios when non-zero)."""
    out = {}
    for key in ("dirty_bytes", "dirty_background_bytes", "dirty_ratio", "dirty_background_ratio"):
        text = fs.read(fs.proc / "sys" / "vm" / key).strip()
        out[key] = int(text) if text.isdigit() else 0
    return out


def _limit(text):
    """A cgroup limit file as an int, or None for "max" / unreadable."""
    text = text.strip()
    return int(text) if text.isdigit() else None


def slice_memory(fs):
    base = fs.cgroup / fs.slice
    return {
        "current": _limit(fs.read(base / "memory.current")),
        "high": _limit(fs.read(base / "memory.high")),
        "max": _limit(fs.read(base / "memory.max")),
    }


def vm_cgroups(fs):
    """{vm id (8 chars): memory state} of every fcd VM cgroup that holds a process.

    This is what the kernel's per-cgroup dirty limits are computed from: the cgroup's file
    pages and how far its memory.current is from the lowest memory.max / memory.high in the
    chain above it."""
    out = {}
    for d in glob.glob(str(fs.cgroup / fs.slice / "fcd-vm-*.service")):
        base = Path(d)
        if not fs.read(base / "cgroup.procs").split():
            continue
        stat = {}
        for line in fs.read(base / "memory.stat").splitlines():
            key, _, value = line.partition(" ")
            if key in ("anon", "file", "file_dirty", "file_writeback", "pgscan"):
                stat[key] = int(value)
        out[base.name[7:15]] = {
            "cur": _limit(fs.read(base / "memory.current")) or 0,
            "max": _limit(fs.read(base / "memory.max")),
            "high": _limit(fs.read(base / "memory.high")),
            "anon": stat.get("anon", 0),
            "file": stat.get("file", 0),
            "dirty": stat.get("file_dirty", 0),
            "wb": stat.get("file_writeback", 0),
            "pgscan": stat.get("pgscan", 0),
        }
    return out


def dirty_ratios(cfg, global_avail_pages):
    """The (background, hard) ratios, in 1/PAGE parts, the kernel applies to a cgroup's own
    dirtyable memory. A bytes setting cannot be applied to a cgroup, so it becomes a ratio of
    the machine's dirtyable memory; that is why 32/64 GiB of vm.dirty_*_bytes on a 235 GiB
    host means 13.6% / 27.2% of each cgroup's (file pages + headroom), not 32/64 GiB."""

    def one(bytes_, pct):
        if bytes_:
            return min(-(-bytes_ // max(global_avail_pages, 1)), PAGE)
        return pct * PAGE // 100

    return (
        one(cfg.get("dirty_background_bytes", 0), cfg.get("dirty_background_ratio", 10)),
        one(cfg.get("dirty_bytes", 0), cfg.get("dirty_ratio", 20)),
    )


def memcg_view(s, assume_max=None):
    """Per-VM dirty limits the kernel derives for each VM cgroup from one sample.

    Follows mm/page-writeback.c: avail = file pages + min(headroom, clean pages elsewhere),
    limit = ratio x avail. `assume_max` (bytes, or "infinity") answers "what if memory.max
    were this". Approximate in the small: the kernel subtracts a reserve and reads batched
    counters, so expect a few percent."""
    mem = s.get("mem", {})
    gavail = (
        mem.get("MemFree", 0) + mem.get("Active(file)", 0) + mem.get("Inactive(file)", 0)
    ) * 1024 // PAGE
    bg_r, hard_r = dirty_ratios(s.get("dirty_cfg", {}), gavail)
    gdirty = mem.get("Dirty", 0) * 1024 // PAGE
    gclean = max(gavail - gdirty, 0)
    sl = s.get("slice_mem", {})
    sl_ceiling = min([x for x in (sl.get("max"), sl.get("high")) if x] or [None], default=None)
    out = []
    for vid, v in s.get("vmcg", {}).items():
        ceilings = [x for x in (v["max"], v["high"]) if x]
        if assume_max is not None:
            ceilings = [] if assume_max == "infinity" else [assume_max]
        heads = []
        if ceilings:
            heads.append(max(min(ceilings) - v["cur"], 0))
        if sl_ceiling and sl.get("current") is not None:
            heads.append(max(sl_ceiling - sl["current"], 0))
        file_pages, dirty_pages = v["file"] // PAGE, v["dirty"] // PAGE
        other_clean = max(gclean - max(file_pages - dirty_pages, 0), 0) * PAGE
        headroom = min(heads + [other_clean])
        avail_pages = file_pages + headroom // PAGE
        out.append(
            {
                "vm": vid,
                "max": v["max"],
                "cur": v["cur"],
                "file": v["file"],
                "dirty": v["dirty"],
                "headroom": headroom,
                "bg": bg_r * avail_pages,
                "hard": hard_r * avail_pages,
            }
        )
    return out


def median(values):
    values = sorted(values)
    return values[len(values) // 2] if values else 0


def memcg_table(s):
    """What each VM class may keep dirty before the kernel starts writing it, now and if
    memory.max were lifted."""
    view = memcg_view(s)
    lifted = {v["vm"]: v for v in memcg_view(s, assume_max="infinity")}
    if not view:
        return "no fcd VM cgroups found"
    gib = 2**30
    lines = [
        "per-VM-cgroup dirty limits (the kernel's, from memory.max headroom; vm.dirty_*_bytes "
        "only sets the ratio):",
        f"  {'memory.max':>10} {'VMs':>4} {'median cur':>11} {'headroom':>9} {'bg limit':>9} "
        f"{'hard limit':>10} {'bg if lifted':>13} {'VMs dirty>=50% bg':>18}",
    ]
    groups = {}
    for v in view:
        groups.setdefault(v["max"], []).append(v)
    for mx in sorted(groups, key=lambda x: (x is None, x or 0)):
        g = groups[mx]
        label = "max" if mx is None else f"{mx / gib:.0f} GiB"
        near = sum(1 for v in g if v["bg"] and v["dirty"] >= v["bg"] / 2)
        lines.append(
            f"  {label:>10} {len(g):4d} {median([v['cur'] for v in g]) / gib:9.1f} G "
            f"{median([v['headroom'] for v in g]) / gib:7.1f} G {median([v['bg'] for v in g]) / gib:7.2f} G "
            f"{median([v['hard'] for v in g]) / gib:8.2f} G "
            f"{median([lifted[v['vm']]['bg'] for v in g]) / gib:11.2f} G {near:18d}"
        )
    return "\n".join(lines)


def flush_events(rows, min_bytes=32e6):
    """Every moment a live VM's dirty set shrank by >= min_bytes between two samples, with
    that VM's predicted per-cgroup background limit at the earlier sample.

    memory.stat counts are batched per CPU (tens of MB of noise on this host), so smaller
    drops are ignored. A VM that vanished took its dirty data with it: that is discarded, not
    written, and is returned separately."""
    events, discarded = [], 0
    for a, b in zip(rows, rows[1:]):
        if "vmcg" not in a or "vmcg" not in b:
            continue
        view = {v["vm"]: v for v in memcg_view(a)}
        for vid, v in view.items():
            now = b["vmcg"].get(vid)
            if now is None:
                discarded += v["dirty"]
                continue
            drop = v["dirty"] - now["dirty"]
            if drop >= min_bytes:
                events.append(
                    {
                        "t": b["t"] - rows[0]["t"],
                        "vm": vid,
                        "dirty": v["dirty"],
                        "dropped": drop,
                        "bg": v["bg"],
                        "ratio": v["dirty"] / v["bg"] if v["bg"] else 0.0,
                    }
                )
    return events, discarded


def flush_report(rows, min_bytes=32e6, near=0.75):
    events, discarded = flush_events(rows, min_bytes)
    if not events:
        return f"no VM flushed >= {min_bytes / MB:.0f} MB in this run"
    total = sum(e["dropped"] for e in events)
    at = sum(e["dropped"] for e in events if e["ratio"] >= near)
    lines = [
        f"{len(events)} flushes of >= {min_bytes / MB:.0f} MB, {total / MB:.0f} MB in all "
        f"(+{discarded / MB:.0f} MB of dirty data discarded with VMs that were destroyed)",
        f"  at the per-cgroup background limit (dirty >= {near:.2f} x it): {at / MB:7.0f} MB  {100 * at / total:3.0f}%",
        f"  below it (another trigger made them go out):         {(total - at) / MB:7.0f} MB  {100 * (total - at) / total:3.0f}%",
        "  largest:  t(s) vm        dirty MB  written MB  bg limit MB  dirty/limit",
    ]
    for e in sorted(events, key=lambda e: -e["dropped"])[:8]:
        lines.append(
            f"            {e['t']:5.0f} {e['vm']}  {e['dirty'] / MB:8.0f}  {e['dropped'] / MB:10.0f}  "
            f"{e['bg'] / MB:11.0f}  {e['ratio']:10.2f}"
        )
    return "\n".join(lines)


def sample(fs, threads=True):
    """One reading of every layer."""
    dev = storage(fs)
    names = [n for n in (dev["loop"], dev["disk"]) if n]
    stat = fs.read(fs.proc / "stat")
    blocked = re.search(r"^procs_blocked (\d+)", stat, re.M)
    tx, commit_us = read_jbd2(fs, dev["part"]) if dev["part"] else (None, None)
    ext4_kb = fs.read(
        fs.sys / "fs" / "ext4" / (dev["part"] or "-") / "session_write_kbytes"
    )
    return {
        "t": time.time(),
        "dev": dev,
        "disk": read_diskstats(fs, names),
        "xfs": read_xfs(fs),
        "mem": read_keyed(
            fs.read(fs.proc / "meminfo"),
            {
                "Dirty",
                "Writeback",
                "MemAvailable",
                "MemFree",
                "Active(file)",
                "Inactive(file)",
            },
        ),
        "dirty_cfg": dirty_config(fs),
        "slice_mem": slice_memory(fs),
        "vmcg": vm_cgroups(fs),
        "vm": read_vmstat(fs),
        "psi_io": read_pressure(fs, "io"),
        "psi_cpu": read_pressure(fs, "cpu"),
        "load1": float((fs.read(fs.proc / "loadavg").split() or ["0"])[0]),
        "blocked": int(blocked[1]) if blocked else 0,
        "slice": read_io_stat(fs),
        "ext4_kb": int(ext4_kb) if ext4_kb.strip().isdigit() else None,
        "jbd2_tx": tx,
        "jbd2_commit_us": commit_us,
        "D": d_state(fs) if threads else {},
        "vmm": vmm_io(fs),
    }


def rates(a, b):
    """Per-second rates between two samples (a before b)."""
    dt = max(b["t"] - a["t"], 1e-9)
    out = {"dt": dt, "dev": b["dev"]}
    for layer in ("loop", "disk"):
        name = b["dev"].get(layer)
        x, y = a["disk"].get(name), b["disk"].get(name)
        if not x or not y:
            continue
        wios = y["wr_ios"] - x["wr_ios"]
        out[layer] = {
            "w_MBs": (y["wr_sec"] - x["wr_sec"]) * 512 / MB / dt,
            "r_MBs": (y["rd_sec"] - x["rd_sec"]) * 512 / MB / dt,
            "w_iops": wios / dt,
            "w_avg_kb": (y["wr_sec"] - x["wr_sec"]) * 512 / 1024 / wios
            if wios
            else 0.0,
            "w_lat_ms": (y["wr_ticks"] - x["wr_ticks"]) / wios if wios else 0.0,
            "flush_s": (y["fl_ios"] - x["fl_ios"]) / dt,
            "flush_ms": (y["fl_ticks"] - x["fl_ticks"])
            / max(1, y["fl_ios"] - x["fl_ios"]),
            "util": (y["io_ticks"] - x["io_ticks"]) / (dt * 1000),
        }
    xa, xb = a["xfs"], b["xfs"]
    if "xpc" in xa and "xpc" in xb and len(xa["xpc"]) > 2 and len(xb["xpc"]) > 2:
        out["xfs_write_MBs"] = (xb["xpc"][1] - xa["xpc"][1]) / MB / dt
    if "rw" in xa and "rw" in xb:
        out["xfs_write_calls_s"] = (xb["rw"][0] - xa["rw"][0]) / dt
    if "log" in xa and "log" in xb and len(xb["log"]) > 3:
        out["xfs_log_writes_s"] = (xb["log"][0] - xa["log"][0]) / dt
    va, vb = a.get("vm", {}), b.get("vm", {})
    if all(k in x for x in (va, vb) for k in ("nr_dirtied", "nr_written")):
        out["dirtied_MBs"] = (vb["nr_dirtied"] - va["nr_dirtied"]) * PAGE / MB / dt
        out["written_MBs"] = (vb["nr_written"] - va["nr_written"]) * PAGE / MB / dt
    shared = [p for p in b["vmm"] if p in a["vmm"]]
    out["vmm_write_MBs"] = (
        sum(b["vmm"][p][1] - a["vmm"][p][1] for p in shared) / MB / dt
    )
    out["vmm_active"] = sum(1 for p in shared if b["vmm"][p][1] - a["vmm"][p][1] > MB)
    out["vmm_n"] = len(b["vmm"])
    sa, sb = a["slice"], b["slice"]
    for label, layer in (("slice_loop_MBs", "loop"), ("slice_disk_MBs", "disk")):
        key = b["dev"]["majmin"].get(b["dev"].get(layer))
        if key in sa and key in sb:
            out[label] = (sb[key].get("wbytes", 0) - sa[key].get("wbytes", 0)) / MB / dt
    if a["jbd2_tx"] is not None and b["jbd2_tx"] is not None:
        out["jbd2_tx_s"] = (b["jbd2_tx"] - a["jbd2_tx"]) / dt
    out["jbd2_commit_ms"] = (b["jbd2_commit_us"] or 0) / 1000
    out["dirty_GB"] = b["mem"].get("Dirty", 0) / 1e6
    out["writeback_GB"] = b["mem"].get("Writeback", 0) / 1e6
    out["dirty_limit_GB"] = b["vm"].get("nr_dirty_threshold", 0) * 4096 / 1e9
    out["io_full10"] = b["psi_io"].get("full", {}).get("avg10", 0.0)
    out["io_some10"] = b["psi_io"].get("some", {}).get("avg10", 0.0)
    out["cpu_some10"] = b["psi_cpu"].get("some", {}).get("avg10", 0.0)
    out["load1"], out["blocked"] = b["load1"], b["blocked"]
    out["D"] = b["D"]
    return out


SERIES_HEAD = (
    "   t | disk MB/s iops  avgKB lat_ms flush/s | loop MB/s iops  avgKB lat_ms flush/s fl_ms | "
    "xfs wr MB/s | slice->loop ->disk | jbd2/s commit_ms | dirty GB | io full cpu | load  D"
)


def series_line(a, b, t0):
    r = rates(a, b)
    d, lp = r.get("disk", {}), r.get("loop", {})
    g = lambda m, k: m.get(k, 0.0)  # noqa: E731
    return (
        f"{b['t'] - t0:4.0f} | {g(d, 'w_MBs'):7.0f} {g(d, 'w_iops'):6.0f} {g(d, 'w_avg_kb'):5.0f} "
        f"{g(d, 'w_lat_ms'):6.1f} {g(d, 'flush_s'):7.1f} | {g(lp, 'w_MBs'):7.0f} {g(lp, 'w_iops'):6.0f} "
        f"{g(lp, 'w_avg_kb'):5.0f} {g(lp, 'w_lat_ms'):6.1f} {g(lp, 'flush_s'):7.1f} {g(lp, 'flush_ms'):5.0f} | "
        f"{r.get('xfs_write_MBs', 0):9.0f} | {r.get('slice_loop_MBs', 0):10.0f} {r.get('slice_disk_MBs', 0):5.0f} | "
        f"{r.get('jbd2_tx_s', 0):6.1f} {r['jbd2_commit_ms']:9.1f} | {r['dirty_GB']:4.1f}/{r['dirty_limit_GB']:<4.0f} "
        f"| {r['io_full10']:7.1f} {r['cpu_some10']:4.1f} | {r['load1']:4.0f} {sum(r['D'].values()):2d}"
    )


def summary(rows):
    """Totals over a run: where the bytes went, layer by layer, and how bursty it was."""
    a, b = rows[0], rows[-1]
    r = rates(a, b)
    dt = r["dt"]
    lines = [f"{dt:.0f} s, {len(rows)} samples, {b['vmm'] and len(b['vmm']) or 0} VMMs"]
    peak = max(
        (rates(x, y).get("disk", {}).get("w_MBs", 0.0) for x, y in zip(rows, rows[1:])),
        default=0.0,
    )
    guest = r["vmm_write_MBs"]
    for label, value in (
        ("guest -> XFS (VMM write())", guest),
        ("XFS -> loop (writeback)", r.get("loop", {}).get("w_MBs", 0.0)),
        ("loop -> disk (ext4 writeback)", r.get("disk", {}).get("w_MBs", 0.0)),
    ):
        share = f"  {100 * value / guest:4.0f}% of guest" if guest else ""
        lines.append(f"  {label:32s} {value:8.1f} MB/s{share}")
    lines.append(f"  disk write peak (per interval)   {peak:8.1f} MB/s")
    if r.get("dirtied_MBs"):
        lines.append(
            f"  pages dirtied -> written back    {r['dirtied_MBs']:8.1f} -> {r['written_MBs']:.1f} MB/s"
            f"  {100 * r['written_MBs'] / r['dirtied_MBs']:4.0f}% of dirtied (host-wide; independent of overwrites)"
        )
    if "jbd2_tx_s" in r:
        lines.append(f"  ext4 journal commits/s           {r['jbd2_tx_s']:8.1f}")
    lines.append(
        f"  io pressure full avg10 at end    {r['io_full10']:8.1f} %   cpu some {r['cpu_some10']:.1f} %"
    )
    tally = collections.Counter()
    for row in rows:
        tally.update(row["D"])
    if tally:
        lines.append(
            "  D-state thread-samples: "
            + ", ".join(f"{k} {v}" for k, v in tally.most_common(8))
        )
    return "\n".join(lines)


def load(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def capture_stacks(fs, limit=200):
    """Kernel stack of every D-state task: {"pid comm": stack text}. Needs root."""
    out = {}
    for path in glob.glob(str(fs.proc / "[0-9]*" / "task" / "[0-9]*" / "stat")):
        comm, state = split_stat(fs.read(path))
        if state != "D":
            continue
        tid_dir = Path(path).parent
        out[f"{tid_dir.name} {comm}"] = (
            fs.read(tid_dir / "stack") or "(unreadable: needs root)"
        )
        if len(out) >= limit:
            break
    return out


def watch(
    fs,
    directory,
    interval,
    trigger,
    cooldown,
    keep,
    clock=time.time,
    sleep=time.sleep,
    ticks=None,
    snapshots=4,
    gap=0.25,
):
    """Sample until stopped; write a capture file whenever io pressure `full` avg10 >= trigger.

    D state is brief, so a capture takes `snapshots` stack readings `gap` seconds apart
    rather than one."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    ring = collections.deque(maxlen=30)
    last, written, n = -cooldown, [], 0
    while ticks is None or n < ticks:
        n += 1
        ring.append(sample(fs, threads=False))
        full = ring[-1]["psi_io"].get("full", {}).get("avg10", 0.0)
        if full >= trigger and clock() - last >= cooldown:
            last = clock()
            snap = sample(fs, threads=True)
            ring[-1] = snap
            path = Path(directory) / f"stall-{int(last)}.json"
            stacks = []
            for i in range(snapshots):
                if i:
                    sleep(gap)
                stacks.append(capture_stacks(fs))
            body = {
                "trigger": {"io_full_avg10": full, "threshold": trigger},
                "samples": list(ring),
                "stacks": stacks,
            }
            path.write_text(json.dumps(body))
            os.chmod(path, 0o600)
            written.append(str(path))
            stamp = lambda name: int(re.search(r"stall-(\d+)", name)[1])  # noqa: E731
            for old in sorted(
                glob.glob(str(Path(directory) / "stall-*.json")), key=stamp
            )[:-keep]:
                os.unlink(old)
        sleep(interval)
    return written


# The writeback tracepoints worth reading: each flusher run says why it started
# (reason=background|periodic|vmscan|sync|foreign_flush|...), for which cgroup, and how many
# pages it wrote. Low rate (tens per second), unlike balance_dirty_pages.
TRACE_EVENTS = (
    "writeback_start",
    "writeback_pages_written",
    "writeback_wake_background",
    "writeback_queue",
    "flush_foreign",
)
TRACE_LINE = re.compile(
    r"^\s*(?P<comm>.+)-(?P<pid>\d+)\s+\[\d+\]\s+\S+\s+(?P<ts>[\d.]+):\s+(?P<ev>\w+):\s*(?P<args>.*)$"
)


def parse_trace_line(line):
    """{"pid","ev", plus the event's key=value fields} of one ftrace line, or None."""
    m = TRACE_LINE.match(line)
    if not m:
        return None
    out = {"pid": m["pid"], "ev": m["ev"]}
    for k, v in re.findall(r"(\w+)=(\S+)", m["args"]):
        out[k] = v
    bdi = re.match(r"bdi (\d+:\d+|\S+?)(?::\s|\s|$)", m["args"])
    if bdi:
        out["bdi"] = bdi[1]
    if m["ev"] == "writeback_pages_written":
        out["pages"] = m["args"].strip()
    return out


def cgroup_names(fs, depth=3):
    """{inode: path under the cgroup root}: the trace names a cgroup by inode number."""
    names, root = {}, fs.cgroup
    for dp, dn, _ in os.walk(root):
        rel = os.path.relpath(dp, root)
        if rel.count(os.sep) >= depth:
            dn[:] = []
        try:
            names[os.stat(dp).st_ino] = "/" if rel == "." else "/" + rel
        except OSError:
            pass
    return names


def tally_trace(lines):
    """Count flusher runs and pages written by (reason, flags, cgroup inode)."""
    runs, pages = collections.Counter(), collections.Counter()
    wake, queue, foreign = collections.Counter(), collections.Counter(), 0
    last = {}
    for line in lines:
        e = parse_trace_line(line)
        if not e:
            continue
        if e["ev"] == "writeback_start":
            flags = "".join(
                tag
                for key, tag in (("background", "bg"), ("kupdate", "kupdate"), ("range_cyclic", ""))
                if e.get(key) == "1" and tag
            )
            key = (e.get("reason", "?"), flags, e.get("cgroup_ino", "0"))
            last[e["pid"]] = key
            runs[key] += 1
        elif e["ev"] == "writeback_pages_written" and e["pid"] in last:
            try:
                pages[last[e["pid"]]] += int(e["pages"])
            except ValueError:
                pass
        elif e["ev"] == "writeback_wake_background":
            wake[e.get("bdi", "?")] += 1
        elif e["ev"] == "writeback_queue":
            queue[e.get("reason", "?")] += 1
        elif e["ev"] == "flush_foreign":
            foreign += 1
    return {"runs": runs, "pages": pages, "wake": wake, "queue": queue, "foreign": foreign}


def trace_summary(t, names, seconds):
    total = sum(t["pages"].values()) * PAGE
    lines = [
        f"traced {seconds:.0f} s: {sum(t['runs'].values())} flusher runs wrote {total / MB:.0f} MB",
        f"  {'reason':14s} {'flags':8s} {'runs':>6s} {'MB written':>11s} {'share':>6s} {'cgroups':>8s}",
    ]
    by = collections.defaultdict(lambda: [0, 0, set()])
    for (reason, flags, ino), n in t["runs"].items():
        row = by[(reason, flags)]
        row[0] += n
        row[1] += t["pages"][(reason, flags, ino)] * PAGE
        row[2].add(ino)
    for (reason, flags), (n, b, inos) in sorted(by.items(), key=lambda kv: -kv[1][1]):
        share = f"{100 * b / total:5.0f}%" if total else "     -"
        lines.append(f"  {reason:14s} {flags:8s} {n:6d} {b / MB:11.0f} {share} {len(inos):8d}")
    per_cg = collections.Counter()
    for (_, _, ino), n in t["pages"].items():
        per_cg[names.get(int(ino), f"inode {ino}") if ino.isdigit() else ino] += n * PAGE
    if per_cg:
        lines.append("  largest cgroups:")
        for name, b in per_cg.most_common(5):
            lines.append(f"    {b / MB:8.0f} MB  {name}")
    if t["wake"]:
        lines.append("  wakes of background writeback by bdi: " + ", ".join(f"{k} {v}" for k, v in t["wake"].most_common()))
    if t["queue"]:
        lines.append("  queued work by reason: " + ", ".join(f"{k} {v}" for k, v in t["queue"].most_common()))
    lines.append(f"  foreign-inode flushes (cgroup writeback ownership changes): {t['foreign']}")
    return "\n".join(lines)


def trace(tracefs, seconds, clock=time.time):
    """Enable the writeback tracepoints for `seconds`, read them, put tracefs back as found.

    Needs root (tracefs is root-only). Reads trace_pipe, so it consumes the events; it
    changes nothing else, and restores the enable flags even if interrupted."""
    base = Path(tracefs)
    flags = [base / "events" / "writeback" / ev / "enable" for ev in TRACE_EVENTS]
    flags = [f for f in flags if f.exists()]
    if not flags:
        raise SystemExit(f"trace: no writeback tracepoints under {tracefs} (needs root; is tracefs mounted?)")
    on = base / "tracing_on"
    saved = {f: f.read_text() for f in flags + ([on] if on.exists() else [])}
    lines, deadline = [], clock() + seconds
    pipe = None
    try:
        for f in flags:
            f.write_text("1")
        if on.exists():
            on.write_text("1")
        pipe = os.open(base / "trace_pipe", os.O_RDONLY | os.O_NONBLOCK)
        buf = b""
        while clock() < deadline:
            try:
                chunk = os.read(pipe, 1 << 16)
            except BlockingIOError:
                select.select([pipe], [], [], min(0.5, max(deadline - clock(), 0)))
                continue
            if not chunk:
                break
            buf += chunk
            *done, buf = buf.split(b"\n")
            lines += [x.decode("utf-8", "replace") for x in done]
    finally:
        if pipe is not None:
            os.close(pipe)
        for f, value in saved.items():
            try:
                f.write_text(value)
            except OSError:
                pass
    return lines


def wbtest(path, mb=100, watch_s=40.0, stat_path=None, clock=time.time, sleep=time.sleep):
    """Write `mb` MiB in one go, then watch this cgroup's dirty count (memory.stat file_dirty).

    On a host where only the global settings govern, the data stays dirty until
    vm.dirty_expire_centisecs; where per-cgroup writeback flushes early, it is on its way to
    disk within a few seconds. Run it in a fresh cgroup: a cgroup that has just completed
    writes behaves differently from an idle one. Returns {"flushed_after_s": float or None,
    "dirty_mb": [...]}."""
    if stat_path is None:
        with open("/proc/self/cgroup") as f:
            rel = f.read().split("::")[1].strip()
        stat_path = f"/sys/fs/cgroup{rel}/memory.stat"

    def dirty():
        with open(stat_path) as f:
            for line in f:
                k, _, v = line.partition(" ")
                if k == "file_dirty":
                    return int(v)
        return 0

    size = mb << 20
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, b"x" * size)
        t0, series, flushed = clock(), [], None
        while clock() - t0 < watch_s:
            d = dirty()
            series.append(round(d / MB))
            if flushed is None and d < size / 2:
                flushed = clock() - t0
                break
            sleep(0.5)
    finally:
        os.close(fd)
        os.unlink(path)  # dirty pages of a deleted file are dropped, not written
    return {"flushed_after_s": flushed, "dirty_mb": series}


def wbtest_verdict(result, mb, watch_s, expire_s):
    if result["flushed_after_s"] is not None:
        return (
            f"FLUSHED EARLY: {mb} MB written by an idle cgroup was on its way to disk after "
            f"{result['flushed_after_s']:.1f} s, although vm.dirty_expire_centisecs allows {expire_s:.0f} s.\n"
            "Per-cgroup writeback is overriding the global dirty settings on this host."
        )
    return (
        f"RETAINED: {mb} MB written by an idle cgroup was still dirty after {watch_s:.0f} s "
        f"(the global expiry of {expire_s:.0f} s governs from here)."
    )


def main(argv=None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--root", default="/var/lib/fcd", help="the fcd volume's mount point"
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample", help="print one JSON sample per tick")
    s.add_argument("seconds", type=float)
    s.add_argument("--interval", type=float, default=3.0)
    s.add_argument(
        "--no-threads",
        action="store_true",
        help="skip the D-state thread walk (cheaper)",
    )
    r = sub.add_parser("report", help="table and totals from a sample file")
    r.add_argument("file")
    r.add_argument("--summary", action="store_true")
    r.add_argument(
        "--flushes",
        action="store_true",
        help="classify each VM flush against its per-cgroup background limit",
    )
    r.add_argument("--min-mb", type=float, default=32.0, help="smallest flush to count")
    sub.add_parser("memcg", help="each VM class's dirty limits now (read-only)")
    t = sub.add_parser("trace", help="name the kernel's reason for each flush (root)")
    t.add_argument("seconds", type=float, nargs="?", default=90.0)
    t.add_argument("--tracefs", default="/sys/kernel/tracing")
    wt = sub.add_parser("wbtest", help="does a fresh cgroup keep 100 MB dirty? (any user)")
    wt.add_argument("--dir", default=os.path.expanduser("~"), help="a directory on a local disk")
    wt.add_argument("--mb", type=int, default=100)
    wt.add_argument("--watch", type=float, default=40.0)
    wt.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    w = sub.add_parser(
        "watch", help="capture the system when I/O stalls (run as root for stacks)"
    )
    w.add_argument("--dir", default="/var/tmp/fcd-io")
    w.add_argument("--interval", type=float, default=2.0)
    w.add_argument(
        "--trigger-full",
        type=float,
        default=10.0,
        help="io pressure full avg10 (percent)",
    )
    w.add_argument("--cooldown", type=float, default=60.0)
    w.add_argument("--keep", type=int, default=20, help="captures to keep on disk")
    args = p.parse_args(argv)
    fs = Fs(root=args.root)
    if args.cmd == "sample":
        end = time.time() + args.seconds
        while True:
            print(
                json.dumps(
                    sample(fs, threads=not args.no_threads), separators=(",", ":")
                ),
                flush=True,
            )
            if time.time() + args.interval > end:
                break
            time.sleep(args.interval)
    elif args.cmd == "report":
        rows = load(args.file)
        if len(rows) < 2:
            sys.exit("report: need at least two samples")
        if not args.summary:
            print(SERIES_HEAD)
            for x, y in zip(rows, rows[1:]):
                print(series_line(x, y, rows[0]["t"]))
            print()
        print(summary(rows))
        if args.flushes:
            print()
            print(flush_report(rows, args.min_mb * MB))
    elif args.cmd == "memcg":
        print(memcg_table(sample(fs, threads=False)))
    elif args.cmd == "trace":
        if os.geteuid() != 0:
            sys.exit("trace: tracefs is root-only; re-run with sudo")
        names = cgroup_names(fs)
        print(f"tracing writeback for {args.seconds:.0f} s ...", file=sys.stderr)
        lines = trace(args.tracefs, args.seconds)
        print(trace_summary(tally_trace(lines), names, args.seconds))
    elif args.cmd == "wbtest":
        scratch = os.path.join(args.dir, f".fcd-io-wbtest-{os.getpid()}")
        if not args.inner and shutil.which("systemd-run"):
            # a throwaway scope: a fresh cgroup, as a new VM's is
            raise SystemExit(
                subprocess.call(
                    ["systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryAccounting=yes",
                     sys.executable, "-I", os.path.abspath(__file__), "wbtest", "--inner",
                     "--dir", args.dir, "--mb", str(args.mb), "--watch", str(args.watch)]
                )
            )
        if not args.inner:
            print("note: no systemd-run; testing in your current cgroup, whose history may skew it", file=sys.stderr)
        result = wbtest(scratch, args.mb, args.watch)
        expire = int(fs.read(fs.proc / "sys" / "vm" / "dirty_expire_centisecs").strip() or 3000) / 100
        print(f"dirty MB each 0.5 s: {result['dirty_mb']}")
        print(wbtest_verdict(result, args.mb, args.watch, expire))
    else:
        print(f"watching; captures go to {args.dir}", file=sys.stderr)
        try:
            watch(
                fs, args.dir, args.interval, args.trigger_full, args.cooldown, args.keep
            )
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
