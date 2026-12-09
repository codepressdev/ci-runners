#!/usr/bin/env python3
"""A CI job's disk writes, and how many bytes of them reach the guest's virtual disk.

Run INSIDE a throwaway guest (an LXD VM from the CI image is enough; fcd cannot run a command in a
live Firecracker guest). The bytes that reach the virtual disk are what the VMM, and then the host,
has to write, so this measures what guest-side dirty settings save.

    python3 -I guest_writeback_probe.py job GB SECONDS [--anon-gib N] [--dir DIR] [--disk sda]
    python3 -I guest_writeback_probe.py sweep [A C E ...]     # root: sets the vm.dirty_* of each config

`job` writes like a job: 30% of the bytes in the first tenth of the run (checkout, install), the rest
steadily (build, test), 15% of the later writes overwriting earlier ones, 35% of the later files temp
files deleted at 70% of the run. It stops at SECONDS without syncing, as destroying the VM does, and
prints one JSON line. `sweep` runs three job sizes under each named set of dirty settings, each in a
fresh systemd scope (a new cgroup, as a job's is), and puts the settings back.
"""

import argparse
import json
import mmap
import os
import shutil
import subprocess
import sys
import time

CHUNK = 1 << 20
# name: (dirty_expire_centisecs, dirty_background_ratio, dirty_ratio, dirty_writeback_centisecs)
CONFIGS = {
    "A": (3000, 10, 20, 500),  # the kernel defaults
    "B": (60000, 10, 20, 500),  # a 600 s expiry alone
    "C": (60000, 40, 60, 500),  # and the ratios, which are of available memory
    "E": (60000, 40, 60, 0),  # and no periodic flusher: what guest-setup.sh bakes (writes go out only past the background ratio)
}
VM_KEYS = (
    "dirty_expire_centisecs",
    "dirty_background_ratio",
    "dirty_ratio",
    "dirty_writeback_centisecs",
)
PROFILES = ((1.7, 40, 0.0), (3.8, 120, 0.0), (5.0, 200, 5.0))  # GB, seconds, GiB of anonymous memory


def target_bytes(total, seconds, t):
    """Bytes a job has written by time t."""
    front = seconds * 0.1
    if t <= front:
        return total * 0.3 * (t / front)
    return total * (0.3 + 0.7 * (t - front) / (seconds - front))


def read_counter(path, key, field=1):
    with open(path) as f:
        for line in f:
            parts = line.split()
            if parts and parts[0].rstrip(":") == key:
                return int(parts[field])
    return 0


def disk_sectors(disk, proc="/proc"):
    with open(f"{proc}/diskstats") as f:
        for line in f:
            parts = line.split()
            if len(parts) > 9 and parts[2] == disk:
                return int(parts[9])
    return 0


def run_job(
    total_gb,
    seconds,
    outdir,
    anon_gib=0.0,
    disk="sda",
    proc="/proc",
    clock=time.time,
    sleep=time.sleep,
):
    total = total_gb * 1e9
    os.makedirs(outdir, exist_ok=True)
    anon = None
    if anon_gib:
        anon = mmap.mmap(-1, int(anon_gib * (1 << 30)), flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
        for off in range(0, len(anon), 4096):
            anon[off] = 1
    block = os.urandom(CHUNK)
    files, temps, written, seq, rng, fd, size = [], [], 0, 0, 12345, None, 0
    sectors0 = disk_sectors(disk, proc)
    dirtied0 = read_counter(f"{proc}/vmstat", "nr_dirtied")
    t0, deleted, max_dirty = clock(), False, 0
    while True:
        t = clock() - t0
        if t >= seconds:
            break
        want = target_bytes(total, seconds, t)
        while written < want:
            if fd is None or size >= (64 << 20):
                if fd is not None:
                    os.close(fd)
                seq += 1
                path = os.path.join(outdir, f"f{seq}")
                fd, size = os.open(path, os.O_RDWR | os.O_CREAT, 0o600), 0
                (temps if t > seconds * 0.1 and seq * 2654435761 % 100 < 35 else files).append(path)
            rng = (rng * 1103515245 + 12345) & 0x7FFFFFFF
            if t > seconds * 0.1 and files and rng % 100 < 15:
                other = os.open(files[rng % len(files)], os.O_RDWR)
                os.pwrite(other, block, 0)
                os.close(other)
            else:
                os.write(fd, block)
                size += CHUNK
            written += CHUNK
        if not deleted and t > seconds * 0.7:
            for path in temps:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            temps, deleted = [], True
        max_dirty = max(max_dirty, read_counter(f"{proc}/meminfo", "Dirty") * 1024)
        sleep(0.05)
    result = {
        "gb_written": round(written / 1e9, 2),
        "seconds": seconds,
        "anon_gib": anon_gib,
        "disk_gb": round((disk_sectors(disk, proc) - sectors0) * 512 / 1e9, 2),
        "dirtied_gb": round((read_counter(f"{proc}/vmstat", "nr_dirtied") - dirtied0) * 4096 / 1e9, 2),
        "max_dirty_gb": round(max_dirty / 1e9, 2),
        "dirty_at_end_gb": round(read_counter(f"{proc}/meminfo", "Dirty") * 1024 / 1e9, 2),
    }
    if fd is not None:
        os.close(fd)
    shutil.rmtree(outdir, ignore_errors=True)
    return result


def set_vm(values, vm_dir="/proc/sys/vm"):
    for key, value in zip(VM_KEYS, values):
        with open(f"{vm_dir}/{key}", "w") as f:
            f.write(f"{value}\n")


def get_vm(vm_dir="/proc/sys/vm"):
    out = []
    for key in VM_KEYS:
        with open(f"{vm_dir}/{key}") as f:
            out.append(int(f.read()))
    return tuple(out)


def sweep(names, run=subprocess.run, vm_dir="/proc/sys/vm", settle=15, sleep=time.sleep, out=print):
    """Each config x each profile, results as JSON lines; the original settings are put back."""
    original = get_vm(vm_dir)
    try:
        for name in names:
            set_vm(CONFIGS[name], vm_dir)
            out(json.dumps({"config": name, "settings": dict(zip(VM_KEYS, CONFIGS[name]))}))
            for gb, seconds, anon in PROFILES:
                run(["sync"], check=False)
                sleep(settle)
                done = run(
                    ["systemd-run", "--scope", "-q", "-p", "MemoryAccounting=yes", sys.executable, "-I", os.path.abspath(__file__),
                     "job", str(gb), str(seconds), "--anon-gib", str(anon)],
                    capture_output=True, text=True, check=True,
                )
                out(done.stdout.strip())
    finally:
        set_vm(original, vm_dir)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    j = sub.add_parser("job")
    j.add_argument("gb", type=float)
    j.add_argument("seconds", type=float)
    j.add_argument("--anon-gib", type=float, default=0.0)
    j.add_argument("--dir", default="/var/tmp/guest-writeback-probe")
    j.add_argument("--disk", default="sda")
    s = sub.add_parser("sweep")
    s.add_argument("configs", nargs="*", default=["A", "C", "E"], choices=sorted(CONFIGS))
    args = p.parse_args(argv)
    if args.cmd == "job":
        print(json.dumps(run_job(args.gb, args.seconds, args.dir, args.anon_gib, args.disk)))
    else:
        sweep(args.configs)


if __name__ == "__main__":
    main()
