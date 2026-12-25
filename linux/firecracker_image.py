#!/usr/bin/env python3
"""Native Ubuntu -> Firecracker image preparation. No LXD or runner registration."""
import argparse
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
import uuid
import zlib


def _sibling(name):
    """A module from beside this file. `python3 -I` puts no directory on sys.path, so it is loaded by path."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The host names: names.json beside this file, else the defaults.
NAMES = _sibling("ci_names").installed(Path(__file__).resolve().parent)
# The toolchain profile an image is built from (image_profile.py documents its directory).
profiles = _sibling("image_profile")
GIB = 1024**3
SIGNER = "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81"
BUILD_ROOT = Path(NAMES.firecracker_build)
# fcd's XFS store (fcd.Config.root, ci_install.FCD_ROOT). A builder root inside it shares a filesystem with the image builds
# (image_refresh.py's REFRESH_VAR_LIB): there the asset rootfs is a reflink clone, and a refused clone stops the build with its reason.
# finalize's native copy is the one deliberate byte copy, on the store, for a contiguous layout. A builder root elsewhere
# copies as it always did.
STORE = Path("/var/lib/fcd")
FICLONE = 0x40049409
BOOT_COPY_MAX = 64 * 1024**2  # on the store, the boot files and records install byte-copies (never the image): refused above this in total
HELPER = NAMES.firecracker_libexec + "/firecracker_host.py"
SOURCES = ("guest-setup.sh", "guest_client_probe.py", "guest_loopback_probe.py", "firecracker_guest_agent.py", "hostcache_preload.mjs",
           "firecracker-guest-agent.service", "firecracker_image_builder.py",
           "firecracker-image-builder.service", "firecracker_image.py", "firecracker_image_vm.py",
           "firecracker_image_snapshot.py", "snapshot_residency.py", "firecracker_image_check.py", "firecracker-image.sh",
           "image_profile.py")
# Everything else the image carries comes from the toolchain profile (image_profile.input_plan): its profile.json and
# bake.sh under profile/, and the inputs it names under their own relative names. Nothing is read from a repository.


def require(ok, code):
    if not ok:
        raise RuntimeError(code)


def reflink_only():
    """True when the builder root is on fcd's store, where every image copy is a reflink clone."""
    return BUILD_ROOT.is_relative_to(STORE)


def clone_file(src_fd, dst_fd):
    """FICLONE: reflink the whole source into the empty destination (keep_copy.clone_file). The tests replace it."""
    fcntl.ioctl(dst_fd, FICLONE, src_fd)


def errno_name(code):
    """The errno's name. Linux gives EOPNOTSUPP and ENOTSUP one number (95) and errno.errorcode calls it ENOTSUP; a refused reflink is
    named EOPNOTSUPP on every platform."""
    return "EOPNOTSUPP" if code == errno.EOPNOTSUPP else errno.errorcode.get(code, "EUNKNOWN")


def clone(source, destination, reason):
    """Reflink `source` into a new `destination` (never an existing one). No byte-copy fallback: a refusal raises
    RuntimeError("<reason>:<errno name>"), EXDEV across filesystems or EOPNOTSUPP without reflinks, and leaves no destination."""
    try:
        src = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise RuntimeError(reason+":"+errno_name(error.errno)) from None
    try:
        try:
            dst = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise RuntimeError(reason+":"+errno_name(error.errno)) from None
        try:
            clone_file(src, dst)
        except OSError as error:
            os.close(dst)
            os.unlink(destination)
            raise RuntimeError(reason+":"+errno_name(error.errno)) from None
        os.close(dst)
    finally:
        os.close(src)


def profile_plan(profile):
    """image_profile.input_plan, refusing an input that would replace one of the builder's own sources: every check a
    profile's inputs get, run before any download or other work."""
    plan = profiles.input_plan(profile)
    collide = sorted(name for name, _ in plan if name in SOURCES)
    require(not collide, "profile_input_collides_with_source "+",".join(collide))
    return plan


def stage_profile_inputs(profile, inputs, sources):
    """Copy what the profile puts in the image into `inputs`, hashing each. Every file is checked first (profile_plan),
    so a missing or colliding one stops the build before anything is copied."""
    for name, source in profile_plan(profile):
        (inputs/name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, inputs/name)
        sources[name] = sha(inputs/name)


def check_pnpm_pin(profile, cfg, inputs):
    """The profile's package.json asks for the pnpm the config pins (only a profile with `pnpm_pin` asks this)."""
    pin = profile.get("pnpm_pin")
    if pin is None:
        return
    package = json.loads((inputs/pin["package_json"]).read_text())
    require(str(package.get("packageManager", "")).split("+", 1)[0] == "pnpm@"+cfg["pnpm"]["version"], "source_pnpm_pin_mismatch")


def regular(path):
    path = Path(path)
    require(path.is_absolute() and stat.S_ISREG(path.lstat().st_mode), "regular_absolute_input_required")
    return path


def sha(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def rust_target_base(cfg, profile=None):
    """An operator-supplied, pinned cache export; absence preserves ordinary bakes. Only a profile with a
    `rust_target_base` installer takes one (profile None: the check of the pin alone)."""
    if "rust_target_base" not in cfg:
        return None
    require(profile is None or profile.get("rust_target_base") is not None, "profile_takes_no_rust_target_base")
    row = cfg["rust_target_base"]
    require(isinstance(row, dict) and set(row) == {"file", "sha256"} and
            isinstance(row["sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", row["sha256"]),
            "rust_target_base_pin_required")
    require(sha(regular(row["file"])) == row["sha256"], "rust_target_base_hash_mismatch")
    return row


def stage_rust_target_base(cfg, inputs, sources, profile=None):
    row = rust_target_base(cfg, profile)
    if row is not None:
        name = "terminal-rust-base.tar.gz"
        shutil.copy2(row["file"], inputs/name)
        require(sha(inputs/name) == row["sha256"], "rust_target_base_stage_hash_mismatch")
        sources[name] = row["sha256"]
        save(inputs/"terminal-rust-base.json", {"sha256": row["sha256"]})
        sources["terminal-rust-base.json"] = sha(inputs/"terminal-rust-base.json")


def save(path, value):
    path = Path(path)
    with path.open("x") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def command(argv, timeout=120, **kwargs):
    return subprocess.run([str(x) for x in argv], check=True, timeout=timeout,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)


def signed_checksum(row, name, expected, proof_dir, label, run=command):
    require(row.get("signing_fingerprint") == SIGNER, "untrusted_signing_identity")
    sums, signature, keyring = (regular(row[k]) for k in ("file", "signature", "keyring"))
    argv = ["gpgv", "--status-fd=1", "--keyring", str(keyring), str(signature), str(sums)]
    try:
        result = run(argv)
    except subprocess.CalledProcessError as error:
        (proof_dir / (label + "-signature.status")).write_bytes(error.stdout or b"")
        (proof_dir / (label + "-signature.stderr")).write_bytes(error.stderr or b"")
        raise RuntimeError("signature_invalid") from error
    status = result.stdout.decode()
    (proof_dir / (label + "-signature.status")).write_bytes(result.stdout)
    (proof_dir / (label + "-signature.stderr")).write_bytes(result.stderr)
    require(result.returncode == 0 and any(line.split()[2:3] == [SIGNER]
            for line in status.splitlines() if line.startswith("[GNUPG:] VALIDSIG ")), "signature_invalid")
    matches = []
    for line in sums.read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64}) [ *](.+)", line)
        if match and match[2] == name:
            matches.append(match[1])
    require(matches == [expected], "signed_checksum_missing_or_mismatch")
    return {"command": argv, "returncode": result.returncode, "signing_fingerprint": SIGNER,
            "checksums_sha256": sha(sums), "signature_sha256": sha(signature), "keyring_sha256": sha(keyring)}


def tools_pinned(profile):
    """The tools the config must pin: the runner always, pnpm when the profile installs it."""
    return ("runner", "pnpm") if profile["toolchains"]["pnpm"] else ("runner",)


def verify_inputs(cfg, proof_dir, run=command, profile=None):
    """Check the config's downloads, signatures and pins. `profile` (image_profile.load) says which kernel releases
    and tools it asks for; without one, the checks of an image from before profiles."""
    require(cfg.get("schema") == 1, "config_schema")
    rust_target_base(cfg, profile)
    origin = cfg["origin"]
    date = origin["release_date"]
    require(origin.get("kind") == "canonical-cloud-image" and re.fullmatch(r"20\d{6}", date), "canonical_origin_required")
    prefix = "https://cloud-images.ubuntu.com/releases/noble/release-" + date + "/"
    name = "ubuntu-24.04-server-cloudimg-amd64.img"
    require(origin["url"] == prefix + name, "dated_ubuntu_url_required")
    for field in (origin, cfg["kernel"], cfg["initrd"], cfg["firecracker"]):
        require(re.fullmatch(r"[a-f0-9]{64}", field["sha256"]), "input_hash_required")
    require(sha(regular(cfg["ubuntu_image"])) == origin["sha256"], "ubuntu_hash_mismatch")
    proofs = {"image": signed_checksum(cfg["checksums"], name, origin["sha256"], proof_dir, "image", run)}
    for key, suffix in (("kernel", "vmlinuz-generic"), ("initrd", "initrd-generic")):
        asset = cfg[key]
        filename = "ubuntu-24.04-server-cloudimg-amd64-" + suffix
        require(asset["url"] == prefix + "unpacked/" + filename, "boot_asset_origin_mismatch")
        require(sha(regular(asset["file"])) == asset["sha256"], "boot_asset_hash_mismatch")
        proofs[key] = signed_checksum(cfg["boot_checksums"], filename, asset["sha256"], proof_dir, key, run)
    require(sha(regular(cfg["firecracker"]["file"])) == cfg["firecracker"]["sha256"], "firecracker_hash_mismatch")
    release = cfg["kernel"]["release"]
    summary = profiles.summary(profile) if profile is not None else {"readiness": {"kernel_release": r"6\.8\.0-\d+-generic"}}
    require(profiles.kernel_release_ok(summary, release), "matching_ubuntu_generic_kernel_required")
    with open(cfg["kernel"]["file"], "rb") as stream:
        header = stream.read(65536)
    require(header[0x202:0x206] == b"HdrS", "bzimage_required")
    offset = struct.unpack_from("<H", header, 0x20e)[0] + 0x200
    require(header[offset:].split(b"\0", 1)[0].startswith((release + " ").encode()), "kernel_release_mismatch")
    listing = run(["lsinitramfs", cfg["initrd"]["file"]]).stdout.decode().splitlines()
    releases = {m[1] for line in listing if (m := re.search(r"(?:^|/)lib/modules/([^/]+)(?:/|$)", line))}
    require(releases == {release}, "initrd_kernel_release_mismatch")
    for tool in (tools_pinned(profile) if profile is not None else ("runner", "pnpm")):
        require(tool in cfg and re.fullmatch(r"\d+\.\d+\.\d+", cfg[tool]["version"]) and
                re.fullmatch(r"[a-f0-9]{64}", cfg[tool]["sha256"]), "tool_pin_required")
    require(type(cfg.get("build_seconds", 5400)) is int and 60 <= cfg.get("build_seconds", 5400) <= 21600,
            "finite_build_deadline_required")
    # Optional QA knob: the builder's bound on stopping apt units and waiting for apt locks (default 900 s).
    rootfs_gib(cfg)
    require("apt_quiesce_seconds" not in cfg or (type(cfg["apt_quiesce_seconds"]) is int and
            1 <= cfg["apt_quiesce_seconds"] <= 3600), "finite_apt_quiesce_required")
    return proofs


def rootfs_gib(cfg):
    """The guest root disk's size in whole GiB: the config's `rootfs_size_gib` (build_image.py writes it from
    host_settings), else 80, the size of every image built before it was a setting."""
    value = cfg.get("rootfs_size_gib", 80)
    require(type(value) is int and 1 <= value <= 80, "rootfs_size_gib_invalid")
    return value


def qcow_info(info):
    require(info.get("format") == "qcow2" and not info.get("backing-filename") and
            not info.get("full-backing-filename") and not info.get("snapshots") and
            not info.get("encrypted") and not info.get("format-specific", {}).get("data", {}).get("data-file") and
            type(info.get("virtual-size")) is int and GIB <= info["virtual-size"] <= 80*GIB,
            "independent_bounded_qcow2_required")


def root_partition(stream):
    """Validate GPT CRC/bounds/overlap and choose the named Ubuntu root filesystem."""
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(512)
    header = bytearray(stream.read(512))
    require(header[:8] == b"EFI PART", "gpt_required")
    length, checksum = struct.unpack_from("<II", header, 12)
    require(92 <= length <= 512, "gpt_header_size")
    struct.pack_into("<I", header, 16, 0)
    require(zlib.crc32(header[:length]) == checksum, "gpt_header_crc")
    first_usable, last_usable = struct.unpack_from("<QQ", header, 40)
    lba, count, entry_size, checksum = struct.unpack_from("<QIII", header, 72)
    require(0 < count <= 1024 and 128 <= entry_size <= 1024 and lba >= 2 and
            (lba*512 + count*entry_size) <= first_usable*512 and last_usable < size//512, "gpt_entries_bounds")
    stream.seek(lba*512)
    entries = stream.read(count*entry_size)
    require(zlib.crc32(entries) == checksum, "gpt_entries_crc")
    extents, candidates = [], []
    for i in range(count):
        row = entries[i*entry_size:(i+1)*entry_size]
        if row[:16] == bytes(16):
            continue
        first, last = struct.unpack_from("<QQ", row, 32)
        require(first_usable <= first <= last <= last_usable and
                all(last < a or first > b for a, b in extents), "partition_bounds_or_overlap")
        extents.append((first, last))
        stream.seek(first*512 + 1024)
        sb = stream.read(136)
        if len(sb) >= 136 and sb[56:58] == b"\x53\xef" and sb[120:136].rstrip(b"\0") == b"cloudimg-rootfs":
            candidates.append({"offset": first*512, "bytes": (last-first+1)*512, "number": i+1})
    require(len(candidates) == 1, "unique_ubuntu_ext4_root_required")
    return candidates[0]


def manifest(cfg, rootfs, sources, purpose, profile=None):
    value = {"schema": 1, "backend": "firecracker", "purpose": purpose,
             "parent_image": cfg["origin"]["sha256"], "origin": cfg["origin"],
             "rootfs": {"file": "rootfs.ext4", "sha256": sha(rootfs), "logical_bytes": rootfs.stat().st_size},
             "sources": sources, "guest": {"user": "ci", "uid": 1001, "vsock_port": 9000, "runner_dir": "/opt/runner",
             "network_boot_args": ["ci.fc_ip", "ci.fc_gateway", "ci.fc_dns"], "job_seconds_boot_arg": "ci.fc_job_seconds"},
             "qualification": "UNQUALIFIED_NATIVE_IMAGE_CANDIDATE"}
    for name in ("kernel", "initrd", "firecracker"):
        value[name] = cfg[name]
    if "rust_target_base" in cfg:
        value["rust_target_base"] = {"sha256": cfg["rust_target_base"]["sha256"]}
    if profile is not None:
        value["profile"] = profile
    return value


def guest_path(root, relative, *, unlink_leaf=False):
    """No-follow traversal in the stopped private guest filesystem.

    The mounted image has no guest writer. Reject every symlink ancestor;
    only explicitly named leaf links may be returned for unlink itself.
    """
    root, relative = Path(root), Path(relative)
    require(root.is_absolute() and root.resolve() == root and root.is_dir(), "guest_root_not_contained")
    require(not relative.is_absolute() and relative.parts and
            all(part not in (".", "..") for part in relative.parts), "guest_relative_path_required")
    current = root
    for index, part in enumerate(relative.parts):
        current = current/part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        leaf = index == len(relative.parts)-1
        require(not stat.S_ISLNK(info.st_mode) or leaf and unlink_leaf, "guest_symlink_path_refused")
        if not leaf:
            require(stat.S_ISDIR(info.st_mode), "guest_ancestor_not_directory")
    return current


def exact_mount(root, run=command):
    argv = ["findmnt", "--json", "--list", "--output", "TARGET,SOURCE", "--mountpoint", str(root)]
    try:
        result = run(argv)
    except subprocess.CalledProcessError as error:
        # findmnt documents exit 1 for no match. Any diagnostic/row is uncertain.
        require(error.returncode == 1 and not error.stdout and not error.stderr,
                "mount_observation_uncertain")
        return None
    require(getattr(result, "returncode", 0) == 0, "mount_observation_uncertain")
    rows = json.loads(result.stdout).get("filesystems")
    require(isinstance(rows, list) and len(rows) == 1 and rows[0].get("target") == str(root) and
            isinstance(rows[0].get("source"), str), "mount_observation_ambiguous")
    return rows[0]["source"]


def unmount(root, loop, run=command):
    actual = exact_mount(root, run)
    if actual is not None:
        require(actual == loop, "mount_identity_changed_retained")
        run(["umount", "--", str(root)])
        require(exact_mount(root, run) is None, "owned_mount_still_present")
    # Detach is permitted only after a fresh exact-target absence observation.
    run(["losetup", "--detach", loop])


def mounted(rootfs, root, action, run=command):
    loop = run(["losetup", "--find", "--show", "--nooverlap", str(rootfs)]).stdout.decode().strip()
    require(re.fullmatch(r"/dev/loop\d+", loop), "loop_identity_uncertain")
    try:
        run(["mount", "-o", "nosuid,nodev", loop, str(root)])
        return action(root)
    finally:
        try:
            # A failed/lost mount reply can still have installed the mount.
            unmount(root, loop, run)
        except Exception as error:
            raise RuntimeError("IMAGE_CLEANUP_UNCERTAIN retained " + str(rootfs) + " " + loop) from error


def has_module(root, modules, name):
    """The guest kernel must carry the module (loadable or built in) for the memory balloon."""
    for index in ("modules.dep", "modules.builtin"):
        path = guest_path(root, modules+"/"+index)
        if path.is_file() and any(re.match(r"(?:kernel/)?[^:\s]*/"+re.escape(name)+r"\.ko(?:\.\w+)?(?::|$)", line)
                                  for line in path.read_text().splitlines()):
            return True
    return False


def overlay(root, output, cfg, sources, profile=None):
    """Put the staged sources and profile inputs in the stopped builder rootfs, and the units and inputs record.
    `profile` is image_profile.summary of the profile, recorded for guest-setup.sh and the guest agent."""
    require(not guest_path(root, "opt/runner").exists() and not guest_path(root, "opt/actions-runner").exists() and
            not guest_path(root, "etc/ci-server-image.json").exists(), "dirty_upstream_refused")
    modules = "usr/lib/modules/"+cfg["kernel"]["release"]
    require(guest_path(root, modules+"/modules.dep").is_file(), "root_kernel_modules_missing")
    require(has_module(root, modules, "virtio_balloon"), "guest_kernel_lacks_virtio_balloon")
    target = guest_path(root, "usr/local/lib/ci-firecracker-build")
    target.mkdir(parents=True)
    for name in sources:
        staged = guest_path(root, "usr/local/lib/ci-firecracker-build/"+name)
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(output/"inputs"/name, staged)
    for path in ("etc/systemd/system/multi-user.target.wants", "etc/cloud", "run/ci-firecracker"):
        guest_path(root, path).mkdir(parents=True, exist_ok=True)
    service = guest_path(root, "etc/systemd/system/ci-firecracker-image-builder.service")
    shutil.copy2(output/"inputs/firecracker-image-builder.service", service)
    service.write_text(service.read_text().replace("TimeoutStartSec=21600", "TimeoutStartSec="+str(cfg.get("build_seconds", 5400))))
    guest_path(root, "etc/systemd/system/multi-user.target.wants/ci-firecracker-image-builder.service").symlink_to("../ci-firecracker-image-builder.service")
    for unit in ("cloud-init.service", "cloud-init-local.service", "cloud-config.service", "cloud-final.service",
                 "lxd-agent.service", "lxd-agent-9p.service", "lxd-agent.socket", "ssh.service", "ssh.socket",
                 "systemd-networkd.service", "systemd-networkd-wait-online.service", "NetworkManager.service",
                 "NetworkManager-wait-online.service", "systemd-resolved.service",
                 # Ubuntu's automatic upgrades never start in the builder (firecracker_image_builder.APT_UNITS).
                 "apt-daily.timer", "apt-daily-upgrade.timer", "apt-daily.service", "apt-daily-upgrade.service",
                 "unattended-upgrades.service"):
        path = guest_path(root, "etc/systemd/system/"+unit, unlink_leaf=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        path.symlink_to("/dev/null")
    guest_path(root, "etc/cloud/cloud-init.disabled").touch()
    guest_path(root, "etc/fstab").write_text("/dev/vda / ext4 defaults,noatime 0 1\n")
    guest_path(root, "etc/hostname").write_text("ci-firecracker\n")
    guest_path(root, "etc/machine-id").write_text("")
    resolver = guest_path(root, "etc/resolv.conf", unlink_leaf=True)
    resolver.unlink(missing_ok=True)
    resolver.symlink_to("/run/ci-firecracker/resolv.conf")
    inputs = {"schema": 1, "backend": "firecracker", "origin": cfg["origin"], "files": sources,
              "runner": cfg["runner"], "build_seconds": cfg.get("build_seconds", 5400),
              "kernel": cfg["kernel"], "initrd": cfg["initrd"], "firecracker": cfg["firecracker"]}
    if "pnpm" in cfg and (profile is None or profile["toolchains"]["pnpm"]):
        inputs["pnpm"] = cfg["pnpm"]
    if profile is not None:
        inputs["profile"] = profile
    if "apt_quiesce_seconds" in cfg:
        inputs["apt_quiesce_seconds"] = cfg["apt_quiesce_seconds"]
    save(guest_path(root, "etc/ci-server-inputs.json"), inputs)
    shutil.copy2(guest_path(root, "etc/ci-server-inputs.json"), output/"guest-inputs.json")


def stage(cfg, profile, inputs):
    """Stage this package's SOURCES, then what the profile names, then the optional Rust target base, into `inputs`,
    and check the profile's pnpm pin when it has one. Returns {staged name: sha256}."""
    here = Path(__file__).resolve().parent
    inputs.mkdir()
    sources = {}
    for name in SOURCES:
        shutil.copy2(here/name, inputs/name)
        sources[name] = sha(inputs/name)
    stage_profile_inputs(profile, inputs, sources)
    stage_rust_target_base(cfg, inputs, sources, profile)
    check_pnpm_pin(profile, cfg, inputs)
    return sources


def prepare(config, output, profile_dir, run=command):
    profile = profiles.load(profile_dir)
    profile_plan(profile)  # every input is there and replaces no source, before any other work
    cfg = json.loads(regular(config).read_text())
    output = Path(output)
    require(output.is_absolute() and not output.exists() and not output.is_symlink(), "new_absolute_output_required")
    output.mkdir(mode=0o700)
    (output/"proofs").mkdir()
    proofs = verify_inputs(cfg, output/"proofs", run, profile)
    summary = profiles.summary(profile)
    save(output/"verified-inputs.json", {"config": cfg, "signature_proofs": proofs, "profile": summary,
                                         "profile_directory": str(profile["directory"])})
    sources = stage(cfg, profile, output/"inputs")
    save(output/"sources.json", sources)
    info = json.loads(run(["qemu-img", "info", "--output=json", cfg["ubuntu_image"]]).stdout)
    qcow_info(info)
    save(output/"qcow-info.json", info)
    run(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", cfg["ubuntu_image"], str(output/"disk.raw")], timeout=900)
    with (output/"disk.raw").open("rb") as stream:
        partition = root_partition(stream)
    save(output/"partition.json", partition)
    size = rootfs_gib(cfg)
    require(partition["bytes"] <= size*GIB, "rootfs_size_below_ubuntu_root")
    rootfs = output/"rootfs.ext4"
    run(["dd", "if="+str(output/"disk.raw"), "of="+str(rootfs), "bs=4M", "iflag=skip_bytes,count_bytes",
         "skip="+str(partition["offset"]), "count="+str(partition["bytes"]), "conv=sparse", "status=none"], timeout=900)
    run(["truncate", "-s", str(size)+"G", str(rootfs)])
    fsck(rootfs, run)
    grow(rootfs, run)
    itables(rootfs, run, "prepare")
    root = output/"mount";root.mkdir()
    mounted(rootfs, root, lambda r: overlay(r, output, cfg, sources, summary), run)
    value = manifest(cfg, rootfs, sources, "image-builder", summary)
    value["origin"] = {**cfg["origin"], "verification": proofs}
    save(output/"manifest.json", value)
    return {"prepared": str(output), "purpose": "image-builder", "manifest_sha256": sha(output/"manifest.json")}


# prepare's grow of the Ubuntu root to rootfs_gib adds about 600 groups. resize2fs leaves their inode tables to the kernel's lazy
# init when the host kernel has it (/sys/fs/ext4/features/lazy_itable_init), and that init then ran in whatever had the disk
# mounted long enough: the builder VM, finalize's seal mount, and, when neither finished, every CI VM (4 MiB written per group).
# RESIZE2FS_FORCE_ITABLE_INIT makes resize2fs initialise them itself, offline, before the builder boots: on a file it zeroes them
# with fallocate (unwritten extents, no data written); reflink clones share those extents and finalize's sparse byte copy makes them
# holes again. RESIZE2FS_FORCE_LAZY_ITABLE_INIT would win over it.
RESIZE_TIMEOUT = 600


def grow(rootfs, run):
    """Grow the filesystem to fill `rootfs`, with every new group's inode table initialised (ITABLE_ZEROED). A failing or
    timed-out resize2fs, or one that can't start, raises RuntimeError("rootfs_itable_init_failed:<exit_N|timeout|unavailable_ERRNO>"),
    before any builder exists."""
    env = {key: value for key, value in os.environ.items() if key != "RESIZE2FS_FORCE_LAZY_ITABLE_INIT"}
    try:
        run(["resize2fs", str(rootfs)], timeout=RESIZE_TIMEOUT, env={**env, "RESIZE2FS_FORCE_ITABLE_INIT": "1"})
    except subprocess.CalledProcessError as error:
        raise RuntimeError("rootfs_itable_init_failed:exit_"+str(error.returncode)) from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("rootfs_itable_init_failed:timeout") from None
    except OSError as error:
        raise RuntimeError("rootfs_itable_init_failed:unavailable_"+errno_name(error.errno or 0)) from None


def itables(rootfs, run, label):
    """Fail closed unless every group of `rootfs` has an initialised inode table: rootfs_itable_uninit:<n>, or
    rootfs_itable_unreadable:<why> when the full dumpe2fs listing can't be read. Logged as FC_IMAGE_ITABLE; returns
    {"groups": n, "uninit": 0}."""
    import firecracker_image_snapshot
    found = firecracker_image_snapshot.itable_groups(rootfs, run)
    print("FC_IMAGE_ITABLE stage=%s groups=%s uninit=%s%s" % (label, found["groups"], "null" if found["uninit"] is None else found["uninit"],
          "" if found["reason"] is None else " reason="+found["reason"]), file=sys.stderr, flush=True)
    require(found["reason"] is None, "rootfs_itable_unreadable:"+str(found["reason"]))
    require(found["uninit"] == 0, "rootfs_itable_uninit:"+str(found["uninit"]))
    return {"groups": found["groups"], "uninit": 0}


def fsck(rootfs, run):
    try:
        run(["e2fsck", "-pf", str(rootfs)], timeout=300)
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise


def seal_root(root, expected, receipt, expected_inputs_sha, need_docker=True):
    # Resolve every path before any sealing mutation, including known link leaves.
    read_paths = ("etc/ci-firecracker-build-result.json", "etc/ci-firecracker-image.json", "etc/ci-server-inputs.json")
    credentials = ("opt/runner/.runner", "opt/runner/.credentials", "opt/runner/.credentials_rsaparams",
                   "var/lib/ci-firecracker/launch.json",
                   "root/.aws", "root/.config/gh", "home/ci/.aws", "home/ci/.config/gh", "home/ci/.ssh")
    caches = ("home/ci/.cache", "root/.cache", "var/cache/apt/archives", "var/lib/apt/lists")
    units = ("etc/systemd/system/multi-user.target.wants/ci-firecracker-image-builder.service",
             "etc/systemd/system/ci-firecracker-image-builder.service")
    paths = {rel: guest_path(root, rel) for rel in (*read_paths, *credentials, *caches,
             "usr/local/lib/ci-firecracker-build", "etc/machine-id", "var/lib/systemd/random-seed")}
    paths.update({rel: guest_path(root, rel, unlink_leaf=True) for rel in units})
    result_path = paths[read_paths[0]]
    result = json.loads(result_path.read_text())
    control = json.loads(paths[read_paths[1]].read_text())
    require(sha(paths[read_paths[2]]) == expected_inputs_sha and
            control.get("build_result_sha256") == sha(result_path), "guest_input_or_result_bytes_mismatch")
    require(result.get("status") == "READY_NOT_QUALIFIED" and result.get("id") == receipt["id"] and
            result.get("inputs_sha256") == sha(paths[read_paths[2]]) and
            result.get("sources") == expected and result.get("readiness", {}).get("ready") is True and
            result.get("readiness", {}).get("uid") == 1001 and
            (not need_docker or result.get("readiness", {}).get("docker_ready") is True),
            "actual_build_readiness_missing_or_mismatch")
    for rel in credentials:
        require(not paths[rel].exists(), "image_credentials_or_launch_state_refused")
    for rel in units:
        paths[rel].unlink()
    shutil.rmtree(paths["usr/local/lib/ci-firecracker-build"])
    # Exact build-only cache paths, on the stopped owned builder. Keep installed uv Python/Rust.
    for rel in caches:
        if paths[rel].exists():
            shutil.rmtree(paths[rel])
    paths["etc/machine-id"].write_text("")
    paths["var/lib/systemd/random-seed"].unlink(missing_ok=True)
    return result


# finalize's store-mode byte copy of the sealed export: about 20 GiB of data under the image phase's 80 MB/s write cap
# (REFRESH_STORE_WBPS) takes about 270 s; this allows over four times that.
NATIVE_COPY_TIMEOUT = 1200


def native_copy(exported, rootfs, run):
    """Byte-copy the sealed export into a new native rootfs, skipping holes: never a reflink, so the copy gets fresh, contiguous
    extents. A failing or timed-out cp raises RuntimeError("native_copy_failed:<exit_N|timeout>")."""
    try:
        run(["cp", "--reflink=never", "--sparse=always", "--no-clobber", str(exported), str(rootfs)], timeout=NATIVE_COPY_TIMEOUT)
    except subprocess.CalledProcessError as error:
        raise RuntimeError("native_copy_failed:exit_"+str(error.returncode)) from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("native_copy_failed:timeout") from None


def extent_count(path, run):
    """The file's extent count from filefrag (FIEMAP), as {"count": n, "reason": None}. One that can't be read is
    {"count": None, "reason": <why>} and never fails the build."""
    try:
        out = run(["filefrag", str(path)], timeout=60).stdout.decode(errors="replace")
    except OSError as error:
        return {"count": None, "reason": "filefrag_unavailable_"+errno_name(error.errno or 0)}
    except subprocess.CalledProcessError as error:
        return {"count": None, "reason": "filefrag_exit_"+str(error.returncode)}
    except subprocess.TimeoutExpired:
        return {"count": None, "reason": "filefrag_timeout"}
    match = re.search(r": (\d+) extents? found\s*$", out)
    return {"count": int(match[1]), "reason": None} if match else {"count": None, "reason": "filefrag_output_unparsed"}


def finalize(output, receipt_file, run=command):
    output = Path(output)
    receipt = json.loads(regular(receipt_file).read_text())
    identity = receipt.get("id", "")
    require(re.fullmatch(r"[a-f0-9]{32}", identity), "builder_id_required")
    exported = BUILD_ROOT/"builds"/identity/"rootfs.ext4"
    require(receipt.get("artifact") == str(exported) and receipt.get("no_launch_history") is True and
            receipt.get("process_absent") is True and receipt.get("cleanup_complete") is True and
            receipt.get("normal_shutdown") is True and receipt.get("diagnostic_only") is False,
            "exact_stopped_builder_receipt_required")
    require(sha(regular(exported)) == receipt.get("sha256"), "sealed_export_hash_mismatch")
    verified = json.loads((output/"verified-inputs.json").read_text())
    cfg, summary = verified["config"], verified.get("profile")
    sources = json.loads((output/"sources.json").read_text())
    destination = output/"native";destination.mkdir(mode=0o700)
    rootfs = destination/"rootfs.ext4"
    if reflink_only():
        # One deliberate byte copy on the store, the only image-sized one: the sealed export carries the builder VM's
        # copy-on-write layout (thousands of extents), and every later reflink (cold-boot image, shards, snapshots, each restore
        # spare) inherits whatever layout native/ has. A fresh write lays it out contiguously. The export stays as it is.
        try:
            native_copy(exported, rootfs, run)
            require(rootfs.stat().st_size == rootfs_gib(cfg)*GIB and sha(rootfs) == receipt["sha256"], "export_copy_mismatch")
            fsck(rootfs, run)
        except BaseException:
            shutil.rmtree(destination)
            raise
    else:
        run(["cp", "--reflink=auto", "--sparse=always", "--no-clobber", str(exported), str(rootfs)], timeout=900)
        require(rootfs.stat().st_size == rootfs_gib(cfg)*GIB and sha(rootfs) == receipt["sha256"], "export_copy_mismatch")
        fsck(rootfs, run)
    root = destination/"mount";root.mkdir()
    need_docker = profiles.readiness(summary)["docker"]
    result = mounted(rootfs, root, lambda r: seal_root(r, sources, receipt, sha(output/"guest-inputs.json"), need_docker), run)
    run(["e2fsck", "-fn", str(rootfs)], timeout=300)
    try:
        # The finished native rootfs, as the cold-boot image and every class snapshot will copy it.
        itable = itables(rootfs, run, "native")
    except BaseException:
        shutil.rmtree(destination)
        raise
    value = manifest(cfg, rootfs, sources, "ci-runner", summary)
    value["origin"] = {**cfg["origin"], "verification": json.loads((output/"verified-inputs.json").read_text())["signature_proofs"]}
    value["build"] = {"id": identity, "readiness": result, "seal_receipt_sha256": sha(receipt_file)}
    save(destination/"manifest.json", value)
    extents = extent_count(rootfs, run)
    print("FC_IMAGE_NATIVE rootfs_extents="+("null reason="+extents["reason"] if extents["count"] is None else str(extents["count"])),
          file=sys.stderr, flush=True)
    save(destination/"build-report.json", {"outcome": "NATIVE_BUILD_READY_NOT_CI_QUALIFIED", "build": value["build"],
                                          "manifest_sha256": sha(destination/"manifest.json"), "native_rootfs_extents": extents,
                                          "native_rootfs_itable": itable})
    return {"native": str(destination), "manifest_sha256": sha(destination/"manifest.json")}


class BuilderConsole:
    """Read only fixed safe markers from this exact generated builder console."""
    def __init__(self, identity, created, manifest_sha):
        run = BUILD_ROOT/"runs"/identity
        require(created.get("id") == identity and created.get("run") == str(run) and
                created.get("manifest_sha256") == manifest_sha, "builder_console_identity_mismatch")
        self.identity, self.generation, self.offset, self.pending = identity, None, 0, b""

    def read(self):
        path = guest_path(BUILD_ROOT, "runs/"+self.identity+"/console.log")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            generation = (info.st_dev, info.st_ino)
            require(stat.S_ISREG(info.st_mode) and (self.generation is None or generation == self.generation) and
                    info.st_size >= self.offset, "builder_console_generation_changed")
            self.generation = generation
            stream.seek(self.offset)
            raw = stream.read(65536)
            self.offset = stream.tell()
        lines = (self.pending+raw).split(b"\n")
        self.pending = lines.pop()[-65536:]
        markers = []
        pattern = rb"CI_FC_IMAGE_(STAGE|FAIL) id="+self.identity.encode()+rb" stage=([a-z][a-z0-9-]{0,63})(?: error=([A-Za-z_][A-Za-z_0-9]{0,127}))?\r?$"
        for line in lines:
            match = re.search(pattern, line)
            if match:
                markers.append({"kind": match[1].decode(), "id": self.identity, "stage": match[2].decode(),
                                "error_type": match[3].decode() if match[3] else None})
        return markers


ATTEMPT_FILES = ("builder-created.json", "builder-readiness.jsonl", "builder-seal-receipt.json", "builder-failure.json")


def archive_attempt(output):
    """Move an earlier attempt's records to attempts/<n>/ so a rerun on the same output keeps them all."""
    present = [Path(output)/name for name in ATTEMPT_FILES if (Path(output)/name).exists()]
    if not present:
        return None
    number = 1
    while (Path(output)/"attempts"/str(number)).exists():
        number += 1
    destination = Path(output)/"attempts"/str(number)
    destination.mkdir(parents=True)
    for path in present:
        os.rename(path, destination/path.name)
    return destination


def unsettled_builder_runs():
    """Builder runs the host helper would refuse to create past: any run not in the cleaned phase."""
    unsettled = []
    for path in sorted((BUILD_ROOT/"runs").glob("*/state.json")):
        try:
            phase = json.loads(path.read_text()).get("phase")
        except (OSError, ValueError):
            phase = "unreadable"
        if phase != "cleaned":
            unsettled.append(path.parent.name)
    return unsettled


def helper_error_code(error):
    """The host helper's own sanitized failure code (its last stderr JSON line), or None."""
    stderr = getattr(error, "stderr", None)
    if not isinstance(error, subprocess.CalledProcessError) or not stderr:
        return None
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    try:
        value = json.loads(stderr.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    code = value.get("code") if isinstance(value, dict) else None
    return code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_-]{1,100}", code) else None


CREATE_TIMEOUT_S = 900
# The helper's codes for a builder whose VMM is no longer running: its unit is gone and nothing asked it to stop.
VMM_GONE = ("unit_absence_unproved",)

def build(output, identity, helper, run=command, clock=time.monotonic, wait=time.sleep, write_bps=None):
    output = Path(output)
    require(re.fullmatch(r"[a-f0-9]{32}", identity), "builder_id_required")
    helper = str(regular(helper))
    unsettled = unsettled_builder_runs()
    require(not unsettled, "unsettled_builder_runs "+",".join(unsettled)+"; settle each with: "+helper+" cleanup --builder --id <id>")
    archive_attempt(output)
    verified = json.loads((output/"verified-inputs.json").read_text())
    cfg, need_docker = verified["config"], profiles.readiness(verified.get("profile"))["docker"]
    require(sha(regular(BUILD_ROOT/"assets/manifest.json")) == sha(output/"manifest.json"),
            "installed_builder_manifest_mismatch")
    deadline = clock()+cfg.get("build_seconds", 5400)
    def call(op, *extra, limit=120):
        result = run([helper, op, "--id", identity, *extra], timeout=max(1, min(limit, deadline-clock())))
        return json.loads(result.stdout)
    # One create attempt only. Even a lost response must close through the original holder/record.
    # create re-hashes the 80 GiB sparse rootfs and copies it into the run (about 110 s of hashing
    # alone on the server), so it gets the same bound as seal-image, not the 120 s poll.
    try:
        # write_bps: the image scope's store write cap (image_refresh.py REFRESH_STORE_WBPS). The builder VM runs in its own
        # unit, outside that scope, so the helper puts the same cap on it.
        created = call("create", "--builder", *(["--write-bps", str(write_bps)] if write_bps else []), limit=CREATE_TIMEOUT_S)
        save(output/"builder-created.json", created)
        # its own unit (<firecracker_unit_prefix><id>.service): image_refresh.py adds that unit's io.stat to the night's metrics
        print("NATIVE_IMAGE_BUILDER_STARTED id="+identity, flush=True)
        console = BuilderConsole(identity, created, sha(output/"manifest.json"))
        with (output/"builder-readiness.jsonl").open("x") as log:
            while True:
                require(clock() < deadline, "builder_deadline_expired")
                for marker in console.read():
                    log.write(json.dumps({"build_marker": marker})+"\n");log.flush()
                    print("NATIVE_IMAGE_"+marker["kind"]+" id="+identity+" stage="+marker["stage"], flush=True)
                    require(marker["kind"] != "FAIL", "builder_reported_failure")
                try:
                    ready = call("info", "--builder")
                    log.write(json.dumps(ready)+"\n");log.flush()
                    if ready.get("uid") == 1001 and (ready.get("docker_ready") or not need_docker):
                        break
                except (subprocess.SubprocessError, ValueError) as error:
                    log.write(json.dumps({"readiness_error": type(error).__name__})+"\n");log.flush()
                    # The VMM's transient unit is gone without a stop: Firecracker exited (it may not even have read
                    # its config). No marker will come, so stop now instead of waiting out build_seconds.
                    require(helper_error_code(error) not in VMM_GONE, "builder_vmm_exited")
                wait(min(1, max(0, deadline-clock())))
        sealed = json.loads(run([helper, "seal-image", "--id", identity], timeout=900).stdout)
        save(output/"builder-seal-receipt.json", sealed)
    except BaseException as error:
        # Preserve the failed stopped disk before cleanup, outside the build envelope.
        # No fallback deletion if exact export/stop is uncertain; Root owns recovery.
        failure = {"outcome": "FAIL", "id": identity, "stage_error": type(error).__name__}
        code = helper_error_code(error)
        if code:
            failure["stage_error_code"] = code
        try:
            cleanup = run([helper, "seal-image", "--id", identity], timeout=900)
            failure["preservation_and_cleanup_receipt"] = json.loads(cleanup.stdout)
            require(failure["preservation_and_cleanup_receipt"].get("cleanup_complete") is True,
                    "failed_builder_cleanup_unconfirmed")
        except Exception as cleanup_error:
            failure["cleanup_uncertain"] = type(cleanup_error).__name__
        save(output/"builder-failure.json", failure)
        raise
    return finalize(output, output/"builder-seal-receipt.json", run)


def make_config(previous, downloads, runner, pnpm, output, build_seconds=5400):
    """Write a frozen native-image config that reuses an earlier build's authenticated downloads.

    `previous` is that build's manifest.json (it names the signed checksum files and the verified
    kernel/initrd/Firecracker); `downloads` is the directory holding the Ubuntu image. prepare still
    re-verifies every signature and hash, so a wrong path here fails there rather than building.
    """
    old = json.loads(regular(previous).read_text())
    proof = old["origin"]["verification"]

    def signed(key):
        argv = proof[key]["command"]
        require(argv[:3] == ["gpgv", "--status-fd=1", "--keyring"] and len(argv) == 6, "previous_signature_command_unexpected")
        return {"file": argv[5], "signature": argv[4], "keyring": argv[3], "signing_fingerprint": SIGNER}

    images = sorted(Path(downloads).glob("*.img"))
    require(len(images) == 1, "single_ubuntu_image_required_in_downloads")
    origin = {k: old["origin"][k] for k in ("kind", "release_date", "url", "sha256")}
    config = {"schema": 1, "origin": origin, "ubuntu_image": str(images[0]), "checksums": signed("image"),
              "boot_checksums": signed("kernel"),
              "kernel": {k: old["kernel"][k] for k in ("file", "url", "sha256", "release")},
              "initrd": {k: old["initrd"][k] for k in ("file", "url", "sha256")},
              "firecracker": {k: old["firecracker"][k] for k in ("file", "sha256")},
              "runner": {"version": runner[0], "sha256": runner[1]}, "build_seconds": build_seconds}
    if pnpm and any(pnpm):
        config["pnpm"] = {"version": pnpm[0], "sha256": pnpm[1]}
    save(output, config)
    return {"config": str(output), "config_sha256": sha(output)}


def install_builder_assets(output, run=command, stamp=None, host_policy=None):
    """Install the prepared builder bundle as the build assets the host helper boots.

    Stages beside the live directory and swaps by rename; the previous assets stay as assets.prev-<stamp>.
    The reviewed host-policy.json is carried over from the previous assets, never regenerated. A first build, with no
    previous assets, takes it from `host_policy` (bootstrap.py writes one from the host's own addresses); a build
    with previous assets refuses one, so a reviewed policy is never replaced here.
    """
    output = Path(output)
    cfg = json.loads((output/"verified-inputs.json").read_text())["config"]
    value = json.loads((output/"manifest.json").read_text())
    require(value.get("purpose") == "image-builder", "builder_manifest_required")
    assets = BUILD_ROOT/"assets"
    stamp = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    staged, previous = BUILD_ROOT/("assets.new-"+stamp), BUILD_ROOT/("assets.prev-"+stamp)
    require(not staged.exists() and not previous.exists(), "installed_assets_stamp_in_use")
    first = not assets.exists() and not assets.is_symlink()
    require(not first or host_policy is not None, "first_build_needs_host_policy")
    require(first or host_policy is None, "host_policy_carried_over_from_previous_assets")
    policy = Path(host_policy) if first else assets/"host-policy.json"
    copied = 0
    if reflink_only():
        copied = sum(Path(source).stat().st_size for source in (output/"manifest.json", cfg["kernel"]["file"], cfg["initrd"]["file"],
                                                                 cfg["firecracker"]["file"], policy))
        require(copied <= BOOT_COPY_MAX, "boot_file_copy_over_cap %d>%d" % (copied, BOOT_COPY_MAX))
    staged.mkdir(mode=0o755)
    # main() runs under umask 077, which turns the mode above into 0700. The builder VM runs as an
    # unprivileged user and must be able to traverse this directory to execute the Firecracker binary.
    os.chmod(staged, 0o755)
    parts = (("rootfs.ext4", output/"rootfs.ext4", value["rootfs"]["sha256"], 0o444), ("manifest.json", output/"manifest.json", None, 0o444),
             ("vmlinux", cfg["kernel"]["file"], cfg["kernel"]["sha256"], 0o444), ("initrd", cfg["initrd"]["file"], cfg["initrd"]["sha256"], 0o444),
             ("firecracker", cfg["firecracker"]["file"], cfg["firecracker"]["sha256"], 0o555),
             ("host-policy.json", policy, None, 0o444))
    for name, source, digest, mode in parts:
        destination = staged/name
        if not reflink_only():
            run(["cp", "--reflink=auto", "--sparse=always", str(source), str(destination)], timeout=900)
        elif name == "rootfs.ext4":
            clone(source, destination, "asset_reflink_refused")
        else:
            # Boot files and records, a few MB: the Firecracker binary comes from the pool assets on another filesystem,
            # so these are byte-copied on purpose. The image itself never is.
            run(["cp", "--reflink=never", "--sparse=always", str(source), str(destination)], timeout=900)
        os.chown(destination, 0, 0)
        os.chmod(destination, mode)
        require(digest is None or sha(destination) == digest, name.replace(".", "_")+"_install_hash_mismatch")
    if reflink_only():
        print("FC_IMAGE_ASSETS rootfs=reflink boot_files_byte_copied="+str(copied), file=sys.stderr, flush=True)
    expected = {".": 0o755, **{name: mode for name, _, _, mode in parts}}
    for name, mode in expected.items():
        info = (staged/name).stat()
        require(stat.S_IMODE(info.st_mode) == mode, "installed_assets_mode_unexpected")
    if first:
        os.rename(staged, assets)
        return {"installed": str(assets), "previous": None, "manifest_sha256": sha(assets/"manifest.json")}
    os.rename(assets, previous)
    try:
        os.rename(staged, assets)
    except BaseException:
        os.rename(previous, assets)
        raise
    return {"installed": str(assets), "previous": str(previous), "manifest_sha256": sha(assets/"manifest.json")}


def make_vm(spec, **kwargs):
    import firecracker_image_vm
    return firecracker_image_vm.FirecrackerVm(spec, **kwargs)


def snapshot(output, classes=("small", "medium", "large"), overrides=None, scratch_gib=None, shapes=None):
    import firecracker_image_snapshot
    return firecracker_image_snapshot.snapshot_all(Path(output)/"native", classes, make_vm, overrides, scratch_gib=scratch_gib,
                                                   shapes=shapes)


SHAPE_VCPUS, SHAPE_GIB = (1, 16), (2, 64)  # fcd.SHAPE_VCPUS, fcd.SHAPE_GIB
# The classes a snapshot can be built for (firecracker_image_vm.CLASSES); fast only when --classes names it.
SNAPSHOT_CLASSES = ("small", "medium", "large", "fast")


def class_shapes(text):
    """`medium=6x16` (vCPUs x GiB, whole numbers): the shape each named class's template boots with, as fcd's
    FCD_CLASS_SHAPES (fcd.parse_class_shapes, the same form and bounds). Empty: every class at its default shape."""
    shapes = {}
    for part in filter(None, (p.strip() for p in (text or "").split(","))):
        name, sep, value = (x.strip() for x in part.partition("="))
        require(name in SNAPSHOT_CLASSES and name not in shapes, "bad_class_shapes_class")
        found = re.fullmatch(r"([0-9]{1,3})x([0-9]{1,3})", value) if sep else None
        require(found is not None, "bad_class_shapes_form")
        vcpus, gib = int(found[1]), int(found[2])
        require(SHAPE_VCPUS[0] <= vcpus <= SHAPE_VCPUS[1] and SHAPE_GIB[0] <= gib <= SHAPE_GIB[1], "bad_class_shapes_size")
        shapes[name] = (vcpus, gib)
    return shapes


def scratch_sizes(text):
    """`small=6,medium=12,large=24` (GiB): the RAM scratch drive baked into each named class's snapshot. Empty: none."""
    sizes = {}
    for part in filter(None, (text or "").split(",")):
        name, _, value = part.partition("=")
        require(name in SNAPSHOT_CLASSES and name not in sizes, "bad_scratch_gib_class")
        try:
            sizes[name] = float(value)
        except ValueError:
            raise RuntimeError("bad_scratch_gib_size") from None
        require(0.0625 <= sizes[name] <= 1024, "bad_scratch_gib_size")
    return sizes


def check(output, boots=20, overrides=None):
    import firecracker_image_check
    scratch = Path(output)/"checks"
    if scratch.exists():
        os.rename(scratch, Path(output)/("checks.prev-"+time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())))
    scratch.mkdir(mode=0o700)
    return firecracker_image_check.run_checks(Path(output)/"native", make_vm, scratch, overrides, boots)


STAGES = ("prepare", "install", "build", "snapshot", "check")


def run_all(config, output, helper, boots=20, stages=None, classes=("small", "medium", "large"), overrides=None, start="prepare",
            scratch_gib=None, shapes=None, profile=None, stop="check", host_policy=None, write_bps=None):
    """Prepare, install, build, snapshot and measure in one run; `start` resumes at a later stage on the same output,
    `stop` ends after an earlier one. `host_policy`: a first build's host-policy.json (install_builder_assets)."""
    stages = stages or {}
    identity = uuid.uuid4().hex
    plan = (("prepare", lambda: prepare(config, output, profile)), ("install", lambda: install_builder_assets(output, **({"host_policy": host_policy} if host_policy else {}))),
            ("build", lambda: build(output, identity, helper, **({"write_bps": write_bps} if write_bps else {}))), ("snapshot", lambda: snapshot(output, classes, overrides, scratch_gib, **({"shapes": shapes} if shapes else {}))),
            ("check", lambda: check(output, boots, overrides)))
    results = {}
    for name, default in plan:
        if not STAGES.index(start) <= STAGES.index(name) <= STAGES.index(stop):
            print("FC_IMAGE_STAGE_SKIP "+name, file=sys.stderr, flush=True)
            continue
        started = time.monotonic()
        print("FC_IMAGE_STAGE_START "+name, file=sys.stderr, flush=True)
        results[name] = stages.get(name, default)()
        print("FC_IMAGE_STAGE_DONE "+name+" seconds="+str(round(time.monotonic()-started, 1)), file=sys.stderr, flush=True)
    results["builder_id"] = identity
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("op", choices=("config", "prepare", "build", "finalize", "install", "snapshot", "check", "all"))
    parser.add_argument("--output", required=True)
    parser.add_argument("--config")
    parser.add_argument("--profile", help="prepare, all: the toolchain profile directory (image_profile.py), e.g. profiles/minimal")
    parser.add_argument("--id")
    parser.add_argument("--helper", default=HELPER)
    parser.add_argument("--seal-receipt")
    parser.add_argument("--classes", default="small,medium,large")
    parser.add_argument("--scratch-gib", default="", help="snapshot, all: bake a RAM scratch drive into these classes, e.g. small=6,medium=12,large=24 (fcd FCD_SCRATCH)")
    parser.add_argument("--class-shapes", default="", help="snapshot, all: boot these classes' templates at this shape, e.g. medium=6x16 (fcd FCD_CLASS_SHAPES)")
    parser.add_argument("--from", dest="start", choices=STAGES, default="prepare", help="all: resume at this stage on an existing --output")
    parser.add_argument("--boots", type=int, default=20)
    parser.add_argument("--builder-write-bps", type=int, help="build, all: cap the builder VM's disk writes at this many bytes/s")
    parser.add_argument("--previous-manifest", help="config: an earlier build's manifest.json")
    parser.add_argument("--downloads", help="config: directory holding the earlier build's Ubuntu image")
    for name in ("runner", "pnpm"):
        parser.add_argument("--"+name+"-version")
        parser.add_argument("--"+name+"-sha256")
    for name in ("kernel", "initrd", "firecracker"):
        parser.add_argument("--"+name, help="override the image manifest's "+name+" path; its hash must still match")
    args = parser.parse_args()
    require(args.profile or not (args.op == "prepare" or args.op == "all" and args.start == "prepare"), "profile_required")
    require(os.geteuid() == 0, "explicit_root_image_operation_required")
    os.umask(0o077)
    overrides = {name: getattr(args, name) for name in ("kernel", "initrd", "firecracker") if getattr(args, name)}
    if args.op == "config":
        result = make_config(args.previous_manifest, args.downloads, (args.runner_version, args.runner_sha256),
                             (args.pnpm_version, args.pnpm_sha256), args.output)
    elif args.op == "prepare":
        result = prepare(args.config, args.output, args.profile)
    elif args.op == "install":
        result = install_builder_assets(args.output)
    elif args.op == "build":
        result = build(args.output, args.id, args.helper, write_bps=args.builder_write_bps)
    elif args.op == "snapshot":
        shapes = class_shapes(args.class_shapes)
        result = snapshot(args.output, tuple(args.classes.split(",")), overrides, scratch_sizes(args.scratch_gib),
                          **({"shapes": shapes} if shapes else {}))
    elif args.op == "check":
        result = check(args.output, args.boots, overrides)
    elif args.op == "all":
        result = run_all(args.config, args.output, args.helper, args.boots, classes=tuple(args.classes.split(",")), overrides=overrides,
                         start=args.start, scratch_gib=scratch_sizes(args.scratch_gib), shapes=class_shapes(args.class_shapes),
                         profile=args.profile, write_bps=args.builder_write_bps)
    else:
        result = finalize(args.output, args.seal_receipt)
    print(json.dumps(result))
    passed = result.get("passed", result.get("check", {}).get("passed", True)) if isinstance(result, dict) else True
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
