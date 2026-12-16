#!/usr/bin/env python3
"""Build a Firecracker guest image from a toolchain profile, from this package, the profile and public downloads alone.

    sudo python3 -B build_image.py --profile profiles/minimal --release-date 20261201 \\
        --runner-version 2.330.0 --runner-sha256 <hex> \\
        --firecracker /usr/local/bin/firecracker --firecracker-sha256 <hex> \\
        --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg --work /var/lib/<prefix>-firecracker-build/images/new

It checks the profile and that every input it names is there, then downloads the dated Ubuntu 24.04 cloud image, its
unpacked kernel and initrd and their signed checksum lists into <work>/downloads, checks each signature against the
keyring and each file against its signed row, writes <work>/config.json, and runs firecracker_image.py's stages
(prepare, install, build, snapshot, check) into <work>/build. A profile that installs pnpm needs --pnpm-version and
--pnpm-sha256. --dry-run prints the plan (what it reads, downloads and writes) and touches nothing.

--config names the deployment's config.json: its `host` section (host_settings.py) sizes the guest's root disk
(`rootfs_size_gib`, else the profile's, else 80 GiB) and the class snapshots' shapes (`class_shapes`). --stop ends
after an earlier stage (bootstrap.py stops after build). A first build on a host with no builder assets yet takes
--host-policy, the host-policy.json to install with them.

--scratch-gib bakes an empty second drive of that many GiB into each named class's snapshot (`small=6,medium=12,large=24`;
a class not named has none), for fcd's RAM scratch (FCD_SCRATCH): a drive cannot be added to a restored VM, so a class
built without one restores without scratch. Each class manifest records it as `scratch`. --rust-target-base and
--rust-target-base-sha256, given together, bake a pinned Rust target-cache archive into the image; only a profile that
declares `rust_target_base` takes one, and a file that does not hash to the pin stops the build before any download.

The build stage boots the builder VM through the root helper (firecracker_host.py, installed under the libexec
directory with its ci_names.py and names.json): it is a separate root process, never loaded here, and this command
refuses to start without it.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import urllib.request

import firecracker_image as image
import host_settings

HERE = Path(__file__).resolve().parent
UBUNTU = "https://cloud-images.ubuntu.com/releases/noble/release-{date}/"
IMAGE_NAME = "ubuntu-24.04-server-cloudimg-amd64.img"
BOOT_NAMES = {"kernel": "ubuntu-24.04-server-cloudimg-amd64-vmlinuz-generic",
              "initrd": "ubuntu-24.04-server-cloudimg-amd64-initrd-generic"}
HELPER_COMPANIONS = ("ci_names.py", "names.json")


def downloads(date):
    """[(name in <work>/downloads, url)] for one dated release, in the order they are fetched: each signed checksum
    list and its signature before the files it vouches for."""
    base = UBUNTU.format(date=date)
    return [("SHA256SUMS", base + "SHA256SUMS"), ("SHA256SUMS.gpg", base + "SHA256SUMS.gpg"),
            ("unpacked/SHA256SUMS", base + "unpacked/SHA256SUMS"), ("unpacked/SHA256SUMS.gpg", base + "unpacked/SHA256SUMS.gpg"),
            (IMAGE_NAME, base + IMAGE_NAME),
            ("unpacked/" + BOOT_NAMES["kernel"], base + "unpacked/" + BOOT_NAMES["kernel"]),
            ("unpacked/" + BOOT_NAMES["initrd"], base + "unpacked/" + BOOT_NAMES["initrd"])]


def check_args(args, profile):
    image.require(re.fullmatch(r"20\d{6}", args.release_date or ""), "release_date_required")
    for name in ("runner_version", "pnpm_version"):
        value = getattr(args, name)
        image.require(value is None or re.fullmatch(r"\d+\.\d+\.\d+", value), name + "_invalid")
    for name in ("runner_sha256", "pnpm_sha256", "firecracker_sha256"):
        value = getattr(args, name)
        image.require(value is None or re.fullmatch(r"[a-f0-9]{64}", value), name + "_invalid")
    image.require(args.runner_version and args.runner_sha256, "runner_pin_required")
    image.require(args.firecracker and args.firecracker_sha256, "firecracker_pin_required")
    image.require(args.keyring, "keyring_required")
    wants_pnpm = profile["toolchains"]["pnpm"]
    image.require(not wants_pnpm or (args.pnpm_version and args.pnpm_sha256), "profile_needs_pnpm_pin")
    image.require(wants_pnpm or not (args.pnpm_version or args.pnpm_sha256), "profile_takes_no_pnpm_pin")
    image.require(args.work and Path(args.work).is_absolute(), "absolute_work_directory_required")
    image.require(args.stop in image.STAGES, "unknown_stop_stage")
    base, digest = rust_target_base_pin(args)
    image.require(bool(base) == bool(digest), "rust_target_base_pair_required")
    image.require(not digest or re.fullmatch(r"[a-f0-9]{64}", digest), "rust_target_base_sha256_invalid")
    image.require(not base or Path(base).is_absolute(), "rust_target_base_absolute_required")


def rust_target_base_pin(args):
    """(file, sha256) of --rust-target-base and --rust-target-base-sha256, each None when not given."""
    return getattr(args, "rust_target_base", None) or None, getattr(args, "rust_target_base_sha256", None) or None


def rust_target_base(args, profile):
    """The config's `rust_target_base` row ({file, sha256}), checked the way prepare checks it (the profile declares one,
    the file hashes to the pin), or None when none was given."""
    base, digest = rust_target_base_pin(args)
    if not base:
        return None
    row = {"file": str(Path(base)), "sha256": digest}
    image.rust_target_base({"rust_target_base": row}, profile)
    return row


def host(args, profile):
    """The `host` settings of --config (host_settings.settings), or the defaults with the profile's rootfs size."""
    raw = json.loads(Path(args.config).read_text()) if args.config else {}
    try:
        return host_settings.settings(raw, profile)
    except host_settings.HostSettingsError as error:
        raise RuntimeError("host_settings_refused " + str(error)) from None


def plan(args):
    """What a build reads, downloads and writes. Checks the profile and its inputs first, so nothing is downloaded for
    a profile that names a missing file."""
    profile = image.profiles.load(args.profile)
    staged = image.profile_plan(profile)
    check_args(args, profile)
    scratch = image.scratch_sizes(getattr(args, "scratch_gib", None))
    base = rust_target_base(args, profile)
    sizes = host(args, profile)
    work = Path(args.work)
    operator_files = {"keyring": str(args.keyring), "firecracker": str(args.firecracker)}
    if base:
        operator_files["rust_target_base"] = base["file"]
    steps = {"profile": profile["name"], "profile_directory": str(profile["directory"]),
             "rootfs_size_gib": sizes["rootfs_size_gib"], "class_shapes": host_settings.fcd_class_shapes(sizes),
             "stop": args.stop,
             "reads": [str(HERE / name) for name in image.SOURCES] + [str(source) for _, source in staged],
             "stages": [name for name, _ in staged],
             "operator_files": operator_files,
             "downloads": [{"file": str(work / "downloads" / name), "url": url} for name, url in downloads(args.release_date)],
             "writes": {"config": str(work / "config.json"), "build": str(work / "build")},
             "helper": str(args.helper), "pnpm": bool(profile["toolchains"]["pnpm"])}
    if scratch:
        steps["scratch_gib"] = scratch
    if base:
        steps["rust_target_base"] = base
    return steps


def fetch(url, destination, opener=urllib.request.urlopen):
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    with opener(url, timeout=60) as response, partial.open("wb") as stream:
        shutil.copyfileobj(response, stream, 1 << 20)
    os.replace(partial, destination)


def signed_row(sums, name):
    rows = [m[1] for line in Path(sums).read_text().splitlines()
            if (m := re.fullmatch(r"([a-f0-9]{64}) [ *](.+)", line)) and m[2] == name]
    image.require(len(rows) == 1, "signed_checksum_missing_or_mismatch")
    return rows[0]


def kernel_release(path):
    """The release a bzImage names in its header (the same reading firecracker_image.verify_inputs checks)."""
    with open(path, "rb") as stream:
        header = stream.read(65536)
    image.require(header[0x202:0x206] == b"HdrS", "bzimage_required")
    offset = int.from_bytes(header[0x20e:0x210], "little") + 0x200
    return header[offset:].split(b"\0", 1)[0].split(b" ", 1)[0].decode()


def check_helper(helper):
    """The root helper the build stage runs, with the names it refuses to run without beside it."""
    helper = Path(helper)
    image.require(helper.is_file(), "helper_missing " + str(helper))
    missing = [name for name in HELPER_COMPANIONS if not helper.with_name(name).is_file()]
    image.require(not missing, "helper_names_missing " + ",".join(missing) + " beside " + str(helper))


def fetch_verified(args, steps, fetch=fetch, run=image.command):
    """Download the dated release into <work>/downloads and check every signature and checksum: {name: path}, and the
    guest kernel's release. Stops at the first file that fails, naming it, with nothing installed."""
    profile = image.profiles.summary(image.profiles.load(args.profile))
    work = Path(args.work)
    proofs = work / "proofs"
    proofs.mkdir(parents=True, exist_ok=True)
    keyring = {"keyring": str(Path(args.keyring).resolve()), "signing_fingerprint": image.SIGNER}
    files = {}
    for entry, (name, url) in zip(steps["downloads"], downloads(args.release_date)):
        destination = Path(entry["file"])
        fetch(url, destination)
        files[name] = destination
        if name.endswith(".gpg"):
            continue
        sums = files["unpacked/SHA256SUMS" if name.startswith("unpacked/") else "SHA256SUMS"]
        if name.endswith("SHA256SUMS"):
            continue
        try:
            expected = signed_row(sums, Path(name).name)
            image.signed_checksum({"file": str(sums), "signature": str(sums) + ".gpg", **keyring}, Path(name).name,
                                  expected, proofs, Path(name).name, run)
        except RuntimeError as error:  # the code, then the file it is about
            raise RuntimeError(str(error) + " " + name) from None
        image.require(image.sha(destination) == expected, "download_hash_mismatch " + name)
    kernel = files["unpacked/" + BOOT_NAMES["kernel"]]
    release = kernel_release(kernel)
    image.require(image.profiles.kernel_release_ok(profile, release), "matching_ubuntu_generic_kernel_required " + release)
    return files, release


def build(args, fetch=fetch, run=image.command, run_all=image.run_all, fetched=None):
    """The whole build. `fetched` is fetch_verified's answer when the caller already downloaded and checked
    (bootstrap.py does that before it installs anything)."""
    steps = plan(args)
    if args.dry_run:
        return {"dry_run": True, **steps}
    check_helper(args.helper)
    image.require(os.geteuid() == 0, "explicit_root_image_operation_required")
    work = Path(args.work)
    image.require(not (work / "build").exists(), "new_build_directory_required")
    files, release = fetched or fetch_verified(args, steps, fetch, run)
    keyring = {"keyring": str(Path(args.keyring).resolve()), "signing_fingerprint": image.SIGNER}
    base = UBUNTU.format(date=args.release_date)
    kernel = files["unpacked/" + BOOT_NAMES["kernel"]]
    config = {"schema": 1,
              "origin": {"kind": "canonical-cloud-image", "release_date": args.release_date, "url": base + IMAGE_NAME,
                         "sha256": image.sha(files[IMAGE_NAME])},
              "ubuntu_image": str(files[IMAGE_NAME]),
              "checksums": {"file": str(files["SHA256SUMS"]), "signature": str(files["SHA256SUMS.gpg"]), **keyring},
              "boot_checksums": {"file": str(files["unpacked/SHA256SUMS"]), "signature": str(files["unpacked/SHA256SUMS.gpg"]), **keyring},
              "kernel": {"file": str(kernel), "url": base + "unpacked/" + BOOT_NAMES["kernel"], "sha256": image.sha(kernel),
                         "release": release},
              "initrd": {"file": str(files["unpacked/" + BOOT_NAMES["initrd"]]), "url": base + "unpacked/" + BOOT_NAMES["initrd"],
                         "sha256": image.sha(files["unpacked/" + BOOT_NAMES["initrd"]])},
              "firecracker": {"file": str(Path(args.firecracker).resolve()), "sha256": args.firecracker_sha256},
              "runner": {"version": args.runner_version, "sha256": args.runner_sha256},
              "build_seconds": args.build_seconds, "rootfs_size_gib": steps["rootfs_size_gib"]}
    if args.pnpm_version:
        config["pnpm"] = {"version": args.pnpm_version, "sha256": args.pnpm_sha256}
    if "rust_target_base" in steps:
        config["rust_target_base"] = steps["rust_target_base"]
    config_path = work / "config.json"
    config_path.unlink(missing_ok=True)
    image.save(config_path, config)
    shapes = image.class_shapes(",".join(part for part in steps["class_shapes"].split(",")
                                         if part.split("=")[0] in image.SNAPSHOT_CLASSES))
    return run_all(str(config_path), str(work / "build"), args.helper, args.boots, classes=tuple(args.classes.split(",")),
                   profile=args.profile, stop=args.stop, **({"shapes": shapes} if shapes else {}),
                   **({"scratch_gib": steps["scratch_gib"]} if "scratch_gib" in steps else {}),
                   **({"host_policy": args.host_policy} if args.host_policy else {}),
                   **({"write_bps": args.builder_write_bps} if getattr(args, "builder_write_bps", None) else {}))


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--profile", required=True, help="the toolchain profile directory, e.g. profiles/minimal")
    p.add_argument("--release-date", required=True, help="the Ubuntu 24.04 cloud image release, YYYYMMDD")
    p.add_argument("--work", required=True, help="an absolute directory for the downloads, the config and the build")
    p.add_argument("--keyring", help="the keyring that holds Ubuntu's cloud image signing key")
    p.add_argument("--firecracker", help="the Firecracker binary the builder and snapshot VMs run")
    p.add_argument("--firecracker-sha256")
    for name in ("runner", "pnpm"):
        p.add_argument("--" + name + "-version")
        p.add_argument("--" + name + "-sha256")
    p.add_argument("--helper", default=image.HELPER, help="the installed root helper (default %(default)s)")
    p.add_argument("--classes", default="small,medium,large")
    p.add_argument("--boots", type=int, default=20)
    p.add_argument("--build-seconds", type=int, default=5400)
    p.add_argument("--config", help="the deployment's config.json, for its `host` sizes (host_settings.py)")
    p.add_argument("--stop", default="check", help="end after this stage (%(default)s: all of them)")
    p.add_argument("--host-policy", help="a first build's host-policy.json, installed with the builder assets")
    p.add_argument("--builder-write-bps", type=int, help="cap the builder VM's disk writes at this many bytes/s (image_refresh.py "
                   "passes REFRESH_STORE_WBPS when the builder root is on fcd's store)")
    p.add_argument("--scratch-gib", default="", help="bake a RAM scratch drive of this many GiB into these classes' snapshots, "
                   "e.g. small=6,medium=12,large=24 (fcd FCD_SCRATCH); a class not named has none")
    p.add_argument("--rust-target-base", help="an absolute path to a Rust target-cache archive to bake in (a profile that "
                   "declares rust_target_base only); needs --rust-target-base-sha256")
    p.add_argument("--rust-target-base-sha256", help="the archive's sha256: a file that does not match stops the build")
    p.add_argument("--dry-run", action="store_true", help="print the plan and touch nothing")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    if not args.dry_run:
        os.umask(0o077)
    try:
        result = build(args)
    except RuntimeError as error:  # ProfileError included: a named code, then what it is about
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    passed = result.get("passed", result.get("check", {}).get("passed", True)) if isinstance(result, dict) else True
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
