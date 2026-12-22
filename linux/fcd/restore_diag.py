#!/usr/bin/python3 -I
"""Where does a restore spend its time, and why would a restored guest not answer?

Run by `live_test.sh --diagnose` as root against a daemon that already runs with FCD_RESTORE=1.
For each batch size it makes that many parallel `create(small)` calls and, while they run,
samples every VM that is still being created, from outside:

  vmm      the Firecracker API's `GET /` (Running or Paused) and the VMM's RSS
  vcpu     each vCPU thread's state (R running, S sleeping, D waiting on I/O), CPU time and the
           major/minor page faults of the process (a major fault is a read from disk: the guest
           memory is a file mapping, so a guest waiting on those is not running)
  vsock    a bare `CONNECT 9000` to the VM's vsock socket: OK, closed at once (nothing listens in
           the guest) or silent (the guest is not running its network stack)
  host     /proc/pressure/{cpu,io,memory}

It writes samples.jsonl, each sampled VM's console.log and a summary per batch to --out, and
prints the summary. It judges nothing: it is the evidence for a decision.
"""

import argparse
import asyncio
import errno
import json
import os
from pathlib import Path
import stat
import sys
import time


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


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, -(-len(ordered) * q // 100) - 1))]


async def rpc(sock, op, timeout=300, **fields):
    reader, writer = await asyncio.open_unix_connection(sock, limit=1 << 24)
    try:
        writer.write(json.dumps({"op": op, **fields}).encode() + b"\n")
        return json.loads(await asyncio.wait_for(reader.readline(), timeout))
    finally:
        writer.close()


async def create(sock, klass, t0):
    start = time.monotonic()
    try:
        reply = await rpc(sock, "create", **{"class": klass})
    except Exception as e:  # noqa: BLE001 - reported as a failed create
        reply = {"ok": False, "error": type(e).__name__}
    reply["_client_s"] = round(time.monotonic() - start, 3)
    reply["_done_at"] = round(time.monotonic() - t0, 3)
    return reply


def pressure():
    out = {}
    for name in ("cpu", "io", "memory"):
        try:
            line = Path(f"/proc/pressure/{name}").read_text().splitlines()[0]
            out[name] = float(dict(p.split("=") for p in line.split()[1:])["avg10"])
        except (OSError, ValueError, KeyError, IndexError):
            out[name] = None
    return out


def firecracker_pid(slice_dir, vm):
    try:
        for pid in (
            (slice_dir / f"fcd-vm-{vm}.service" / "cgroup.procs").read_text().split()
        ):
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if argv and argv[0].endswith(b"firecracker"):
                return int(pid)
    except (OSError, ValueError):
        pass
    return None


def threads(pid):
    out = []
    try:
        for task in sorted(Path(f"/proc/{pid}/task").iterdir()):
            raw = (task / "stat").read_text()
            comm = raw[raw.index("(") + 1 : raw.rindex(")")]
            rest = raw[raw.rindex(")") + 2 :].split()
            # rest[0] state, [7] minflt, [9] majflt, [11] utime, [12] stime (clock ticks)
            out.append(
                {
                    "comm": comm,
                    "state": rest[0],
                    "minflt": int(rest[7]),
                    "majflt": int(rest[9]),
                    "cpu_ticks": int(rest[11]) + int(rest[12]),
                }
            )
    except (OSError, ValueError, IndexError):
        pass
    return out


async def open_vm_socket(path):
    """A connection to a socket in a VM's folder, which belongs to the VM user: the name is opened O_PATH|O_NOFOLLOW,
    must be a socket, and is reached through /proc/self/fd, so a link put there is never followed (fcd.py's own
    open_vm_socket)."""
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "not a socket", str(path))
        return await asyncio.open_unix_connection(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


async def api_state(path):
    """Firecracker's `GET /`: the VMM's own view of whether the guest is running."""
    try:
        reader, writer = await asyncio.wait_for(open_vm_socket(path), 0.5)
        writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        raw = await asyncio.wait_for(reader.read(4096), 0.5)
        writer.close()
        return json.loads(raw.split(b"\r\n\r\n", 1)[1]).get("state")
    except Exception as e:  # noqa: BLE001 - a probe: the answer is the failure
        return "api:" + type(e).__name__


async def vsock_probe(path):
    """A bare CONNECT: how the guest's vsock stack answers, and how fast."""
    start = time.monotonic()
    try:
        reader, writer = await asyncio.wait_for(open_vm_socket(path), 0.5)
        writer.write(b"CONNECT 9000\n")
        line = await asyncio.wait_for(reader.readline(), 1.0)
        writer.close()
        result = (
            "OK" if line.startswith(b"OK ") else ("closed" if not line else "other")
        )
    except asyncio.TimeoutError:
        result = "silent"
    except OSError as e:
        result = "os:" + type(e).__name__
    return result, round(time.monotonic() - start, 3)


def console_bytes(path):
    """A VM's console.log, which fcd keeps in its own folder (fcd.py VM_HOST_DIR); never read through a link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as console:
        return console.read()


async def sampler(args, out, stop, t0, seen):
    slice_dir = Path("/sys/fs/cgroup") / NAMES.slice
    sampled = []
    while not stop.is_set():
        try:
            listed = (await rpc(args.socket, "list", 30))["vms"]
        except Exception:  # noqa: BLE001
            listed = []
        creating = [v["vm"] for v in listed if v["state"] == "creating"]
        for vm in creating:
            seen.setdefault(vm, time.monotonic())
            if vm not in sampled and len(sampled) < args.sample_vms:
                sampled.append(vm)
        host = pressure()
        for vm in sampled:
            vm_dir = Path(args.root) / "vms" / vm
            pid = firecracker_pid(slice_dir, vm)
            sample = {
                "t": round(time.monotonic() - t0, 2),
                "vm": vm,
                "age": round(time.monotonic() - seen.get(vm, t0), 2),
                "creating": vm in creating,
                "pid": pid,
                "host": host,
            }
            if pid is not None:
                sample["threads"] = threads(pid)
                if (vm_dir / "api.sock").exists():
                    sample["vmm"] = await api_state(str(vm_dir / "api.sock"))
                for name in ("vsock.sock", "v.sock"):
                    if (vm_dir / name).exists():
                        sample["vsock"], sample["vsock_s"] = await vsock_probe(
                            str(vm_dir / name)
                        )
                        break
            out.write(json.dumps(sample) + "\n")
            if (
                vm in creating
                and sample["age"] > 6
                and not (Path(args.out) / f"console-{vm}.log").exists()
            ):
                try:  # the console is only there while the VM is
                    (Path(args.out) / f"console-{vm}.log").write_bytes(
                        console_bytes(Path(args.root) / "vm-host" / vm / "console.log")
                    )
                except OSError:
                    pass
        out.flush()
        await asyncio.sleep(args.interval)


def summarize(samples, replies, n, wall):
    by_vm = {}
    for s in samples:
        by_vm.setdefault(s["vm"], []).append(s)
    first_ok, d_fraction, majflt, cpu_ms = [], [], [], []
    for series in by_vm.values():
        ok = [s["age"] for s in series if s.get("vsock") == "OK"]
        first_ok.append(min(ok) if ok else None)
        states = [
            t["state"]
            for s in series
            for t in s.get("threads", [])
            if t["comm"].startswith("fc_vcpu")
        ]
        if states:
            d_fraction.append(round(states.count("D") / len(states), 2))
        last = series[-1].get("threads", [])
        majflt.append(
            sum(t["majflt"] for t in last)
        )  # faults are counted per thread; the vCPU threads take them
        cpu_ms.append(
            sum(t["cpu_ticks"] for t in last if t["comm"].startswith("fc_vcpu")) * 10
        )
    answers = [s.get("vsock") for s in samples if s.get("vsock")]
    vmm = [s.get("vmm") for s in samples if s.get("vmm")]
    peak = {
        k: max(
            [s["host"][k] for s in samples if s["host"].get(k) is not None] or [None]
        )
        for k in ("cpu", "io", "memory")
    }
    ok = [r for r in replies if r.get("ok")]
    return {
        "batch": n,
        "wall_s": wall,
        "creates_ok": len(ok),
        "booted": {
            b: sum(1 for r in ok if r.get("boot") == b) for b in ("restore", "cold")
        },
        "errors": sorted(
            {
                str(r.get("error")) + ": " + str(r.get("detail", ""))[:80]
                for r in replies
                if not r.get("ok")
            }
        )[:5],
        "client_s": {
            "p50": percentile([r["_client_s"] for r in ok], 50),
            "p95": percentile([r["_client_s"] for r in ok], 95),
        },
        "restore_errors": sorted(
            {str(r.get("restore_error"))[:90] for r in ok if r.get("restore_error")}
        )[:5],
        "phases_ms": {
            name: {"p50": percentile(v, 50), "p95": percentile(v, 95), "max": max(v)}
            for name in ("clone", "spawn", "load", "ready", "total")
            if (
                v := [
                    r["phases_ms"][name] for r in ok if name in r.get("phases_ms", {})
                ]
            )
        },
        "adopted_started_vmm": sum(
            1 for r in ok if "spawn" not in r.get("phases_ms", {})
        ),
        "sampled_vms": len(by_vm),
        "seconds_until_vsock_answers_OK": {
            "answered": sum(1 for x in first_ok if x is not None),
            "min": min([x for x in first_ok if x is not None] or [None]),
            "max": max([x for x in first_ok if x is not None] or [None]),
        },
        "vsock_probe_results": {a: answers.count(a) for a in sorted(set(answers))},
        "vmm_states": {a: vmm.count(a) for a in sorted(set(vmm))},
        "vcpu_threads_in_D_state_fraction": {
            "median": percentile(d_fraction, 50),
            "max": max(d_fraction or [None]),
        },
        "major_page_faults_per_vmm": {
            "p50": percentile(majflt, 50),
            "max": max(majflt or [None]),
        },
        "vcpu_cpu_ms_at_last_sample": {
            "p50": percentile(cpu_ms, 50),
            "max": max(cpu_ms or [None]),
        },
        "host_pressure_avg10_peak": peak,
    }


async def batch(args, n):
    out_dir = Path(args.out) / f"batch-{n}"
    out_dir.mkdir(parents=True, exist_ok=True)
    args_n = argparse.Namespace(**{**vars(args), "out": str(out_dir)})
    stop, seen, t0 = asyncio.Event(), {}, time.monotonic()
    with open(out_dir / "samples.jsonl", "w") as handle:
        watcher = asyncio.ensure_future(sampler(args_n, handle, stop, t0, seen))
        replies = await asyncio.gather(
            *(create(args.socket, "small", t0) for _ in range(n))
        )
        wall = round(time.monotonic() - t0, 2)
        await asyncio.sleep(1.0)
        stop.set()
        await watcher
    samples = [
        json.loads(line)
        for line in (out_dir / "samples.jsonl").read_text().splitlines()
    ]
    summary = summarize(samples, replies, n, wall)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1))
    print(f"== batch of {n}: {json.dumps(summary, indent=1)}", flush=True)
    vms = [r["vm"] for r in replies if r.get("vm")]
    await asyncio.gather(
        *(rpc(args.socket, "destroy", 120, vm=vm) for vm in vms), return_exceptions=True
    )
    return summary


async def main(args):
    health = await rpc(args.socket, "health")
    print(
        "restore:",
        json.dumps(health.get("restore")),
        "clone/share:",
        os.environ.get("FCD_SNAPSHOT_MEMORY", "(daemon env)"),
        flush=True,
    )
    deadline = time.monotonic() + args.settle_seconds
    while time.monotonic() < deadline:  # the snapshot is hashed after each start
        classes = (health.get("restore") or {}).get("classes") or {}
        if classes and all(c["state"] != "verifying" for c in classes.values()):
            break
        await asyncio.sleep(2)
        health = await rpc(args.socket, "health")
    print("restore after settling:", json.dumps(health.get("restore")), flush=True)
    for n in args.sizes:
        await batch(args, n)
        await asyncio.sleep(3)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--socket", default=os.environ.get("FCD_SOCKET", "/run/fcd.sock")
    )
    parser.add_argument("--root", default=os.environ.get("FCD_ROOT", "/var/lib/fcd"))
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--sizes", type=lambda v: [int(x) for x in v.split(",")], default=[1, 10, 70]
    )
    parser.add_argument("--sample-vms", type=int, default=6)
    parser.add_argument("--interval", type=float, default=0.5)
    parser.add_argument("--settle-seconds", type=float, default=900.0)
    sys.exit(asyncio.run(main(parser.parse_args())))
