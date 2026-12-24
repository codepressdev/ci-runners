#!/usr/bin/python3 -I
"""fcd: one root-owned daemon that creates, assigns and destroys Firecracker VMs.

Install with install-fcd.sh; nothing here runs until an operator does that.
Clients speak JSON lines on /run/fcd.sock (mode 0660, the CI user's group:
Config.group):

  {"op":"create","class":"small"}                      -> vm id once the guest agent answers
  {"op":"assign","vm":ID,"jit_config":"..."}           -> hand the VM its single-use runner config
  {"op":"destroy","vm":ID}  {"op":"list"}  {"op":"metrics"}  {"op":"health"}

Every request may carry an opaque "id" that its reply echoes, so one connection
can pipeline requests. Closing the connection cancels that connection's
in-flight requests, and a cancelled create/assign destroys its VM.

With FCD_RESTORE=1 a create restores the class snapshot (reflinked memory and
disk, PUT /snapshot/load onto the slot's TAP, then the guest agent's `reidentify`)
instead of cold booting, and with FCD_WARM_POOL=1 a few restored VMs per class
wait for the next create. A missing, unverified or mismatched snapshot, or a
restore that fails, cold boots instead and says why.

Failure semantics: any failed step, missed deadline, lost socket or daemon
restart destroys the VM. Startup sweeps every VM, TAP and rule this daemon owns
and re-creates the pool; nothing is retained across a restart.
"""

import argparse
import asyncio
import collections
import concurrent.futures
import contextlib
import ctypes
import dataclasses
import errno
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import stat
import struct
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor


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

VERSION = 1
GIB = 1024**3
# Directories that are never the scratch directory: tmpfs mounts other programs share. Anything with fewer than two path
# components is refused as well (Config.scratch_check).
SHARED_TMPFS_DIRS = ("/run", "/tmp", "/var", "/dev/shm", "/run/lock", "/run/user")
# fcd writes this into the tmpfs it prepared; the orphan sweep deletes files only from a directory that holds it, so a
# misdirected FCD_SCRATCH_DIR can never turn the sweep on someone else's files.
SCRATCH_MARK = ".fcd-scratch"
MAX_FRAME = 65536  # guest agent frame limit
API_LINE_LIMIT = 1 << 17  # a 50000 byte JIT config plus JSON framing fits
HEX32 = re.compile(r"[a-f0-9]{32}\Z")
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
FICLONE = 0x40049409
PHASE_ERRORS = {
    "clone": "clone_failed",
    "spawn": "start_failed",
    "load": "load_failed",
    "ready": "ready_failed",
    "assign": "assign_failed",
}
# (vCPUs, guest GiB), as the legacy pool's classes: the default shape of each class. FCD_CLASS_SHAPES overrides a
# class's shape (Config.shape); with it unset, every shape is this one.
CLASSES = {"small": (2, 8), "medium": (4, 16), "large": (8, 32), "medium-lite": (4, 8), "fast": (2, 2),
           "medium-4c": (4, 16)}
# medium-lite: a 4 vCPU / 8 GiB slice for medium jobs that use about a third of a medium VM. No image build
# makes a snapshot of it (the builder, rebuild-plan.sh and image_refresh.py name only the three classes above), so its
# snapshot is refused as missing and every create of it cold boots; its scratch figures are small's (same 8 GiB guest),
# and it keeps no warm pool (that pool is restored VMs). Nothing creates one until the scheduler's config.json names the
# class, so this daemon behaves exactly as before for small, medium and large.
# medium-4c: a 4 vCPU / 16 GiB slice, medium's memory at two fewer vCPUs than medium's served 6, for medium jobs that
# need medium's memory but not its cores (a bundle build using about 2.3 cores and peaking near 5.5 GB RSS).
# Like medium-lite it has no snapshot, cold boots and keeps no warm pool; its scratch figures are medium's (same 16 GiB
# guest). Nothing creates one until the scheduler's config.json names the class.
SNAPSHOT_LESS_CLASSES = frozenset({"medium-lite", "medium-4c"})
# The oldest Firecracker fcd runs: GHSA-48ww-rqpp-2mgm (CVE-2026-122192) lets guest root read or modify VMM
# memory after a restore with the File memory backend plus a balloon, which is how fcd restores. Fixed in 1.16.2 and
# 1.17.0; fcd refuses to start, and so to boot or restore any VM, below it.
FIRECRACKER_MIN_VERSION = (1, 16, 2)
FIRECRACKER_ADVISORY = "GHSA-48ww-rqpp-2mgm"
# fast: a 2 vCPU / 2 GiB size for the fast lane, whose worst measured guest memory in use is 1.2 GiB. Unlike
# medium-lite it has a snapshot of its own, but only once a build names it (FCD_SNAPSHOT_CLASSES, the refresh plan's
# classes); until then its snapshot is refused as missing like any class's. Its scratch figures are small's, it keeps no
# warm pool unless FCD_WARM_FAST says so, and it is pinned only when FCD_PIN_CLASSES names it. Nothing creates one until
# the scheduler's config.json gives the fast class `size: "fast"`, so small, medium and large behave exactly as before.
# The bounds of a shape FCD_CLASS_SHAPES (or a snapshot_stage request's `shapes`) may name: whole vCPUs, whole GiB.
SHAPE_VCPUS = (1, 16)
SHAPE_GIB = (2, 64)
# Always denied to guests: private, loopback, link-local, metadata, multicast.
DENIED = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
DNS = ("1.1.1.1", "9.9.9.9")
BALLOON = {
    "amount_mib": 0,
    "deflate_on_oom": True,
    "free_page_reporting": True,
    "stats_polling_interval_s": 5,
}
# A guest agent answers these when it predates the requested op or its fields
# (the pre-fc2-image agent rejects unknown fields before it looks at the op).
UNSUPPORTED = {"unknown_operation", "unknown_request_fields"}
# What a snapshot's manifest must say about the paths baked into its vmstate: Firecracker cannot
# override them on load, so the VMM runs in the VM's directory and finds its own files there.
DRIVE_NAME = "disk.ext4"
SNAPSHOT_FILES = {"vmstate": "vmstate", "memory": "memory", "disk": DRIVE_NAME}
# A snapshot built with a scratch drive (firecracker_image_snapshot.py --scratch-gib) has it baked into
# vmstate as a second drive at this path, relative to the VM's directory, and says so in its manifest.
# A drive cannot be added to a restored VM, so a class whose manifest does not say so restores without scratch.
SCRATCH_DRIVE_NAME = "scratch.img"
SCRATCH_DRIVE_ID = "scratch"
SCRATCH_MIN_BYTES = 64 * 1024 * 1024
# What the tmpfs is charged for the VMs granted scratch (Fcd._scratch_ledger): `committed` is each one's charge (what
# it is expected to write, or what it holds if more, up to its drive), `capacity` their drives in full, `unwritten`
# the part of `committed` the guests have not written yet, which is the part the tmpfs's free space has to cover.
ScratchLedger = collections.namedtuple("ScratchLedger", "committed capacity unwritten")
SAFE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
# Cold-boot image generations (image_stage, image_activate, ...): which images/<name> new cold boots use, and the
# one before it, saved under the root so a restart comes up on the activated image. Without the file fcd uses
# FCD_IMAGE (default `current`), as it always has. An image folder holds these files; initrd is optional.
IMAGE_STATE_FILE = "image-state.json"
IMAGE_FILES = ("rootfs.ext4", "vmlinux", "manifest.json")
IMAGE_OPTIONAL_FILES = ("initrd",)
HASH_CHUNK = 8 * 1024 * 1024
API_SOCKET = (
    "api.sock"  # the VMM's API socket, relative to its working directory
)
# The files of a VM that fcd itself writes or reads as root (its boot config.json and console.log) live in
# <root>/vm-host/<id>, which stays root's: the VM's own folder <root>/vms/<id> is handed to the VM user, who could
# put a link there in place of either file and have root write, chmod or read whatever it points at.
VM_HOST_DIR = "vm-host"
CONSOLE_TAIL_BYTES = 2048
TAP_PREFIX = "fcdt"
TAP_ALIAS = NAMES.fcd_tag
UNIT_PREFIX = "fcd-vm-"
FW_TAG = NAMES.fcd_tag
CHAINS = {
    "filter": ("FCD-INPUT", "FCD-FORWARD", "FCD-FROM-VM", "FCD-EGRESS"),
    "nat": ("FCD-POSTROUTING",),
}
# Chain jumps in the built-in chains, removed on sweep. (table, chain, target)
JUMPS = (
    ("filter", "INPUT", "FCD-INPUT"),
    ("filter", "FORWARD", "FCD-FORWARD"),
    ("nat", "POSTROUTING", "FCD-POSTROUTING"),
)
TAP_JUMPS6 = (("INPUT", "-i"), ("FORWARD", "-i"), ("FORWARD", "-o"))


def log(event, **fields):
    """One JSON line to stderr (journald). Never pass secrets."""
    print(
        json.dumps({"event": event, **fields}, default=str), file=sys.stderr, flush=True
    )


# ---------------------------------------------------------------- configuration


ADMIT_MEMORY_BASES = ("current", "working_set")


def working_set(current, stat):
    """Slice memory the kernel cannot hand back: memory.current less the clean inactive file pages in
    memory.stat (`stat`, its text), clamped at 0. Dirty and writeback pages stay in: they must be written
    before they can go. The same definition as Host.working_set in scripts/ci-linux-server/scheduler.py,
    which fcd cannot import (it runs as one file under `python3 -I`); fcd_test.py pins the two together.
    None when `stat` is missing or has no inactive_file line."""

    def field(name):
        match = re.search(rf"^{name} (\d+)", stat or "", re.M)
        return int(match[1]) if match else None

    inactive = field("inactive_file")
    if current is None or inactive is None:
        return None
    busy = (field("file_dirty") or 0) + (field("file_writeback") or 0)
    return max(0, current - max(0, inactive - busy))


def _env(name, default, cast=str):
    value = os.environ.get("FCD_" + name)
    return default if value in (None, "") else cast(value)


def _on(value):
    return value.strip().lower() in ("1", "true", "yes", "on")


def parse_class_shapes(text, name="FCD_CLASS_SHAPES"):
    """`medium=6x16[,large=8x32]` -> {class: (vCPUs, GiB)} for the classes it names; empty or unset: {}.

    Whole numbers only, vCPUs SHAPE_VCPUS and GiB SHAPE_GIB inclusive. A class fcd does not serve, a class named twice or
    an entry of another form is a ValueError that says which and why, so a typo stops the daemon at start rather than
    leaving a class at a shape nobody asked for."""
    shapes = {}
    for part in (p.strip() for p in (text or "").split(",")):
        if not part:
            continue
        klass, sep, value = (x.strip() for x in part.partition("="))
        if klass not in CLASSES:
            raise ValueError(
                f"{name}: unknown class {klass!r} in {part!r} (classes: {', '.join(sorted(CLASSES))})"
            )
        if klass in shapes:
            raise ValueError(f"{name}: class {klass} is given twice")
        match = re.fullmatch(r"([0-9]{1,3})x([0-9]{1,3})", value) if sep else None
        if match is None:
            raise ValueError(
                f"{name}: {part!r} must be <class>=<vCPUs>x<GiB> in whole numbers, e.g. medium=6x16"
            )
        vcpus, gib = int(match[1]), int(match[2])
        if not SHAPE_VCPUS[0] <= vcpus <= SHAPE_VCPUS[1]:
            raise ValueError(
                f"{name}: {klass} vCPUs must be {SHAPE_VCPUS[0]} to {SHAPE_VCPUS[1]}, not {vcpus}"
            )
        if not SHAPE_GIB[0] <= gib <= SHAPE_GIB[1]:
            raise ValueError(
                f"{name}: {klass} memory must be {SHAPE_GIB[0]} to {SHAPE_GIB[1]} GiB, not {gib}"
            )
        shapes[klass] = (vcpus, gib)
    return shapes


def _cache_headroom_gib(value):
    try:
        gib = float(value)
        if isinstance(value, bool) or not 0.125 <= gib <= 64:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError(
            "FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB must be a finite number from 0.125 to 64"
        ) from None
    return gib


def _cache_headroom_by_class(value):
    try:
        return json.loads(value)
    except ValueError:
        raise ValueError(
            "FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB_BY_CLASS must be a JSON object mapping classes to GiB"
        ) from None


@dataclasses.dataclass
class Config:
    root: Path = Path("/var/lib/fcd")
    socket: str = "/run/fcd.sock"
    group: str = NAMES.group
    image: str = "current"
    firecracker: str = NAMES.fcd_libexec + "/firecracker"
    vm_user: str = NAMES.user
    slice: str = NAMES.slice
    # The legacy pool owns the first /24 of this /22 (slot_offset /30s), so fcd
    # allocates above it. Slots whose /30 overlaps a live interface are skipped.
    subnet: str = "172.31.240.0/22"
    slot_offset: int = 64
    slots: int = 128
    cid_base: int = 5000
    overhead_gib: int = 2
    job_seconds: int = 21600
    # Operational timers; every one has an env override so QA can compress it.
    # Cold boot of the unslimmed image with dozens of VMs starting at once.
    ready_deadline: float = 60.0
    probe_timeout: float = 2.0
    probe_interval: float = 0.2
    assign_timeout: float = 180.0
    status_interval: float = 5.0
    # A ready VM nobody assigned (its orchestrator died) is destroyed after this.
    unassigned_seconds: float = 600.0
    vm_max_seconds: float = 21600.0 + 900.0
    destroy_reply: float = 30.0
    destroy_retry: float = 1.0
    stop_deadline: float = 10.0
    poll_interval: float = 0.02
    # Admission: observed slice memory plus a boot allowance per unfinished VM.
    boot_reserve_gib: float = 1.0
    memory_high_ratio: float = 0.9
    # What "observed slice memory" means in that check: "current" is the slice's memory.current, page cache
    # included; "working_set" is memory.current less its clean inactive file pages (the scheduler's
    # Host.working_set), which the kernel reclaims at memory.high. Read at each check, so a restart applies it.
    admit_memory_basis: str = "current"
    image_shards: int = 16
    # Pre-made reflink clones kept ready so a burst of creates only renames.
    clone_pool: int = 96
    clone_warn_ms: float = 100.0
    clone_workers: int = 64
    # Deletes (a destroyed VM's folders, its scratch file, the scratch sweep, a refused import) run in their own
    # pool, so a delete stuck in XFS's inode inactivation never holds a thread a clone needs. `shared` puts them
    # back in the clone pool, as before; both are read at start.
    delete_workers: int = 64
    delete_pool: str = "separate"
    # Snapshot restore (off until an operator turns it on). Snapshots live in
    # <root>/snapshots/<class>/ on the reflink volume, installed by install-fcd.sh.
    restore: bool = False
    snapshots: str = ""  # default <root>/snapshots
    # Pre-made (disk + memory) reflink pairs per class, so a restore only renames.
    restore_pool: int = 96
    # Firecracker processes already started and waiting for a snapshot to load, per class. Starting a
    # unit goes through systemd's main process one at a time (about 20 ms each), so 70 restores that
    # each start their own cost 1.5 s before anything is loaded; a standby is started ahead of time.
    # 0 starts each VMM inside its own create.
    standby_pool: int = 64
    # How often a refill that is waiting for in-flight creates to finish looks again (see Fcd.start).
    standby_pause: float = 0.05
    # A restore normally takes well under a second; this bounds a stuck one before
    # the create falls back to a cold boot.
    restore_deadline: float = 20.0
    restore_probe_interval: float = 0.02
    load_timeout: float = 10.0
    # `share` maps the class's one memory file read-only into every VM (Firecracker maps it
    # MAP_PRIVATE, so a write is the guest's own copy). `clone` gives every VM its own reflink of
    # it, which the first design called for but cannot serve a burst: each VM's reads of its own
    # file miss the page cache (70 at once: ~1,700 major faults per VMM, the guests stalled on I/O
    # and restored in 33 s, host I/O pressure 63), where one shared file is read once, and the
    # snapshot hash at start has already put it in the page cache (same burst: 4 s, no major faults).
    snapshot_memory: str = "share"
    # Read each class's memory file into the page cache and lock it there before the class is ready.
    # Verifying hashes ~100 GiB of disk per class after the memory files and the kernel evicts them
    # for it (a burst a minute later: ~1,000 major faults per VMM, 17 s restores, then cold boots);
    # a locked file cannot be evicted, whatever else the host reads or writes.
    pin_memory: bool = True
    # Which classes' memory files are locked (a comma list; the others are read in and left evictable). A locked class
    # holds its guest size (small 8, medium 16, large 32 GiB) out of MemAvailable, which is where the scheduler's
    # admission counts: one nothing is routed to holds that memory for nothing.
    pin_classes: str = "small,medium,large"
    verify_workers: int = 6
    # Warm pool of restored, unassigned VMs per class (off until an operator turns it on).
    warm_pool: bool = False
    warm_small: int = 2
    warm_medium: int = 2
    warm_large: int = 1
    warm_fast: int = 0  # FCD_WARM_FAST: restored fast VMs kept warm; 0 until the scheduler creates fast at size fast
    warm_max: int = 10
    warm_window_seconds: float = 900.0
    warm_idle_seconds: float = 1800.0
    # Demand is the most creates of a class seen inside any window this long.
    warm_burst_seconds: float = 10.0
    # The warm pool re-checks its targets this often (it also re-checks at once on a
    # take, an expiry or a failed build's turn), e.g. while a snapshot is still verifying.
    warm_reconcile_seconds: float = 5.0
    # A warm VM is only built while this many more creates would still be admitted, and a
    # real create refused for capacity evicts one warm VM and tries again.
    warm_headroom: int = 16
    # Host-local services guests may reach (the git mirror and Actions cache of
    # scripts/ci-linux-server/hostcache/): one address on the host's loopback, a list of TCP ports.
    # Everything else from a VM to the host stays dropped. Empty address: no service rule.
    host_service_addr: str = ""
    host_service_ports: str = ""
    # While starting, tell systemd the daemon is alive this often, so a long sweep
    # or snapshot discovery is not mistaken for a hang (TimeoutStartSec).
    startup_extend_interval: float = 10.0
    # RAM scratch disk (off until an operator turns it on, then fcd restarts; FCD_SCRATCH=0 and a restart
    # is the whole rollback). A VM gets a second virtio-blk drive backed by a sparse file on a tmpfs that
    # fcd mounts at scratch_dir; the guest agent formats it and mounts it at the runner's work directory
    # and /tmp, so a job's test-phase writes never reach the SSD. Sizes are the drive's capacity per class
    # (0 turns a class off). The tmpfs's own size is the hard ceiling on all scratch together; what fcd
    # grants a new VM is bounded by the host's MemAvailable above the scheduler's floor (see Fcd._scratch_decide).
    scratch: bool = False
    scratch_dir: str = "/run/fcd-scratch"
    scratch_small_gib: float = 6.0
    scratch_medium_gib: float = 12.0
    scratch_large_gib: float = 24.0
    scratch_total_gib: float = 64.0
    # fcd mounts scratch_dir as a tmpfs of scratch_total_gib; False when the operator provides that mount.
    scratch_mount: bool = True
    # What a new scratch VM is expected to use before it finishes (its pages are the host's, charged to its
    # cgroup, and the guest fills them as the job runs): admission reserves it, and so does everything the
    # VMs already granted scratch have yet to use. Roughly the p90 of use, not the capacity.
    scratch_expect_small_gib: float = 3.0
    scratch_expect_medium_gib: float = 5.0
    scratch_expect_large_gib: float = 8.0
    # The same floor and pressure limit as the scheduler's admission (SCHED_MEM_RESERVE_GIB, SCHED_MEM_PSI_MAX).
    scratch_floor_gib: float = 48.0
    scratch_psi_max: float = 20.0
    # Admission charges the tmpfs what each VM granted scratch is expected to write, not its drive's capacity, so
    # a fleet that writes more than that fills the tmpfs from the other end. A new grant therefore needs this much
    # of the tmpfs's free space left once every granted VM, itself included, has written what it is expected to
    # (0: the ledger alone).
    scratch_tmpfs_floor_gib: float = 16.0
    # A scratch file with no VM is removed within this many seconds (the orphan sweep).
    scratch_sweep_s: float = 30.0
    # Guest file-cache give-back (off until an operator turns it on, then fcd restarts; FCD_CACHE_GIVEBACK=0 and a restart is the
    # whole rollback). A guest keeps every file it reads or writes in its page cache, and a cached page is not a free page, so the
    # balloon's free page reporting never returns it to the host. With this on, fcd tells the guest agent (the `cache_giveback` op,
    # before the runner starts) to keep that cache small while the job runs, for the classes listed. Mode "cap" holds the job's
    # cgroup `memory.high` at its non-cache memory plus the class headroom (or cache_giveback_cap_headroom_gib fallback),
    # re-set every cache_giveback_cap_interval_s;
    # mode "drop" drops the clean part of the cache every cache_giveback_drop_interval_s. A class that is not listed, and an agent
    # that predates the op, run exactly as they did before.
    cache_giveback: bool = False
    cache_giveback_mode: str = "cap"
    cache_giveback_cap_interval_s: float = 2.0
    cache_giveback_cap_headroom_gib: float = 1.5
    cache_giveback_cap_headroom_gib_by_class: dict[str, float] = dataclasses.field(
        default_factory=lambda: {"medium": 3.0}
    )
    cache_giveback_drop_interval_s: float = 30.0
    cache_giveback_classes: str = "small,medium-lite,medium-4c,medium,large"
    # Per-class VM shape overrides, `medium=6x16` (parse_class_shapes); empty: every class has its CLASSES shape. A cold
    # boot gets the configured shape; a restore gets its snapshot's, which must be the configured shape to be staged, and
    # the configured or the default shape to serve from start (Config.serving_shapes).
    class_shapes: str = ""

    @classmethod
    def from_env(cls):
        c = cls()
        config = dataclasses.replace(
            c,
            root=Path(_env("ROOT", str(c.root))),
            socket=_env("SOCKET", c.socket),
            group=_env("GROUP", c.group),
            image=_env("IMAGE", c.image),
            firecracker=_env("FIRECRACKER", c.firecracker),
            vm_user=_env("VM_USER", c.vm_user),
            slice=_env("SLICE", c.slice),
            subnet=_env("SUBNET", c.subnet),
            slot_offset=_env("SLOT_OFFSET", c.slot_offset, int),
            slots=_env("SLOTS", c.slots, int),
            cid_base=_env("CID_BASE", c.cid_base, int),
            overhead_gib=_env("OVERHEAD_GIB", c.overhead_gib, int),
            job_seconds=_env("JOB_SECONDS", c.job_seconds, int),
            ready_deadline=_env("READY_DEADLINE_S", c.ready_deadline, float),
            probe_timeout=_env("PROBE_TIMEOUT_S", c.probe_timeout, float),
            probe_interval=_env("PROBE_INTERVAL_S", c.probe_interval, float),
            assign_timeout=_env("ASSIGN_TIMEOUT_S", c.assign_timeout, float),
            status_interval=_env("STATUS_INTERVAL_S", c.status_interval, float),
            unassigned_seconds=_env("UNASSIGNED_SECONDS", c.unassigned_seconds, float),
            vm_max_seconds=_env("VM_MAX_SECONDS", c.vm_max_seconds, float),
            destroy_reply=_env("DESTROY_REPLY_S", c.destroy_reply, float),
            destroy_retry=_env("DESTROY_RETRY_S", c.destroy_retry, float),
            stop_deadline=_env("STOP_DEADLINE_S", c.stop_deadline, float),
            poll_interval=_env("POLL_INTERVAL_S", c.poll_interval, float),
            boot_reserve_gib=_env("BOOT_RESERVE_GIB", c.boot_reserve_gib, float),
            memory_high_ratio=_env("MEMORY_HIGH_RATIO", c.memory_high_ratio, float),
            admit_memory_basis=_env("ADMIT_MEMORY_BASIS", c.admit_memory_basis),
            image_shards=_env("IMAGE_SHARDS", c.image_shards, int),
            clone_pool=_env("CLONE_POOL", c.clone_pool, int),
            clone_warn_ms=_env("CLONE_WARN_MS", c.clone_warn_ms, float),
            clone_workers=_env("CLONE_WORKERS", c.clone_workers, int),
            delete_workers=_env("DELETE_WORKERS", c.delete_workers, int),
            delete_pool=_env("DELETE_POOL", c.delete_pool),
            restore=_env("RESTORE", c.restore, _on),
            snapshots=_env("SNAPSHOTS", c.snapshots),
            restore_pool=_env("RESTORE_POOL", c.restore_pool, int),
            standby_pool=_env("STANDBY_POOL", c.standby_pool, int),
            standby_pause=_env("STANDBY_PAUSE_S", c.standby_pause, float),
            restore_deadline=_env("RESTORE_DEADLINE_S", c.restore_deadline, float),
            restore_probe_interval=_env(
                "RESTORE_PROBE_INTERVAL_S", c.restore_probe_interval, float
            ),
            load_timeout=_env("LOAD_TIMEOUT_S", c.load_timeout, float),
            snapshot_memory=_env("SNAPSHOT_MEMORY", c.snapshot_memory),
            pin_memory=_env("PIN_MEMORY", c.pin_memory, _on),
            pin_classes=_env("PIN_CLASSES", c.pin_classes),
            verify_workers=_env("VERIFY_WORKERS", c.verify_workers, int),
            warm_pool=_env("WARM_POOL", c.warm_pool, _on),
            warm_small=_env("WARM_SMALL", c.warm_small, int),
            warm_medium=_env("WARM_MEDIUM", c.warm_medium, int),
            warm_large=_env("WARM_LARGE", c.warm_large, int),
            warm_fast=_env("WARM_FAST", c.warm_fast, int),
            warm_max=_env("WARM_MAX", c.warm_max, int),
            warm_window_seconds=_env("WARM_WINDOW_S", c.warm_window_seconds, float),
            warm_idle_seconds=_env("WARM_IDLE_S", c.warm_idle_seconds, float),
            warm_burst_seconds=_env("WARM_BURST_S", c.warm_burst_seconds, float),
            warm_reconcile_seconds=_env(
                "WARM_RECONCILE_S", c.warm_reconcile_seconds, float
            ),
            warm_headroom=_env("WARM_HEADROOM", c.warm_headroom, int),
            startup_extend_interval=_env(
                "STARTUP_EXTEND_INTERVAL_S", c.startup_extend_interval, float
            ),
            host_service_addr=_env("HOST_SERVICE_ADDR", c.host_service_addr),
            host_service_ports=_env("HOST_SERVICE_PORTS", c.host_service_ports),
            scratch=_env("SCRATCH", c.scratch, _on),
            scratch_dir=_env("SCRATCH_DIR", c.scratch_dir),
            scratch_small_gib=_env("SCRATCH_SMALL_GIB", c.scratch_small_gib, float),
            scratch_medium_gib=_env("SCRATCH_MEDIUM_GIB", c.scratch_medium_gib, float),
            scratch_large_gib=_env("SCRATCH_LARGE_GIB", c.scratch_large_gib, float),
            scratch_total_gib=_env("SCRATCH_TOTAL_GIB", c.scratch_total_gib, float),
            scratch_mount=_env("SCRATCH_MOUNT", c.scratch_mount, _on),
            scratch_expect_small_gib=_env(
                "SCRATCH_EXPECT_SMALL_GIB", c.scratch_expect_small_gib, float
            ),
            scratch_expect_medium_gib=_env(
                "SCRATCH_EXPECT_MEDIUM_GIB", c.scratch_expect_medium_gib, float
            ),
            scratch_expect_large_gib=_env(
                "SCRATCH_EXPECT_LARGE_GIB", c.scratch_expect_large_gib, float
            ),
            scratch_floor_gib=_env("SCRATCH_FLOOR_GIB", c.scratch_floor_gib, float),
            scratch_psi_max=_env("SCRATCH_PSI_MAX", c.scratch_psi_max, float),
            scratch_tmpfs_floor_gib=_env(
                "SCRATCH_TMPFS_FLOOR_GIB", c.scratch_tmpfs_floor_gib, float
            ),
            scratch_sweep_s=_env("SCRATCH_SWEEP_S", c.scratch_sweep_s, float),
            cache_giveback=_env("CACHE_GIVEBACK", c.cache_giveback, _on),
            cache_giveback_mode=_env("CACHE_GIVEBACK_MODE", c.cache_giveback_mode),
            cache_giveback_cap_interval_s=_env(
                "CACHE_GIVEBACK_CAP_INTERVAL_S", c.cache_giveback_cap_interval_s, float
            ),
            cache_giveback_cap_headroom_gib=_env(
                "CACHE_GIVEBACK_CAP_HEADROOM_GIB",
                c.cache_giveback_cap_headroom_gib,
                _cache_headroom_gib,
            ),
            cache_giveback_cap_headroom_gib_by_class=_env(
                "CACHE_GIVEBACK_CAP_HEADROOM_GIB_BY_CLASS",
                c.cache_giveback_cap_headroom_gib_by_class,
                _cache_headroom_by_class,
            ),
            cache_giveback_drop_interval_s=_env(
                "CACHE_GIVEBACK_DROP_INTERVAL_S",
                c.cache_giveback_drop_interval_s,
                float,
            ),
            cache_giveback_classes=_env(
                "CACHE_GIVEBACK_CLASSES", c.cache_giveback_classes
            ),
            class_shapes=_env("CLASS_SHAPES", c.class_shapes),
        )
        config.shape_overrides  # a bad shape is an error now, not a class that quietly keeps its old size
        config.pinned_classes  # a bad list is an error now, not a class that quietly is or is not locked
        config.scratch_check()
        config.cache_giveback_check()
        config.admit_memory_basis_check()
        config.delete_pool_check()
        return config

    def delete_pool_check(self):
        """A bad delete pool setting is an error at start, not a pool with no thread that never frees a slot."""
        if self.delete_workers < 1:
            raise ValueError("FCD_DELETE_WORKERS must be at least 1")
        if self.delete_pool not in ("separate", "shared"):
            raise ValueError("FCD_DELETE_POOL must be separate or shared")

    @property
    def host_service(self):
        """(address, ports) guests may reach on the host, or None. A bad value is an error at start,
        not a firewall that silently opens something else."""
        if not self.host_service_addr:
            return None
        address = ipaddress.IPv4Address(self.host_service_addr)
        ports = [int(p) for p in self.host_service_ports.split(",") if p.strip()]
        if not ports or not all(1 <= p <= 65535 for p in ports):
            raise ValueError("FCD_HOST_SERVICE_PORTS must list TCP ports")
        return str(address), ports

    @property
    def shape_overrides(self):
        """{class: (vCPUs, GiB)} that FCD_CLASS_SHAPES names. A bad value is a ValueError."""
        return parse_class_shapes(self.class_shapes)

    def shape(self, klass):
        """(vCPUs, GiB) a cold-booted VM of the class gets, and that a staged snapshot of it must have."""
        return self.shape_overrides.get(klass, CLASSES[klass])

    def serving_shapes(self, klass):
        """The shapes a class's serving snapshot may have at start: the configured one, and the default one. The
        default is kept so that setting FCD_CLASS_SHAPES (and a restart) before the new snapshot is activated keeps
        the class restoring from its old snapshot instead of cold booting; with no override this is the default alone."""
        return {self.shape(klass), CLASSES[klass]}

    @property
    def pinned_classes(self):
        """The classes whose memory file is locked. A name that is not a class is a ValueError."""
        names = [n.strip() for n in self.pin_classes.split(",") if n.strip()]
        if not names or not set(names) <= set(CLASSES):
            raise ValueError(
                f"FCD_PIN_CLASSES must list classes from {sorted(CLASSES)}"
            )
        return frozenset(names)

    def scratch_bytes(self, klass):
        """Capacity of the class's scratch drive in bytes: whole 4 KiB blocks, 0 when the class has none."""
        gib = {
            "small": self.scratch_small_gib,
            "medium": self.scratch_medium_gib,
            "large": self.scratch_large_gib,
            "medium-lite": self.scratch_small_gib,
            "fast": self.scratch_small_gib,
            "medium-4c": self.scratch_medium_gib,
        }[klass]
        return int(gib * GIB) // 4096 * 4096

    def scratch_expected_bytes(self, klass):
        gib = {
            "small": self.scratch_expect_small_gib,
            "medium": self.scratch_expect_medium_gib,
            "large": self.scratch_expect_large_gib,
            "medium-lite": self.scratch_expect_small_gib,
            "fast": self.scratch_expect_small_gib,
            "medium-4c": self.scratch_expect_medium_gib,
        }[klass]
        return int(gib * GIB)

    def scratch_check(self):
        """A bad scratch setting is an error at start, not a daemon that quietly gives nobody scratch."""
        sizes = [
            self.scratch_small_gib,
            self.scratch_medium_gib,
            self.scratch_large_gib,
            self.scratch_total_gib,
            self.scratch_floor_gib,
            self.scratch_tmpfs_floor_gib,
            self.scratch_expect_small_gib,
            self.scratch_expect_medium_gib,
            self.scratch_expect_large_gib,
        ]
        if any(v < 0 for v in sizes) or self.scratch_psi_max <= 0:
            raise ValueError(
                "FCD_SCRATCH_* sizes cannot be negative and FCD_SCRATCH_PSI_MAX must be positive"
            )
        # Whatever the flag says: the startup sweep reads this directory with scratch off too, so a rollback leaves no RAM behind.
        # Judged by where the path really points ("//run", "/var/run" and "/run/./" are /run), and never a top-level
        # directory or a tmpfs other programs share.
        where = os.path.realpath(self.scratch_dir)
        if (
            not os.path.isabs(self.scratch_dir)
            or where.count("/") < 2
            or where in SHARED_TMPFS_DIRS
        ):
            raise ValueError("FCD_SCRATCH_DIR must be a dedicated absolute directory")
        if self.scratch and self.scratch_sweep_s <= 0:
            raise ValueError("FCD_SCRATCH_SWEEP_S must be positive")
        if self.scratch and self.scratch_mount and self.scratch_total_gib <= 0:
            # tmpfs reads size=0 as no limit, which would take away the one bound on all scratch together
            raise ValueError("FCD_SCRATCH_TOTAL_GIB must be positive")

    @property
    def cache_classes(self):
        """The classes whose jobs give file cache back. A name that is not a class is a ValueError."""
        names = [n.strip() for n in self.cache_giveback_classes.split(",") if n.strip()]
        if not names or not set(names) <= set(CLASSES):
            raise ValueError(
                f"FCD_CACHE_GIVEBACK_CLASSES must list classes from {sorted(CLASSES)}"
            )
        return frozenset(names)

    def admit_memory_basis_check(self):
        """An unknown basis stops fcd at startup rather than quietly admitting on one it did not ask for."""
        if self.admit_memory_basis not in ADMIT_MEMORY_BASES:
            raise ValueError(
                f"FCD_ADMIT_MEMORY_BASIS must be one of {', '.join(ADMIT_MEMORY_BASES)},"
                f" not {self.admit_memory_basis!r}"
            )

    def cache_giveback_check(self):
        """Reject bad headroom at startup even when off; other settings are checked only when enabled."""
        _cache_headroom_gib(self.cache_giveback_cap_headroom_gib)
        overrides = self.cache_giveback_cap_headroom_gib_by_class
        name = "FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB_BY_CLASS"
        if not isinstance(overrides, dict) or not set(overrides) <= set(CLASSES):
            raise ValueError(
                f"{name} must be a JSON object with classes from {sorted(CLASSES)}"
            )
        for klass, gib in overrides.items():
            if (
                isinstance(gib, bool)
                or not isinstance(gib, (int, float))
                or not 0.125 <= gib <= 64
            ):
                raise ValueError(
                    f"{name}[{klass!r}] must be a finite number from 0.125 to 64"
                )
        if not self.cache_giveback:
            return
        self.cache_classes
        if self.cache_giveback_mode not in ("cap", "drop"):
            raise ValueError("FCD_CACHE_GIVEBACK_MODE must be cap or drop")
        # the same ranges the guest agent accepts (CACHE_INTERVAL_S and CACHE_HEADROOM_BYTES there)
        for name, seconds in (
            ("CAP_INTERVAL_S", self.cache_giveback_cap_interval_s),
            ("DROP_INTERVAL_S", self.cache_giveback_drop_interval_s),
        ):
            if not 0.1 <= seconds <= 3600:
                raise ValueError(
                    f"FCD_CACHE_GIVEBACK_{name} must be from 0.1 to 3600 seconds"
                )

    def cache_giveback_fields(self, klass=None):
        """What the guest agent is told: the mode and what that mode needs."""
        if self.cache_giveback_mode == "cap":
            headroom = self.cache_giveback_cap_headroom_gib_by_class.get(
                klass, self.cache_giveback_cap_headroom_gib
            )
            return {
                "mode": "cap",
                "interval_s": self.cache_giveback_cap_interval_s,
                "headroom_bytes": int(headroom * GIB),
            }
        return {"mode": "drop", "interval_s": self.cache_giveback_drop_interval_s}

    @property
    def snapshot_root(self):
        return Path(self.snapshots) if self.snapshots else self.root / "snapshots"

    def warm_base(self, klass):
        return {
            "small": self.warm_small,
            "medium": self.warm_medium,
            "large": self.warm_large,
            "medium-lite": 0,
            "fast": self.warm_fast,
            "medium-4c": 0,
        }[klass]


@dataclasses.dataclass(frozen=True)
class Slot:
    index: int
    tap: str
    gateway: str
    guest_ip: str
    mac: str
    cid: int

    @property
    def network(self):
        return ipaddress.ip_network(self.gateway + "/30", strict=False)


def build_slots(cfg):
    """Every candidate /30 of the pool; the host drops the ones it cannot use."""
    base = ipaddress.ip_network(cfg.subnet, strict=True)
    first = cfg.slot_offset
    if not (
        first >= 0 and cfg.slots >= 1 and (first + cfg.slots) * 4 <= base.num_addresses
    ):
        raise ValueError("pool_does_not_fit_subnet")
    slots = []
    for index in range(cfg.slots):
        start = base.network_address + (first + index) * 4
        gateway, guest = start + 1, start + 2
        slots.append(
            Slot(
                index=index,
                tap=f"{TAP_PREFIX}{index:03d}",
                gateway=str(gateway),
                guest_ip=str(guest),
                # Locally administered unicast MAC derived from the guest IP.
                mac="02:fc:" + ":".join(f"{b:02x}" for b in guest.packed),
                cid=cfg.cid_base + index,
            )
        )
    return slots


# -------------------------------------------------------------------------- VMs


class SnapshotRefused(Exception):
    """A class snapshot cannot be used; the message is a short reason code."""


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """A class snapshot as its manifest describes it (see firecracker_image_snapshot.py)."""

    klass: str
    dir: Path
    template_id: str  # the ci.fc_id the guest was booted with; restored guests keep it
    vsock_name: str  # the vsock UDS path baked into vmstate, relative to the VMM's cwd
    firecracker: str
    files: dict  # name -> (sha256, logical bytes)
    # name -> (device, inode, size, mtime) as read; None for a snapshot that is not tracked.
    stamp: dict | None = None
    # The resolvers the template guest booted with (its ci.fc_dns): a restored guest already has them.
    dns: tuple = ()
    # Capacity of the scratch drive baked into vmstate, 0 for a snapshot built without one.
    scratch_bytes: int = 0
    generation: str | None = None
    image_manifest_sha256: str | None = None
    # (vCPUs, guest GiB) the manifest declares, which vmstate fixes: what a VM restored from it has.
    shape: tuple | None = None

    def path(self, name):
        return self.dir / SNAPSHOT_FILES[name]

    def unchanged(self):
        """False once any of the three files is no longer the one that was read and hashed
        (an installer swapped the class directory under a running daemon)."""
        if self.stamp is None:
            return True
        try:
            return all(file_stamp(self.path(n)) == self.stamp[n] for n in self.stamp)
        except OSError:
            return False


def file_stamp(path):
    return info_stamp(os.stat(path))


def info_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


# Opening a name another user may control: never through a link, never blocking on a FIFO, never inherited.
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
MANIFEST_MAX_BYTES = 1 << 20


def read_file_at(dir_fd, name, limit):
    """The bytes of regular file `name` in the open folder `dir_fd`, opened without following a link.
    OSError when it cannot be opened or is not a regular file, ValueError when it is over `limit` bytes."""
    fd = os.open(name, READ_FLAGS, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", name)
        if info.st_size > limit:
            raise ValueError(f"{name} is over {limit} bytes")
        data = os.pread(fd, limit + 1, 0)
        if len(data) > limit:
            raise ValueError(f"{name} is over {limit} bytes")
        return data
    finally:
        os.close(fd)


# snapshot_stage imports only from <root>/snapshots.refresh-<name>: an image refresh makes that folder as root in
# fcd's root, which only root may write, and fills it with `cp -a` (copying a build folder's `.` even gives the folder
# itself the build folder's owner), so what is inside may belong to the builder's user and is read accordingly.
STAGE_INPUT = re.compile(r"snapshots\.refresh-[A-Za-z0-9._-]{1,200}\Z")


def open_stage_input(root, path):
    """Descriptor of a snapshot_stage input: exactly <root>/snapshots.refresh-<name> (STAGE_INPUT), a folder
    reached without following a link, in a root owned by this user and writable by no one else, and itself not
    writable by everyone. SnapshotRefused with the reason otherwise. The caller closes it."""
    path = Path(path)
    if path.parent != Path(root) or not STAGE_INPUT.fullmatch(path.name):
        raise SnapshotRefused("stage_input_outside_staging")
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        info = os.fstat(root_fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise SnapshotRefused("stage_root_not_owned")
        try:
            fd = os.open(path.name, DIR_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            raise SnapshotRefused("stage_input_missing") from None
        except OSError:  # ELOOP or ENOTDIR: a link, or not a folder
            raise SnapshotRefused("stage_input_not_a_folder") from None
    finally:
        os.close(root_fd)
    if os.fstat(fd).st_mode & 0o002:
        os.close(fd)
        raise SnapshotRefused("stage_input_world_writable")
    return fd


def open_stage_class(root, directory):
    """Descriptor of class folder `directory` of a staged input (open_stage_input), each component opened
    without following a link. SnapshotRefused with the reason otherwise; the caller closes it."""
    directory = Path(directory)
    input_fd = open_stage_input(root, directory.parent)
    try:
        return os.open(directory.name, DIR_FLAGS, dir_fd=input_fd)
    except FileNotFoundError:
        raise SnapshotRefused("snapshot_missing") from None
    except OSError:
        raise SnapshotRefused("snapshot_dir_not_a_folder") from None
    finally:
        os.close(input_fd)


def seal_file(path, mode):
    """Set `path`'s mode on its descriptor, opened without following a link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def read_snapshot(directory, klass, firecracker_version, shapes=None, dir_fd=None):
    """The class's snapshot, if its manifest is coherent with this daemon and VMM.

    `shapes`: the (vCPUs, GiB) the manifest may declare (None: the class's CLASSES shape alone).
    `dir_fd`: the class folder, already open (a staged input another user may own): every name in it is then
    read relative to it and never through a link, and `directory` only names it.
    Cheap (one small file and the sizes of three): the hashes are checked separately
    because they read every byte. Raises SnapshotRefused with the reason."""
    directory = Path(directory)
    try:
        if dir_fd is None:
            manifest = json.loads((directory / "manifest.json").read_text())
        else:
            manifest = json.loads(read_file_at(dir_fd, "manifest.json", MANIFEST_MAX_BYTES))
    except FileNotFoundError:
        raise SnapshotRefused("snapshot_missing") from None
    except (OSError, ValueError):
        raise SnapshotRefused("manifest_unreadable") from None
    try:
        accepted = [CLASSES[klass]] if shapes is None else sorted(shapes)
        if (
            manifest["schema"] != 1
            or manifest["kind"] != "firecracker-snapshot"
            or manifest["class"] != klass
        ):
            raise SnapshotRefused("manifest_unexpected")
        declared = (manifest["vcpu_count"], manifest["mem_size_mib"])
        shape = next(
            ((vcpu, gib) for vcpu, gib in accepted if declared == (vcpu, gib * 1024)),
            None,
        )
        if shape is None:
            raise SnapshotRefused("manifest_class_shape_mismatch")
        have, want = manifest["firecracker"]["version"], firecracker_version
        if have != want:
            raise SnapshotRefused(f"firecracker_version_mismatch:{have}!={want}")
        baked = manifest["paths_baked_into_vmstate"]
        vsock = baked["vsock_uds_path"]
        if baked["drive_path_on_host"] != DRIVE_NAME or not (
            isinstance(vsock, str) and SAFE_NAME.fullmatch(vsock)
        ):
            raise SnapshotRefused("baked_paths_unsupported")
        scratch_bytes = 0
        if "scratch" in manifest or "scratch_drive_path_on_host" in baked:
            # The drive is in vmstate whether or not scratch is used, so a restore that cannot put a
            # file at its path would fail every time: refuse the class (it cold boots) rather than guess.
            declared = manifest.get("scratch")
            scratch_bytes = (
                declared.get("bytes") if isinstance(declared, dict) else None
            )
            if (
                not isinstance(declared, dict)
                or baked.get("scratch_drive_path_on_host") != SCRATCH_DRIVE_NAME
                or declared.get("kind") != "blk"
                or type(scratch_bytes) is not int
                or scratch_bytes < SCRATCH_MIN_BYTES
                or scratch_bytes % 4096
            ):
                raise SnapshotRefused("scratch_drive_unsupported")
        template_id = manifest["template"]["id"]
        if not (isinstance(template_id, str) and HEX32.fullmatch(template_id)):
            raise SnapshotRefused("template_id_unexpected")
        files, stamp = {}, {}
        for name, filename in SNAPSHOT_FILES.items():
            record = manifest["files"][name]
            digest, size = record["sha256"], record["logical_bytes"]
            if record["file"] != filename or not (
                isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}\Z", digest)
            ):
                raise SnapshotRefused("manifest_unexpected")
            try:
                info = (
                    (directory / filename).stat()
                    if dir_fd is None
                    else os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
                )
            except OSError:
                raise SnapshotRefused(f"{name}_missing") from None
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise SnapshotRefused(f"{name}_size_mismatch")
            files[name] = (digest, size)
            stamp[name] = info_stamp(info)
    except (KeyError, TypeError):
        raise SnapshotRefused("manifest_unexpected") from None
    boot_args = manifest["template"].get("boot_args")
    match = re.search(
        r"(?:\A|\s)ci\.fc_dns=([0-9.,]+)(?:\s|\Z)",
        boot_args if isinstance(boot_args, str) else "",
    )
    dns = tuple(match[1].split(",")) if match else ()
    return Snapshot(
        klass,
        directory,
        template_id,
        vsock,
        have,
        files,
        stamp,
        dns,
        scratch_bytes,
        image_manifest_sha256=manifest["image"].get("manifest_sha256")
        if isinstance(manifest.get("image"), dict)
        else None,
        shape=shape,
    )


def hash_file(path, stop=None):
    """Full sha256; shutdown interrupts between sequential reads, never returning a partial digest."""
    digest = hashlib.sha256()
    buffer = bytearray(HASH_CHUNK)
    view = memoryview(buffer)
    with open(path, "rb", buffering=0) as stream:
        with contextlib.suppress(AttributeError, OSError):
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_SEQUENTIAL)
        while True:
            if stop is not None and stop.is_set():
                raise concurrent.futures.CancelledError()
            count = stream.readinto(buffer)
            if not count:
                return digest.hexdigest()
            digest.update(view[:count])


def low_priority_io(function, *args):
    """Set only this verifier thread to Linux idle I/O priority, restoring it after work."""
    numbers = {"x86_64": (251, 252), "aarch64": (30, 31)}.get(os.uname().machine)
    if numbers is None:
        return function(*args)
    libc = ctypes.CDLL(None, use_errno=True)
    set_call, get_call = numbers
    previous = libc.syscall(get_call, 1, 0)  # IOPRIO_WHO_PROCESS, this thread
    changed = previous >= 0 and libc.syscall(set_call, 1, 0, 3 << 13) == 0
    try:
        return function(*args)
    finally:
        if changed:
            libc.syscall(set_call, 1, 0, previous)


class PinnedFile:
    """A file read into the page cache and locked there for as long as this object lives.

    The file is mapped read-only and mlock()ed, which reads every page in and makes it unevictable;
    a Firecracker that maps the same file MAP_PRIVATE finds its pages already resident. Where the
    kernel refuses the lock (a memory limit), the pages are read in anyway and `locked` is False:
    resident for now, but nothing keeps them there."""

    PROT_READ, MAP_SHARED = 1, 1

    def __init__(self, path):
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_longlong,
        ]
        libc.mlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        self.libc, self.size, self.address, self.error = (
            libc,
            os.stat(path).st_size,
            None,
            None,
        )
        fd = os.open(path, os.O_RDONLY)
        try:
            with contextlib.suppress(AttributeError, OSError):
                os.posix_fadvise(
                    fd, 0, 0, os.POSIX_FADV_WILLNEED
                )  # start the reads now
            address = libc.mmap(None, self.size, self.PROT_READ, self.MAP_SHARED, fd, 0)
        finally:
            os.close(fd)
        if address in (None, ctypes.c_void_p(-1).value):
            raise OSError(ctypes.get_errno(), "mmap")
        if libc.mlock(address, self.size) == 0:
            self.address = address
        else:
            self.error = os.strerror(ctypes.get_errno())
            libc.munmap(address, self.size)
            hash_file(
                path
            )  # the same sequential read, kept for its side effect on the cache
        self.locked = self.address is not None

    def close(self):
        address, self.address = self.address, None
        if address is not None:
            self.libc.munmap(address, self.size)
        self.locked = False


class ApiError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(code)
        self.code, self.detail = code, str(detail)[:2048]


def firecracker_version(banner):
    """The version (`v1.17.0`) in `firecracker --version`'s output, or HostError when the output is not a
    Firecracker banner or names a version older than FIRECRACKER_MIN_VERSION."""
    words = (banner or "").split("\n")[0].split()
    if len(words) != 2 or words[0] != "Firecracker":
        raise HostError("unexpected_banner")
    version = words[1]
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)(?:[-+.][0-9A-Za-z.+-]*)?", version)
    if match is None:
        raise HostError("unexpected_version:" + version[:40])
    if tuple(int(part) for part in match.groups()) < FIRECRACKER_MIN_VERSION:
        minimum = "v" + ".".join(map(str, FIRECRACKER_MIN_VERSION))
        raise HostError(
            f"firecracker_too_old:{version}<{minimum}: Firecracker {version} is affected by "
            f"{FIRECRACKER_ADVISORY}; install {minimum} or later"
        )
    return version


class HostError(Exception):
    """A host effect failed; the message is safe to log and return."""


# Independently allowlist guest evidence. fcd and the guest ship separately.
RUNNER_PHASE_MARKER = Path(NAMES.fcd_env_file + ".runner-phases")
RUNNER_PHASES = {name: name for name in (
    "queue_shutdown", "queue_signal", "background_stopped",
    "console_draining", "console_drained", "files_draining", "files_drained",
    "results_draining", "results_drained", "timeline_draining", "timeline_drained",
    "queues_drained", "queue_error", "completion_attempt", "run_service_retry_error",
    "completion_error", "worker_exit",
)}


_PhaseMetadata = collections.namedtuple(
    "_PhaseMetadata", "st_dev st_ino st_ctime_ns st_mode st_uid st_nlink"
)


def _phase_metadata(path):
    # Linux openat2, metadata only. Do not cross into a possibly remote
    # settings mount, follow links, trigger a device open or wait on a cache miss.
    statx = {"x86_64": 332, "aarch64": 291}.get(os.uname().machine)
    if sys.platform != "linux" or statx is None:
        raise OSError
    resolve = 0x01 | 0x04 | 0x20  # NO_XDEV | NO_SYMLINKS | CACHED
    how = (ctypes.c_uint64 * 3)(os.O_PATH | os.O_CLOEXEC, 0, resolve)
    syscall = ctypes.CDLL(None).syscall
    fd = syscall(437, -100, os.fsencode(path), how, ctypes.sizeof(how))
    if fd < 0:
        raise OSError
    try:
        # Path resolution and attribute caching are independent. Request only
        # cached attributes of the pinned inode, without a libc fstat fallback.
        flags = 0x1000 | 0x4000  # AT_EMPTY_PATH | AT_STATX_DONT_SYNC
        mask = 0x18F  # TYPE | MODE | NLINK | UID | CTIME | INO
        data = ctypes.create_string_buffer(256)  # Linux UAPI struct statx (linux/stat.h)
        if syscall(statx, fd, b"", flags, mask, data) or struct.unpack_from("=I", data)[0] & mask != mask:
            raise OSError
        nlink, uid = struct.unpack_from("=II", data, 16)
        mode, = struct.unpack_from("=H", data, 28)
        ino, = struct.unpack_from("=Q", data, 32)
        sec, ns = struct.unpack_from("=qI", data, 96)
        major, minor = struct.unpack_from("=II", data, 136)
        return _PhaseMetadata(os.makedev(major, minor), ino, sec * 1_000_000_000 + ns, mode, uid, nlink)
    finally:
        os.close(fd)


def _phase_directories():
    identities = []
    for directory in reversed(RUNNER_PHASE_MARKER.parents):
        info = _phase_metadata(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return None
        identities.append((info.st_dev, info.st_ino, info.st_ctime_ns))
    return identities


def runner_phase_marker():
    """Require a stable, root-controlled directory chain across the leaf lookup."""
    try:
        directories = _phase_directories()
        if directories is None:
            return None
        marker = _phase_metadata(RUNNER_PHASE_MARKER)
        if (stat.S_ISREG(marker.st_mode) and marker.st_uid == 0
                and marker.st_nlink == 1 and not marker.st_mode & 0o022
                and _phase_directories() == directories):
            return marker.st_dev, marker.st_ino, marker.st_ctime_ns
    except Exception:  # noqa: BLE001 - any metadata failure disables this optional observation
        pass
    return None


def _status_reply(frame):
    """A deeply nested or enormous integer in phases must not hide terminal status."""
    try:
        return json.loads(frame)
    except json.JSONDecodeError:
        raise  # invalid envelope
    except (RecursionError, ValueError):
        pass

    # Only on decoder resource limits, locate result.phases in the bounded
    # frame, skipping quoted strings (including escapes). Never salvage an
    # invalid envelope or discard a required field. The usual identity and
    # operation checks still apply to the decoded reply.
    text = frame.decode(json.detect_encoding(frame))
    path, key, pos = [], None, 0
    envelope, kept_from = [], 0
    while pos < len(text):
        char = text[pos]
        if char == '"':
            key, pos = json.decoder.scanstring(text, pos + 1)
            continue
        if char == ":" and len(path) == 2 and path[1] == "result" and key == "phases":
            start = json.decoder.WHITESPACE.match(text, pos + 1).end()
            if text.startswith(("[", "{"), start):
                end = _phase_value_end(text, start)
            else:
                _, end = json.JSONDecoder(parse_int=str).raw_decode(text, start)
            # Drop all occurrences in one pass, even with duplicate JSON keys.
            envelope.extend((text[kept_from:start], "null"))
            kept_from = pos = end
            key = None
            continue
        if char in "[{":
            path.append(key)
            key = None
        elif char in "]}":
            if not path:
                break
            path.pop()
        pos += 1
    if not envelope:
        raise ValueError
    envelope.append(text[kept_from:])
    return json.loads("".join(envelope))


def _phase_value_end(text, start):
    # Validate the discarded value with the normal JSON decoder, one level
    # at a time. Substitute null for children and validate all shallow pieces
    # together, avoiding Python recursion and integer conversion.
    levels, pieces = [], []
    pos = start
    while pos < len(text):
        char = text[pos]
        if char == '"':
            _, pos = json.decoder.scanstring(text, pos + 1)
            continue
        if char in "[{":
            if levels:
                levels[-1].extend((text[start:pos], "null"))
            levels.append([])
            start = pos
        elif char in "]}":
            level = levels.pop()
            level.append(text[start:pos + 1])
            pieces.append("".join(level))
            start = pos + 1
            if not levels:
                json.loads("[" + ",".join(pieces) + "]", parse_int=str)
                return start
        pos += 1
    raise ValueError


def validated_runner_phases(raw, age):
    """Reject a bad batch as a unit, without touching the rest of status."""
    if type(raw) is not list or not 1 <= len(raw) <= 32:
        return None
    now = int(time.time())
    # Guest wall clock, whole seconds in epoch ms. Allow five seconds of skew.
    earliest = (now - int(age) - 5) * 1000
    phases = []
    for pair in raw:
        if type(pair) is not list or len(pair) != 2:
            return None
        name, when = pair
        if (type(name) is not str or name not in RUNNER_PHASES
                or type(when) is not int or when % 1000
                or not earliest <= when <= (now + 5) * 1000):
            return None
        phases.append([RUNNER_PHASES[name], when])
        earliest = when
    return phases


class VM:
    def __init__(self, cfg, klass, slot, now, snapshot=None, vm_id=None):
        self.id = vm_id or uuid.uuid4().hex
        self.klass, self.slot = klass, slot
        # A cold boot's shape is the configured one; use_snapshot gives a restore its snapshot's.
        self.cold_shape = cfg.shape(klass)
        self.vcpu, self.memory_gib = self.cold_shape
        self.state = "creating"
        self.created = now
        self.pid = None
        self.phases = {}
        self.exited = asyncio.Event()
        self.gone = asyncio.Event()
        self.destroy_task = None
        self.destroy_attempts = 0
        self.timer = None
        self.dir = cfg.root / "vms" / self.id
        self.disk = self.dir / DRIVE_NAME
        self.host_dir = cfg.root / VM_HOST_DIR / self.id  # root's, never the VM user's (VM_HOST_DIR)
        self.config = self.host_dir / "config.json"
        self.console = self.host_dir / "console.log"
        self.console_identity = None  # (device, inode) of the console.log fcd made, once made
        self.unit = UNIT_PREFIX + self.id + ".service"
        self.runner_name = "fc-ci-" + self.id
        self.runner = None  # last runner status result once assigned
        self.monitor = None
        self.build = None  # the one task that creates this VM; destroy cancels it
        self.idle_timer = None
        self.disk_source = (
            None  # 'spare' (pre-made clone) or 'reflink' (made on demand)
        )
        self.snapshot_ref = (
            None  # held until the VMM and all its in-flight work are gone
        )
        self.snapshot_probe = False  # an operator probe, never offered to the scheduler
        # A cold boot's image: `image_name` names a staged image for an image_test_create (None: the image that is
        # current when the clone starts). The clone records the folder the VMM boots from and holds the image's
        # shards (`image_ref`) until destruction has proved the VM gone.
        self.image_name = None
        self.image_dir = None
        self.image_ref = None
        self.standby = False  # a VMM started ahead of time, taken by a create
        self.warm = False  # waiting in the warm pool, unassigned
        self.warm_hit = False  # taken from the warm pool by a create
        self.warm_since = None
        self.restore_error = (
            None  # why a restore was skipped or failed (then cold booted)
        )
        # RAM scratch (FCD_SCRATCH). `scratch_want` is the capacity admission granted this VM (0: none),
        # `scratch_size` the capacity of the drive that is attached to it (a restored VM has the snapshot's
        # drive whether or not it was granted), `scratch_file` the tmpfs file behind it when there is one,
        # `scratch_state` how it ended: pending, on, or off:<why>, and `scratch_done` that the guest was told.
        self.scratch_file = Path(cfg.scratch_dir) / self.id
        self.scratch_want = self.scratch_size = 0
        self.scratch_tmpfs = False
        self.scratch_released = False  # its file was removed: it holds no RAM and can write none (until re-attached)
        self.scratch_state = None
        self.scratch_done = False
        self.use_snapshot(snapshot)

    def use_snapshot(self, snapshot):
        """Prepare for a restore from `snapshot`, or (None) for a cold boot.

        The id the guest agent expects in every request (its ci.fc_id) is per VM: a cold
        boot gets the VM's id on its command line, while a restored guest keeps its
        template's id until `reidentify` gives it the VM's. A snapshot also fixes the
        vsock path inside the VM's directory."""
        self.snapshot = snapshot
        self.standby = False
        # vmstate fixes a restored VM's vCPUs and memory: its shape is the snapshot's, whatever is configured now.
        self.vcpu, self.memory_gib = (
            snapshot.shape
            if snapshot is not None and snapshot.shape is not None
            else self.cold_shape
        )
        self.guest_id = self.id if snapshot is None else snapshot.template_id
        self.vsock = self.dir / ("v.sock" if snapshot is None else snapshot.vsock_name)
        self.reidentified = False
        self.runner_phases_capable = False
        self.runner_phase_marker, self.runner_phases = None, []
        self.identity = None  # what the guest reported when it applied its new identity
        self.pid = None
        self.exited = asyncio.Event()
        # The drive list differs between a cold boot and a restore, so what was attached and told is redone.
        self.scratch_size, self.scratch_done, self.scratch_tmpfs = 0, False, False
        self.scratch_released = False
        # File-cache give-back (FCD_CACHE_GIVEBACK): `cache_state` how it ended (None until the guest was told, then on or
        # off:<why>), `cache_done` that the guest was told, `cache_stats` what the guest last reported of its work. A cold boot
        # after a failed restore is a different guest agent, so what was told is redone.
        self.cache_state, self.cache_done, self.cache_stats = None, False, None

    def runner_phases_active(self):
        # Only assignment can enroll a VM. Revocation is permanent for this job.
        if self.runner_phase_marker is None:
            return False
        if runner_phase_marker() == self.runner_phase_marker:
            return True
        self.runner_phase_marker, self.runner_phases = None, []
        return False


def boot_args(cfg, vm):
    return (
        "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw rootfstype=ext4 "
        f"net.ifnames=0 ci.fc_id={vm.guest_id} ci.fc_ip={vm.slot.guest_ip}/30 "
        f"ci.fc_gateway={vm.slot.gateway} ci.fc_dns={','.join(DNS)} "
        f"ci.fc_job_seconds={cfg.job_seconds}"
    )


def vm_config(cfg, vm, kernel, initrd=None):
    """Firecracker --config-file contents; same device shape as the legacy pool."""
    config = {
        "boot-source": {
            "kernel_image_path": str(kernel),
            "boot_args": boot_args(cfg, vm),
        },
        "drives": [
            {
                "drive_id": "rootfs",
                # Relative to the VMM's working directory (vm.dir): snapshots
                # record this path and Firecracker cannot override it on load.
                "path_on_host": vm.disk.name,
                "is_root_device": True,
                "is_read_only": False,
            }
        ],
        "machine-config": {
            "vcpu_count": vm.vcpu,
            "mem_size_mib": vm.memory_gib * 1024,
            "smt": False,
        },
        "network-interfaces": [
            {"iface_id": "eth0", "host_dev_name": vm.slot.tap, "guest_mac": vm.slot.mac}
        ],
        "vsock": {"guest_cid": vm.slot.cid, "uds_path": str(vm.vsock)},
        # Same values as snapshot templates, so restored and cold-booted guests match.
        "balloon": dict(BALLOON),
    }
    if initrd is not None:
        config["boot-source"]["initrd_path"] = str(initrd)
    if vm.scratch_size and vm.snapshot is None:
        # Second, so the root device stays vda and the scratch drive is vdb. A restored VM has this drive
        # from its snapshot (SCRATCH_DRIVE_NAME), where it cannot be added.
        config["drives"].append(
            {
                "drive_id": SCRATCH_DRIVE_ID,
                "path_on_host": str(vm.scratch_file),
                "is_root_device": False,
                "is_read_only": False,
            }
        )
    return config


# ------------------------------------------------------------------- host effects


class CommandError(HostError):
    pass


class RestoreFailed(HostError):
    """Restoring this VM cannot succeed by retrying; `code` names why (it is returned to the caller)."""

    def __init__(self, code, detail=""):
        super().__init__(code + (":" + detail if detail else ""))
        self.code, self.detail = code, detail


class GuestRefused(HostError):
    """The guest agent answered ok:false; code is its fixed error string."""

    def __init__(self, code):
        super().__init__("guest_refused:" + code)
        self.code = code


async def run_command(argv, *, input=None, timeout=60, check=True):
    """Run argv with a fixed environment; kills the child on timeout or cancel."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE
        if input is not None
        else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": SAFE_PATH, "LC_ALL": "C"},
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(input), timeout)
    except BaseException as e:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        if isinstance(e, asyncio.TimeoutError):
            raise CommandError(f"timeout:{Path(argv[0]).name}") from None
        raise
    if check and proc.returncode:
        raise CommandError(
            f"failed:{Path(argv[0]).name}:{proc.returncode}:{err.decode(errors='replace')[:300].strip()}"
        )
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


# A file fcd makes in a folder: always a new name, never through a link, never inherited by a child.
NEW_FILE_FLAGS = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def ficlone(src, dst, mode=0o600):
    """Reflink src (a path, or a descriptor open for reading, which stays open) to a new file dst; never falls
    back to copying (cp --reflink=always)."""
    src_fd = src if isinstance(src, int) else os.open(src, os.O_RDONLY | os.O_CLOEXEC)
    try:
        dst_fd = os.open(dst, NEW_FILE_FLAGS | os.O_WRONLY, mode)
        try:
            fcntl.ioctl(dst_fd, FICLONE, src_fd)
        except BaseException:
            os.close(dst_fd)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(dst)
            raise
        os.close(dst_fd)
    finally:
        if src_fd is not src:
            os.close(src_fd)


async def open_vm_socket(path, **kwargs):
    """asyncio.open_unix_connection to a socket in a VM's folder, which the VM user owns. The name is opened
    with O_PATH|O_NOFOLLOW and must be a socket, and the connect goes through /proc/self/fd to that inode: a link
    the VM user put in its place is never followed to another service's socket. FileNotFoundError while the
    VMM has not made it yet; ConnectionRefusedError for anything that is not a socket."""
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "not a socket", str(path))
        return await asyncio.open_unix_connection(f"/proc/self/fd/{fd}", **kwargs)
    finally:
        os.close(fd)


# ---------------------------------------------------------------- the trash
# sweep sets old VM folders, shards and spares aside in <root>/trash by rename; purge_trash_dir
# deletes them later. Neither ever follows a link: the trash is opened from the root with
# O_NOFOLLOW, everything below it is reached relative to an open folder, and only unlinkat and
# rmdir(AT_REMOVEDIR) relative to that folder remove anything. A folder on another mount, a device,
# an unknown type, or anything that changed between its check and its use is left and reported.

TRASH = "trash"
TRASH_DEPTH = 64  # deeper folders are left: every level holds one open descriptor
TRASH_LOG_ITEMS = 50  # left or failed items logged by name per purge; the rest are counted
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
RENAME_NOREPLACE = 1


class TrashUnsafe(Exception):
    """The trash folder is missing a check (a link, not a folder, wrong owner or mode, another mount)."""


def mount_id(fd):
    """The mount an open descriptor is on (`mnt_id` in /proc/self/fdinfo), or None when it cannot be read."""
    try:
        with open(f"/proc/self/fdinfo/{fd}") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key == "mnt_id":
                    return int(value)
    except (OSError, ValueError):
        return None
    return None


def rename_noreplace(src_dir_fd, src, dst_dir_fd, dst):
    """renameat2(RENAME_NOREPLACE): moves the name itself (never through a link in it) and never
    replaces an existing destination."""
    libc = ctypes.CDLL(None, use_errno=True)
    call = libc.renameat2
    call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if call(src_dir_fd, os.fsencode(src), dst_dir_fd, os.fsencode(dst), RENAME_NOREPLACE):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def open_trash(root, create):
    """(descriptor, mount id) of <root>/trash, opened without following a link, owned by this
    user, not writable by group or others, and on the root's own mount. FileNotFoundError when it
    does not exist and create is false; TrashUnsafe for any failed check. The caller closes it."""
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if create:
            with contextlib.suppress(FileExistsError):
                os.mkdir(TRASH, 0o700, dir_fd=root_fd)
        try:
            fd = os.open(TRASH, DIR_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            raise
        except OSError as e:  # ENOTDIR (or ELOOP): a link or not a folder
            raise TrashUnsafe("not_a_folder:" + errno.errorcode.get(e.errno, str(e.errno))) from None
        try:
            st = os.fstat(fd)
            if st.st_uid != os.geteuid():
                raise TrashUnsafe("owner:%d" % st.st_uid)
            if st.st_mode & 0o022:
                raise TrashUnsafe("mode:%o" % stat.S_IMODE(st.st_mode))
            trash_mount, root_mount = mount_id(fd), mount_id(root_fd)
            if trash_mount is None or root_mount is None:
                raise TrashUnsafe("mount_unknown")
            if trash_mount != root_mount:
                raise TrashUnsafe("mount_point")
        except BaseException:
            os.close(fd)
            raise
        return fd, trash_mount
    finally:
        os.close(root_fd)


class TrashPurge:
    """One purge of the trash: what it removed, left, failed on or did not reach, and why."""

    class Stopped(Exception):
        pass

    def __init__(self, stop):
        self.stop = stop
        self.trees = self.removed = self.not_reached = 0
        self.left, self.failed = [], []  # (path inside the trash, reason)
        self.links = []  # top-level links removed, by their own name
        self.error = None  # why the purge could not start or list the trash

    @property
    def complete(self):
        return not (self.error or self.left or self.failed or self.not_reached)

    def summary(self):
        return {
            "trees": self.trees,
            "removed": self.removed,
            "left": len(self.left),
            "failed": len(self.failed),
            "not_reached": self.not_reached,
            "complete": self.complete,
            **({"error": self.error} if self.error else {}),
        }

    def run(self, root):
        try:
            trash_fd, self.mount = open_trash(root, create=False)
        except FileNotFoundError:
            return self
        except (TrashUnsafe, OSError) as e:
            self.error = "trash_unsafe:" + (str(e) if isinstance(e, TrashUnsafe) else _errname(e))
            log("trash_unsafe", reason=self.error)
            return self
        try:
            try:
                names = sorted(os.listdir(trash_fd))
            except OSError as e:
                self.error = "list_failed:" + _errname(e)
                return self
            for i, name in enumerate(names):
                try:
                    if self.remove(trash_fd, name, name, 0):
                        self.trees += 1
                except self.Stopped:
                    self.not_reached = len(names) - i
                    break
        finally:
            os.close(trash_fd)
            for kind, items in (("trash_left", self.left), ("trash_purge_failed", self.failed)):
                for path, reason in items[:TRASH_LOG_ITEMS]:
                    log(kind, path=path, reason=reason)
                if len(items) > TRASH_LOG_ITEMS:
                    log(kind + "_more", count=len(items) - TRASH_LOG_ITEMS)
        return self

    def remove(self, dir_fd, name, path, depth):
        """Remove `name` in the open folder `dir_fd`; True once it is gone. Raises Stopped on shutdown."""
        if self.stop.is_set():
            raise self.Stopped()
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError as e:
            self.failed.append((path, "stat:" + _errname(e)))
            return False
        mode = st.st_mode
        if stat.S_ISDIR(mode):
            if not self.empty(dir_fd, name, path, depth, st):
                return False
            remove = lambda: os.rmdir(name, dir_fd=dir_fd)  # noqa: E731
        elif stat.S_ISLNK(mode) or stat.S_ISREG(mode) or stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode):
            # unlinkat removes the name only: it never follows a link and refuses a folder
            remove = lambda: os.unlink(name, dir_fd=dir_fd)  # noqa: E731
        else:
            self.left.append((path, "type:%o" % stat.S_IFMT(mode)))
            return False
        # A folder at the top of the trash is removed with itself held open (as SystemHost._remove_tree does): its
        # inode's last iput, where XFS can throttle a delete, then comes at the close, with trash/ unlocked, so a
        # rename into the trash or into vms/ never waits on it.
        held = None
        if depth == 0 and stat.S_ISDIR(mode):
            with contextlib.suppress(OSError):
                held = os.open(name, DIR_FLAGS, dir_fd=dir_fd)
        try:
            remove()
        except FileNotFoundError:
            return True
        except OSError as e:
            self.failed.append((path, _errname(e)))
            return False
        finally:
            if held is not None:
                os.close(held)
        self.removed += 1
        if depth == 0 and stat.S_ISLNK(mode):
            self.links.append(name)
            log("trash_link_removed", name=name)
        return True

    def empty(self, dir_fd, name, path, depth, st):
        """Empty the folder `name`, opened without following a link, if it is the folder that was
        checked and on the trash's own mount. True when everything in it is gone."""
        if depth >= TRASH_DEPTH:
            self.left.append((path, "too_deep"))
            return False
        try:
            fd = os.open(name, DIR_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            return True
        except OSError as e:  # ELOOP or ENOTDIR: replaced since it was checked
            self.left.append((path, "open:" + _errname(e)))
            return False
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                self.left.append((path, "replaced"))
                return False
            mount = mount_id(fd)
            if mount is None:
                self.left.append((path, "mount_unknown"))
                return False
            if mount != self.mount:
                self.left.append((path, "mount_point"))
                return False
            try:
                children = sorted(os.listdir(fd))
            except OSError as e:
                self.failed.append((path, "list:" + _errname(e)))
                return False
            clean = True
            for child in children:
                clean = self.remove(fd, child, path + "/" + child, depth + 1) and clean
            return clean
        finally:
            os.close(fd)


def _errname(e):
    return errno.errorcode.get(e.errno, str(e.errno)) if isinstance(e, OSError) else type(e).__name__


def fresh_dir(parent, name, mode):
    """A new, empty folder parent/name, never one that already exists (a path sweep could not set
    aside, or a link). Uses parent/name.<hex> instead when name is still taken, and logs it."""
    path = Path(parent) / name
    try:
        os.mkdir(path, mode)
        return path
    except FileExistsError:
        pass
    fresh = path.with_name(f"{name}.{uuid.uuid4().hex}")
    os.mkdir(fresh, mode)
    log("fresh_dir", taken=str(path), using=fresh.name)
    return fresh


def purge_trash_dir(root, stop):
    """Delete what sweep set aside in <root>/trash, one item at a time, giving up between names
    when `stop` is set. Never follows a link; returns the TrashPurge with its counts."""
    return TrashPurge(stop).run(root)


def same_device(a, b):
    """True when paths a and b are on one filesystem device, where a generation import must reflink."""
    return os.stat(a).st_dev == os.stat(b).st_dev


def render_firewall(slots, denied, pool_networks, host_service=None):
    """iptables-restore input for the static pool rules (one chain set for every slot).

    host_service is (address, ports): the one place on the host a VM may open TCP connections to."""
    lines = ["*filter"] + [f":{c} - [0:0]" for c in CHAINS["filter"]]
    for cidr in denied:
        lines.append(f"-A FCD-EGRESS -d {cidr} -j DROP")
    for dns in DNS:
        for proto in ("udp", "tcp"):
            lines.append(f"-A FCD-EGRESS -d {dns}/32 -p {proto} --dport 53 -j ACCEPT")
    lines += [
        "-A FCD-EGRESS -p tcp -m multiport --dports 80,443 -j ACCEPT",
        "-A FCD-EGRESS -j DROP",
    ]
    for s in slots:
        lines.append(f"-A FCD-FROM-VM -i {s.tap} ! -s {s.guest_ip}/32 -j DROP")
        lines.append(f"-A FCD-FROM-VM -i {s.tap} -m mac ! --mac-source {s.mac} -j DROP")
    lines.append("-A FCD-FROM-VM -j FCD-EGRESS")
    if host_service:
        address, ports = host_service
        lines.append(
            f"-A FCD-INPUT -i {TAP_PREFIX}+ -d {address}/32 -p tcp -m multiport --dports {','.join(map(str, ports))} -j ACCEPT"
        )
    lines += [
        f"-A FCD-INPUT -i {TAP_PREFIX}+ -j DROP",
        f"-A FCD-FORWARD -i {TAP_PREFIX}+ -j FCD-FROM-VM",
        f"-A FCD-FORWARD -o {TAP_PREFIX}+ -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        f"-A FCD-FORWARD -o {TAP_PREFIX}+ -j DROP",
        "COMMIT",
        "*nat",
        ":FCD-POSTROUTING - [0:0]",
    ]
    for net in pool_networks:
        # Routing chooses the live uplink; never NAT traffic heading to another VM.
        lines.append(f"-A FCD-POSTROUTING -s {net} ! -o {TAP_PREFIX}+ -j MASQUERADE")
    lines.append("COMMIT")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- thread pools, with accounting

# What each submission to a pool is, by the function it runs (low_priority_io by the function it wraps): call
# metrics counts busy workers by these, and a clone_slow event names what the workers ahead of a clone are doing.
IO_KINDS = {
    "_clone_into": "clone",
    "_restore_clone_into": "restore_clone",
    "_make_spare": "spare",
    "_make_restore_spare": "restore_spare",
    "_make_shards": "shards",
    "_image_shards": "shards",
    "_stabilize_serving": "stabilize",
    "rmtree": "rmtree",
    "_remove_tree": "rmtree",
    "_scratch_remove": "scratch_remove",
    "scratch_sweep": "scratch_sweep",
}
# vm.phases entries that are counts, not seconds: the clone pool's queued and running jobs when a clone was submitted.
# They ride in phases_ms because that is the one dict the scheduler copies into timelines.jsonl.
COUNT_PHASES = frozenset({"clone_depth", "clone_busy"})
DELETE_KINDS = frozenset({"rmtree", "rmtree_host", "rmtree_import", "scratch_remove", "scratch_sweep"})
# The files of a VM folder that hold its disk blocks: what a delete's bytes_pending reads, by name, never a walk.
VM_DISK_FILES = (DRIVE_NAME, "memory", "vmstate", SCRATCH_DRIVE_NAME)
CLONE_SLOW_S = 5.0  # a clone still unfinished this long is logged (clone_slow) with what it waits on
CLONE_SLOW_EVERY_S = 30.0  # at most one clone_slow event in this long
CLONE_SLOW_CAPTURE_S = 2.0  # a procfs capture that takes longer is logged without it
_io_job = threading.local()


def io_kind(fn, args=()):
    name = getattr(fn, "__name__", None) or type(fn).__name__
    if name == "low_priority_io" and args:
        return io_kind(args[0], args[1:])
    return IO_KINDS.get(name, name.lstrip("_"))


def current_io_job():
    """The IoJob the calling pool thread is running, or None outside one."""
    return getattr(_io_job, "job", None)


class IoJob:
    """One submission to a TrackedPool: what it is, for which VM, and when it was submitted, started and ended
    (time.monotonic), with the native id of the thread that ran it and, for a delete, the bytes it frees."""

    __slots__ = ("kind", "vm", "submitted", "started", "ended", "tid", "bytes")

    def __init__(self, kind, vm, submitted):
        self.kind, self.vm, self.submitted = kind, vm, submitted
        self.started = self.ended = self.tid = None
        self.bytes = 0


class TrackedPool(ThreadPoolExecutor):
    """A ThreadPoolExecutor that knows, for every submission (run_in_executor's included), what is queued and what
    is running on which thread. Observe-only: it changes nothing about how or when work runs, and it never reads
    the executor's private queue."""

    def __init__(self, max_workers, thread_name_prefix, clock=time.monotonic):
        super().__init__(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        self.workers, self.clock = max_workers, clock
        self.jobs_lock = threading.Lock()
        self.waiting = {}  # IoJob -> None, oldest first: submitted, not started (cancelled ones leave on done)
        self.running = {}  # native tid -> IoJob

    def submit(self, fn, /, *args, **kwargs):
        return self.track(io_kind(fn, args), None, fn, *args, **kwargs)[0]

    def track(self, kind, vm_id, fn, *args, **kwargs):
        """Submit fn(*args) as `kind` for `vm_id`; (future, IoJob)."""
        job = IoJob(kind, vm_id, self.clock())
        with self.jobs_lock:
            self.waiting[job] = None
        try:
            future = super().submit(self._run, job, fn, args, kwargs)
        except BaseException:
            self._unqueue(job)
            raise
        future.add_done_callback(lambda _: self._unqueue(job))  # a job cancelled before it ran
        return future, job

    def _unqueue(self, job):
        with self.jobs_lock:
            self.waiting.pop(job, None)

    def _run(self, job, fn, args, kwargs):
        job.tid, job.started = threading.get_native_id(), self.clock()
        with self.jobs_lock:
            self.waiting.pop(job, None)
            self.running[job.tid] = job
        _io_job.job = job
        try:
            return fn(*args, **kwargs)
        finally:
            _io_job.job = None
            job.ended = self.clock()
            with self.jobs_lock:
                self.running.pop(job.tid, None)

    def depth(self):
        """(queued, running) now."""
        with self.jobs_lock:
            return len(self.waiting), len(self.running)

    def snapshot(self):
        """(queued jobs oldest first, running jobs)."""
        with self.jobs_lock:
            return list(self.waiting), list(self.running.values())

    def report(self, backlog=False):
        """What call metrics shows of the pool; with `backlog`, the deletes in it, how old the oldest is, and what
        they will free (the bytes of each started delete's disk files, read once when it started, in its delete thread:
        a delete still queued is counted in `queued` and adds no bytes until it starts)."""
        now = self.clock()
        waiting, running = self.snapshot()
        out = {
            "workers": self.workers,
            "busy": len(running),
            "busy_by_kind": dict(sorted(collections.Counter(j.kind for j in running).items())),
            "queued": len(waiting),
            "oldest_queued_s": round(now - waiting[0].submitted, 3) if waiting else 0.0,
        }
        if backlog:
            queued = [j for j in waiting if j.kind in DELETE_KINDS]
            started = [j for j in running if j.kind in DELETE_KINDS]
            out["backlog"] = {
                "queued": len(queued),
                "running": len(started),
                "oldest_s": round(now - min(j.submitted for j in queued + started), 3) if queued or started else 0.0,
                "bytes_pending": sum(j.bytes for j in queued + started),
            }
        return out


def disk_bytes(dir_fd):
    """Bytes the disk files of the open VM folder `dir_fd` hold (st_blocks), each read by name: never a walk."""
    total = 0
    for name in VM_DISK_FILES:
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            total += st.st_blocks * 512
    return total


def _task_read(proc, tid, name, limit=4096):
    try:
        return (Path(proc) / "self" / "task" / str(tid) / name).read_bytes()[:limit].decode(errors="replace")
    except OSError as e:
        return "!" + _errname(e)


def _task_state(stat_text):
    """The one-letter state in /proc/<pid>/task/<tid>/stat (after the parenthesised name, which may hold spaces)."""
    rest = stat_text.rpartition(")")[2].split()
    return rest[0] if rest else "?"


def _stack_frames(stack_text, n=None):
    """Function names of /proc/.../stack lines (`[<0>] xfs_inodegc_queue+0x1/0x2`), innermost first."""
    frames = []
    for line in stack_text.splitlines():
        name = line.split("] ", 1)[-1].split("+", 1)[0].strip()
        if name:
            frames.append(name)
    return frames[:n] if n else frames


def clone_wait_capture(proc, job, pool):
    """What a late clone waits on, from procfs. Started: its own thread's state, wchan and kernel stack. Still
    queued: the pool's running workers counted by kind and state, with the top three frames of each D one.
    Runs in its own thread: a read that hangs or fails can never touch the clone."""
    if job.started is not None and job.ended is None and job.tid is not None:
        stat_text = _task_read(proc, job.tid, "stat")
        return {
            "tid": job.tid,
            "state": _task_state(stat_text) if not stat_text.startswith("!") else stat_text,
            "wchan": _task_read(proc, job.tid, "wchan", 256).strip(),
            "stack": _stack_frames(_task_read(proc, job.tid, "stack"), 32),
        }
    counts, stuck = collections.Counter(), collections.Counter()
    for worker in pool.snapshot()[1]:
        stat_text = _task_read(proc, worker.tid, "stat")
        state = _task_state(stat_text) if not stat_text.startswith("!") else "?"
        counts[worker.kind + ":" + state] += 1
        if state == "D":
            frames = _stack_frames(_task_read(proc, worker.tid, "stack"), 3)
            stuck[(worker.kind, " < ".join(frames))] += 1
    return {
        "workers": dict(sorted(counts.items())),
        "d_stacks": [
            {"kind": kind, "frames": frames, "count": n} for (kind, frames), n in stuck.most_common()
        ],
    }


async def off_loop(fn, *args, timeout):
    """fn(*args) in a new daemon thread, awaited for at most `timeout` s (TimeoutError past it). The thread is
    never joined: a read stuck in the kernel stays there, not in the event loop or any pool."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def settle(outcome, value):
        if not done.done():
            (done.set_result if outcome else done.set_exception)(value)

    def work():
        try:
            value = fn(*args)
        except BaseException as e:  # noqa: BLE001 - handed to the waiter
            with contextlib.suppress(RuntimeError):  # the loop is closed
                loop.call_soon_threadsafe(settle, False, e)
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(settle, True, value)

    threading.Thread(target=work, name="fcd-capture", daemon=True).start()
    return await asyncio.wait_for(done, timeout)


class SystemHost:
    """Real effects. Everything it creates is named so sweep() can prove ownership."""

    def __init__(
        self,
        cfg,
        run=run_command,
        cgroup_root=Path("/sys/fs/cgroup"),
        proc=Path("/proc"),
    ):
        self.cfg, self.run = cfg, run
        self.cgroup_root, self.proc = Path(cgroup_root), Path(proc)
        # The image new cold boots use (image_dir, its shards and its spare pool, swapped together under
        # image_switch_lock by an activation) and the one before it; every image fcd has shards for is in
        # image_sets, and image_refs counts the VMs cloned from each.
        self.image_name, self.image_previous = self._load_image_state()
        self.image_dir = cfg.root / "images" / self.image_name
        self.shards = []
        self.shard_dir = None
        self.image_sets = {}
        self.image_refs = collections.Counter()
        self.image_retired = 0
        self.image_lock = asyncio.Lock()
        self.image_switch_lock = threading.Lock()
        self.image_boot_ids = collections.deque(maxlen=1024)
        self.uid = self.gid = None
        self.pool = TrackedPool(cfg.clone_workers, "fcd-io")
        # Deletes have their own threads (Config.delete_pool): XFS can hold a delete for minutes in inode
        # inactivation, and one in the clone pool takes a thread every clone, spare and standby needs.
        self.deleter = (
            self.pool
            if cfg.delete_pool == "shared"
            else TrackedPool(cfg.delete_workers, "fcd-delete")
        )
        self.clone_slow_at = None  # loop time of the last clone_slow event (one per CLONE_SLOW_EVERY_S)
        self.watchers = {}
        # In-flight clone/start work per VM. A cancelled await does not stop a thread
        # or a systemd-run that already began, so destroy settles these first.
        self.steps = {}
        self.spare = collections.deque()
        self.loop = self.refill_wake = self.refill_task = None
        self._spare_n = 0
        # Snapshot restore: classes whose snapshot is verified and usable, why the others
        # are not, and a pool of (disk + memory) reflinks per class.
        self.snapshots, self.snapshot_status = {}, {}
        self.restore_spare = {k: collections.deque() for k in CLASSES}
        self.restore_sources = {}  # spare path -> the exact snapshot its files came from
        self.snapshot_files_lock = threading.RLock()
        self.snapshot_files_condition = threading.Condition(self.snapshot_files_lock)
        self.snapshot_readers = 0
        self.generation_lock = asyncio.Lock()
        self.staged, self.generations, self.previous = {}, {k: {} for k in CLASSES}, {}
        self.snapshot_refs = collections.Counter()
        self.snapshot_loads = set()
        self.firecracker_version = None
        self.startup_generation = "startup-" + uuid.uuid4().hex
        self.verifier = ThreadPoolExecutor(
            max_workers=max(1, cfg.verify_workers), thread_name_prefix="fcd-verify"
        )
        self.verify_stop = threading.Event()
        self.purger = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fcd-purge")
        self.purge_stop = threading.Event()
        self.verify_task = self.purge_task = None
        self.spare_dir = cfg.root / "spare"  # _make_shards makes it new on every start
        # Standby VMMs per class (VM objects with no slot yet) and the background work around them.
        self.standby = {k: collections.deque() for k in CLASSES}
        self.background = set()
        # Locked memory files per class, and whether any create is in flight (set by Fcd.start): the
        # background refills wait while one is, so a burst never competes with them for systemd.
        self.pins, self.pin = {}, PinnedFile
        self.busy = None
        # Which generation of guest agent an image has, learned from its first refusal. A cold boot
        # runs the installed image and a restore runs the snapshot's, which are not always the same
        # build, so each is learned apart: one old-agent cold boot must not make every restored
        # guest `prepare` (start Docker and run a smoke container, ~4 s) before it launches.
        self.agent_ops = {
            kind: {"ready": "ready", "runner": "start_runner"}
            for kind in ("cold", "restore")
        }
        # RAM scratch: the tmpfs is mounted and usable, why not, the ids that own a file in it (a file nobody
        # owns is an orphan) with the lock that makes a sweep and a create agree about that, and the sweep's task.
        self.scratch_ok, self.scratch_error = False, None
        self.scratch_owned, self.scratch_lock = set(), threading.Lock()
        self.scratch_task = None

    # -- startup / sweep

    async def setup(self, slots):
        c = self.cfg
        await self.sweep()
        self._preflight()
        # No VM boots or restores on a Firecracker affected by GHSA-48ww-rqpp-2mgm: the daemon does not start.
        self.firecracker_version = await self._read_firecracker_version()
        entry = pwd.getpwnam(c.vm_user)
        self.uid, self.gid = entry.pw_uid, entry.pw_gid
        denied, egress, existing = await self._network_policy()
        usable = []
        for s in slots:
            clash = next((n for n in existing if s.network.overlaps(n)), None)
            if clash is None:
                usable.append(s)
            else:
                log("slot_skipped", slot=s.index, overlaps=str(clash))
        if not usable:
            raise HostError("no_usable_slots")
        batch = []
        for s in usable:
            batch += [
                f"tuntap add dev {s.tap} mode tap user {self.uid}",
                f"link set dev {s.tap} alias {TAP_ALIAS}",
                f"addr add {s.gateway}/30 dev {s.tap}",
                f"link set dev {s.tap} up",
            ]
        await self.run(
            [self._bin("ip"), "-batch", "-"],
            input=("\n".join(batch) + "\n").encode(),
            timeout=120,
        )
        await self._install_firewall(usable, denied)
        self.loop = asyncio.get_running_loop()
        await self.loop.run_in_executor(self.pool, self._make_shards)
        self.refill_wake = asyncio.Event()
        self.refill_wake.set()
        self.refill_task = self.loop.create_task(self._refill_loop())
        if c.scratch:
            await self._scratch_prepare()
        if c.restore:
            await self._discover_snapshots()
        log("pool_ready", slots=len(usable), egress=egress, denied=len(denied))
        return usable

    def _bin(self, name):
        path = shutil.which(name, path=SAFE_PATH)
        if path is None:
            raise HostError("missing_command:" + name)
        return path

    def _preflight(self):
        c = self.cfg
        problems = []
        if not (self.cgroup_root / "cgroup.controllers").is_file():
            problems.append("cgroup_v2_required")
        if not (self.cgroup_root / c.slice).is_dir():
            problems.append("slice_missing")
        if self._read(Path("/proc/sys/net/ipv4/ip_forward")) != "1":
            problems.append("ipv4_forwarding_disabled")
        for path in ("/dev/kvm", "/dev/net/tun"):
            if not Path(path).is_char_device():
                problems.append("missing:" + path)
        if not os.path.ismount(c.root):
            problems.append("volume_not_mounted")
        for path in (
            c.firecracker,
            self.image_dir / "vmlinux",
            self.image_dir / "rootfs.ext4",
        ):
            if not Path(path).is_file():
                problems.append("missing:" + str(path))
        if problems:
            raise HostError("preflight:" + ",".join(problems))

    @staticmethod
    def _read(path):
        try:
            return Path(path).read_text().strip()
        except OSError:
            return None

    async def _network_policy(self):
        """Snapshot deny/busy networks; the best-effort egress read is only for logging."""
        policy = json.loads((self.cfg.root / "host-policy.json").read_text())
        listed = [ipaddress.ip_network(v, strict=True) for v in policy["denied_cidrs"]]
        # The host's own public address must be listed, as the legacy helper required. A policy that sets
        # require_global_host_cidr false (a host behind NAT, host_settings.py) lists its own private /32 instead.
        require_global = policy.get("require_global_host_cidr", True)
        if require_global is not True and require_global is not False:
            raise HostError("host_policy_invalid")
        if not any(
            n.version == 4 and n.prefixlen == 32 and (n.is_global or not require_global)
            for n in listed
        ):
            raise HostError(
                "host_public_address_policy_required"
                if require_global
                else "host_address_policy_required"
            )
        _, out, _ = await self.run([self._bin("ip"), "-j", "-4", "addr", "show"])
        existing = []
        for link in json.loads(out):
            for entry in link.get("addr_info", []):
                existing.append(
                    ipaddress.ip_network(
                        f"{entry['local']}/{entry['prefixlen']}", strict=False
                    )
                )
        _, out, _ = await self.run([self._bin("ip"), "-j", "-4", "route", "show"])
        for route in json.loads(out):
            if route.get("dst") not in (None, "default"):
                existing.append(ipaddress.ip_network(route["dst"], strict=False))
        egress = None
        with contextlib.suppress(CommandError):
            rc, out, _ = await self.run(
                [self._bin("ip"), "-j", "-4", "route", "get", "1.1.1.1"],
                check=False,
            )
            if rc == 0:
                routes = json.loads(out)
                if routes:
                    egress = routes[0].get("dev")
        denied = list(
            ipaddress.collapse_addresses(
                [*map(ipaddress.ip_network, DENIED), *listed, *existing]
            )
        )
        return [str(n) for n in denied], egress, existing

    async def _install_firewall(self, slots, denied):
        # Only the usable slots: a skipped /30 may belong to someone else.
        pool_networks = [
            str(n) for n in ipaddress.collapse_addresses([s.network for s in slots])
        ]
        service = self.cfg.host_service
        if service:
            # The services bind to this address, so it must exist before they can start.
            await self.run(
                [self._bin("ip"), "addr", "replace", f"{service[0]}/32", "dev", "lo"],
                timeout=30,
            )
        text = render_firewall(slots, denied, pool_networks, service)
        await self.run(
            [self._bin("iptables-restore"), "-w", "5", "-n"],
            input=text.encode(),
            timeout=60,
        )
        for table, chain, target in JUMPS:
            await self.run(self._insert(table, chain, target))
        for chain, flag in TAP_JUMPS6:
            await self.run(
                [
                    self._bin("ip6tables"),
                    "-w",
                    "5",
                    "-I",
                    chain,
                    "1",
                    flag,
                    TAP_PREFIX + "+",
                    "-m",
                    "comment",
                    "--comment",
                    FW_TAG,
                    "-j",
                    "DROP",
                ]
            )

    def _insert(self, table, chain, target):
        return [
            self._bin("iptables"),
            "-w",
            "5",
            "-t",
            table,
            "-I",
            chain,
            "1",
            "-m",
            "comment",
            "--comment",
            FW_TAG,
            "-j",
            target,
        ]

    async def sweep(self):
        """Remove everything fcd owns: VMs, their cgroups and files, TAPs, rules, socket."""
        c = self.cfg
        _, out, _ = await self.run(
            [
                self._bin("systemctl"),
                "list-units",
                "--all",
                "--output=json",
                "--no-pager",
                UNIT_PREFIX + "*.service",
            ],
            check=False,
        )
        units = [
            u["unit"]
            for u in (json.loads(out) if out.strip() else [])
            if u["unit"].startswith(UNIT_PREFIX)
        ]
        if units:
            await self.run(
                [self._bin("systemctl"), "stop", *units], timeout=120, check=False
            )
        slice_dir = self.cgroup_root / c.slice
        for cg in slice_dir.glob(UNIT_PREFIX + "*.service"):
            with contextlib.suppress(OSError):
                (cg / "cgroup.kill").write_text("1")
        for cg in slice_dir.glob(UNIT_PREFIX + "*.service"):
            await self._wait_absent(cg, c.stop_deadline, remove=True)
        # Set aside by rename, never deleted here: a VM disk or shard is a reflink with
        # thousands of extents and removing a few thousand of them takes minutes, which
        # held up the first start past TimeoutStartSec. purge_trash deletes them once the
        # daemon is serving.
        for parent in (c.root / "vms", c.root / VM_HOST_DIR):
            if parent.is_dir() and not parent.is_symlink():
                for entry in parent.iterdir():
                    if HEX32.fullmatch(entry.name):
                        self._trash(entry)
        # A fixed name the trash left in place is never used again: _make_shards then makes a
        # fresh, uniquely named folder (shards.<hex>, spare.<hex>), which the next sweep sets aside too.
        # Every image folder's: a staged, previous or retired image left shards too (image_stage makes them).
        images = c.root / "images"
        image_dirs = [images / c.image, images / self.image_name]
        if images.is_dir():
            image_dirs += sorted(p for p in images.iterdir() if p.is_dir() and not p.is_symlink())
        parents = list(dict.fromkeys((d, "shards") for d in image_dirs))
        for parent, name in (*parents, (c.root, "spare")):
            for entry in sorted(parent.glob(name + ".*")) if parent.is_dir() else []:
                if HEX32.fullmatch(entry.name[len(name) + 1 :]):
                    self._trash(entry)
            self._trash(parent / name)
        # Whatever scratch the stopped VMs left in RAM, whether or not scratch is on now: a rollback to
        # FCD_SCRATCH=0 must not leave gigabytes behind in a tmpfs nobody sweeps any more.
        with self.scratch_lock:
            self.scratch_owned.clear()
        self.scratch_sweep()
        self.spare.clear()
        for pool in (*self.restore_spare.values(), *self.standby.values()):
            pool.clear()  # their units and directories are what was just swept
        await self._sweep_taps()
        await self._sweep_firewall()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(c.socket)
        left = [cg.name for cg in slice_dir.glob(UNIT_PREFIX + "*.service")]
        if left:
            raise HostError("sweep_incomplete:" + ",".join(left))

    def _trash(self, path):
        """Move a tree (or a link, as a link) into the trash at once, by name, without following
        it. Returns "moved", "gone" (it was not there), "left" (still in place: the trash failed a
        check or the rename failed) or "unknown" (it came back). Never deletes anything itself:
        a caller never reuses a path that was left or unknown."""
        path = Path(path)
        if not os.path.lexists(path):
            return "gone"
        reason = None
        try:
            trash_fd, _ = open_trash(self.cfg.root, create=True)
        except TrashUnsafe as e:
            reason = "trash_unsafe:" + str(e)
        except OSError as e:
            reason = "trash_unsafe:" + _errname(e)
        else:
            try:
                parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    rename_noreplace(parent_fd, path.name, trash_fd, f"{path.name}.{uuid.uuid4().hex}")
                finally:
                    os.close(parent_fd)
                return "moved"
            except FileNotFoundError:
                if not os.path.lexists(path):
                    return "gone"
                reason = "came_back"
            except OSError as e:
                reason = "rename:" + _errname(e)
            finally:
                os.close(trash_fd)
        result = "unknown" if reason == "came_back" else "left"
        log("trash_" + result, path=str(path), reason=reason)
        return result

    async def purge_trash(self):
        """Delete what sweep set aside, one item at a time on the purge thread, which owns every
        descriptor it opens. Called once the daemon serves; whatever shutdown interrupts is
        finished by the next start. Returns how many top-level items were removed whole."""
        t0 = time.monotonic()
        purge = await asyncio.get_running_loop().run_in_executor(
            self.purger, purge_trash_dir, self.cfg.root, self.purge_stop
        )
        log("trash_purged", **purge.summary(), seconds=round(time.monotonic() - t0, 1))
        return purge.trees

    async def close(self):
        """Stop background work that outlives requests (not the VMs: shutdown destroys those)."""
        self.verify_stop.set()
        self.purge_stop.set()
        for pinned in self.pins.values():
            pinned.close()
        self.pins.clear()
        for entry in self.staged.values():
            for pinned in entry["pins"].values():
                pinned.close()
            entry["pins"].clear()
        tasks = [
            self.verify_task,
            self.purge_task,
            self.refill_task,
            self.scratch_task,
            *self.background,
            *(entry["task"] for entry in self.staged.values()),
        ]
        for task in tasks:
            if task is not None:
                task.cancel()
        await asyncio.gather(*(t for t in tasks if t), return_exceptions=True)
        # Cancelling an asyncio await leaves its running hash thread alive. Let its current
        # chunk finish and join it before the final sweep and process exit.
        await asyncio.to_thread(self.verifier.shutdown, wait=True, cancel_futures=True)

    async def _sweep_taps(self):
        _, out, _ = await self.run([self._bin("ip"), "-j", "link", "show"])
        batch = []
        for link in json.loads(out):
            name = link["ifname"]
            if re.fullmatch(TAP_PREFIX + r"\d{3}", name):
                if link.get("ifalias") != TAP_ALIAS:
                    log("foreign_tap_left_alone", tap=name)
                    continue
                batch.append(f"link delete dev {name}")
        if batch:
            await self.run(
                [self._bin("ip"), "-batch", "-"],
                input=("\n".join(batch) + "\n").encode(),
                timeout=120,
            )

    async def _sweep_firewall(self):
        ipt = self._bin("iptables")
        for table, chain, target in JUMPS:
            for _ in range(8):
                rc, _, _ = await self.run(
                    [
                        ipt,
                        "-w",
                        "5",
                        "-t",
                        table,
                        "-D",
                        chain,
                        "-m",
                        "comment",
                        "--comment",
                        FW_TAG,
                        "-j",
                        target,
                    ],
                    check=False,
                )
                if rc:
                    break
        for table, chains in CHAINS.items():
            for chain in chains:
                await self.run([ipt, "-w", "5", "-t", table, "-F", chain], check=False)
        for table, chains in CHAINS.items():
            for chain in chains:
                await self.run([ipt, "-w", "5", "-t", table, "-X", chain], check=False)
        ip6 = self._bin("ip6tables")
        for chain, flag in TAP_JUMPS6:
            for _ in range(8):
                rc, _, _ = await self.run(
                    [
                        ip6,
                        "-w",
                        "5",
                        "-D",
                        chain,
                        flag,
                        TAP_PREFIX + "+",
                        "-m",
                        "comment",
                        "--comment",
                        FW_TAG,
                        "-j",
                        "DROP",
                    ],
                    check=False,
                )
                if rc:
                    break
        for table, chains in CHAINS.items():
            for chain in chains:
                rc, _, _ = await self.run(
                    [ipt, "-w", "5", "-t", table, "-S", chain], check=False
                )
                if rc == 0:
                    raise HostError("sweep_incomplete:chain:" + chain)

    async def _wait_absent(self, path, deadline, remove=False):
        end = time.monotonic() + deadline
        while Path(path).exists():
            if remove:
                with contextlib.suppress(OSError):
                    os.rmdir(path)
            if time.monotonic() >= end:
                raise HostError("still_present:" + str(path))
            await asyncio.sleep(self.cfg.poll_interval)

    def _make_shards(self):
        """Source files for clones. XFS locks a reflink's source inode, so one
        golden image would serialize every create; clones fan out over N copies.
        The time of each is logged: it scales with the golden image's extent count."""
        shard_dir = fresh_dir(self.image_dir, "shards", 0o755)
        self.spare_dir = fresh_dir(self.cfg.root, "spare", 0o700)
        self.shards, took = [], []
        for k in range(self.cfg.image_shards):
            shard = shard_dir / f"{k:02d}.ext4"
            t0 = time.monotonic()
            ficlone(self.image_dir / "rootfs.ext4", shard, 0o444)
            took.append(round((time.monotonic() - t0) * 1000, 1))
            self.shards.append(shard)
        self.shard_dir = shard_dir
        self.image_sets[self.image_name] = self._image_entry(
            self.image_name, self.image_dir, "startup", "ready"
        )
        self.image_sets[self.image_name].update(shard_dir=shard_dir, shards=list(self.shards))
        log("shards_ready", image=self.image_name, reflink_ms=took)
        if max(took) > self.cfg.clone_warn_ms:
            log(
                "slow_reflink",
                max_ms=max(took),
                hint="rewrite the golden rootfs with `cp --sparse=never`: a file "
                "with thousands of extents makes every clone slow",
            )

    # -- pool of pre-made clones

    def clone_pool(self):
        return {"ready": len(self.spare), "target": self.cfg.clone_pool}

    def _make_spare(self):
        # The shards and the pool are read together and the clone joins that pool only if it is still the current
        # image's: one made from an image that an activation replaced meanwhile goes to the trash instead.
        with self.image_switch_lock:
            n, self._spare_n = self._spare_n, self._spare_n + 1
            shards, pool = self.shards, self.spare
        path = self.spare_dir / f"{os.getpid()}-{n}.ext4"
        ficlone(shards[n % len(shards)], path, 0o600)
        with self.image_switch_lock:
            if pool is self.spare:
                pool.append(path)
                return
        self._trash(path)

    async def _quiet(self):
        """Wait while creates are in flight: refilling is background work and never queues ahead of them."""
        while self.busy is not None and self.busy():
            await asyncio.sleep(self.cfg.standby_pause)

    async def refill(self):
        """Top the pools up one clone at a time, so refilling never queues ahead of a create."""
        loop = asyncio.get_running_loop()
        while len(self.spare) < self.cfg.clone_pool:
            await self._quiet()
            await loop.run_in_executor(self.pool, self._make_spare)
        for klass, snapshot in list(self.snapshots.items()):
            while (
                self.snapshots.get(klass) is snapshot
                and len(self.restore_spare[klass]) < self.cfg.restore_pool
            ):
                await self._quiet()
                await loop.run_in_executor(
                    self.pool, self._make_restore_spare, snapshot
                )
        for klass, snapshot in list(self.snapshots.items()):
            while (
                self.snapshots.get(klass) is snapshot
                and len(self.standby[klass]) < self.cfg.standby_pool
            ):
                await self._quiet()
                if self.snapshots.get(klass) is snapshot:  # not refused while it waited
                    await self._make_standby(snapshot)

    async def _refill_loop(self):
        while True:
            await self.refill_wake.wait()
            self.refill_wake.clear()
            try:
                await self.refill()
            except Exception as e:  # noqa: BLE001 - creates fall back to cloning on demand
                log("clone_pool_refill_failed", error=str(e)[:200])

    def _wake_refill(self):
        if self.loop is not None and self.refill_wake is not None:
            with contextlib.suppress(RuntimeError):  # the loop is closing
                self.loop.call_soon_threadsafe(self.refill_wake.set)

    # -- cold-boot image generations
    # images/<name>/ belongs to whatever wrote it (the image refresh, install-fcd.sh); fcd only adds a
    # shards.<hex> folder of FICLONE copies of its rootfs inside it, and later sets that folder aside. Switching
    # the image new cold boots use is a swap of (image_dir, shards, spare pool): a running VM's disk is its own
    # reflink and its VMM already read the kernel, so nothing it uses changes.

    def _load_image_state(self):
        """(current, previous) image names: the saved activation, else FCD_IMAGE and no previous. A saved choice
        whose folder is gone or not a real image folder is logged and ignored, so the daemon still starts."""
        path = self.cfg.root / IMAGE_STATE_FILE
        try:
            state = json.loads(path.read_text())
        except FileNotFoundError:
            return self.cfg.image, None
        except (OSError, ValueError) as error:
            log("image_state_ignored", reason="unreadable:" + type(error).__name__)
            return self.cfg.image, None
        current = state.get("current") if isinstance(state, dict) else None
        previous = state.get("previous") if isinstance(state, dict) else None
        ok = lambda name: (  # noqa: E731
            isinstance(name, str) and SAFE_NAME.fullmatch(name) and name not in (".", "..")
        )
        if not ok(current) or not (previous is None or ok(previous)):
            log("image_state_ignored", reason="bad_names")
            return self.cfg.image, None
        directory = self.cfg.root / "images" / current
        if directory.is_symlink() or not (directory / "rootfs.ext4").is_file():
            log("image_state_ignored", reason="image_missing", current=current)
            return self.cfg.image, None
        log("image_state_loaded", current=current, previous=previous)
        return current, previous

    def _save_image_state(self, current, previous):
        """Write the activation atomically: a crash leaves the old file or the new one, never a torn one."""
        path = self.cfg.root / IMAGE_STATE_FILE
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
        data = (json.dumps({"current": current, "previous": previous}) + "\n").encode()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.replace(temporary, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    @staticmethod
    def _image_name(name):
        if not isinstance(name, str) or not SAFE_NAME.fullmatch(name) or name in (".", ".."):
            raise ApiError(
                "bad_request", "name must be a safe name of 1 to 64 characters"
            )
        return name

    @staticmethod
    def _image_entry(name, directory, origin, state):
        return {
            "name": name,
            "dir": directory,
            "origin": origin,  # startup (the image fcd started on), stage or rollback
            "state": state,  # staging, ready or refused
            "error": None,
            "import": {"files": 0, "reflinked": 0, "copied": 0, "copied_bytes": 0},
            "tests": {},  # class -> the last image_test_create of it
            "shard_dir": None,
            "shards": [],
            "testing": 0,  # image_test_create calls in flight
            "retired": 0,  # order it stopped being current (0: never was)
        }

    def _image_checked(self, name):
        """images/<name> as a real folder directly under images/, with the image's files on the store's device;
        SnapshotRefused names what is wrong. Nothing is written."""
        images = self.cfg.root / "images"
        directory = images / name
        try:
            st = os.lstat(directory)
        except FileNotFoundError:
            raise SnapshotRefused("image_missing") from None
        if not stat.S_ISDIR(st.st_mode):
            raise SnapshotRefused("image_not_a_directory")
        if directory.resolve().parent != images.resolve():
            raise SnapshotRefused("image_outside_store")
        store = os.stat(self.cfg.root).st_dev
        for filename in (*IMAGE_FILES, *IMAGE_OPTIONAL_FILES):
            try:
                fst = os.lstat(directory / filename)
            except FileNotFoundError:
                if filename in IMAGE_OPTIONAL_FILES:
                    continue
                raise SnapshotRefused("image_file_missing:" + filename) from None
            if not stat.S_ISREG(fst.st_mode):
                raise SnapshotRefused("image_file_not_regular:" + filename)
            if fst.st_dev != store:
                # FICLONE cannot cross devices, and a byte copy of the rootfs is never made.
                raise SnapshotRefused("image_cross_device:" + filename)
        return directory

    def _image_shards(self, entry):
        """FICLONE the image's rootfs into a fresh shards folder, never a byte copy: a FICLONE that fails refuses
        the image (reflink_failed_same_device:<errno>, as a snapshot import does) and removes what it made."""
        counts, directory = entry["import"], entry["dir"]
        shard_dir = fresh_dir(directory, "shards", 0o755)
        shards, took = [], []
        try:
            for k in range(self.cfg.image_shards):
                shard = shard_dir / f"{k:02d}.ext4"
                counts["files"] += 1
                t0 = time.monotonic()
                try:
                    ficlone(directory / "rootfs.ext4", shard, 0o444)
                except OSError as error:
                    code = _errname(error)
                    log("image_import_refused", image=entry["name"], shard=k, error=code)
                    raise SnapshotRefused("reflink_failed_same_device:" + code) from None
                took.append(round((time.monotonic() - t0) * 1000, 1))
                counts["reflinked"] += 1
                shards.append(shard)
        except BaseException:
            shutil.rmtree(shard_dir, ignore_errors=True)
            raise
        log("image_shards_ready", image=entry["name"], reflink_ms=took)
        return shard_dir, shards

    async def _image_build(self, name, origin):
        """A ready entry with shards for images/<name>, recorded in image_sets; ApiError image_refused (with the
        refused entry recorded, its counts and no shards) when the folder or a FICLONE refuses it."""
        entry = self._image_entry(name, self.cfg.root / "images" / name, origin, "staging")
        self.image_sets[name] = entry
        work = None
        try:
            entry["dir"] = self._image_checked(name)
            work = asyncio.get_running_loop().run_in_executor(
                self.pool, low_priority_io, self._image_shards, entry
            )
            entry["shard_dir"], entry["shards"] = await asyncio.shield(work)
        except SnapshotRefused as error:
            entry.update(state="refused", error=str(error))
            raise ApiError("image_refused", str(error)) from None
        except BaseException as error:
            entry.update(state="refused", error="image_stage_error:" + type(error).__name__)
            if work is not None and entry["shard_dir"] is None:
                # A lost requester cancels this await, not the clone thread: what the thread made, now or when it
                # finishes, is set aside, so no shards folder outlives its refused entry (a done work runs it at once).
                work.add_done_callback(self._image_orphaned)
            raise
        entry["state"] = "ready"
        return entry

    def _image_orphaned(self, work):
        if work.cancelled() or work.exception() is not None:
            return  # _image_shards removed its own folder
        shard_dir, _ = work.result()
        self._trash(shard_dir)
        log("image_shards_orphaned", shard_dir=str(shard_dir))

    async def image_stage(self, name):
        name = self._image_name(name)
        async with self.image_lock:
            if name == self.image_name:
                raise ApiError("image_active", name)
            existing = self.image_sets.get(name)
            if existing is not None and existing["state"] != "refused":
                raise ApiError("image_exists", name)
            entry = await self._image_build(name, "stage")
            return {"name": name, "state": entry["state"], "import": dict(entry["import"])}

    def image_staged(self, name):
        """The ready staged image a test VM boots from."""
        entry = self.image_sets.get(self._image_name(name))
        if entry is None or entry["origin"] == "startup":
            raise ApiError("image_missing", name)
        if entry["state"] != "ready":
            raise ApiError("image_not_ready", entry["error"] or entry["state"])
        return entry

    def image_test_begin(self, name):
        self.image_staged(name)["testing"] += 1

    def image_test_end(self, name, klass, result):
        entry = self.image_sets.get(name)
        if entry is not None:
            entry["testing"] -= 1
            entry["tests"][klass] = result

    async def image_activate(self, name):
        name = self._image_name(name)
        async with self.image_lock:
            if name == self.image_name:  # idempotent: a refresh that lost the reply asks again
                return self._image_reply()
            entry = self.image_staged(name)
            tests = entry["tests"]
            failed = sorted(k for k, t in tests.items() if not t.get("ok"))
            if not tests or failed:
                raise ApiError(
                    "image_untested",
                    "failed image_test_create: " + ",".join(failed)
                    if failed
                    else "no passing image_test_create recorded",
                )
            self._image_switch(entry)
            return self._image_reply()

    async def image_rollback(self):
        async with self.image_lock:
            previous = self.image_previous
            if previous is None:
                raise ApiError("image_missing", "no previous image")
            entry = self.image_sets.get(previous)
            if entry is None or entry["state"] != "ready":
                # fcd restarted since it served it: its shards are made again, by FICLONE only.
                entry = await self._image_build(previous, "rollback")
            self._image_switch(entry)
            return self._image_reply()

    def _image_switch(self, entry):
        """Save the choice, then swap what new cold boots use. A VM already cloned keeps its disk and
        kernel; the old image's spare clones go to the trash and the pool refills from the new shards."""
        old = self.image_name
        try:
            self._save_image_state(entry["name"], old)
        except OSError as error:
            raise ApiError("image_state_unwritable", _errname(error)) from None
        with self.image_switch_lock:
            spares = self.spare
            self.image_dir, self.shards = entry["dir"], list(entry["shards"])
            self.shard_dir, self.spare = entry["shard_dir"], collections.deque()
            self.image_name, self.image_previous = entry["name"], old
            self.image_retired += 1
            if old in self.image_sets:
                self.image_sets[old]["retired"] = self.image_retired
        while True:
            try:
                self._trash(spares.popleft())
            except IndexError:
                break
        self._wake_refill()
        log("image_activated", current=self.image_name, previous=old)

    def _image_reply(self):
        return {"current": self.image_name, "previous": self.image_previous}

    async def image_reclaim(self, keep=1):
        """Set aside the shards of images that are neither current nor previous (nor among the keep - 1 retired
        before it), that no VM was cloned from and that no stage or test is using. Never an images/<name>/ folder."""
        if type(keep) is not int or keep < 0:
            raise ApiError("bad_request", "keep must be a nonnegative integer")
        async with self.image_lock:
            with self.image_switch_lock:
                retired = sorted(
                    (
                        e
                        for n, e in self.image_sets.items()
                        if n not in (self.image_name, self.image_previous) and e["retired"]
                    ),
                    key=lambda e: e["retired"],
                    reverse=True,
                )
                # images/<FCD_IMAGE> (current) is what install-fcd.sh writes and a fresh start uses: always kept.
                protected = {self.image_name, self.image_previous, self.cfg.image}
                protected.update(e["name"] for e in retired[: max(0, keep - 1)])
                reclaimed, retained = [], []
                for name, entry in list(self.image_sets.items()):
                    if (
                        name in protected
                        or self.image_refs[name]
                        or entry["testing"]
                        or entry["state"] == "staging"
                    ):
                        retained.append(name)
                        continue
                    if entry["shard_dir"] is not None and self._trash(entry["shard_dir"]) not in (
                        "moved",
                        "gone",
                    ):
                        retained.append(name)
                        continue
                    del self.image_sets[name]
                    self.image_refs.pop(name, None)
                    reclaimed.append(name)
            return {"keep": keep, "reclaimed": reclaimed, "retained": retained}

    def image_status(self):
        return {
            "current": self.image_name,
            "previous": self.image_previous,
            "staged": {
                name: {
                    "state": entry["state"],
                    "error": entry["error"],
                    "import": dict(entry["import"]),
                    "tests": dict(entry["tests"]),
                }
                for name, entry in self.image_sets.items()
                if entry["origin"] != "startup"
            },
        }

    def _image_for_clone(self, vm):
        """(shards, spare pool or None, folder) a cold boot of `vm` clones and boots from, holding the image."""
        with self.image_switch_lock:
            name = vm.image_name or self.image_name
            if name == self.image_name and vm.image_name is None:
                found = (self.shards, self.spare, self.image_dir)
            else:
                entry = self.image_sets.get(name)
                if entry is None or entry["state"] != "ready":
                    raise HostError("image_missing:" + name)
                # A test VM clones straight from the staged shards; spares are the current image's alone.
                found = (entry["shards"], collections.deque(), entry["dir"])
            if vm.image_ref is None:
                vm.image_ref = name
                self.image_refs[name] += 1
        vm.image_dir = found[2]
        return found

    def image_release(self, vm):
        if vm.image_ref is not None:
            with self.image_switch_lock:
                self.image_refs[vm.image_ref] -= 1
                if self.image_refs[vm.image_ref] <= 0:
                    del self.image_refs[vm.image_ref]
            vm.image_ref = None

    async def image_checks(self, vm):
        """The checks an image test VM must pass once its agent is ready: ARP (the host's neighbour entry for the
        slot is cleared, the guest is pinged once, and must answer from its slot's TAP with the slot's MAC) and
        identity (the guest reports its slot's address and gateway and a boot id no earlier test VM had)."""
        c, slot = self.cfg, vm.slot
        problems = []
        flushed, _, _ = await self.run(
            [self._bin("ip"), "neigh", "flush", "dev", slot.tap], timeout=10, check=False
        )
        ping = shutil.which("ping", path=SAFE_PATH)
        if ping is not None:  # the ping itself is dropped by the host's rules; the ARP exchange is the point
            await self.run(
                [ping, "-c", "1", "-W", "2", "-n", slot.guest_ip], timeout=10, check=False
            )
        else:
            problems.append("missing_command:ping")
        _, out, _ = await self.run(
            [self._bin("ip"), "-j", "neigh", "show", "dev", slot.tap], timeout=10, check=False
        )
        try:
            neighbours = json.loads(out or "[]")
        except ValueError:
            neighbours = []
        entry = next((n for n in neighbours if n.get("dst") == slot.guest_ip), None)
        if flushed:
            problems.append(f"could not clear the neighbour table of {slot.tap}")
        if entry is None or {"FAILED", "INCOMPLETE"} & set(entry.get("state") or []):
            problems.append(f"{slot.guest_ip} on {slot.tap} did not answer ARP")
        elif entry.get("lladdr") != slot.mac:
            problems.append(f"{slot.guest_ip} answered as {entry.get('lladdr')}, not {slot.mac}")
        arp = {"ok": not problems, "problems": problems}
        problems = []
        try:
            info = await self.guest(vm, "info", c.ready_deadline)
        except HostError as error:
            info = {}
            problems.append("info failed: " + str(error)[:100])
        network = info.get("network") or {}
        boot_id = info.get("boot_id")
        if info and network.get("address") != f"{slot.guest_ip}/30":
            problems.append(f"address {network.get('address')}, not {slot.guest_ip}/30")
        if info and network.get("gateway") != slot.gateway:
            problems.append(f"gateway {network.get('gateway')}, not {slot.gateway}")
        if info and (not isinstance(boot_id, str) or not boot_id):
            problems.append("no boot_id")
        elif boot_id in self.image_boot_ids:
            problems.append("boot_id repeats an earlier test VM's")
        if isinstance(boot_id, str) and boot_id:
            self.image_boot_ids.append(boot_id)
        identity = {
            "ok": not problems,
            "problems": problems,
            "address": network.get("address"),
            "boot_id": boot_id,
        }
        return {"arp": arp, "identity": identity}

    # -- RAM scratch (FCD_SCRATCH)

    def _mount_type(self, path):
        """The filesystem type mounted exactly at `path`, or None when nothing is."""
        found = None
        path = os.path.realpath(
            path
        )  # the kernel lists a mount by its real path; a setting may spell it any other way
        for line in (self._read(self.proc / "mounts") or "").splitlines():
            fields = line.split()
            if len(fields) >= 3 and fields[1].replace("\\040", " ") == str(path):
                found = fields[2]
        return found

    async def _scratch_mount(self):
        """scratch_dir as a tmpfs of scratch_total_gib: the hard ceiling on all scratch together. Admission
        (Fcd._scratch_decide) reserves what each VM is expected to write, not its drive, so the drives it grants
        can add up to more than this. A tmpfs that fills all the same fails the next write of whichever VM
        makes it with an I/O error, not its drive's ENOSPC; the free-space floor on a grant is what keeps that
        from being the normal way to find out."""
        c = self.cfg
        path = Path(c.scratch_dir)
        path.mkdir(mode=0o711, parents=True, exist_ok=True)
        size = int(c.scratch_total_gib * GIB)
        if c.scratch_mount and size < 1:
            raise HostError(
                "scratch_total_gib_must_be_positive"
            )  # tmpfs reads size=0 as no limit
        options = f"size={size},mode=0711,nosuid,nodev,noexec"
        kind = self._mount_type(path)
        if kind not in (None, "tmpfs"):
            raise HostError(f"scratch_dir_is_a_{kind}_mount")
        if c.scratch_mount:
            args = (
                ["-o", "remount," + options]
                if kind
                else ["-t", "tmpfs", "-o", options, "fcd-scratch"]
            )
            await self.run([self._bin("mount"), *args, str(path)], timeout=30)
        elif kind is None:
            raise HostError("scratch_dir_not_mounted")
        if self._mount_type(path) != "tmpfs":
            raise HostError("scratch_dir_not_tmpfs")
        mark = path / SCRATCH_MARK
        if mark.is_symlink():
            mark.unlink()
        mark.write_text(
            "the orphan sweep of fcd only deletes from a tmpfs that holds this file\n"
        )
        mark.chmod(0o600)

    def _scratch_prepared(self):
        """True for a directory that is a tmpfs mount and that fcd itself prepared (it holds the marker)."""
        mark = Path(self.cfg.scratch_dir) / SCRATCH_MARK
        return (
            self._mount_type(self.cfg.scratch_dir) == "tmpfs"
            and mark.is_file()
            and not mark.is_symlink()
        )

    async def _scratch_prepare(self):
        """Mount the tmpfs and start the orphan sweep. A scratch that cannot be set up does not stop the
        daemon: every create runs without it and says why."""
        c = self.cfg
        try:
            await self._scratch_mount()
        except (HostError, OSError) as e:
            self.scratch_ok, self.scratch_error = False, str(e)[:200]
            log("scratch_unavailable", error=self.scratch_error)
            return
        self.scratch_ok, self.scratch_error = True, None
        self.scratch_task = self.loop.create_task(self._scratch_loop())
        log("scratch_ready", dir=c.scratch_dir, total_gib=c.scratch_total_gib)

    async def _scratch_loop(self):
        """Remove a scratch file that no VM owns within scratch_sweep_s of its owner going: the backstop for
        a destroy that failed part way, and for anything a crash left behind."""
        while True:
            await asyncio.sleep(self.cfg.scratch_sweep_s)
            try:
                await self.loop.run_in_executor(self.deleter, self.scratch_sweep)
            except Exception as e:  # noqa: BLE001 - the next round tries again
                log("scratch_sweep_failed", error=str(e)[:200])

    def scratch_sweep(self):
        """Delete the files in scratch_dir that no VM owns. Returns their names. Only the daemon's own
        32-hex names are ever touched, a file is owned from before it is created until it is removed, and
        only a tmpfs mount that fcd prepared (it holds SCRATCH_MARK) is looked at at all: a setting that points
        at an ordinary directory, or at a tmpfs someone else owns, is never swept, with the flag off as much
        as on."""
        removed = []
        if not self._scratch_prepared():
            return removed
        with self.scratch_lock:
            try:
                entries = list(os.scandir(self.cfg.scratch_dir))
            except OSError:  # no scratch directory: nothing was ever made
                return removed
            for entry in entries:
                if (
                    HEX32.fullmatch(entry.name)
                    and entry.name not in self.scratch_owned
                    and not entry.is_dir(follow_symlinks=False)
                ):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(entry.path)
                        removed.append(entry.name)
        for name in removed:
            log("scratch_orphan_removed", file=name)
        return removed

    def _scratch_make(self, path, size):
        """A sparse file of `size` bytes owned by the VM user. It takes no memory until the guest writes."""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.ftruncate(fd, size)
            os.fchown(fd, self.uid, self.gid)
        except BaseException:
            os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(path)
            raise
        os.close(fd)

    def _scratch_attach(self, vm, size, link=None):
        """Give `vm` its scratch file in RAM. A restore also gets a link to it under the name its snapshot
        recorded for the drive."""
        with self.scratch_lock:
            self.scratch_owned.add(vm.id)
        vm.scratch_released = False
        vm.scratch_tmpfs = (
            True  # from here destroy removes the file, whatever happens next
        )
        self._scratch_make(vm.scratch_file, size)
        if link is not None:
            os.symlink(vm.scratch_file, vm.dir / link)
        vm.scratch_size = size

    def _scratch_attach_cold(self, vm):
        """A cold boot's drive. Scratch is an optimisation: a file that cannot be made is a VM without it."""
        try:
            self._scratch_attach(vm, vm.scratch_want)
        except OSError as e:
            self._scratch_remove(vm)
            log("scratch_attach_failed", vm=vm.id, error=str(e)[:200])
            vm.scratch_tmpfs, vm.scratch_size = False, 0
            vm.scratch_want, vm.scratch_state = 0, "off:attach_failed"

    def _scratch_attach_restore(self, vm):
        """The scratch drive baked into the class snapshot needs a file at its recorded path, used or not.
        With scratch on that is the VM's tmpfs file (a standby cannot know yet whether it will be granted;
        a file nobody writes takes no memory); otherwise it is a sparse file in the VM's directory."""
        size = vm.snapshot.scratch_bytes
        if self.scratch_ok:
            self._scratch_attach(vm, size, link=SCRATCH_DRIVE_NAME)
        else:
            self._scratch_make(vm.dir / SCRATCH_DRIVE_NAME, size)
            vm.scratch_size = size

    def _scratch_remove(self, vm):
        """Free the VM's memory: the file goes first, then its ownership, so a failure leaves it owned and retried."""
        with contextlib.suppress(FileNotFoundError):
            os.unlink(vm.scratch_file)
        with self.scratch_lock:
            self.scratch_owned.discard(vm.id)
        vm.scratch_released = True  # from here the VM commits and owes nothing, however long its destroy goes on

    def scratch_usable(self):
        return self.scratch_ok

    def scratch_used(self, vm):
        """Bytes of RAM the VM's scratch file holds: the pages the guest wrote, not the drive's capacity."""
        try:
            return os.stat(vm.scratch_file).st_blocks * 512 if vm.scratch_tmpfs else 0
        except OSError:
            return 0

    def scratch_free(self):
        try:
            stats = os.statvfs(self.cfg.scratch_dir)
        except OSError:
            raise HostError("scratch_unreadable") from None
        return stats.f_bavail * stats.f_frsize

    def mem_available(self):
        for line in (self._read(self.proc / "meminfo") or "").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
        raise HostError("meminfo_unreadable")

    def memory_pressure(self):
        match = re.search(
            r"^some avg10=([0-9.]+)",
            self._read(self.proc / "pressure" / "memory") or "",
            re.M,
        )
        if not match:
            raise HostError("pressure_unreadable")
        return float(match[1])

    def scratch_status(self):
        c = self.cfg
        out = {
            "ready": self.scratch_ok,
            "error": self.scratch_error,
            "dir": c.scratch_dir,
            "caps_bytes": {k: c.scratch_bytes(k) for k in CLASSES},
            # Files the daemon believes it owns: more than the VMs that exist (the standbys of a restore's
            # snapshot included) is a removal path that did not run, which the orphan sweep will not catch.
            "owned": len(self.scratch_owned),
            "total_bytes": None,
            "free_bytes": None,
        }
        if self.scratch_ok:
            with contextlib.suppress(OSError):
                stats = os.statvfs(c.scratch_dir)
                out["total_bytes"] = stats.f_blocks * stats.f_frsize
                out["free_bytes"] = stats.f_bavail * stats.f_frsize
        return out

    async def _scratch_guest(self, vm, timeout):
        """Tell the guest whether it has scratch: the drive's size to format and mount, or 0 and why not.
        Every VM is told when scratch is on, so a job's log always says "scratch: on" or "scratch: off".
        Nothing here fails a create: a guest that cannot do it (an agent from before scratch, a mkfs that
        failed) runs the job on its image disk, and the VM's state says why."""
        size = vm.scratch_size if vm.scratch_want else 0
        fields = {"bytes": size}
        if not size:
            fields["reason"] = (vm.scratch_state or "off:unknown").removeprefix("off:")[
                :48
            ]
        try:
            result = await self.guest(vm, "scratch", timeout, **fields)
        except GuestRefused as e:
            vm.scratch_done, vm.scratch_want = True, 0
            vm.scratch_state = (
                "off:agent_without_scratch"
                if e.code in UNSUPPORTED
                else f"off:guest_refused:{e.code}"
            )
            return
        vm.scratch_done = True
        if size and result.get("state") == "on" and result.get("bytes") == size:
            vm.scratch_state = "on"
            return
        vm.scratch_want = 0
        if size:  # asked for, not mounted: the guest says why
            vm.scratch_state = "off:" + str(result.get("reason") or "not_mounted")[:48]

    async def _cache_guest(self, vm, timeout):
        """Tell the guest whether its job gives file cache back, and how often (the `cache_giveback` op). A class that
        is not listed is told nothing, so it runs exactly as before. Nothing here fails a create: an agent from before
        the op, or one that refuses it, runs the job as it always did, and the VM's state says why."""
        c = self.cfg
        if vm.klass not in c.cache_classes:
            vm.cache_done, vm.cache_state = True, "off:class_disabled"
            return
        try:
            result = await self.guest(
                vm, "cache_giveback", timeout, **c.cache_giveback_fields(vm.klass)
            )
        except GuestRefused as e:
            vm.cache_done = True
            vm.cache_state = (
                "off:agent_without_cache_giveback"
                if e.code in UNSUPPORTED
                else f"off:guest_refused:{e.code}"
            )
            return
        vm.cache_done = True
        vm.cache_state = (
            "on"
            if result.get("state") == "on"
            else "off:" + str(result.get("reason") or "not_on")[:48]
        )

    # -- per-VM

    def _track(self, vm, step):
        self.steps.setdefault(vm.id, []).append(step)

    async def _settle(self, vm):
        """Wait for work already begun for this VM; a cancelled await leaves it running."""
        steps = self.steps.pop(vm.id, [])
        await asyncio.gather(
            *(
                asyncio.wrap_future(s)
                if isinstance(s, concurrent.futures.Future)
                else s
                for s in steps
            ),
            return_exceptions=True,
        )

    async def clone(self, vm):
        if vm.snapshot is not None:
            await self._timed_clone(vm, "restore_clone", self._restore_clone_into, vm)
        else:
            shards, pool, _ = self._image_for_clone(vm)
            shard = shards[vm.slot.index % len(shards)]
            await self._timed_clone(vm, "clone", self._clone_into, vm, shard, pool)

    async def _timed_clone(self, vm, kind, fn, *args, track=True):
        """fn(*args) in the clone pool, timed apart: vm.phases clone_queue (submitted to started) and clone_work
        (started to done), with clone_depth (queued) and clone_busy (running) at submit. One still unfinished after
        CLONE_SLOW_S is logged as clone_slow, and awaited on unchanged. Observe-only."""
        depth, busy = self.pool.depth()
        step, job = self.pool.track(kind, vm.id, fn, *args)
        if track:
            self._track(vm, step)
        vm.phases["clone_depth"], vm.phases["clone_busy"] = depth, busy
        fut = asyncio.wrap_future(step)
        try:
            try:
                await asyncio.wait_for(asyncio.shield(fut), CLONE_SLOW_S)
            except asyncio.CancelledError:
                # The shield must not outlive its awaiter: a cancelled create (or standby) cancels its job as a bare
                # await did, so a clone still queued never runs after destroy has proved the VM gone.
                fut.cancel()
                raise
            except TimeoutError:
                if not fut.done():
                    self._clone_slow(vm, job, depth, busy)
                await fut
        finally:
            if job.started is not None:
                vm.phases["clone_queue"] = job.started - job.submitted
                if job.ended is not None:
                    vm.phases["clone_work"] = job.ended - job.started

    def _clone_slow(self, vm, job, depth, busy):
        """Log one clone_slow (at most one per CLONE_SLOW_EVERY_S) for a clone that is late, with what it waits on.
        The procfs capture runs in its own thread in the background: the clone is never kept waiting on it, and
        nothing it does or raises reaches the clone."""
        try:
            now = asyncio.get_running_loop().time()
            if self.clone_slow_at is not None and now - self.clone_slow_at < CLONE_SLOW_EVERY_S:
                return
            self.clone_slow_at = now
            self._background(self._clone_slow_report(vm, job, depth, busy))
        except Exception:  # noqa: BLE001 - telemetry must never touch the clone
            pass

    async def _clone_slow_report(self, vm, job, depth, busy):
        try:
            t = time.monotonic()
            started = job.started
            fields = {
                "vm": vm.id,
                "class": vm.klass,
                "kind": job.kind,
                "state": "queued" if started is None else "working",
                "queued_s": round((t if started is None else started) - job.submitted, 3),
                **({"working_s": round(t - started, 3)} if started is not None else {}),
                "depth": depth,
                "busy": busy,
            }
            try:
                fields["capture"] = await off_loop(
                    clone_wait_capture, self.proc, job, self.pool, timeout=CLONE_SLOW_CAPTURE_S
                )
            except Exception as e:  # noqa: BLE001 - a capture that fails or hangs is reported, not raised
                fields["capture_error"] = (
                    "timeout" if isinstance(e, TimeoutError) else type(e).__name__ + ":" + str(e)[:200]
                )
            log("clone_slow", **fields)
        except Exception:  # noqa: BLE001 - telemetry must never touch the clone
            pass

    # -- snapshots: discovery, verification, per-VM files

    async def _read_firecracker_version(self):
        """The installed Firecracker's version; HostError below FIRECRACKER_MIN_VERSION or when unreadable."""
        _, out, _ = await self.run([self.cfg.firecracker, "--version"], timeout=10)
        return firecracker_version(out)

    async def _discover_snapshots(self):
        """Read every class's manifest now (cheap) and hash its files in the background.
        Until a class is verified, creates for it cold boot; the daemon serves meanwhile."""
        c = self.cfg
        try:
            version = await self._read_firecracker_version()
        except HostError as e:
            reason = str(e)
            if not reason.startswith("firecracker_too_old:"):
                reason = "firecracker_version_unreadable:" + reason[:80]
            for klass in CLASSES:
                self._snapshot_refused(klass, reason)
            return
        self.firecracker_version = version
        pending = []
        for klass in CLASSES:
            if klass in SNAPSHOT_LESS_CLASSES and not (c.snapshot_root / klass).exists():
                self._snapshot_refused(klass, "cold_boot_class")
                continue
            try:
                directory = c.snapshot_root / klass
                snapshot = read_snapshot(
                    directory.resolve() if directory.is_symlink() else directory,
                    klass,
                    version,
                    c.serving_shapes(klass),
                )
                if (
                    directory.is_symlink()
                    and snapshot.dir.parent.parent == c.root / "snapshots.gen"
                ):
                    object.__setattr__(snapshot, "generation", snapshot.dir.parent.name)
                    self.generations[klass][snapshot.generation] = snapshot
            except SnapshotRefused as e:
                self._snapshot_refused(klass, str(e))
            else:
                self.snapshot_status[klass] = {"state": "verifying", "error": None}
                pending.append(snapshot)
        if pending:
            self.verify_task = self.loop.create_task(self._verify_snapshots(pending))

    def _snapshot_refused(self, klass, reason):
        """Record why this class cold boots and drop whatever was prepared for it."""
        self.snapshots.pop(klass, None)
        pinned = self.pins.pop(klass, None)
        if pinned is not None:
            pinned.close()
        self.snapshot_status[klass] = {"state": "refused", "error": reason}
        pool = self.restore_spare[klass]
        while True:  # pool threads append and pop at the same time: never iterate it
            try:
                spare = pool.popleft()
            except IndexError:
                break
            self.restore_sources.pop(spare, None)
            self._trash(spare)
        standby = self.standby[klass]
        while standby:
            self._background(self._drop(standby.popleft(), "snapshot_refused"))
        log("snapshot_refused", **{"class": klass, "error": reason})

    def refuse_snapshot(self, klass, reason, snapshot=None):
        """A restore showed this class's snapshot cannot work (e.g. its guest agent lacks
        `reidentify`): stop trying it until the next start."""
        if klass in self.snapshots and (
            snapshot is None or self.snapshots[klass] is snapshot
        ):
            self._snapshot_refused(klass, reason)

    async def _verify_snapshots(self, pending):
        await asyncio.gather(*(self._verify_class(s) for s in pending))

    async def _verify_class(self, snapshot):
        klass, loop, t0 = snapshot.klass, asyncio.get_running_loop(), time.monotonic()
        names = list(SNAPSHOT_FILES)
        try:
            got = await asyncio.gather(
                *(
                    loop.run_in_executor(
                        self.verifier, hash_file, snapshot.path(n), self.verify_stop
                    )
                    for n in names
                )
            )
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            raise
        except OSError as e:
            return self._snapshot_refused(
                klass, "snapshot_unreadable:" + (e.strerror or "")
            )
        except Exception as e:  # noqa: BLE001 - never leave a class "verifying" for ever
            return self._snapshot_refused(
                klass, "snapshot_verify_error:" + type(e).__name__
            )
        if self.verify_stop.is_set():
            return
        bad = [n for n, digest in zip(names, got) if digest != snapshot.files[n][0]]
        if bad:
            return self._snapshot_refused(
                klass, ",".join(f"{n}_hash_mismatch" for n in bad)
            )
        await self._pin_memory(snapshot)
        if self.verify_stop.is_set():
            return
        self.snapshots[klass] = snapshot
        seconds = round(time.monotonic() - t0, 1)
        self.snapshot_status[klass] = {
            "state": "ready",
            "error": None,
            "verified_s": seconds,
        }
        log("snapshot_ready", **{"class": klass, "verify_seconds": seconds})
        self._wake_refill()

    async def _pin_memory(self, snapshot, pins=None):
        """Have the class's memory file resident before the class is ready (see Config.pin_memory).
        A file that cannot be locked or read in is logged and the class still restores, slower."""
        c, klass = self.cfg, snapshot.klass
        if (
            not c.pin_memory
            or c.snapshot_memory != "share"
            or klass not in c.pinned_classes
        ):
            return
        t0 = time.monotonic()
        loop = asyncio.get_running_loop()
        pending = (
            loop.run_in_executor(self.verifier, self.pin, snapshot.path("memory"))
            if pins is None
            else loop.run_in_executor(
                self.verifier, low_priority_io, self.pin, snapshot.path("memory")
            )
        )
        try:
            pinned = await asyncio.shield(pending)
        except asyncio.CancelledError:
            # Cancellation cannot stop a running pin thread. Its eventual mapping
            # belongs to nobody and must be closed rather than leaked on shutdown.
            def close_late(result):
                if not result.cancelled() and result.exception() is None:
                    result.result().close()

            pending.add_done_callback(close_late)
            raise
        except OSError as e:
            log(
                "snapshot_pin_failed", **{"class": klass, "error": e.strerror or str(e)}
            )
            return
        (self.pins if pins is None else pins)[klass] = pinned
        log(
            "snapshot_pinned",
            **{"class": klass},
            gib=round(pinned.size / GIB, 1),
            locked=pinned.locked,
            error=pinned.error,
            seconds=round(time.monotonic() - t0, 1),
        )

    def snapshot_acquire(self, vm):
        """Hold a generation until destruction has proved its VMM and work are gone."""
        if vm.snapshot is not None and vm.snapshot_ref is None:
            vm.snapshot_ref = vm.snapshot
            self.snapshot_refs[id(vm.snapshot)] += 1

    def snapshot_release(self, vm):
        if vm.snapshot_ref is not None:
            self.snapshot_refs[id(vm.snapshot_ref)] -= 1
            vm.snapshot_ref = None

    def staged_status(self):
        return {
            gen: {
                "classes": entry["classes"],
                "pin_deferred": entry["pin_deferred"],
                "import": entry["import"],
            }
            for gen, entry in self.staged.items()
        }

    def generations_status(self):
        result = {}
        for klass, generations in self.generations.items():
            current = self.snapshots.get(klass)
            if current is None:
                # Serving identity remains observable while startup verification
                # runs or refuses a snapshot; this does not admit any restores.
                serving = (self.cfg.snapshot_root / klass).resolve()
                current = next(
                    (
                        snapshot
                        for snapshot in generations.values()
                        if snapshot.dir == serving
                    ),
                    None,
                )
            previous = self.previous.get(klass)
            result[klass] = {
                "current": current.generation if current is not None else None,
                "manifest_sha256": current.image_manifest_sha256
                if current is not None
                else None,
                "previous": previous.generation if previous is not None else None,
                "generations": {
                    gen: {
                        "path": str(snapshot.dir),
                        "refs": self.snapshot_refs[id(snapshot)],
                        "removable": snapshot is not current
                        and snapshot is not previous
                        and self.snapshot_refs[id(snapshot)] == 0
                        and not self._stage_holds(gen, klass),
                    }
                    for gen, snapshot in generations.items()
                },
            }
        return result

    def _stage_holds(self, gen, klass):
        entry = self.staged.get(gen)
        return entry is not None and (
            (entry["task"] is not None and not entry["task"].done())
            or klass in entry["pins"]
        )

    @staticmethod
    def _retired_order(directory):
        try:
            return int((directory / ".retired").read_text())
        except (OSError, ValueError):
            return 0

    async def snapshot_reclaim(self, keep=1):
        """Reclaim owned imports without racing activation, restore or stage workers."""
        if type(keep) is not int or keep < 0:
            raise ApiError("bad_request", "keep must be a nonnegative integer")
        async with self.generation_lock:
            # No await between deciding and unlinking: probes acquire a VM reference
            # before their first await, and activation holds generation_lock. A clone
            # worker already reading any snapshot conservatively defers generation GC.
            with self.snapshot_files_lock:
                root = self.cfg.root / "snapshots.gen"
                directories = sorted(
                    path
                    for path in root.glob("*")
                    if path.is_dir() and not path.is_symlink()
                )
                serving = {
                    (self.cfg.snapshot_root / klass).resolve() for klass in CLASSES
                }
                serving.update(snapshot.dir for snapshot in self.snapshots.values())
                protected = set(serving)
                for klass in CLASSES:
                    previous = self.previous.get(klass)
                    retired = sorted(
                        (
                            path / klass
                            for path in directories
                            if (path / klass).is_dir()
                            and not (path / klass).is_symlink()
                        ),
                        key=lambda path: (self._retired_order(path), path.parent.name),
                        reverse=True,
                    )
                    history = [
                        path
                        for path in retired
                        if path not in serving and self._retired_order(path)
                    ]
                    if previous is not None:
                        history = [
                            previous.dir,
                            *(path for path in history if path != previous.dir),
                        ]
                    protected.update(history[:keep])
                    for gen, snapshot in self.generations[klass].items():
                        if self.snapshot_refs[id(snapshot)]:
                            protected.add(snapshot.dir)
                    for gen, entry in self.staged.items():
                        if entry["task"] is not None and not entry["task"].done():
                            protected.add(root / gen / klass)
                reclaimed, retained = [], []
                for directory in directories:
                    for path in sorted(directory.iterdir()):
                        if (
                            path.name not in CLASSES
                            or path.is_symlink()
                            or not path.is_dir()
                        ):
                            continue
                        if path in protected or self.snapshot_readers:
                            retained.append(str(path.relative_to(self.cfg.root)))
                            continue
                        entry = self.staged.get(directory.name)
                        if entry is not None:
                            pinned = entry["pins"].pop(path.name, None)
                            if pinned is not None:
                                pinned.close()
                        shutil.rmtree(path)
                        reclaimed.append(str(path.relative_to(self.cfg.root)))
                        removed = self.generations[path.name].pop(directory.name, None)
                        if removed is not None:
                            self.snapshot_refs.pop(id(removed), None)
                        previous = self.previous.get(path.name)
                        if previous is not None and previous.dir == path:
                            self.previous.pop(path.name)
                        if entry is not None:
                            entry["classes"].pop(path.name, None)
                            entry["snapshots"].pop(path.name, None)
                    entry = self.staged.get(directory.name)
                    active = (
                        entry is not None
                        and entry["task"] is not None
                        and not entry["task"].done()
                    )
                    if not active and not any(directory.iterdir()):
                        directory.rmdir()
                        if entry is not None:
                            self.staged.pop(directory.name)
                active_inputs = {
                    entry["source"]
                    for entry in self.staged.values()
                    if entry["task"] is not None and not entry["task"].done()
                }
                for path in sorted(self.cfg.root.glob("snapshots.refresh-*")):
                    if path.is_symlink() or not path.is_dir():
                        continue
                    if any(
                        path.resolve() == source or path.resolve() in source.parents
                        for source in active_inputs | serving
                    ):
                        retained.append(path.name)
                    else:
                        shutil.rmtree(path)
                        reclaimed.append(path.name)
                return {"keep": keep, "reclaimed": reclaimed, "retained": retained}

    @staticmethod
    def _generation_name(gen):
        if (
            not isinstance(gen, str)
            or not SAFE_NAME.fullmatch(gen)
            or gen in (".", "..")
        ):
            raise ApiError(
                "bad_request", "gen must be a safe name of 1 to 64 characters"
            )
        return gen

    def _stabilize_serving(self):
        """Give legacy snapshots immutable paths before their serving names can change.

        Keep the Snapshot object itself: clones, standby VMMs and running loads already
        hold it. The file lock waits out cloning threads before changing its paths.
        Hardlinks preserve the exact verified inodes, including memory mapped by VMs.
        """
        with self.snapshot_files_condition:
            while self.snapshot_readers:
                self.snapshot_files_condition.wait()
            for klass, snapshot in list(self.snapshots.items()):
                if snapshot.generation is not None:
                    continue
                if not snapshot.unchanged():
                    raise SnapshotRefused("snapshot_replaced")
                gen = self.startup_generation
                directory = self.cfg.root / "snapshots.gen" / gen / klass
                directory.mkdir(parents=True, mode=0o755, exist_ok=True)
                for parent in (directory.parent.parent, directory.parent, directory):
                    os.chmod(parent, 0o755)
                for filename in ("manifest.json", *SNAPSHOT_FILES.values()):
                    target = directory / filename
                    if not target.exists():
                        os.link(snapshot.dir / filename, target)
                if not snapshot.unchanged():
                    raise SnapshotRefused("snapshot_replaced")
                object.__setattr__(snapshot, "dir", directory)
                object.__setattr__(snapshot, "generation", gen)
                self.generations[klass][gen] = snapshot

    def _import_generation(self, sources, destination):
        """Import each class's files as owned inodes under `destination`; return how they got there.

        The input belongs to the builder (open_stage_input): each class folder and file is opened without
        following a link, must be a regular file, and must be the very file read_snapshot sized (its stamp)
        before and after it is copied, from that descriptor. Every import stays 0600, root's alone, until its
        hashes are checked (_verify_staged_class seals it 0444); a refused one is deleted.
        A file on the destination's device must reflink: if FICLONE fails there the import is
        refused (`reflink_failed_same_device:<errno>`), never turned into a silent full copy.
        Only a file on another device is copied, and the returned counts and a log line say so.
        A refused or failed import removes the class directories it made, so no partial
        generation is left behind."""
        counts = {"files": 0, "reflinked": 0, "copied": 0, "copied_bytes": 0}
        names = {filename: name for name, filename in SNAPSHOT_FILES.items()}
        made = []
        try:
            for klass, snapshot in sources.items():
                if self.verify_stop.is_set():
                    raise concurrent.futures.CancelledError()
                directory = destination / klass
                directory.mkdir(mode=0o755)
                made.append(directory)
                os.chmod(directory, 0o755)
                copied, copied_bytes = 0, 0
                class_fd = open_stage_class(self.cfg.root, snapshot.dir)
                try:
                    for filename in ("manifest.json", *SNAPSHOT_FILES.values()):
                        copied_one = self._import_file(
                            snapshot, class_fd, filename, names.get(filename), directory, counts
                        )
                        if copied_one is not None:
                            copied_bytes += copied_one
                            copied += 1
                finally:
                    os.close(class_fd)
                if copied:
                    log(
                        "generation_import_copied",
                        gen=destination.name,
                        files=copied,
                        bytes=copied_bytes,
                        **{"class": klass},
                    )
                counts["copied"] += copied
                counts["copied_bytes"] += copied_bytes
        except concurrent.futures.CancelledError:
            raise
        except Exception:
            for directory in made:
                shutil.rmtree(directory, ignore_errors=True)
            raise
        return counts

    def _import_file(self, snapshot, class_fd, filename, name, directory, counts):
        """Import one file of a class from its open input folder into `directory`, mode 0600. Returns the
        bytes copied when it had to be copied (another device), None when it was reflinked."""
        try:
            source = os.open(filename, READ_FLAGS, dir_fd=class_fd)
        except OSError:  # ELOOP for a link; missing
            raise SnapshotRefused("snapshot_file_not_regular") from None
        try:
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode):
                raise SnapshotRefused("snapshot_file_not_regular")
            expected = None if name is None or snapshot.stamp is None else snapshot.stamp[name]
            if expected is not None and info_stamp(info) != expected:
                raise SnapshotRefused("snapshot_replaced")
            target = directory / filename
            # Own an independent inode even for read-only sources: their owner
            # can change them later without changing this verified generation.
            counts["files"] += 1
            result = None
            try:
                ficlone(source, target)
            except OSError as error:
                if same_device(source, directory):
                    code = errno.errorcode.get(error.errno, str(error.errno))
                    log(
                        "generation_import_refused",
                        gen=directory.parent.name,
                        file=filename,
                        error=code,
                        **{"class": directory.name},
                    )
                    raise SnapshotRefused("reflink_failed_same_device:" + code) from None
                result = self._copy_file(source, target)
            else:
                counts["reflinked"] += 1
            if expected is not None and info_stamp(os.fstat(source)) != expected:
                raise SnapshotRefused("snapshot_replaced")
            return result
        finally:
            os.close(source)

    def _copy_file(self, source, target):
        """Byte-copy open descriptor `source` (another device) to a new file `target`, mode 0600, in
        cancellable chunks; return the bytes copied."""
        copied = 0
        with os.fdopen(os.open(target, NEW_FILE_FLAGS | os.O_WRONLY, 0o600), "wb") as writer:
            while True:
                if self.verify_stop.is_set():
                    raise concurrent.futures.CancelledError()
                chunk = os.pread(source, HASH_CHUNK, copied)
                if not chunk:
                    return copied
                writer.write(chunk)
                copied += len(chunk)

    def stage_shapes(self, shapes=None):
        """class -> the one (vCPUs, GiB) a staged snapshot of it must declare: the configured shape, or the one a
        stage request's `shapes` (`medium=6x16`, parse_class_shapes) names for it. The request's form lets a refresh
        stage a new shape that this daemon was started without, so a class changes shape with no restart."""
        if shapes is not None and not isinstance(shapes, str):
            raise ApiError("bad_request", "shapes must be a string like medium=6x16")
        try:
            named = parse_class_shapes(shapes, "shapes")
        except ValueError as error:
            raise ApiError("bad_request", str(error)) from None
        return {klass: named.get(klass, self.cfg.shape(klass)) for klass in CLASSES}

    async def snapshot_stage(self, gen, path, shapes=None):
        gen = self._generation_name(gen)
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise ApiError(
                "bad_request", "path must be an absolute snapshot-set directory"
            )
        expected = self.stage_shapes(shapes)
        async with self.generation_lock:
            destination = self.cfg.root / "snapshots.gen" / gen
            if gen in self.staged or destination.exists():
                raise ApiError("generation_exists", gen)
            if self.firecracker_version is None:
                raise ApiError(
                    "snapshot_not_ready", "Firecracker version not discovered"
                )
            sources, statuses = {}, {}
            try:
                input_fd = open_stage_input(self.cfg.root, path)
            except SnapshotRefused as error:
                raise ApiError(
                    "bad_request",
                    f"path must be a folder {self.cfg.root}/snapshots.refresh-<name>, reached without a link"
                    f" ({error})",
                ) from None
            try:
                for klass in CLASSES:
                    try:
                        class_fd = os.open(klass, DIR_FLAGS, dir_fd=input_fd)
                    except FileNotFoundError:
                        continue
                    except OSError:  # a link, or not a folder
                        statuses[klass] = {"state": "refused", "error": "snapshot_dir_not_a_folder"}
                        continue
                    try:
                        sources[klass] = read_snapshot(
                            Path(path) / klass,
                            klass,
                            self.firecracker_version,
                            {expected[klass]},
                            dir_fd=class_fd,
                        )
                    except SnapshotRefused as error:
                        statuses[klass] = {"state": "refused", "error": str(error)}
                    else:
                        statuses[klass] = {"state": "verifying", "error": None}
                    finally:
                        os.close(class_fd)
            finally:
                os.close(input_fd)
            if not statuses:
                raise ApiError("bad_request", "path contains no snapshot classes")
            pin_bytes = sum(
                snapshot.files["memory"][1]
                for klass, snapshot in sources.items()
                if self.cfg.pin_memory
                and self.cfg.snapshot_memory == "share"
                and klass in self.cfg.pinned_classes
            )
            reserved = sum(
                entry["pin_budget"]
                for entry in self.staged.values()
                if entry["task"] is not None and not entry["task"].done()
            )
            try:
                pin_deferred = bool(
                    pin_bytes and pin_bytes + reserved > self.mem_available()
                )
            except HostError:
                pin_deferred = bool(pin_bytes)
            destination.mkdir(parents=True, mode=0o755)
            os.chmod(destination.parent, 0o755)
            os.chmod(destination, 0o755)
            entry = {
                "source": Path(path).resolve(),
                "snapshots": {},
                "classes": statuses,
                "pins": {},
                "pin_deferred": pin_deferred,
                "pin_budget": 0 if pin_deferred else pin_bytes,
                "import": None,
                "task": None,
            }
            self.staged[gen] = entry
            entry["task"] = asyncio.create_task(
                self._verify_generation(gen, sources, destination, expected)
            )
            return {"gen": gen, "classes": list(statuses), "state": "verifying"}

    async def _verify_generation(self, gen, sources, destination, expected=None):
        entry = self.staged[gen]
        loop = asyncio.get_running_loop()
        try:
            entry["import"] = await loop.run_in_executor(
                self.verifier,
                low_priority_io,
                self._import_generation,
                sources,
                destination,
            )
            for klass in sources:
                snapshot = read_snapshot(
                    destination / klass,
                    klass,
                    self.firecracker_version,
                    {expected[klass]} if expected else None,
                )
                snapshot = dataclasses.replace(snapshot, generation=gen)
                entry["snapshots"][klass] = snapshot
                self.generations[klass][gen] = snapshot
            await asyncio.gather(
                *(
                    self._verify_staged_class(entry, snapshot)
                    for snapshot in entry["snapshots"].values()
                )
            )
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            raise
        except Exception as error:  # a refused stage never touches the serving set
            reason = (
                str(error)
                if isinstance(error, SnapshotRefused)
                else "snapshot_stage_error:" + type(error).__name__
            )
            for klass, status in list(entry["classes"].items()):
                if status["state"] == "verifying":
                    entry["classes"][klass] = {"state": "refused", "error": reason}
                    await self._discard_import(entry, gen, klass)

    async def _discard_import(self, entry, gen, klass):
        """Delete a refused class's import at once (it is 0600, never sealed) and forget it: nothing was ever
        served or probed from it, since only a ready class is."""
        pinned = entry["pins"].pop(klass, None)
        if pinned is not None:
            pinned.close()
        entry["snapshots"].pop(klass, None)
        removed = self.generations[klass].pop(gen, None)
        if removed is not None:
            self.snapshot_refs.pop(id(removed), None)
        await self._delete(
            "rmtree_import", None, shutil.rmtree, self.cfg.root / "snapshots.gen" / gen / klass, True
        )

    async def _verify_staged_class(self, entry, snapshot):
        t0, loop = time.monotonic(), asyncio.get_running_loop()
        try:
            names = list(SNAPSHOT_FILES)
            got = await asyncio.gather(
                *(
                    loop.run_in_executor(
                        self.verifier,
                        low_priority_io,
                        hash_file,
                        snapshot.path(name),
                        self.verify_stop,
                    )
                    for name in names
                )
            )
            if self.verify_stop.is_set():
                return
            bad = [
                name
                for name, digest in zip(names, got)
                if digest != snapshot.files[name][0]
            ]
            if bad:
                raise SnapshotRefused(",".join(name + "_hash_mismatch" for name in bad))
            if not snapshot.unchanged():
                raise SnapshotRefused("snapshot_replaced")
            # Verified: now the unprivileged VMM may read it (memory and vmstate are mapped by every restore).
            for filename in ("manifest.json", *SNAPSHOT_FILES.values()):
                seal_file(snapshot.dir / filename, 0o444)
            if not entry["pin_deferred"]:
                await self._pin_memory(snapshot, entry["pins"])
            if self.verify_stop.is_set():
                return
            entry["classes"][snapshot.klass] = {
                "state": "ready",
                "error": None,
                "verified_s": round(time.monotonic() - t0, 1),
            }
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            raise
        except Exception as error:
            reason = (
                str(error)
                if isinstance(error, SnapshotRefused)
                else "snapshot_verify_error:" + type(error).__name__
            )
            entry["classes"][snapshot.klass] = {"state": "refused", "error": reason}
            await self._discard_import(entry, snapshot.generation, snapshot.klass)

    def staged_snapshot(self, gen, klass):
        entry = self.staged.get(gen)
        if entry is None or klass not in entry["classes"]:
            raise ApiError("generation_missing", str(gen))
        if entry["classes"][klass]["state"] != "ready":
            raise ApiError(
                "snapshot_not_ready", entry["classes"][klass]["error"] or "verifying"
            )
        snapshot = entry["snapshots"][klass]
        if not snapshot.unchanged():
            entry["classes"][klass] = {"state": "refused", "error": "snapshot_replaced"}
            raise ApiError("snapshot_not_ready", "snapshot_replaced")
        return snapshot

    async def snapshot_activate(self, gen, classes=None):
        self._generation_name(gen)
        entry = self.staged.get(gen)
        if entry is None:
            raise ApiError("generation_missing", gen)
        classes = list(entry["classes"]) if classes is None else classes
        if (
            not isinstance(classes, list)
            or not classes
            or any(not isinstance(k, str) or k not in CLASSES for k in classes)
        ):
            raise ApiError(
                "bad_class", "classes must be a nonempty list of snapshot classes"
            )
        targets = {klass: self.staged_snapshot(gen, klass) for klass in classes}
        return await self._activate_generations(targets)

    async def snapshot_rollback(self, klass=None):
        if klass is not None and (not isinstance(klass, str) or klass not in CLASSES):
            raise ApiError("bad_class", str(klass))
        classes = [klass] if klass is not None else list(self.previous)
        if not classes or any(k not in self.previous for k in classes):
            raise ApiError("generation_missing", "no previous generation")
        return await self._activate_generations({k: self.previous[k] for k in classes})

    async def _activate_generations(self, targets):
        # Finish an activation if its requesting socket disappears. All preparation
        # awaits precede the per-class atomic rename and in-memory serving swap.
        task = asyncio.create_task(self._activate_generation_set(targets))
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return await asyncio.shield(task)

    async def _activate_generation_set(self, targets):
        async with self.generation_lock:
            if not self.restore_settled():
                raise ApiError(
                    "snapshot_not_ready", "startup verification is still running"
                )
            try:
                await asyncio.get_running_loop().run_in_executor(
                    self.pool, self._stabilize_serving
                )
            except SnapshotRefused as error:
                raise ApiError("snapshot_not_ready", str(error)) from None
            # A load issued before stabilization could already have sent the legacy
            # memory path to Firecracker. Wait for those requests; new ones use stable paths.
            loads = list(self.snapshot_loads)
            if loads:
                await asyncio.gather(
                    *(asyncio.shield(task) for task in loads), return_exceptions=True
                )
            prepared = {}
            try:
                for klass, snapshot in targets.items():
                    if not snapshot.unchanged():
                        raise ApiError("snapshot_not_ready", "snapshot_replaced")
                    if self.snapshots.get(klass) is snapshot:
                        continue
                    entry = self.staged.get(snapshot.generation)
                    if entry is not None and klass in entry["pins"]:
                        prepared[klass] = entry["pins"].pop(klass)
                    else:
                        await self._pin_memory(snapshot, prepared)
                for klass, snapshot in targets.items():
                    if not snapshot.unchanged():
                        raise ApiError("snapshot_not_ready", "snapshot_replaced")
                for klass, snapshot in targets.items():
                    old = self.snapshots.get(klass)
                    if old is snapshot:
                        continue
                    self._swap_snapshot_pointer(snapshot, old)
                    self.snapshots[klass] = snapshot
                    self.snapshot_status[klass] = {"state": "ready", "error": None}
                    if old is not None:
                        self.previous[klass] = old
                    pinned = self.pins.pop(klass, None)
                    if klass in prepared:
                        self.pins[klass] = prepared.pop(klass)
                    if pinned is not None:
                        pinned.close()
                    with self.snapshot_files_lock:
                        pool = self.restore_spare[klass]
                        while pool:
                            spare = pool.popleft()
                            self.restore_sources.pop(spare, None)
                            self._trash(spare)
                    while self.standby[klass]:
                        self._background(
                            self._drop(
                                self.standby[klass].popleft(), "snapshot_replaced"
                            )
                        )
                self._wake_refill()
                return {
                    "activated": {
                        klass: snapshot.generation
                        for klass, snapshot in targets.items()
                    }
                }
            finally:
                for pinned in prepared.values():
                    pinned.close()

    def _swap_snapshot_pointer(self, snapshot, old):
        serving = self.cfg.snapshot_root / snapshot.klass
        serving.parent.mkdir(parents=True, exist_ok=True)
        temporary = serving.parent / (".activate-" + uuid.uuid4().hex)
        temporary.symlink_to(snapshot.dir)
        try:
            if old is not None:
                # Persist retirement order, rather than import mtime: failed or
                # never-activated imports must not consume the rollback allowance.
                root = self.cfg.root / "snapshots.gen"
                order = (
                    max(
                        (
                            self._retired_order(path / old.klass)
                            for path in root.iterdir()
                        ),
                        default=0,
                    )
                    + 1
                )
                (old.dir / ".retired").write_text(str(order))
            if serving.exists() and not serving.is_symlink():
                # renameat2 EXCHANGE replaces a nonempty legacy directory with a symlink
                # without a gap in which snapshots/<class> is missing, including on crash.
                libc = ctypes.CDLL(None, use_errno=True)
                exchange = libc.renameat2
                exchange.argtypes = [
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_uint,
                ]
                if exchange(
                    -100, os.fsencode(temporary), -100, os.fsencode(serving), 2
                ):
                    err = ctypes.get_errno()
                    raise OSError(err, os.strerror(err))
                # Every live user now has a stable hardlink path. Removing this
                # obsolete alias cannot remove the generation's verified inodes.
                self._trash(temporary)
            else:
                os.replace(temporary, serving)
        finally:
            if temporary.is_symlink():
                temporary.unlink()

    def pinned_status(self):
        return {
            k: {"gib": round(p.size / GIB, 1), "locked": p.locked, "error": p.error}
            for k, p in self.pins.items()
        }

    def class_shape(self, klass):
        """(vCPUs, GiB) a create of this class gets: its serving snapshot's while restores serve it, else the
        configured cold-boot shape. Health's `shapes`, which the scheduler and its reports read as the class's size."""
        snapshot = self.snapshots.get(klass) if self.cfg.restore else None
        if snapshot is not None and snapshot.shape is not None:
            return snapshot.shape
        return self.cfg.shape(klass)

    def snapshot_for(self, klass):
        """The verified snapshot a create of this class restores, else None (cold boot).
        A snapshot whose files were replaced since they were hashed is refused: the files
        already cloned and the ones a new load would read could be from different builds."""
        snapshot = self.snapshots.get(klass) if self.cfg.restore else None
        if snapshot is not None and not snapshot.unchanged():
            self._snapshot_refused(
                klass, "snapshot_replaced: restart fcd to use the new snapshot"
            )
            return None
        return snapshot

    def restore_status(self, klass):
        if not self.cfg.restore:
            return {"state": "off", "error": None}
        return self.snapshot_status.get(klass) or {
            "state": "refused",
            "error": "not_discovered",
        }

    def restore_settled(self):
        """No class is still being verified (each is now restorable or known not to be)."""
        return all(v["state"] != "verifying" for v in self.snapshot_status.values())

    def restore_pool(self):
        """Restores a create can start from at once: VMMs already waiting (else file pairs)."""
        pools = self.standby if self.cfg.standby_pool else self.restore_spare
        return {k: len(v) for k, v in pools.items() if k in self.snapshots}

    def standby_status(self):
        """The pooled VMMs by class, with ids and ages. `list` and `metrics.vms` show only
        VMs that have a slot, so without this the pool reads as leaked units."""
        now = self.loop.time()
        return {
            klass: [{"vm": v.id, "age_s": round(now - v.created, 1)} for v in pool]
            for klass, pool in self.standby.items()
        }

    # -- standby VMMs

    def _background(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def _make_standby(self, snapshot):
        """A VM directory with its own vmstate, disk and memory and a Firecracker already
        running in it, waiting on its API socket for the load that makes it a restore."""
        loop = asyncio.get_running_loop()
        vm = VM(self.cfg, snapshot.klass, None, loop.time(), snapshot)
        vm.standby = True
        self.snapshot_acquire(vm)
        try:
            await self._timed_clone(vm, "standby_clone", self._restore_clone_into, vm, track=False)
            vm.disk_source = "standby"
            await self.start(vm)
        except BaseException:
            await asyncio.shield(self._drop(vm, "start_failed"))
            raise
        if (
            self.snapshots.get(snapshot.klass) is not snapshot
            or not snapshot.unchanged()
        ):
            await self._drop(vm, "snapshot_replaced")  # refused while it was starting
            return
        self.watch(vm, lambda: self._standby_died(vm))
        self.standby[snapshot.klass].append(vm)
        log(
            "standby_started",
            vm=vm.id,
            pid=vm.pid,
            pool=len(self.standby[snapshot.klass]),
            clone_ms={k: round(vm.phases[k] * 1000, 1) for k in ("clone_queue", "clone_work") if k in vm.phases},
            clone_depth=vm.phases.get("clone_depth"),
            **{"class": vm.klass},
        )

    def _standby_died(self, vm):
        with contextlib.suppress(ValueError):
            self.standby[vm.klass].remove(vm)
        self._background(self._drop(vm, "vmm_died"))
        self._wake_refill()

    async def _drop(self, vm, reason, attempt=1):
        """Stop an unused standby and remove its directory. A failed attempt is retried in
        the background until both are proved gone, as `Fcd._destroy_loop` does for a VM:
        nothing else tracks a standby that left the pool, so giving up would leave a
        running VMM behind until the next daemon restart."""
        try:
            await self.destroy(vm)
        except Exception as e:  # noqa: BLE001 - retried until proven gone
            log(
                "standby_drop_failed",
                vm=vm.id,
                reason=reason,
                attempt=attempt,
                error=str(e)[:200],
                **{"class": vm.klass},
            )
            self._background(self._drop_again(vm, reason, attempt + 1))
            return
        log(
            "standby_dropped",
            vm=vm.id,
            reason=reason,
            attempt=attempt,
            **{"class": vm.klass},
        )

    async def _drop_again(self, vm, reason, attempt):
        await asyncio.sleep(self.cfg.destroy_retry)
        await self._drop(vm, reason, attempt)

    def take_standby(self, klass, snapshot):
        """A started VMM for a restore of `snapshot`, or None. The caller owns it from here:
        it gives it a slot, watches it and, on failure, destroys it like any VM."""
        pool = self.standby[klass]
        while pool:
            vm = pool.popleft()
            if (
                vm.snapshot is snapshot
                and snapshot.unchanged()
                and self._main_pid_alive(vm)
            ):
                self.unwatch(vm)
                self._wake_refill()
                return vm
            self._background(self._drop(vm, "unusable"))
        self._wake_refill()
        return None

    def _make_restore_files(self, snapshot, target):
        with self.snapshot_files_condition:
            self.snapshot_readers += 1
        try:
            return self._make_restore_files_locked(snapshot, target)
        finally:
            with self.snapshot_files_condition:
                self.snapshot_readers -= 1
                self.snapshot_files_condition.notify_all()

    def _make_restore_files_locked(self, snapshot, target):
        """Reflink a class's vmstate, disk and memory into `target`, owned by the VM user,
        so the VM's files are one build's whatever happens to the class directory later.
        Never copies: a clone that cannot reflink fails and leaves nothing behind."""
        if not snapshot.unchanged():
            raise HostError("snapshot_replaced")
        os.mkdir(target, 0o700)
        try:
            ficlone(snapshot.path("vmstate"), target / "vmstate", 0o600)
            ficlone(snapshot.path("disk"), target / DRIVE_NAME, 0o600)
            if self.cfg.snapshot_memory != "share":
                ficlone(snapshot.path("memory"), target / "memory", 0o600)
            # The files before their folder, while no one else can rename in it; never through a link.
            for path in (*target.iterdir(), target):
                os.chown(path, self.uid, self.gid, follow_symlinks=False)
        except OSError as e:
            shutil.rmtree(target, ignore_errors=True)
            raise HostError(f"reflink_failed:{e.strerror or e.errno}") from None
        if not snapshot.unchanged():  # swapped while cloning: the three may not match
            shutil.rmtree(target, ignore_errors=True)
            raise HostError("snapshot_replaced")

    def _make_restore_spare(self, snapshot):
        n, self._spare_n = self._spare_n, self._spare_n + 1
        target = self.spare_dir / f"{os.getpid()}-{n}-{snapshot.klass}"
        try:
            self._make_restore_files(snapshot, target)
        except HostError as e:
            if str(e) != "snapshot_replaced":
                raise
            return  # the next snapshot_for() refuses the class and drops its spares
        with self.snapshot_files_lock:
            if self.snapshots.get(snapshot.klass) is not snapshot:
                self._trash(target)
                return
            self.restore_sources[target] = snapshot
            self.restore_spare[snapshot.klass].append(target)

    def _restore_clone_into(self, vm):
        """The VM's directory with its own disk and memory: a pre-made pair renamed into
        place, else reflinked now."""
        try:
            try:
                while True:
                    if vm.snapshot_probe:
                        raise IndexError
                    with self.snapshot_files_lock:
                        spare = self.restore_spare[vm.klass].popleft()
                        source = self.restore_sources.pop(spare, None)
                    if source is vm.snapshot:
                        break
                    self._trash(spare)
            except IndexError:
                vm.disk_source = "reflink"
                self._make_restore_files(vm.snapshot, vm.dir)
            else:
                vm.disk_source = "spare"
                if not vm.snapshot.unchanged():
                    shutil.rmtree(spare, ignore_errors=True)
                    raise HostError("snapshot_replaced")
                try:
                    os.rename(spare, vm.dir)
                except OSError as e:
                    raise HostError(f"clone_failed:{e.strerror or e.errno}") from None
            if vm.snapshot.scratch_bytes:
                try:
                    self._scratch_attach_restore(vm)
                except OSError as e:  # the load needs the file: this restore cannot work, so the VM cold boots
                    raise HostError(
                        f"scratch_attach_failed:{e.strerror or e.errno}"
                    ) from None
        finally:
            self._wake_refill()

    def _clone_into(self, vm, shard, pool=None):
        """The VM's disk: a spare from `pool` (default: the current image's) renamed into place, else a
        reflink of `shard` made now."""
        os.mkdir(vm.dir, 0o700)
        try:
            try:
                spare = (self.spare if pool is None else pool).popleft()
            except IndexError:
                vm.disk_source = "reflink"
                try:
                    ficlone(shard, vm.disk, 0o600)
                except OSError as e:
                    raise HostError(f"reflink_failed:{e.strerror or e.errno}") from None
            else:
                vm.disk_source = "spare"
                try:
                    os.rename(spare, vm.disk)
                except OSError as e:
                    raise HostError(f"clone_failed:{e.strerror or e.errno}") from None
        finally:
            self._wake_refill()
        os.chown(vm.disk, self.uid, self.gid, follow_symlinks=False)
        os.chown(vm.dir, self.uid, self.gid, follow_symlinks=False)
        if vm.scratch_want:
            self._scratch_attach_cold(vm)

    async def start(self, vm):
        c = self.cfg
        config = None
        if vm.snapshot is None:
            image_dir = vm.image_dir or self.image_dir  # the image its disk was cloned from
            initrd = image_dir / "initrd"
            config = json.dumps(
                vm_config(
                    c,
                    vm,
                    image_dir / "vmlinux",
                    initrd if initrd.is_file() else None,
                )
            ).encode()
            (vm.dir / API_SOCKET).unlink(missing_ok=True)
        try:
            self._vm_host_files(vm, config)
        except OSError as e:
            raise HostError(f"vm_host_files:{e.strerror or e.errno}") from None
        step = asyncio.ensure_future(self.run(self.systemd_run_argv(vm), timeout=60))
        self._track(vm, step)
        await asyncio.shield(step)
        pid = self._main_pid(vm)
        if pid is None:
            raise HostError("vmm_not_running")
        vm.pid = pid
        return pid

    def _vm_host_files(self, vm, config=None):
        """Make the VM's root-owned folder <root>/vm-host/<id> (VM_HOST_DIR) with its console.log, and its
        config.json when `config` (bytes) is given. Every name is made new, relative to an open folder, with
        O_CREAT|O_EXCL|O_NOFOLLOW and its mode set on the descriptor: nothing the VM user can reach is followed.
        The VM user may traverse the folder and read config.json (the VMM loads it); console.log is root's alone,
        and systemd appends the VMM's output to it."""
        parent = self.cfg.root / VM_HOST_DIR
        with contextlib.suppress(FileExistsError):
            os.mkdir(parent, 0o711)
        parent_fd = os.open(parent, DIR_FLAGS)
        try:
            info = os.fstat(parent_fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise OSError(errno.EPERM, "vm-host folder is not root's alone")
            os.fchmod(parent_fd, 0o711)
            try:
                os.mkdir(vm.id, 0o711, dir_fd=parent_fd)
            except FileExistsError:
                pass  # this VM's own, made by an earlier start of it: the parent is root's alone
            dir_fd = os.open(vm.id, DIR_FLAGS, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        try:
            info = os.fstat(dir_fd)
            if info.st_uid != os.geteuid():
                raise OSError(errno.EPERM, "vm-host folder is not root's")
            os.fchmod(dir_fd, 0o711)
            if vm.console_identity is None:
                fd = os.open(
                    "console.log", NEW_FILE_FLAGS | os.O_WRONLY, 0o600, dir_fd=dir_fd
                )
                try:
                    os.fchmod(fd, 0o600)
                    info = os.fstat(fd)
                    vm.console_identity = (info.st_dev, info.st_ino)
                finally:
                    os.close(fd)
            if config is not None:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink("config.json", dir_fd=dir_fd)
                fd = os.open(
                    "config.json", NEW_FILE_FLAGS | os.O_WRONLY, 0o600, dir_fd=dir_fd
                )
                try:
                    view = memoryview(config)
                    while view:
                        view = view[os.write(fd, view) :]
                    os.fchmod(fd, 0o444)
                finally:
                    os.close(fd)
        finally:
            os.close(dir_fd)

    def systemd_run_argv(self, vm):
        c = self.cfg
        weight = 50 * vm.vcpu  # relative share only; there is no hard CPU quota
        # The scratch file's pages are charged to the VMM's cgroup, like its guest's memory, so a VM that
        # has one may hold its capacity more than the guest size and overhead or it would be OOM-killed
        # with a full drive. It is a limit, not a reservation: admission is what keeps the host from it.
        memory_max = (vm.memory_gib + c.overhead_gib) * GIB + (
            vm.scratch_size if vm.scratch_tmpfs else 0
        )
        writable = f"{vm.dir} {vm.scratch_file}" if vm.scratch_tmpfs else str(vm.dir)
        props = [
            f"User={c.vm_user}",
            f"Group={c.vm_user}",
            "SupplementaryGroups=kvm",
            f"CPUWeight={weight}",
            "CPUAccounting=yes",
            "MemoryAccounting=yes",
            f"MemoryMax={memory_max}",
            "MemorySwapMax=0",
            "TasksMax=64",
            "DevicePolicy=closed",
            "DeviceAllow=/dev/kvm rw",
            "DeviceAllow=/dev/net/tun rw",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "PrivateTmp=yes",
            "ProtectKernelTunables=yes",
            "ProtectKernelModules=yes",
            "ProtectControlGroups=yes",
            "RestrictSUIDSGID=yes",
            "CapabilityBoundingSet=",
            "UMask=0077",
            "KillMode=control-group",
            "KillSignal=SIGKILL",
            "TimeoutStopSec=5",
            f"WorkingDirectory={vm.dir}",
            f"ReadWritePaths={writable}",
            f"StandardOutput=append:{vm.console}",
            f"StandardError=append:{vm.console}",
        ]
        return [
            self._bin("systemd-run"),
            "--quiet",
            "--collect",
            "--service-type=exec",
            "--unit=" + vm.unit,
            "--slice=" + c.slice,
            f"--description={NAMES.title} fcd VM {vm.id}",
            *["--property=" + p for p in props],
            c.firecracker,
            "--id",
            vm.id,
            # Both cold boots and restores expose the API socket (for balloon stats and ops);
            # a cold boot also loads its initial configuration from its config file.
            *(
                ["--api-sock", API_SOCKET, "--config-file", str(vm.config)]
                if vm.snapshot is None
                else ["--api-sock", API_SOCKET]
            ),
        ]

    async def load(self, vm):
        task = asyncio.current_task()
        self.snapshot_loads.add(task)
        try:
            return await self._load_snapshot(vm)
        finally:
            self.snapshot_loads.discard(task)

    async def _load_snapshot(self, vm):
        """Load the class snapshot into the started VMM and resume it, with its network
        device moved onto this slot's TAP. The drive and vsock paths in vmstate are
        relative to the VMM's working directory, which is the VM's directory."""
        snapshot = vm.snapshot
        if not snapshot.unchanged():
            raise HostError("snapshot_replaced")
        memory = (
            snapshot.path("memory")
            if self.cfg.snapshot_memory == "share"
            else vm.dir / "memory"
        )
        await self._api(
            vm,
            "PUT",
            "/snapshot/load",
            {
                "snapshot_path": str(vm.dir / "vmstate"),
                "mem_backend": {"backend_path": str(memory), "backend_type": "File"},
                "network_overrides": [
                    {"iface_id": "eth0", "host_dev_name": vm.slot.tap}
                ],
                "resume_vm": True,
            },
            self.cfg.load_timeout,
        )

    async def _api(self, vm, method, route, body, timeout):
        """One call to the VMM's API socket, which appears a moment after the process starts."""

        async def call():
            while True:
                try:
                    reader, writer = await open_vm_socket(vm.dir / API_SOCKET)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    await asyncio.sleep(0.005)
            try:
                payload = b"" if body is None else json.dumps(body).encode()
                writer.write(
                    f"{method} {route} HTTP/1.1\r\nHost: localhost\r\nAccept: application/json\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
                    f"Connection: close\r\n\r\n".encode()
                    + payload
                )
                status = (await reader.readline()).split()
                length = 0
                while True:
                    line = await reader.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    name, _, value = line.decode(errors="replace").partition(":")
                    if name.strip().lower() == "content-length":
                        length = int(value)
                text = (await reader.readexactly(length)) if length else b""
                if len(status) < 2 or not status[1].isdigit():
                    raise HostError("api_bad_response")
                return int(status[1]), text
            finally:
                writer.close()

        try:
            code, text = await asyncio.wait_for(call(), timeout)
        except asyncio.TimeoutError:
            raise HostError(f"api_timeout:{route}") from None
        except (OSError, ValueError, asyncio.IncompleteReadError) as e:
            raise HostError(f"api_unreachable:{route}:{type(e).__name__}") from None
        if not 200 <= code < 300:
            try:
                fault = str(json.loads(text).get("fault_message", ""))
            except (ValueError, AttributeError):
                fault = text.decode(errors="replace")
            raise HostError(f"api_{code}:{route}:{fault[:300]}")
        try:
            return json.loads(text) if text else {}
        except ValueError:
            return {}

    async def guest_memory(self, vm, timeout=1.0):
        """What the guest says its memory holds, from the balloon device's last statistics report (the
        guest driver sends one every BALLOON["stats_polling_interval_s"]): the part its processes and
        kernel hold (`anon_bytes`, total - free - disk caches) against the part its page cache holds
        (`cache_bytes`, tmpfs included), which the VMM's RSS cannot tell apart, and what the kernel
        still calls available. None when the VMM has no socket, no report yet, or does not answer."""
        if not (
            vm.dir / API_SOCKET
        ).exists():  # _api would wait for a socket that is not coming
            return None
        try:
            reply = await self._api(vm, "GET", "/balloon/statistics", None, timeout)
            total, free, cache, available = (
                int(reply[key])
                for key in (
                    "total_memory",
                    "free_memory",
                    "disk_caches",
                    "available_memory",
                )
            )
        except (HostError, KeyError, TypeError, ValueError):
            return None
        return {
            "total_bytes": total,
            "anon_bytes": max(0, total - free - cache),
            "cache_bytes": cache,
            "available_bytes": available,
        }

    async def diagnose(self, vm):
        """The VMM as seen from outside, for the log of a restore that failed: is the guest
        running (the API's state), and what are its vCPU threads doing."""
        info = {}
        with contextlib.suppress(Exception):
            info["vmm"] = (await self._api(vm, "GET", "/", None, 1.0)).get("state")
        if vm.pid is not None:
            states, faults, ticks = "", 0, 0
            with contextlib.suppress(OSError, ValueError, IndexError):
                for task in sorted((self.proc / str(vm.pid) / "task").iterdir()):
                    raw = (task / "stat").read_text()
                    rest = raw[raw.rindex(")") + 2 :].split()
                    if "fc_vcpu" in raw[: raw.rindex(")")]:
                        states += rest[0]
                        faults += int(rest[9])
                        ticks += int(rest[11]) + int(rest[12])
            info.update(
                vcpu_states=states, vcpu_major_faults=faults, vcpu_cpu_ticks=ticks
            )
        return info

    def _cgroup(self, vm):
        return self.cgroup_root / self.cfg.slice / vm.unit

    def _main_pid(self, vm):
        try:
            pids = [
                int(p) for p in (self._cgroup(vm) / "cgroup.procs").read_text().split()
            ]
        except (OSError, ValueError):
            return None
        for pid in pids:
            try:
                argv = (self.proc / str(pid) / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if argv[:3] == [self.cfg.firecracker.encode(), b"--id", vm.id.encode()]:
                return pid
        return None

    def watch(self, vm, callback):
        """Call back from the event loop the moment the VMM process exits."""
        loop = asyncio.get_running_loop()
        try:
            fd = os.pidfd_open(vm.pid)
        except ProcessLookupError:
            loop.call_soon(callback)
            return
        if not self._main_pid_alive(vm):  # the pid was reused after the VMM exited
            os.close(fd)
            loop.call_soon(callback)
            return

        def fired():
            self.unwatch(vm)
            callback()

        self.watchers[vm.id] = fd
        loop.add_reader(fd, fired)

    def unwatch(self, vm):
        fd = self.watchers.pop(vm.id, None)
        if fd is not None:
            asyncio.get_running_loop().remove_reader(fd)
            os.close(fd)

    async def guest(self, vm, op, timeout, **fields):
        """One bounded request over the VM's vsock UDS (Firecracker CONNECT protocol)."""
        request_id = uuid.uuid4().hex
        body = {"v": 1, "id": vm.guest_id, "request_id": request_id, "op": op, **fields}
        raw = json.dumps(body, separators=(",", ":")).encode() + b"\n"
        if len(raw) > MAX_FRAME:
            raise HostError("request_too_large")

        async def attempt():
            reader, writer = await open_vm_socket(vm.vsock, limit=MAX_FRAME + 1)
            try:
                writer.write(b"CONNECT 9000\n")
                if not re.fullmatch(rb"OK [0-9]+\n", await reader.readline()):
                    raise HostError("vsock_handshake")
                writer.write(raw)
                frame = await reader.readline()
                reply = _status_reply(frame) if op == "status" else json.loads(frame)
                if not isinstance(reply, dict) or any(
                    reply.get(k) != body[k] for k in ("v", "id", "request_id")
                ):
                    raise HostError("reply_identity")
                if reply.get("ok") is not True:
                    # An agent that does not know the op cannot echo it.
                    if reply.get("op") not in (op, None):
                        raise HostError("reply_identity")
                    raise GuestRefused(str(reply.get("error"))[:64])
                if reply.get("op") != op or not isinstance(reply.get("result"), dict):
                    raise HostError("reply_identity")
                return reply["result"]
            finally:
                writer.close()

        try:
            return await asyncio.wait_for(attempt(), timeout)
        except HostError:
            raise
        except RecursionError:
            raise HostError("guest_unreachable:RecursionError") from None
        except (OSError, ValueError, asyncio.TimeoutError, EOFError) as e:
            raise HostError("guest_unreachable:" + type(e).__name__) from None

    async def reidentify(self, vm, timeout):
        """Give a restored guest its own address, MAC, name, machine-id, random state,
        clock and id, before anything else is asked of it. A guest that is not answering
        yet is a failed attempt, retried by the readiness loop; a refusal is final."""
        slot = vm.slot
        values = {
            "new_id": vm.id,
            "address": f"{slot.guest_ip}/30",
            "gateway": slot.gateway,
            # A restored guest keeps the resolvers the template booted with; only a different pair is sent.
            "dns": [] if tuple(DNS) == vm.snapshot.dns else list(DNS),
            "mac": slot.mac,
            "hostname": "fc-" + vm.id[:12],
            "machine_id": uuid.uuid4().hex,
            "seed": os.urandom(64).hex(),
            "time_ns": time.time_ns(),
        }
        try:
            result = await self.guest(vm, "reidentify", timeout, **values)
        except GuestRefused as e:
            if e.code in UNSUPPORTED:
                raise RestoreFailed(
                    "restore_unsupported",
                    "the guest agent in this snapshot has no reidentify; rebuild the image",
                ) from None
            raise RestoreFailed("reidentify_refused", e.code) from None
        for key in ("hostname", "machine_id", "mac"):
            if result.get(key) != values[key]:
                raise RestoreFailed("reidentify_mismatch", key)
        if result.get("id") != vm.id or result.get("address") != values["address"]:
            raise RestoreFailed("reidentify_mismatch", "id")
        vm.guest_id, vm.reidentified = vm.id, True
        vm.identity = {
            k: result.get(k)
            for k in (
                "hostname",
                "machine_id",
                "address",
                "mac",
                "urandom_first_8",
                "clock_step_ms",
                "vmgenid",
            )
        }

    async def probe(self, vm, timeout):
        """Agent-ready test: `ready`, or `info` for an agent that predates it."""
        if vm.snapshot is not None and not vm.reidentified:
            await self.reidentify(vm, timeout)
        if self.cfg.scratch and not vm.scratch_done:
            await self._scratch_guest(vm, timeout)
        if self.cfg.cache_giveback and not vm.cache_done:
            await self._cache_guest(vm, timeout)
        ops = self.agent_ops["cold" if vm.snapshot is None else "restore"]
        if ops["ready"] == "ready":
            try:
                result = await self.guest(vm, "ready", timeout)
            except GuestRefused as e:
                if e.code not in UNSUPPORTED:
                    raise
                ops["ready"] = "info"
            else:
                if result.get("ready") is not True:
                    raise HostError(
                        f"not_ready:docker_ready={result.get('docker_ready')}"
                        f",lookup_files_readable={result.get('lookup_files_readable')}"
                    )
                return result
        info = await self.guest(vm, "info", timeout)
        info.pop("runner_phases", None)  # only a successful ready can advertise support
        return info

    async def assign(self, vm, jit_config, runner_name, timeout):
        """`start_runner`, or prepare then launch for an agent that predates it."""
        ops = self.agent_ops["cold" if vm.snapshot is None else "restore"]
        if ops["runner"] == "start_runner":
            try:
                return await self.guest(
                    vm,
                    "start_runner",
                    timeout,
                    jit_config=jit_config,
                    runner_name=runner_name,
                    job_seconds=self.cfg.job_seconds,
                )
            except GuestRefused as e:
                if e.code not in UNSUPPORTED:
                    raise
                ops["runner"] = "launch"
        await self.guest(vm, "prepare", timeout)
        return await self.guest(
            vm, "launch", timeout, jit_config=jit_config, runner_name=runner_name
        )

    async def status(self, vm, timeout):
        if vm.runner_phases_active():
            return await self.guest(vm, "status", timeout, runner_phases=True)
        return await self.guest(vm, "status", timeout)

    async def destroy(self, vm):
        """Idempotent. Returns only once the process, cgroup and disk are proved gone."""
        self.unwatch(vm)
        await self._settle(vm)  # a clone or systemd-run still in flight lands first
        await self.run(
            [self._bin("systemctl"), "stop", vm.unit],
            timeout=self.cfg.stop_deadline + 5,
            check=False,
        )
        await self._wait_absent(self._cgroup(vm), self.cfg.stop_deadline)
        if (
            vm.pid is not None
            and (self.proc / str(vm.pid)).exists()
            and self._main_pid_alive(vm)
        ):
            raise HostError("vmm_still_present")
        if vm.scratch_tmpfs:
            # Its RAM goes back before anything slow below (the disk's extents take a while to free).
            await self._delete("scratch_remove", vm.id, self._scratch_remove, vm)
            if vm.scratch_file.exists():
                raise HostError("scratch_present")
        else:
            vm.scratch_released = True  # granted but never attached (the clone failed first): nothing can write
        if vm.pid is not None and vm.slot is not None:
            await self._flush_conntrack(vm)
        await self._delete("rmtree", vm.id, self._remove_tree, vm.dir, disk=True)
        if vm.dir.exists():
            raise HostError("vm_dir_present")
        if os.path.lexists(vm.host_dir):  # made by start (VM_HOST_DIR)
            await self._delete("rmtree_host", vm.id, self._remove_tree, vm.host_dir)
            if os.path.lexists(vm.host_dir):
                raise HostError("vm_host_dir_present")
        self.snapshot_release(vm)
        self.image_release(vm)

    async def _delete(self, kind, vm_id, fn, *args, **kwargs):
        """fn(*args, **kwargs) in the delete pool (the clone pool with FCD_DELETE_POOL=shared), as `kind` for `vm_id`."""
        future, _ = self.deleter.track(kind, vm_id, fn, *args, **kwargs)
        return await asyncio.wrap_future(future)

    @staticmethod
    def _remove_tree(path, disk=False):
        """shutil.rmtree(path, True) with the folder itself held open across it. Its last rmdir, under the
        parent's lock (vms/ for every VM), then only unhashes the name; the inode's final iput, where XFS can
        throttle a delete for minutes, comes at the close below, with no folder locked, so no mkdir or rename
        into the parent waits on it. Opened as fcd opens its own folders: never through a link; a
        path that is not a folder is left to rmtree as before. With `disk`, the bytes of the VM's disk files
        are read once (by name, through the held fd) into this delete's IoJob for call metrics."""
        try:
            fd = os.open(path, DIR_FLAGS)
        except FileNotFoundError:
            return
        except OSError:
            fd = None
        try:
            job = current_io_job()
            if disk and fd is not None and job is not None:
                with contextlib.suppress(OSError):
                    job.bytes = disk_bytes(fd)
            shutil.rmtree(path, True)
        finally:
            if fd is not None:
                os.close(fd)

    def pool_report(self):
        """call metrics' io_pool and delete_pool blocks, the same shape whether the pools are shared or not: with
        FCD_DELETE_POOL=shared both describe the one pool, and the delete backlog is in delete_pool alone."""
        shared = self.deleter is self.pool
        return {
            "io_pool": self.pool.report(),
            "delete_pool": {"shared": shared, **self.deleter.report(backlog=True)},
        }

    async def _flush_conntrack(self, vm):
        """The next VM on this slot reuses its IP and MAC; drop the old flows so late
        replies are not forwarded to it. Best effort: needs the conntrack tool."""
        tool = shutil.which("conntrack", path=SAFE_PATH)
        if tool is not None:
            await self.run([tool, "-D", "-s", vm.slot.guest_ip], check=False)

    def _main_pid_alive(self, vm):
        try:
            argv = (self.proc / str(vm.pid) / "cmdline").read_bytes().split(b"\0")
        except OSError:
            return False
        return argv[:3] == [self.cfg.firecracker.encode(), b"--id", vm.id.encode()]

    def console_tail(self, vm):
        """The end of the console.log fcd made for this VM, or "" when that exact file is not what the name
        opens: never through a link, and only a regular file of this user's with the identity recorded when it
        was made (VM_HOST_DIR)."""
        if vm.console_identity is None:
            return ""
        try:
            fd = os.open(vm.console, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return ""
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or (info.st_dev, info.st_ino) != vm.console_identity
            ):
                return ""
            start = max(0, info.st_size - CONSOLE_TAIL_BYTES)
            return os.pread(fd, CONSOLE_TAIL_BYTES, start).decode(errors="replace")
        except OSError:
            return ""
        finally:
            os.close(fd)

    # -- readbacks

    def memory(self):
        """(slice memory.current, admission limit): memory.high, else a ratio of memory.max."""
        base = self.cgroup_root / self.cfg.slice
        try:
            current = int(self._read(base / "memory.current"))
            limit = None
            for name, ratio in (
                ("memory.high", 1.0),
                ("memory.max", self.cfg.memory_high_ratio),
            ):
                raw = self._read(base / name)
                if raw and raw != "max":
                    limit = int(int(raw) * ratio)
                    break
        except (TypeError, ValueError):
            raise HostError("slice_memory_unreadable") from None
        if limit is None:
            limit = int(self._meminfo_total() * self.cfg.memory_high_ratio)
        return current, limit

    def memory_stat(self):
        """The slice's memory.stat text, or None when it cannot be read."""
        return self._read(self.cgroup_root / self.cfg.slice / "memory.stat")

    def _meminfo_total(self):
        for line in (self.proc / "meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
        raise HostError("meminfo_unreadable")

    def stats(self, vm):
        out = {"rss_bytes": None, "memory_current_bytes": None, "cpu_usec": None}
        if vm.pid is not None:
            for line in (
                self._read(self.proc / str(vm.pid) / "status") or ""
            ).splitlines():
                if line.startswith("VmRSS:"):
                    out["rss_bytes"] = int(line.split()[1]) * 1024
        cg = self._cgroup(vm)
        with contextlib.suppress(TypeError, ValueError):
            out["memory_current_bytes"] = int(self._read(cg / "memory.current"))
        for line in (self._read(cg / "cpu.stat") or "").splitlines():
            if line.startswith("usage_usec "):
                out["cpu_usec"] = int(line.split()[1])
        return out


# ------------------------------------------------------------------------ daemon


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, -(-len(ordered) * q // 100) - 1))]


class Fcd:
    def __init__(self, cfg, host, loop=None, logger=log):
        self.cfg, self.host, self.log = cfg, host, logger
        self.loop = loop or asyncio.get_running_loop()
        self.vms = {}
        self.slots = {}
        self.free = set()
        self.closing = False
        self.started = self.loop.time()
        self.recent = []
        self.counters = {
            "created": 0,
            "destroyed": 0,
            "refused_capacity": 0,
            "vm_exits": 0,
            "failed": {},
            "restored": 0,
            "cold_booted": 0,
            "restore_fallbacks": {},
            "warm_hits": 0,
            "warm_misses": 0,
            "warm_yielded": 0,
            # The memory half of _admit: which basis it compares, its memory refusals by the basis each one
            # was decided on (a warm build's refusals apart from a real create's), and how often the
            # working_set basis could not read memory.stat and compared memory.current instead.
            "admit_memory": {
                "basis": cfg.admit_memory_basis,
                "refused": {b: 0 for b in ADMIT_MEMORY_BASES},
                "warm_refused": {b: 0 for b in ADMIT_MEMORY_BASES},
                "fallbacks": 0,
            },
        }
        if (
            cfg.scratch
        ):  # absent when scratch is off, so everything fcd reports is as it was
            self.counters["scratch"] = {"on": 0, "off": {}}
        if cfg.cache_giveback:  # likewise
            self.counters["cache_giveback"] = {"on": 0, "off": {}}
        # Warm pool: ready, unassigned VMs per class, builds in flight, recent create
        # times per class (the demand), and the loop that keeps the pool at its target.
        self.warm = {k: collections.deque() for k in CLASSES}
        self.warm_building = dict.fromkeys(CLASSES, 0)
        self.demand = {k: collections.deque() for k in CLASSES}
        self.warm_wake = asyncio.Event()
        self.warm_round = asyncio.Condition()  # notified after each reconcile round
        self.warm_rounds = 0
        self.warm_task = None
        self.warm_builds = set()
        self.conns = set()
        self.server = None
        self.ops = {
            "create": (self.op_create, {"class", "scratch"}),
            "assign": (self.op_assign, {"vm", "jit_config", "runner_name"}),
            "destroy": (self.op_destroy, {"vm"}),
            "list": (self.op_list, set()),
            "metrics": (self.op_metrics, set()),
            "health": (self.op_health, set()),
            "snapshot_stage": (self.op_snapshot_stage, {"gen", "path", "shapes"}),
            "snapshot_test_create": (self.op_snapshot_test_create, {"gen", "class"}),
            "snapshot_activate": (self.op_snapshot_activate, {"gen", "classes"}),
            "snapshot_rollback": (self.op_snapshot_rollback, {"class"}),
            "snapshot_reclaim": (self.op_snapshot_reclaim, {"keep"}),
            "image_stage": (self.op_image_stage, {"name"}),
            "image_test_create": (self.op_image_test_create, {"name", "class"}),
            "image_activate": (self.op_image_activate, {"name"}),
            "image_rollback": (self.op_image_rollback, set()),
            "image_reclaim": (self.op_image_reclaim, {"keep"}),
        }

    async def start(self):
        usable = await self.host.setup(build_slots(self.cfg))
        self.slots = {s.index: s for s in usable}
        self.free = set(self.slots)
        self.host.busy = self._creating
        if self.cfg.warm_pool:
            self.warm_task = self.loop.create_task(self._warm_loop())

    def _creating(self):
        return any(v.state == "creating" for v in self.vms.values())

    # -- admission

    def _admit(self, klass, warm=False):
        """A slot for a new VM, or `capacity`. A warm-pool build must leave warm_headroom
        slots (and their boot allowance of memory) free for real creates, and is not
        counted as a refused create."""
        if self.closing:
            raise ApiError("shutting_down")
        headroom = self.cfg.warm_headroom if warm else 0

        def refuse(detail):
            if not warm:
                self.counters["refused_capacity"] += 1
            return ApiError("capacity", detail)

        if len(self.free) <= headroom:
            raise refuse("no free slot" + (" beyond the warm headroom" if warm else ""))
        try:
            current, limit = self.host.memory()
        except HostError as e:
            raise refuse(str(e)) from None
        basis, raw = "current", current
        if self.cfg.admit_memory_basis == "working_set":
            current, basis = self._admit_working_set(raw)
        pending = sum(1 for v in self.vms.values() if v.state == "creating")
        projected = current + (pending + 1 + headroom) * int(
            self.cfg.boot_reserve_gib * GIB
        )
        if projected > limit:
            counts = self.counters["admit_memory"]
            counts["warm_refused" if warm else "refused"][basis] += 1
            if basis == "working_set":
                raise refuse(
                    f"slice working set {current} (memory {raw}) + boot reserve exceeds {limit}"
                )
            raise refuse(f"slice memory {current} + boot reserve exceeds {limit}")
        return self.slots[min(self.free)]

    def _admit_working_set(self, current):
        """(bytes to compare, basis used): the slice's working set, or memory.current itself, counted as a
        fallback, when memory.stat cannot be read or has no inactive_file. A fallback never refuses by itself."""
        try:
            stat = self.host.memory_stat()
        except (HostError, OSError):
            stat = None
        value = working_set(current, stat)
        if value is None:
            self.counters["admit_memory"]["fallbacks"] += 1
            return current, "current"
        return value, "working_set"

    # -- RAM scratch admission

    def _scratch_owed(self):
        """Bytes the VMs already granted scratch have yet to use, by what each is expected to: what the
        host has promised them and not yet been asked for. What they have used is the host's own reading."""
        cfg, owed = self.cfg, 0
        for v in self.vms.values():
            if v.scratch_want and v.destroy_task is None and not v.scratch_released:
                expected = min(cfg.scratch_expected_bytes(v.klass), v.scratch_want)
                owed += max(0, expected - self.host.scratch_used(v))
        return owed

    def _scratch_charge(self, v, used):
        """Bytes of the tmpfs charged for a VM granted scratch: what it is expected to write for its class, or what
        it has already written if that is more, never more than its drive."""
        return min(v.scratch_want, max(used, self.cfg.scratch_expected_bytes(v.klass)))

    def _scratch_ledger(self):
        """What the tmpfs is charged for the VMs already granted scratch (`ScratchLedger`). Pages a guest has
        written are out of the tmpfs's free space already, so `unwritten` is each charge less its use and a VM past
        its charge adds nothing to it. The tmpfs's free space has to cover `unwritten`: a drive that is 12 GiB and
        takes 1 GiB is charged the 5 it is expected to take, not the 12 it could. The drives in full are
        `capacity`; a guest that writes past its charge is what makes the difference an overcommit."""
        committed = capacity = unwritten = 0
        for v in self.vms.values():
            # A VM being destroyed too: its VMM can write until it is proved gone. Its file is removed then, well
            # before the VM leaves `vms` (the disk's extents take minutes), and it commits nothing from there on.
            if v.scratch_want and not v.scratch_released:
                used = self.host.scratch_used(v)
                charge = self._scratch_charge(v, used)
                committed += charge
                capacity += v.scratch_want
                unwritten += max(0, charge - used)
        return ScratchLedger(committed, capacity, unwritten)

    def _scratch_decide(self, klass, hint, snapshot):
        """(capacity the new VM may use, None) or (0, why not). A VM that gets no scratch is created all the
        same and runs on its image disk: scratch never makes a create fail or wait.

        Scratch is charged once, as host RAM. Pages the guest has written are already out of MemAvailable, so
        they are not counted again; what the VMs with scratch are still expected to write is `owed` here (each
        one's expected use less its own use, by the same expectation this VM is held to). A new VM gets scratch
        only if MemAvailable would still be above the floor with its expected use and everyone's owed use taken
        off, memory pressure is under the limit, and the tmpfs can hold its expected use on top of what the
        granted VMs are still charged (`_scratch_ledger`) with `scratch_tmpfs_floor_gib` left over: once every
        guest has written what it is expected to, that much of the tmpfs is still free. The tmpfs is judged by
        the same expectation as memory, not by drive capacity: a medium drive is 12 GiB and a job writes
        0.2-1.3 GB, so charging the drive filled the pool with room nobody wrote (idle warm standbys held a third
        of it) and sent later VMs to the image disk. A guest can still write all of its drive; if enough of them
        write well past their expectation the tmpfs fills, and the floor is the margin they have to write
        through first.
        A warm VM was decided when it was built, so a later `scratch: false` does not reach it. The scheduler's
        admission has the same floor and pressure limit, and its growth model counts scratch with the guest's
        memory."""
        cfg, host = self.cfg, self.host
        if hint is False:
            return 0, "declined_by_scheduler"
        capacity = cfg.scratch_bytes(klass)
        if capacity <= 0:
            return 0, "class_disabled"
        if snapshot is not None:
            if not snapshot.scratch_bytes:
                return 0, "snapshot_without_scratch_drive"
            capacity = (
                snapshot.scratch_bytes
            )  # baked into vmstate: the drive is this size
        if not host.scratch_usable():
            return 0, "unavailable"
        try:
            available, pressure, free = (
                host.mem_available(),
                host.memory_pressure(),
                host.scratch_free(),
            )
        except HostError:
            return 0, "unknown_metrics"
        need = min(cfg.scratch_expected_bytes(klass), capacity)
        owed = self._scratch_owed()
        booting = sum(1 for v in self.vms.values() if v.state == "creating")
        if pressure >= cfg.scratch_psi_max:
            return 0, "memory_pressure"
        floor = int(cfg.scratch_floor_gib * GIB) + booting * int(
            cfg.boot_reserve_gib * GIB
        )
        if available - floor - owed - need < 0:
            return 0, "available_memory"
        if free - self._scratch_ledger().unwritten - need < int(
            cfg.scratch_tmpfs_floor_gib * GIB
        ):
            return 0, "scratch_full"
        return capacity, None

    def _scratch_note(self, vm):
        """Count how a built VM's scratch ended, for `metrics`."""
        if vm.scratch_state is None:
            return
        counts = self.counters["scratch"]
        if vm.scratch_state == "on":
            counts["on"] += 1
        else:
            reason = vm.scratch_state.removeprefix("off:")
            counts["off"][reason] = counts["off"].get(reason, 0) + 1

    def _scratch_report(self):
        host = self.host
        vms = self.vms.values()
        ledger = self._scratch_ledger()
        return {
            **host.scratch_status(),
            "used_bytes": sum(host.scratch_used(v) for v in vms if v.scratch_tmpfs),
            # What the tmpfs is charged for the granted VMs: each one's expected use, or its use if more, up to its
            # drive. The part not written yet is what free_bytes is checked against.
            "committed_bytes": ledger.committed,
            # The granted drives in full. Against committed_bytes (or total_bytes) it is the overcommit.
            "capacity_bytes": ledger.capacity,
            "vms": sum(1 for v in vms if v.scratch_state == "on"),
            "counters": self.counters["scratch"],
        }

    def _cache_note(self, vm):
        """Count how a built VM's cache give-back ended, for `metrics`."""
        if vm.cache_state is None:
            return
        counts = self.counters["cache_giveback"]
        if vm.cache_state == "on":
            counts["on"] += 1
        else:
            reason = vm.cache_state.removeprefix("off:")
            counts["off"][reason] = counts["off"].get(reason, 0) + 1

    def _cache_report(self):
        c = self.cfg
        return {
            **c.cache_giveback_fields(),
            **(
                {
                    "headroom_bytes_by_class": {
                        klass: int(gib * GIB)
                        for klass, gib in sorted(
                            c.cache_giveback_cap_headroom_gib_by_class.items()
                        )
                    }
                }
                if c.cache_giveback_mode == "cap"
                else {}
            ),
            "classes": sorted(c.cache_classes),
            "vms": sum(1 for v in self.vms.values() if v.cache_state == "on"),
            "counters": self.counters["cache_giveback"],
        }

    # -- lifecycle

    async def _phase(self, vm, name, awaitable):
        t0 = self.loop.time()
        try:
            return await awaitable
        except ApiError:
            raise
        except Exception as e:  # noqa: BLE001 - a failed step is named after its phase
            raise ApiError(PHASE_ERRORS[name], e) from None
        finally:
            vm.phases[name] = self.loop.time() - t0

    def _fail(self, reason):
        self.counters["failed"][reason] = self.counters["failed"].get(reason, 0) + 1

    def _observe_runner_phases(self, vm, result):
        if vm.runner_phases_active():
            age = min(self.cfg.vm_max_seconds, self.loop.time() - vm.created)
            phases = validated_runner_phases(result.get("phases"), age)
            if phases:
                vm.runner_phases = phases

    def _log_runner_phases(self, vm):
        if not vm.runner_phases_active():
            return
        phases, vm.runner_phases = vm.runner_phases, []
        vm.runner_phase_marker = None
        self.log(
            "runner_phases", vm=vm.id, phases=phases,
            truncated=not any(name == "worker_exit" for name, _ in phases),
        )

    def _start_destroy(self, vm, reason):
        if vm.destroy_task is None:
            vm.state = "destroying"
            vm.exited.set()  # wakes a create still waiting for readiness
            for timer in (vm.timer, vm.idle_timer):
                if timer is not None:
                    timer.cancel()
            # One owner per lifecycle: whatever is building or watching this VM stops.
            for task in (vm.build, vm.monitor):
                if task is not None and task is not asyncio.current_task():
                    task.cancel()
            vm.destroy_task = self.loop.create_task(self._destroy_loop(vm, reason))
            with contextlib.suppress(Exception):  # telemetry must never interrupt teardown
                self._log_runner_phases(vm)
        return vm.destroy_task

    async def _destroy_loop(self, vm, reason):
        t0 = self.loop.time()
        self.log("vm_destroying", vm=vm.id, reason=reason, state=vm.state)
        while True:
            vm.destroy_attempts += 1
            try:
                await self.host.destroy(vm)
                getattr(self.host, "snapshot_release", lambda vm: None)(vm)
                break
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - retried until proven gone
                self.log(
                    "vm_destroy_failed",
                    vm=vm.id,
                    attempt=vm.destroy_attempts,
                    error=str(e)[:300],
                )
                await asyncio.sleep(self.cfg.destroy_retry)
        vm.phases["destroy"] = self.loop.time() - t0
        self.vms.pop(vm.id, None)
        self.free.add(vm.slot.index)
        self.counters["destroyed"] += 1
        self.recent.append(
            {
                "vm": vm.id,
                "class": vm.klass,
                "reason": reason,
                "boot": "restore" if vm.snapshot is not None else "cold",
                "warm": vm.warm_hit,
                "runner": vm.runner,
                "phases_ms": self._ms(vm),
            }
        )
        del self.recent[:-1024]
        vm.gone.set()
        self.warm_wake.set()  # a warm VM's slot is back: the pool may be short

    def _ms(self, vm):
        """vm.phases as phases_ms: seconds as milliseconds, and the counts (COUNT_PHASES) as they are."""
        return {k: v if k in COUNT_PHASES else round(v * 1000, 1) for k, v in vm.phases.items()}

    def _expired(self, vm):
        if vm.destroy_task is None:
            self._fail("max_lifetime")
            self._start_destroy(vm, "max_lifetime")

    def _unassigned(self, vm):
        """A ready VM nobody assigned: its orchestrator is gone or lost track of it."""
        if vm.state == "ready" and vm.destroy_task is None:
            self._fail("unassigned_timeout")
            self._start_destroy(vm, "unassigned_timeout")

    def _vm_exited(self, vm):
        if vm.destroy_task is not None:
            return
        self.counters["vm_exits"] += 1
        vm.exited.set()
        if vm.state != "creating":  # create() sees the event itself
            self._start_destroy(vm, "vm_exited")

    async def _wait_ready(self, vm):
        """Probe until the guest agent answers: at most probe_timeout per attempt,
        ready_deadline overall. Enforced here, whatever the host's probe does."""
        cfg = self.cfg
        restoring = vm.snapshot is not None
        deadline = self.loop.time() + (
            cfg.restore_deadline if restoring else cfg.ready_deadline
        )
        interval = cfg.restore_probe_interval if restoring else cfg.probe_interval
        last = "no attempt"
        while True:
            if vm.exited.is_set():
                raise ApiError("vm_exited", self.host.console_tail(vm))
            remaining = deadline - self.loop.time()
            if remaining <= 0:
                raise ApiError("ready_timeout", f"{last}; {self.host.console_tail(vm)}")
            attempt = min(cfg.probe_timeout, remaining)
            probe = asyncio.ensure_future(self.host.probe(vm, attempt))
            exited = asyncio.ensure_future(vm.exited.wait())
            try:
                await asyncio.wait(
                    {probe, exited},
                    timeout=attempt,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if probe.done():
                    try:
                        reply = probe.result()
                        # A timed-out probe cannot change the accepted boot's capability.
                        vm.runner_phases_capable = (
                            isinstance(reply, dict)
                            and reply.get("ready") is True
                            and reply.get("runner_phases") is True
                        )
                        return reply
                    except RestoreFailed as e:
                        raise ApiError(e.code, e.detail) from None
                    except HostError as e:
                        last = str(e)
                elif not exited.done():
                    last = "probe attempt timed out"
            finally:
                probe.cancel()
                exited.cancel()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(vm.exited.wait(), interval)

    async def _spawn(self, vm):
        await self.host.start(vm)
        self.host.watch(vm, lambda: self._vm_exited(vm))

    async def op_create(self, req, conn):
        klass = req.get("class")
        if klass not in CLASSES:
            raise ApiError("bad_class", f"expected one of {sorted(CLASSES)}")
        if self.closing:
            raise ApiError("shutting_down")
        scratch = req.get("scratch")
        if scratch is not None and not isinstance(scratch, bool):
            raise ApiError("bad_request", "scratch must be true or false")
        self._note_demand(klass)
        vm = self._take_warm(klass)
        if vm is None:
            try:
                vm = await self._provision(klass, conn, scratch=scratch)
            except ApiError as e:
                if e.code != "capacity" or not await self._yield_warm():
                    raise
                vm = await self._provision(klass, conn, scratch=scratch)
        elif conn.lost():
            self._start_destroy(vm, "lost_socket")
            raise ApiError("lost_socket")
        return {
            "vm": vm.id,
            "class": klass,
            "shape": {"vcpus": vm.vcpu, "memory_gib": vm.memory_gib},
            "slot": vm.slot.index,
            "guest_ip": vm.slot.guest_ip,
            "runner_name": vm.runner_name,
            "boot": "restore" if vm.snapshot is not None else "cold",
            "warm": vm.warm_hit,
            **({"restore_error": vm.restore_error} if vm.restore_error else {}),
            "phases_ms": self._ms(vm),
        }

    async def op_snapshot_stage(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        if "shapes" in req:
            return await self.host.snapshot_stage(
                req.get("gen"), req.get("path"), req.get("shapes")
            )
        return await self.host.snapshot_stage(req.get("gen"), req.get("path"))

    async def op_snapshot_test_create(self, req, conn):
        klass = req.get("class")
        if not isinstance(klass, str) or klass not in CLASSES:
            raise ApiError("bad_class", f"expected one of {sorted(CLASSES)}")
        if self.closing:
            raise ApiError("shutting_down")
        gen = self.host._generation_name(req.get("gen"))
        snapshot = self.host.staged_snapshot(gen, klass)
        vm = await self._provision(klass, conn, snapshot=snapshot, probe=True)
        return {
            "vm": vm.id,
            "class": klass,
            "gen": gen,
            "slot": vm.slot.index,
            "guest_ip": vm.slot.guest_ip,
            "boot": "restore",
            "shape": {"vcpus": vm.vcpu, "memory_gib": vm.memory_gib},
            "phases_ms": self._ms(vm),
        }

    async def op_snapshot_activate(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        result = await self.host.snapshot_activate(req.get("gen"), req.get("classes"))
        for klass in result["activated"]:
            self._warm_alive(klass)
        self.warm_wake.set()
        return result

    async def op_snapshot_rollback(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        result = await self.host.snapshot_rollback(req.get("class"))
        for klass in result["activated"]:
            self._warm_alive(klass)
        self.warm_wake.set()
        return result

    async def op_snapshot_reclaim(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        return await self.host.snapshot_reclaim(req.get("keep", 1))

    # -- cold-boot image generations: fcd stages, tests, activates and rolls back the image every cold boot
    # (medium-lite, medium-4c, fast, and the fallback of every class) clones, without a restart.

    async def op_image_stage(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        return await self.host.image_stage(req.get("name"))

    async def op_image_test_create(self, req, conn):
        """Cold boot one test VM of `class` from the staged image (admitted like any create, never listed or
        assignable), check agent-ready, ARP and identity, destroy it, and record the result: an image is
        activatable only while its recorded tests pass."""
        klass = req.get("class")
        if not isinstance(klass, str) or klass not in CLASSES:
            raise ApiError("bad_class", f"expected one of {sorted(CLASSES)}")
        if self.closing:
            raise ApiError("shutting_down")
        name = self.host._image_name(req.get("name"))
        self.host.image_test_begin(name)  # image_missing / image_not_ready; holds the shards against reclaim
        t0, vm = self.loop.time(), None
        result = {"ok": False, "error": "cancelled"}
        try:
            try:
                vm = await self._provision(klass, conn, probe=True, image=name)
            except ApiError as e:
                result = {"ok": False, "error": f"{e.code}: {e.detail[:200]}".rstrip(": ")}
                raise ApiError("image_test_failed", result["error"]) from None
            checks = await self.host.image_checks(vm)
            phases = self._ms(vm)
            problems = [
                f"{check}: {problem}"
                for check, verdict in checks.items()
                for problem in verdict["problems"]
            ]
            result = {
                "ok": not problems,
                "error": "; ".join(problems)[:300] or None,
                "vm": vm.id,
                "slot": vm.slot.index,
                "shape": {"vcpus": vm.vcpu, "memory_gib": vm.memory_gib},
                "agent_ready": True,
                "checks": checks,
                "phases_ms": phases,
            }
            if problems:
                raise ApiError("image_test_failed", result["error"])
        finally:
            # Recorded before any await, so a cancelled request still records its (failed) test and releases the
            # image; the VM itself holds the image's shards until it is proved destroyed.
            result["total_ms"] = round((self.loop.time() - t0) * 1000, 1)
            self.host.image_test_end(name, klass, result)
            self.log("image_test", image=name, ok=result["ok"], error=result.get("error"), **{"class": klass})
            if vm is not None:
                task = self._start_destroy(vm, "image_test")
                try:
                    await asyncio.wait_for(asyncio.shield(task), self.cfg.destroy_reply)
                except asyncio.TimeoutError:  # destroy keeps retrying; the test does not pass on a VM still there
                    result.update(ok=False, error="destroy_incomplete: " + vm.id)
                    raise ApiError("image_test_failed", result["error"]) from None
        return {"name": name, "class": klass, "boot": "cold", "destroyed": True, **result}

    async def op_image_activate(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        return self._image_switched(await self.host.image_activate(req.get("name")))

    def _image_switched(self, result):
        for klass in CLASSES:
            self._warm_alive(klass)
        self.warm_wake.set()
        return result

    async def op_image_rollback(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        return self._image_switched(await self.host.image_rollback())

    async def op_image_reclaim(self, req, conn):
        if self.closing:
            raise ApiError("shutting_down")
        return await self.host.image_reclaim(req.get("keep", 1))

    async def _provision(
        self,
        klass,
        conn=None,
        warm=False,
        scratch=None,
        snapshot=None,
        probe=False,
        image=None,
    ):
        """Build one VM to `ready`: restore the class snapshot when there is a usable one,
        else cold boot. `conn` is the requester (None for the warm pool's own builds);
        `scratch` False declines RAM scratch for this VM (the scheduler's way of saying the host cannot
        spare it), anything else leaves it to fcd's own admission."""
        slot = self._admit(klass, warm)
        if not probe:
            snapshot = self.host.snapshot_for(klass)
        vm = None
        if snapshot is not None and not probe:
            vm = self.host.take_standby(klass, snapshot)
        if vm is not None:  # a VMM that is already running: only the load is left
            vm.slot, vm.created = slot, self.loop.time()
            self.host.watch(vm, lambda: self._vm_exited(vm))
        else:
            vm = VM(self.cfg, klass, slot, self.loop.time(), snapshot)
        vm.snapshot_probe = probe
        vm.image_name = image
        getattr(self.host, "snapshot_acquire", lambda vm: None)(vm)
        if snapshot is None and image is None:
            vm.restore_error = self._restore_skipped(klass)
        if self.cfg.scratch:
            # Decided and registered with no await between, so two creates cannot both be granted the
            # same last bytes of memory.
            vm.scratch_want, why = self._scratch_decide(klass, scratch, snapshot)
            vm.scratch_state = "pending" if vm.scratch_want else "off:" + why
        self.vms[vm.id] = vm
        self.free.discard(slot.index)
        vm.timer = self.loop.call_later(self.cfg.vm_max_seconds, self._expired, vm)
        vm.build = self.loop.create_task(self._build(vm))
        try:
            await asyncio.shield(vm.build)
        except asyncio.CancelledError:
            if vm.build.cancelled():  # destroyed while it was being created
                raise ApiError(
                    "destroyed", "destroyed while it was being created"
                ) from None
            self._fail("cancelled")  # the requester went away
            self._start_destroy(vm, "cancelled")
            raise
        except Exception as e:  # noqa: BLE001 - any failed step destroys the VM
            error = e if isinstance(e, ApiError) else ApiError("internal", e)
            self._fail(error.code)
            self.log(
                "vm_create_failed",
                vm=vm.id,
                error=error.code,
                detail=error.detail[:300],
            )
            await asyncio.shield(self._start_destroy(vm, error.code))
            raise error from None
        if vm.destroy_task is not None:  # exited between the last probe and now
            raise ApiError("vm_exited")
        vm.state = "ready"
        vm.phases["total"] = self.loop.time() - vm.created
        self.counters["created"] += 1
        self.counters["restored" if vm.snapshot is not None else "cold_booted"] += 1
        if self.cfg.scratch:
            self._scratch_note(vm)
        if self.cfg.cache_giveback:
            self._cache_note(vm)
        if conn is not None and conn.lost():
            self._start_destroy(vm, "lost_socket")
            raise ApiError("lost_socket")
        if warm:
            vm.warm, vm.warm_since = True, self.loop.time()
            vm.idle_timer = self.loop.call_later(
                self.cfg.warm_idle_seconds, self._warm_expired, vm
            )
        else:
            vm.idle_timer = self.loop.call_later(
                self.cfg.unassigned_seconds, self._unassigned, vm
            )
        return vm

    def _restore_skipped(self, klass):
        """Why a create is cold booting although restore is configured, else None."""
        status = self.host.restore_status(klass)
        if status["state"] in ("off", "ready"):
            return None
        return status["error"] or "snapshot_" + status["state"]

    async def _build(self, vm):
        """Clone, start, wait for the guest agent. The VM's only creator: a destroy
        cancels it where it is suspended, so no later step ever starts. Work the
        host already began (a clone thread, a sent systemd-run) is settled by
        host.destroy before it tears the VM down.

        A restore (clone files, start the VMM, load the snapshot, re-identify, wait for
        the agent) that fails for any reason is torn down and replaced by a cold boot of
        the same VM, with the reason kept for the reply, the log and the counters."""
        if vm.snapshot is not None:
            t0 = self.loop.time()
            steps = (("load", self._load), ("ready", self._wait_ready))
            if not vm.standby:
                steps = (("clone", self.host.clone), ("spawn", self._spawn), *steps)
            try:
                for name, step in steps:
                    await self._phase(vm, name, step(vm))
                return
            except ApiError as e:
                if vm.snapshot_probe:
                    raise
                await self._restore_fell_back(vm, e, self.loop.time() - t0)
        for name, step in (
            ("clone", self.host.clone),
            ("spawn", self._spawn),
            ("ready", self._wait_ready),
        ):
            await self._phase(vm, name, step(vm))

    async def _restore_fell_back(self, vm, error, seconds):
        counts = self.counters["restore_fallbacks"]
        counts[error.code] = counts.get(error.code, 0) + 1
        diag = None  # what the VMM looks like from outside, before it is torn down
        with contextlib.suppress(Exception):
            diag = await asyncio.wait_for(self.host.diagnose(vm), 3.0)
        self.log(
            "restore_failed",
            vm=vm.id,
            error=error.code,
            detail=error.detail[:300],
            diag=diag,
            **{"class": vm.klass},
        )
        if (
            error.code == "restore_unsupported"
            and self.host.snapshot_for(vm.klass) is vm.snapshot
        ):
            # Every restore of this class would fail the same way; stop trying it.
            self.host.refuse_snapshot(vm.klass, error.code + ": " + error.detail)
        vm.restore_error = f"{error.code}: {error.detail[:200]}".rstrip(": ")
        await self.host.destroy(
            vm
        )  # the failed attempt's VMM, files and watcher, proved gone
        getattr(self.host, "snapshot_release", lambda vm: None)(vm)
        vm.phases = {"restore_attempt": seconds}
        vm.use_snapshot(None)
        if vm.scratch_want:
            # The cold boot's drive is the configured size, not the snapshot's, and the room the tmpfs had for
            # the snapshot's drive may not be there for this one: decide again, as a create does, with this VM
            # holding nothing meanwhile (the failed attempt's file went with its VMM). It counts as booting in
            # that decision: one boot allowance on the cautious side.
            vm.scratch_want = 0
            vm.scratch_want, why = self._scratch_decide(vm.klass, None, None)
            vm.scratch_state = "pending" if vm.scratch_want else "off:" + why

    async def _load(self, vm):
        """Load the snapshot, giving up the moment the VMM dies."""
        load = asyncio.ensure_future(self.host.load(vm))
        exited = asyncio.ensure_future(vm.exited.wait())
        try:
            await asyncio.wait({load, exited}, return_when=asyncio.FIRST_COMPLETED)
            if not load.done():
                raise ApiError("vm_exited", self.host.console_tail(vm))
            load.result()
        finally:
            load.cancel()
            exited.cancel()

    # -- warm pool

    def _note_demand(self, klass):
        now = self.loop.time()
        times = self.demand[klass]
        times.append(now)
        while times and now - times[0] > self.cfg.warm_window_seconds:
            times.popleft()

    def _warm_target(self, klass):
        """The base for the class, or the most creates seen in any burst-length window
        of the last warm_window_seconds, whichever is more, up to warm_max."""
        if not self.cfg.warm_pool:
            return 0
        times, burst, peak, low = self.demand[klass], self.cfg.warm_burst_seconds, 0, 0
        for high, at in enumerate(times):
            while at - times[low] > burst:
                low += 1
            peak = max(peak, high - low + 1)
        return min(self.cfg.warm_max, max(self.cfg.warm_base(klass), peak))

    def _warm_alive(self, klass):
        pool = self.warm[klass]
        snapshot = self.host.snapshot_for(klass)
        image = getattr(self.host, "image_name", None)
        for vm in list(pool):
            if (
                vm.destroy_task is not None
                or vm.state != "ready"
                or vm.snapshot is not snapshot
                # a warm cold boot of an image an activation or rollback replaced
                or (vm.snapshot is None and image is not None and vm.image_ref != image)
            ):
                pool.remove(vm)
                if vm.destroy_task is None and vm.state == "ready" and vm.warm:
                    self._start_destroy(vm, "snapshot_replaced")
        return pool

    def _take_warm(self, klass):
        """Hand the oldest warm VM of the class to this create, if there is one."""
        if not self.cfg.warm_pool:
            return None
        pool = self._warm_alive(klass)
        if not pool:
            self.counters["warm_misses"] += 1
            self.warm_wake.set()
            return None
        vm = pool.popleft()
        vm.warm, vm.warm_hit = False, True
        vm.phases["warm_age"] = self.loop.time() - vm.warm_since
        if vm.idle_timer is not None:
            vm.idle_timer.cancel()
        vm.idle_timer = self.loop.call_later(
            self.cfg.unassigned_seconds, self._unassigned, vm
        )
        # The job's lifetime starts now, not when the VM was built, however long it waited.
        vm.timer.cancel()
        vm.timer = self.loop.call_later(self.cfg.vm_max_seconds, self._expired, vm)
        self.counters["warm_hits"] += 1
        self.warm_wake.set()  # build the replacement now, alongside this create
        return vm

    async def _yield_warm(self):
        """A real create was refused for capacity: give back one warm VM's slot and memory
        (from the class with the most), once it is proved gone. False if none is warm or
        its teardown is not done within destroy_reply."""
        victim = None
        for klass in CLASSES:
            pool = self._warm_alive(klass)
            if pool and (victim is None or len(pool) > len(self.warm[victim.klass])):
                victim = pool[-1]
        if victim is None:
            return False
        self.warm[victim.klass].remove(victim)
        self.counters["warm_yielded"] += 1
        try:
            await asyncio.wait_for(
                asyncio.shield(self._start_destroy(victim, "warm_yield")),
                self.cfg.destroy_reply,
            )
        except asyncio.TimeoutError:
            # Still being torn down (the destroy loop keeps retrying): the caller gets the
            # capacity error it would have had, rather than waiting on a stuck teardown.
            return False
        return True

    def _warm_expired(self, vm):
        """A warm VM nobody took in warm_idle_seconds is destroyed (and replaced)."""
        if vm.warm and vm.destroy_task is None:
            self._start_destroy(vm, "warm_idle")
            self.warm_wake.set()

    async def _warm_loop(self):
        while not self.closing:
            self.warm_wake.clear()
            try:
                self._warm_fill()
            except Exception as e:  # noqa: BLE001 - the next round retries
                self.log("warm_fill_failed", error=str(e)[:200])
            async with self.warm_round:
                self.warm_rounds += 1
                self.warm_round.notify_all()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    self.warm_wake.wait(), self.cfg.warm_reconcile_seconds
                )

    def _warm_fill(self):
        """Start every build the pool is short of, all at once. While a snapshot is
        still being verified the pool waits, so it is not stocked with cold boots."""
        if self.closing or not self.host.restore_settled():
            return
        for klass in CLASSES:
            short = (
                self._warm_target(klass)
                - len(self._warm_alive(klass))
                - self.warm_building[klass]
            )
            for _ in range(max(0, short)):
                self.warm_building[klass] += 1
                task = self.loop.create_task(self._warm_build(klass))
                self.warm_builds.add(task)
                task.add_done_callback(self.warm_builds.discard)

    async def _warm_build(self, klass):
        try:
            vm = await self._provision(klass, warm=True)
            if vm.snapshot is not self.host.snapshot_for(klass):
                self._start_destroy(vm, "snapshot_replaced")
            else:
                self.warm[klass].append(vm)
        except (
            ApiError
        ) as e:  # a refusal is routine (no slot, memory); retried next round
            self.log(
                "warm_build_failed",
                error=e.code,
                detail=e.detail[:200],
                **{"class": klass},
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.log("warm_build_failed", error=type(e).__name__, **{"class": klass})
        finally:
            self.warm_building[klass] -= 1

    def warm_status(self):
        if not self.cfg.warm_pool:
            return None
        return {
            k: {
                "ready": len(self._warm_alive(k)),
                "building": self.warm_building[k],
                "target": self._warm_target(k),
            }
            for k in CLASSES
        }

    def _get(self, req):
        vm_id = req.get("vm")
        if not isinstance(vm_id, str) or not HEX32.fullmatch(vm_id):
            raise ApiError("bad_request", "vm must be a 32 hex id")
        return self.vms.get(vm_id)

    async def op_assign(self, req, conn):
        vm = self._get(req)
        if vm is not None and vm.snapshot_probe:
            raise ApiError("probe_vm", "snapshot test VMs cannot be assigned")
        jit = req.get("jit_config")
        if not isinstance(jit, str) or not 1 <= len(jit) <= 50000:
            raise ApiError(
                "bad_request", "jit_config must be a string of 1..50000 characters"
            )
        if vm is None:
            raise ApiError("unknown_vm")
        runner_name = req.get("runner_name", vm.runner_name)
        if runner_name != vm.runner_name:
            raise ApiError("bad_request", "runner_name must be " + vm.runner_name)
        if vm.state != "ready":
            raise ApiError("bad_state", vm.state)
        vm.state = (
            "assigned"  # claimed before the first await: a second assign is refused
        )
        vm.warm = (
            False  # assigned without a create (found by `list`): no longer the pool's
        )
        if vm.idle_timer is not None:
            vm.idle_timer.cancel()
        # A warm VM may have been ready long before this job was assigned.
        if vm.runner_phases_capable:
            vm.runner_phase_marker = runner_phase_marker()
        try:
            await self._phase(
                vm,
                "assign",
                self.host.assign(vm, jit, runner_name, self.cfg.assign_timeout),
            )
        except asyncio.CancelledError:
            self._fail("cancelled")
            self._start_destroy(vm, "cancelled")
            raise
        except Exception as e:  # noqa: BLE001 - a failed assign destroys the VM
            error = e if isinstance(e, ApiError) else ApiError("internal", e)
            self._fail(error.code)
            self.log(
                "vm_assign_failed",
                vm=vm.id,
                error=error.code,
                detail=error.detail[:300],
            )
            await asyncio.shield(self._start_destroy(vm, error.code))
            raise error from None
        if conn.lost():
            self._start_destroy(vm, "lost_socket")
            raise ApiError("lost_socket")
        if vm.destroy_task is None:
            vm.monitor = self.loop.create_task(self._watch_runner(vm))
        return {
            "vm": vm.id,
            "state": "assigned",
            "runner_name": runner_name,
            "phases_ms": self._ms(vm),
        }

    async def _watch_runner(self, vm):
        """Poll the guest's `status` until its runner exits; an ephemeral runner's
        VM has nothing left to do then. A slow or unreachable agent is not a dead
        runner, so only an explicit terminal state destroys the VM."""
        while True:
            try:
                await asyncio.wait_for(vm.exited.wait(), self.cfg.status_interval)
                return  # destruction is already under way
            except asyncio.TimeoutError:
                pass
            try:
                result = await self.host.status(vm, self.cfg.probe_timeout)
            except HostError as e:
                if vm.destroy_task is not None:
                    return
                self.log("runner_status_failed", vm=vm.id, error=str(e)[:200])
                continue
            if vm.destroy_task is not None:  # status completed despite cancellation
                return
            vm.runner = {
                k: result.get(k) for k in ("state", "exit_code", "signal", "result")
            }
            with contextlib.suppress(Exception):
                self._observe_runner_phases(vm, result)
            if self.cfg.cache_giveback:
                vm.cache_stats = (result.get("cache_giveback") or {}).get("stats")
            if vm.runner["state"] == "terminal":
                self.log("runner_exited", vm=vm.id, **vm.runner)
                self._start_destroy(vm, "runner_exited")
                return

    async def op_destroy(self, req, conn):
        vm = self._get(req)
        if vm is None:
            return {"vm": req["vm"], "gone": True}
        task = self._start_destroy(vm, "requested")
        try:
            await asyncio.wait_for(asyncio.shield(task), self.cfg.destroy_reply)
        except asyncio.TimeoutError:
            raise ApiError(
                "destroy_incomplete", f"{vm.destroy_attempts} attempts; retrying"
            ) from None
        return {"vm": vm.id, "gone": True}

    async def op_list(self, req, conn):
        now = self.loop.time()
        return {
            "vms": [
                {
                    "vm": v.id,
                    "class": v.klass,
                    "state": v.state,
                    "slot": v.slot.index,
                    "runner": (v.runner or {}).get("state"),
                    "warm": v.warm,  # fcd's own: a scheduler must not destroy it
                    "age_s": round(now - v.created, 1),
                }
                for v in self.vms.values()
                if not v.snapshot_probe
            ]
        }

    async def op_metrics(self, req, conn):
        now = self.loop.time()
        vms = []
        # Only a VM running a job: an idle one's guest holds nothing worth a peak, and its VMM is left alone.
        reader = getattr(self.host, "guest_memory", None)
        running = (
            [v for v in self.vms.values() if v.state == "assigned"] if reader else []
        )
        found = await asyncio.gather(
            *(reader(v) for v in running), return_exceptions=True
        )  # metrics never fails on it
        guests = {v.id: g for v, g in zip(running, found) if isinstance(g, dict)}
        for v in self.vms.values():
            vms.append(
                {
                    "vm": v.id,
                    "class": v.klass,
                    "state": v.state,
                    "slot": v.slot.index,
                    "pid": v.pid,
                    "shape": {"vcpus": v.vcpu, "memory_gib": v.memory_gib},
                    "disk": v.disk_source,
                    "boot": "restore" if v.snapshot is not None else "cold",
                    "warm": v.warm,
                    "from_warm_pool": v.warm_hit,
                    "identity": v.identity,
                    "restore_error": v.restore_error,
                    "age_s": round(now - v.created, 1),
                    "phases_ms": self._ms(v),
                    **self.host.stats(v),
                    **({"guest": guests[v.id]} if v.id in guests else {}),
                    **(
                        {
                            "scratch": {
                                "state": v.scratch_state,
                                "cap_bytes": v.scratch_size if v.scratch_want else 0,
                                "used_bytes": self.host.scratch_used(v),
                            }
                        }
                        if self.cfg.scratch
                        else {}
                    ),
                    **(
                        {
                            "cache_giveback": {
                                "state": v.cache_state,
                                "stats": v.cache_stats,
                            }
                        }
                        if self.cfg.cache_giveback
                        else {}
                    ),
                }
            )
        current, limit = self.host.memory()
        clones = [
            r["phases_ms"]["clone"]
            for r in [*self.recent, *vms]
            if "clone" in r["phases_ms"]
        ]
        return {
            "vms": vms,
            "shapes": {
                kind: {"vcpus": cpu, "memory_gib": mem}
                for kind, (cpu, mem) in (
                    (k, getattr(self.host, "class_shape", self.cfg.shape)(k))
                    for k in CLASSES
                )
            },
            "recent": self.recent[-256:],
            "slice": {"memory_current": current, "admission_limit": limit},
            "slots": self._slot_counts(),
            "restore": self._restore_report(),
            # the VMMs waiting in the standby pool: running units that `vms` does not list
            "standby": getattr(self.host, "standby_status", lambda: None)(),
            "warm_pool": self.warm_status(),
            "clone_ms": {
                "count": len(clones),
                "p50": percentile(clones, 50),
                "p95": percentile(clones, 95),
            },
            # the clone pool and the delete pool: what is queued and running in each, and the deletes not yet done
            **self._pool_report(),
            "counters": self.counters,
            **({"scratch": self._scratch_report()} if self.cfg.scratch else {}),
            **(
                {"cache_giveback": self._cache_report()}
                if self.cfg.cache_giveback
                else {}
            ),
        }

    def _pool_report(self):
        pools = getattr(self.host, "pool_report", dict)()
        return {"io_pool": pools.get("io_pool"), "delete_pool": pools.get("delete_pool")}

    def _restore_report(self):
        status = getattr(self.host, "restore_status", None)
        return {
            "enabled": self.cfg.restore,
            "classes": {k: status(k) for k in CLASSES} if status else None,
            "pool": getattr(self.host, "restore_pool", lambda: None)(),
            "pinned": getattr(self.host, "pinned_status", lambda: None)(),
            "staged": getattr(self.host, "staged_status", lambda: {})(),
            "generations": getattr(self.host, "generations_status", lambda: {})(),
        }

    def _slot_counts(self):
        return {
            "total": len(self.slots),
            "free": len(self.free),
            "in_use": len(self.slots) - len(self.free),
        }

    async def op_health(self, req, conn):
        stuck = sum(1 for v in self.vms.values() if v.destroy_attempts > 1)
        by_state = {}
        for v in self.vms.values():
            by_state[v.state] = by_state.get(v.state, 0) + 1
        return {
            "status": "degraded" if stuck or self.closing else "ok",
            "version": VERSION,
            "pid": os.getpid(),
            "uptime_s": round(self.loop.time() - self.started, 1),
            "image": getattr(
                self.host,
                "image_status",
                lambda: {"current": self.cfg.image, "previous": None, "staged": {}},
            )(),
            "slots": self._slot_counts(),
            "clone_pool": getattr(self.host, "clone_pool", lambda: None)(),
            "restore": self._restore_report(),
            "warm_pool": self.warm_status(),
            "vms": by_state,
            "stuck_destroys": stuck,
            **({"scratch": self._scratch_report()} if self.cfg.scratch else {}),
            **(
                {"cache_giveback": self._cache_report()}
                if self.cfg.cache_giveback
                else {}
            ),
        }

    # -- socket

    def peer_allowed(self, sock):
        """Belt and braces over the socket's 0660 root:group mode."""
        try:
            pid, uid, gid = struct.unpack(
                "3i",
                sock.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
                ),
            )
            if uid == 0:
                return True
            allowed = grp.getgrnam(self.cfg.group).gr_gid
            if gid == allowed:
                return True
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("Groups:"):
                    return str(allowed) in line.split()[1:]
        except (OSError, KeyError, ValueError, struct.error):
            pass
        return False

    async def bind(self):
        path = self.cfg.socket
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(path)
        except OSError:
            pass
        else:
            raise HostError("another_fcd_is_listening")
        finally:
            probe.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        old = os.umask(0o117)
        try:
            self.server = await asyncio.start_unix_server(
                self._client, path=path, limit=API_LINE_LIMIT, backlog=512
            )
        finally:
            os.umask(old)
        os.chown(path, -1, grp.getgrnam(self.cfg.group).gr_gid)
        os.chmod(path, 0o660)

    async def _client(self, reader, writer):
        task = asyncio.current_task()
        self.conns.add(task)
        conn = Conn(reader, writer)
        requests = set()
        try:
            allowed = self.peer_allowed(writer.get_extra_info("socket"))
            while not self.closing:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    self._reply(writer, {"ok": False, "error": "request_too_large"})
                    return
                if not line:
                    return
                if (
                    not allowed
                ):  # answered after reading, or the close resets the reply away
                    self._reply(writer, {"ok": False, "error": "forbidden"})
                    return
                req = asyncio.ensure_future(self._request(line, conn))
                requests.add(req)
                req.add_done_callback(requests.discard)
        finally:
            # A lost socket cancels what this client had in flight; create/assign
            # turn that into a destroyed VM.
            for req in requests:
                req.cancel()
            await asyncio.gather(*requests, return_exceptions=True)
            writer.close()
            self.conns.discard(task)

    def _reply(self, writer, body):
        if not writer.is_closing():
            writer.write(
                json.dumps(body, separators=(",", ":"), default=str).encode() + b"\n"
            )

    async def _request(self, line, conn):
        rid = None
        try:
            try:
                req = json.loads(line)
            except ValueError:
                raise ApiError("bad_request", "not JSON") from None
            if not isinstance(req, dict):
                raise ApiError("bad_request", "request must be an object")
            rid = req.get("id")
            handler = self.ops.get(req.get("op"))
            if handler is None:
                raise ApiError("bad_request", "unknown op")
            extra = set(req) - handler[1] - {"op", "id"}
            if extra:
                raise ApiError(
                    "bad_request",
                    "unknown fields: " + ",".join(sorted(map(str, extra))),
                )
            body = {"ok": True, **await handler[0](req, conn)}
        except ApiError as e:
            body = {"ok": False, "error": e.code, "detail": e.detail}
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.log("request_failed", error=type(e).__name__, detail=str(e)[:300])
            body = {"ok": False, "error": "internal"}
        if rid is not None:
            body["id"] = rid
        self._reply(conn.writer, body)

    async def shutdown(self):
        self.closing = True
        self.warm_wake.set()
        for task in [self.warm_task, *self.warm_builds]:
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(t for t in [self.warm_task, *self.warm_builds] if t is not None),
            return_exceptions=True,
        )
        if self.server is not None:
            self.server.close()
        for task in list(self.conns):
            task.cancel()
        await asyncio.gather(*self.conns, return_exceptions=True)
        tasks = [self._start_destroy(vm, "shutdown") for vm in list(self.vms.values())]
        await asyncio.gather(*tasks, return_exceptions=True)


class Conn:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    def lost(self):
        return self.writer.is_closing() or self.reader.at_eof()


# --------------------------------------------------------------------------- CLI


def notify(message):
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect("\0" + path[1:] if path.startswith("@") else path)
        s.sendall(message.encode())


async def extend_start_timeout(interval, notifier=None):
    """While the daemon starts, tell systemd it is alive (EXTEND_TIMEOUT_USEC) every
    `interval` seconds, each time good for three more, so a slow sweep is not a hang."""
    notifier = notifier or notify
    usec = int(max(interval, 1.0) * 3 * 1_000_000)
    while True:
        with contextlib.suppress(
            OSError
        ):  # the daemon must start even if systemd cannot be told
            notifier(f"EXTEND_TIMEOUT_USEC={usec}")
        await asyncio.sleep(interval)


async def serve(cfg):
    host = SystemHost(cfg)
    fcd = Fcd(cfg, host)
    starting = asyncio.ensure_future(extend_start_timeout(cfg.startup_extend_interval))
    try:
        await fcd.start()
        await fcd.bind()
    finally:
        starting.cancel()
    stop = asyncio.Event()

    def stopping():
        host.verify_stop.set()
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopping)
    notify("READY=1")
    log("serving", socket=cfg.socket, slots=len(fcd.slots), image=getattr(host, "image_name", cfg.image))
    # Serving comes first; the old VMs' disks, which sweep only set aside, go now.
    host.purge_task = asyncio.ensure_future(host.purge_trash())
    await stop.wait()
    log("stopping")
    await fcd.shutdown()
    await host.close()
    await host.sweep()


def call(cfg, op, fields):
    """Blocking client for operators: fcd.py call create class=small."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(float(os.environ.get("FCD_CALL_TIMEOUT_S", "240")))
        s.connect(cfg.socket)
        s.sendall(json.dumps({"op": op, **fields}).encode() + b"\n")
        return s.makefile("rb").readline().decode()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    sub.add_parser("sweep")
    p = sub.add_parser("call")
    p.add_argument("op")
    p.add_argument("fields", nargs="*", help="key=value pairs")
    args = parser.parse_args(argv)
    cfg = Config.from_env()
    if args.command == "serve":
        asyncio.run(serve(cfg))
    elif args.command == "sweep":
        asyncio.run(SystemHost(cfg).sweep())
    else:
        reply = call(cfg, args.op, dict(f.split("=", 1) for f in args.fields))
        print(reply, end="")
        return 0 if json.loads(reply).get("ok") else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
