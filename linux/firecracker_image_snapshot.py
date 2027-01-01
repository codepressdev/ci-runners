#!/usr/bin/env python3
"""Per-class Firecracker snapshots of a native image, taken after boot with Docker and the agent ready.

Each class directory holds `vmstate`, `memory` and `disk.ext4` (the disk as of the snapshot, which the
memory depends on) plus a manifest binding their hashes, the class and the Firecracker version. Restore
logic is not here: this proves the artifacts exist, are hashed, and load.
"""
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

import firecracker_image_vm as vm_tools
import snapshot_residency

REQUIRED_FIRECRACKER = re.compile(r"v1\.17\.\d+\Z")
SETTLE_SECONDS = 3
# Share of the runner install's pages that must be in the snapshot's memory; the libraries are recorded.
RUNNER_RESIDENT_PERCENT = 90.0
# Every restore spare and the restore test reflink a class's disk.ext4, and a clone's cost grows with the source's extent
# count: Dec 13's disks had 322 extents, Dec 19's about 6,890, which slowed restores past the hot-swap limit. A disk above
# this is refused, and one whose count can't be read is refused too.
SNAPSHOT_DISK_MAX_EXTENTS = 2000


def require(ok, code):
    if not ok:
        raise RuntimeError(code)


def sha(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, value):
    with Path(path).open("x") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def file_record(path):
    info = Path(path).stat()
    return {"file": Path(path).name, "sha256": sha(path), "logical_bytes": info.st_size, "allocated_bytes": info.st_blocks * 512}


def firecracker_version(binary, run=vm_tools.command):
    banner = run([binary, "--version"]).stdout.decode().splitlines()[0].split()
    require(len(banner) == 2 and banner[0] == "Firecracker" and REQUIRED_FIRECRACKER.fullmatch(banner[1]), "firecracker_1_17_required")
    return banner[1]


def copy_disk(source, destination, run=vm_tools.command):
    run(["cp", "--reflink=auto", "--sparse=always", str(source), str(destination)], timeout=900)


def disk_extents(path, run=vm_tools.command):
    """The file's extent count from filefrag (FIEMAP), or None when it can't be read."""
    try:
        out = run(["filefrag", str(path)], timeout=60).stdout.decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r": (\d+) extents? found\s*$", out)
    return int(match[1]) if match else None


def check_disk_layouts(out_root, names, run=vm_tools.command):
    """Each class's snapshot disk extent count, logged, refused above SNAPSHOT_DISK_MAX_EXTENTS or when unreadable (fail-closed)."""
    counts = {}
    for name in names:
        count = disk_extents(Path(out_root) / name / "disk.ext4", run)
        print("FC_IMAGE_SNAPSHOT_DISK class=%s extents=%s max=%d" % (name, "null" if count is None else count, SNAPSHOT_DISK_MAX_EXTENTS),
              file=sys.stderr, flush=True)
        require(count is not None, "snapshot_disk_extents_unreadable:" + name)
        require(count <= SNAPSHOT_DISK_MAX_EXTENTS, "snapshot_disk_fragmented:%s:%d>%d" % (name, count, SNAPSHOT_DISK_MAX_EXTENTS))
        counts[name] = count
    return counts


# A full dumpe2fs of an 80 GiB image lists 640 groups in well under a second; this bounds a stuck read.
ITABLE_CHECK_TIMEOUT = 300
GROUP_LINE = re.compile(r"Group (\d+): \(Blocks [0-9]+-[0-9]+\)(.*)")
# dumpe2fs exits with the low byte of libext2fs's error number. After either of these two it has still listed every group.
STALE_BITMAP_EXITS = {156: "Block bitmap checksum does not match bitmap", 147: "Inode bitmap checksum does not match bitmap"}


def itable_groups(path, run=vm_tools.command, accept_stale_bitmaps=False):
    """How many of the ext4 image's groups have no initialised inode table, from the full `dumpe2fs` group listing (every
    group's flags; `dumpe2fs -h` prints the header alone, the same for a finished image and an unfinished one).

    A group without ITABLE_ZEROED is one the kernel's lazy init still zeroes, 4 MiB at a time, in whatever VM mounts the
    disk next. Returns {"groups": n, "uninit": m, "reason": None}, or {"groups": None, "uninit": None, "reason": <why>} when
    the listing can't be read or is not whole: the callers fail closed on that. A filesystem without group descriptor
    checksums (neither metadata_csum nor uninit_bg) has no lazy init: mke2fs and resize2fs always write its tables.

    `accept_stale_bitmaps` also reads the listing of a dumpe2fs that ended with one of STALE_BITMAP_EXITS, holds it to the same
    tests, and adds "bitmaps": "stale" to the result. Without it, those exits are refused like any other."""
    stale = {}
    unread = lambda reason: {"groups": None, "uninit": None, "reason": reason, **stale}
    try:
        out = run(["dumpe2fs", str(path)], timeout=ITABLE_CHECK_TIMEOUT).stdout.decode(errors="replace")
    except OSError as error:
        return unread("dumpe2fs_unavailable_" + (errno.errorcode.get(error.errno or 0, "EUNKNOWN")))
    except subprocess.CalledProcessError as error:
        if not accept_stale_bitmaps or error.returncode not in STALE_BITMAP_EXITS:
            return unread("dumpe2fs_exit_" + str(error.returncode))
        stale = {"bitmaps": "stale"}
        out = (error.stdout or b"").decode(errors="replace")
    except subprocess.TimeoutExpired:
        return unread("dumpe2fs_timeout")
    header = {}
    for key in ("Filesystem features", "Block count", "First block", "Blocks per group"):
        match = re.search(r"^" + key + r":[ \t]*(.*?)[ \t]*$", out, re.M)
        if match is None:
            return unread("dumpe2fs_output_unparsed")
        header[key] = match[1]
    try:
        blocks, first, per_group = (int(header[key]) for key in ("Block count", "First block", "Blocks per group"))
    except ValueError:
        return unread("dumpe2fs_output_unparsed")
    if per_group <= 0 or blocks <= first:
        return unread("dumpe2fs_output_unparsed")
    expected = -(-(blocks - first) // per_group)
    groups = [(int(match[1]), match[2]) for line in out.splitlines() if (match := GROUP_LINE.fullmatch(line))]
    if [number for number, _ in groups] != list(range(expected)):
        return unread("dumpe2fs_group_listing_incomplete")
    if not {"metadata_csum", "uninit_bg"} & set(header["Filesystem features"].split()):
        return {"groups": expected, "uninit": 0, "reason": None, **stale}
    flags = [set(re.findall(r"[A-Z_]+", tail.partition("[")[2].partition("]")[0])) for _, tail in groups]
    return {"groups": expected, "uninit": sum("ITABLE_ZEROED" not in found for found in flags), "reason": None, **stale}


def check_disk_itables(out_root, names, run=vm_tools.command):
    """Each class's snapshot disk's groups without an initialised inode table, logged; any such group, or a listing that can't be
    read, fails the stage (fail-closed). A class snapshotted from an older, unfinished disk is refused here even when the image is whole.

    A bitmap that doesn't match its checksum is accepted and logged as bitmaps=stale. These disks are copied from a paused guest
    that has them mounted, without a flush first. The likely cause, not proven, is that the guest was writing when it was paused:
    its restored memory then holds the right bitmap."""
    counts = {}
    for name in names:
        found = itable_groups(Path(out_root) / name / "disk.ext4", run, accept_stale_bitmaps=True)
        print("FC_IMAGE_SNAPSHOT_ITABLE class=%s groups=%s uninit=%s%s%s" % (
            name, found["groups"], "null" if found["uninit"] is None else found["uninit"],
            " bitmaps=stale" if "bitmaps" in found else "",
            "" if found["reason"] is None else " reason=" + found["reason"]), file=sys.stderr, flush=True)
        require(found["reason"] is None, "snapshot_itable_unreadable:%s:%s" % (name, found["reason"]))
        require(found["uninit"] == 0, "snapshot_itable_uninit:%s:%d" % (name, found["uninit"]))
        counts[name] = found["uninit"]
    return counts


def record_disk_extents(image_dir, counts, key="snapshot_disk_extents"):
    """Add the classes' snapshot disk counts (`key`: extents, or groups without inode tables) to finalize's
    native/build-report.json, if there is one, replaced whole."""
    report = Path(image_dir) / "build-report.json"
    if not report.is_file():
        return
    value = json.loads(report.read_text())
    value[key] = {**value.get(key, {}), **counts}
    pending = report.with_name("build-report.json.pending")
    pending.unlink(missing_ok=True)
    save(pending, value)
    os.replace(pending, report)


def executable_copy(source, digest, directory):
    """A hash-verified, executable (0555) copy of the Firecracker binary, reused on later runs.

    Downloads are usually mode 0444 and cannot be executed in place, even by root. Running the copy
    also means the bytes that run are exactly the bytes that were hashed.
    """
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / "firecracker"
    if target.exists():
        require(sha(target) == digest and stat.S_IMODE(target.stat().st_mode) == 0o555, "staged_firecracker_drifted")
        return target
    pending = directory / ("firecracker.%d.pending" % os.getpid())
    shutil.copyfile(source, pending)
    os.chmod(pending, 0o555)
    require(sha(pending) == digest, "staged_firecracker_hash_mismatch")
    os.rename(pending, target)
    return target


def boot_inputs(image_dir, overrides=None):
    """Kernel, initrd and an executable Firecracker for the image, each checked against the image manifest."""
    manifest = json.loads((Path(image_dir) / "manifest.json").read_text())
    overrides = overrides or {}
    paths = {}
    for name in ("kernel", "initrd", "firecracker"):
        path = Path(overrides.get(name) or manifest[name]["file"])
        require(path.is_absolute() and path.is_file() and not path.is_symlink(), name + "_input_missing")
        require(sha(path) == manifest[name]["sha256"], name + "_input_hash_mismatch")
        paths[name] = executable_copy(path, manifest[name]["sha256"], Path(image_dir) / "tools") if name == "firecracker" else path
    return manifest, paths


def load_check(spec, out, template, make_vm, clock=time.monotonic, wait=time.sleep, run=vm_tools.command, deadline=60):
    """Load the finished snapshot into a fresh Firecracker and see the agent answer.

    Uses a throwaway disk copy, since a restored VM writes to its drive. Memory is mapped private, so the
    snapshot's memory file is never modified.
    """
    scratch = Path(out) / "load-check"
    scratch.mkdir(mode=0o700)
    try:
        copy_disk(Path(out) / "disk.ext4", scratch / "disk.ext4", run)
        restore = {**spec, "disk": str(scratch / "disk.ext4")}
        with make_vm(restore, run_root=vm_tools.RUN_ROOT / "restore", keep_logs=(Path(out) / "logs", "load")) as vm:
            vm.start_for_restore(template["tap"])
            vm.api("PUT", "/snapshot/load", {"snapshot_path": str(Path(out) / "vmstate"),
                                             "mem_backend": {"backend_path": str(Path(out) / "memory"), "backend_type": "File"},
                                             "resume_vm": True}, timeout=300)
            loaded = clock() - vm.started
            end = clock() + deadline
            while True:
                try:
                    ready = vm.request("ready", timeout=10)
                    break
                except (OSError, ValueError):
                    require(clock() < end, "restored_agent_not_ready")
                    wait(0.01)
            answered = clock() - vm.started
        return {"loaded": True, "load_seconds": loaded, "agent_answers_seconds": answered,
                "docker_ready": ready["docker_ready"], "balloon": ready["balloon"]}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def verified_class(out_root, name, image_dir, firecracker_sha):
    """A finished class's manifest, if its files still hash to it and it was built from this image and Firecracker."""
    out = Path(out_root) / name
    value = json.loads((out / "manifest.json").read_text())
    require(value.get("kind") == "firecracker-snapshot" and value.get("class") == name, "class_manifest_unexpected")
    require(value["image"]["manifest_sha256"] == sha(Path(image_dir) / "manifest.json") and value["firecracker"]["sha256"] == firecracker_sha,
            "class_snapshot_for_another_image")
    for record in value["files"].values():
        require(sha(out / record["file"]) == record["sha256"], "class_snapshot_files_drifted")
    return value


def snapshot_class(name, image_dir, out_root, make_vm, overrides=None, verify_load=True, clock=time.monotonic,
                   wait=time.sleep, run=vm_tools.command, settle=SETTLE_SECONDS, sync=os.sync, stamp=None,
                   residency=snapshot_residency.measure, scratch_gib=None, shape=None):
    """Build one class in a hidden partial directory and rename it into place only when it loaded.

    `scratch_gib`: bake an empty second drive of this many GiB into the template, for fcd's RAM scratch
    (FCD_SCRATCH). A drive cannot be added to a restored VM, so a class built without one restores without
    scratch whatever fcd is told. The manifest says so (`scratch`), which is how fcd knows to supply the file.
    `shape`: (vCPUs, GiB) the template boots with instead of the class's default (fcd FCD_CLASS_SHAPES); vmstate fixes
    it, and the manifest's vcpu_count and mem_size_mib say it, which fcd holds to the shape it is configured for."""
    image_dir, final = Path(image_dir), Path(out_root) / name
    out = Path(out_root) / ("." + name + ".partial")
    manifest, tools = boot_inputs(image_dir, overrides)
    version = firecracker_version(tools["firecracker"], run)
    require(not final.exists(), "class_directory_exists")
    if out.exists():
        # A failed earlier attempt: keep it for diagnosis, out of the way, under a name no earlier attempt used.
        aside = Path(out_root) / (name + ".failed-" + (stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())))
        suffix = 0
        while aside.exists():
            suffix += 1
            aside = aside.with_name(aside.name.split("+")[0] + "+" + str(suffix))
        os.rename(out, aside)
    out.mkdir(mode=0o700, parents=True)
    copy_disk(image_dir / "rootfs.ext4", out / "disk.ext4", run)
    scratch_bytes = int(scratch_gib * (1 << 30)) // 4096 * 4096 if scratch_gib else 0
    spec = vm_tools.vm_spec(name, out / "disk.ext4", tools["kernel"], tools["initrd"], tools["firecracker"],
                            scratch_bytes=scratch_bytes, shape=shape)
    with make_vm(spec, keep_logs=(out / "logs", "boot")) as vm:
        config = vm.start()
        agent_seconds = vm.wait_agent()
        docker_seconds, ready = vm.wait_docker()
        ready = vm.wait_runner_warm(ready)
        require(ready.get("ready") and ready.get("balloon") and ready.get("ipv6_loopback") and not ready.get("runner_processes"),
                "guest_not_ready_for_snapshot")
        # The snapshot's memory is what every restored VM of the class starts with: the runner's files must be in it
        # or each runner start reads them from the VM's disk.
        runner_warm = ready.get("runner_warm") or {}
        require(runner_warm.get("state") == "done" and runner_warm.get("files", 0) > 0, "runner_files_not_in_page_cache")
        wait(settle)
        vm.api("PATCH", "/vm", {"state": "Paused"})
        started = clock()
        vm.api("PUT", "/snapshot/create", {"snapshot_type": "Full", "snapshot_path": str(out / "vmstate"),
                                           "mem_file_path": str(out / "memory")}, timeout=900)
        create_seconds = clock() - started
    sync()
    # Not the agent's word for it: look for the runner's pages in the memory file that was just written.
    try:
        resident = residency(out)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("runner_residency_unmeasurable") from None
    require(snapshot_residency.percent(resident["runner"]) >= RUNNER_RESIDENT_PERCENT, "runner_files_not_resident_in_snapshot")
    tap = config["network-interfaces"][0]["host_dev_name"]
    template = {"id": spec["id"], "tap": tap, "mac": config["network-interfaces"][0]["guest_mac"],
                "guest_cid": config["vsock"]["guest_cid"], "boot_args": config["boot-source"]["boot_args"],
                "vsock_port": vm_tools.VSOCK_PORT}
    value = {
        "schema": 1, "kind": "firecracker-snapshot", "class": name, "vcpu_count": spec["vcpu"], "mem_size_mib": spec["memory_gib"] * 1024,
        "firecracker": {"version": version, "file": str(tools["firecracker"]), "sha256": manifest["firecracker"]["sha256"]},
        "image": {"manifest_sha256": sha(image_dir / "manifest.json"), "rootfs_sha256": manifest["rootfs"]["sha256"],
                  "kernel_sha256": manifest["kernel"]["sha256"], "initrd_sha256": manifest["initrd"]["sha256"]},
        "template": template,
        # Firecracker 1.17 cannot override these on load: restore in a per-VM directory holding its own disk.ext4.
        "paths_baked_into_vmstate": {"drive_path_on_host": config["drives"][0]["path_on_host"], "vsock_uds_path": config["vsock"]["uds_path"],
                                     **({"scratch_drive_path_on_host": config["drives"][1]["path_on_host"]} if scratch_bytes else {})},
        "balloon": config["balloon"], "machine_config": config["machine-config"],
        "files": {"vmstate": file_record(out / "vmstate"), "memory": file_record(out / "memory"), "disk": file_record(out / "disk.ext4")},
        **({"scratch": {"kind": "blk", "bytes": scratch_bytes}} if scratch_bytes else {}),
        "runner_warm": runner_warm,
        "runner_residency": {group: {**value, "percent": round(snapshot_residency.percent(value), 1)} for group, value in resident.items()},
        "timings_seconds": {"agent_ready": agent_seconds, "docker_ready": docker_seconds, "snapshot_create": create_seconds},
    }
    if verify_load:
        value["load_check"] = load_check(spec, out, template, make_vm, clock, wait, run)
    save(out / "manifest.json", value)
    os.rename(out, final)
    return value


def snapshot_shape(value):
    """(vCPUs, GiB) a class manifest declares."""
    return value["vcpu_count"], value["mem_size_mib"] // 1024


def snapshot_all(image_dir, classes, make_vm, overrides=None, verify_load=True, scratch_gib=None, shapes=None, **seams):
    """Build the requested classes that are missing, reuse finished ones, and aggregate every class on disk.

    A rerun after a failure therefore redoes only the failed class. A finished class that no longer matches
    its files or this image is refused, never overwritten. `scratch_gib`: class -> GiB of the RAM scratch
    drive baked into that class (a class not named has none). `shapes`: class -> (vCPUs, GiB) for the classes whose
    shape is not the default; a finished class of another shape is refused (rebuild-plan.sh discards and rebuilds it).
    """
    image_dir = Path(image_dir)
    out_root = image_dir / "snapshots"
    out_root.mkdir(mode=0o700, exist_ok=True)
    for name in classes:
        require(name in vm_tools.CLASSES, "unknown_class")
    manifest, _ = boot_inputs(image_dir, overrides)
    for name in vm_tools.CLASSES:  # before building anything: a finished class of another shape is never mixed with new ones
        if (out_root / name).exists():
            finished = json.loads((out_root / name / "manifest.json").read_text())
            require(snapshot_shape(finished) == tuple((shapes or {}).get(name) or vm_tools.CLASSES[name]),
                    "class_snapshot_shape_differs")
    values, built, reused = {}, [], []
    for name in vm_tools.CLASSES:
        if (out_root / name).exists():
            values[name] = verified_class(out_root, name, image_dir, manifest["firecracker"]["sha256"])
            reused.append(name)
        elif name in classes:
            values[name] = snapshot_class(name, image_dir, out_root, make_vm, overrides, verify_load,
                                          scratch_gib=(scratch_gib or {}).get(name), shape=(shapes or {}).get(name), **seams)
            built.append(name)
    extents = check_disk_layouts(out_root, list(values), seams.get("run", vm_tools.command))
    itables = check_disk_itables(out_root, list(values), seams.get("run", vm_tools.command))
    record_disk_extents(image_dir, extents)
    record_disk_extents(image_dir, itables, key="snapshot_disk_itable_uninit")
    entries = {name: {"manifest": name + "/manifest.json", "manifest_sha256": sha(out_root / name / "manifest.json"),
                      "vmstate_sha256": value["files"]["vmstate"]["sha256"], "memory_sha256": value["files"]["memory"]["sha256"],
                      "disk_sha256": value["files"]["disk"]["sha256"]} for name, value in values.items()}
    aggregate = {"schema": 1, "kind": "firecracker-snapshots", "image_manifest_sha256": sha(image_dir / "manifest.json"),
                 "firecracker": next(iter(values.values()))["firecracker"], "classes": entries}
    pending = out_root / "manifest.json.pending"
    pending.unlink(missing_ok=True)
    save(pending, aggregate)
    os.replace(pending, out_root / "manifest.json")
    return {"snapshots": str(out_root), "manifest_sha256": sha(out_root / "manifest.json"), "classes": list(entries),
            "built": built, "reused": reused, "disk_extents": extents, "disk_itable_uninit": itables}
