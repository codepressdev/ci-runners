#!/usr/bin/env python3
"""A first guest image and everything fcd needs, on a clean KVM machine: no earlier build, no public address needed.

    sudo python3 -B linux/bootstrap.py --config linux/bootstrap.config.json --host-setup --work /var/tmp/ci-bootstrap
    sudo CI_RUNNERS_CONFIG=linux/bootstrap.config.json bash linux/fcd/install-fcd.sh

In order, and each step only once the one before it passed:

1. Checks the machine: root, /dev/kvm (refused with the fix when it is missing), cgroup v2, the commands the build
   runs, and the host pieces fcd needs (the CI user and group, the slice, IPv4 forwarding). A missing host piece is
   refused, naming it, unless --host-setup asks this command to make it. It works out host-policy.json from the
   host's own addresses (host_settings.host_policy): with `host.require_global_host_cidr` and no global address on
   any interface it stops here.
2. Downloads every input into <work>/downloads and checks it: Firecracker and the Actions runner against the sha256 in
   bootstrap.pins.json, then the dated Ubuntu 24.04 cloud image, its kernel and initrd against Ubuntu's signed checksum
   lists (build_image.fetch_verified). A wrong checksum or a bad signature stops it there, naming the file: nothing
   is installed on the host before every download passed.
3. Installs: with --host-setup, the CI group and user (in the kvm group), the slice and IPv4 forwarding; then the root
   helper (firecracker_host.py with firecracker.py, ci_names.py and the config's names.json beside it, all owned by
   root, which the helper requires) and the builder's state directory.
4. Builds the first image from the profile (minimal by default) with build_image.py: prepare, install (with the
   host-policy.json of step 1, as no earlier assets hold one), build. The disk is `host.rootfs_size_gib`, else the
   profile's. The snapshot and check stages are left to build_image.py on a larger machine.
5. Puts the image, kernel, initrd, Firecracker and host-policy.json where install-fcd.sh reads them
   (<firecracker_state>-pool/assets), copied as `host.image_copy` says.

--dry-run prints what it would check, download, install and write, and changes nothing (it does not need root).
The output is one JSON object; an error is {"error": "<code> <what it is about>"} on stderr and exit status 2.
"""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

import build_image
import ci_names
import firecracker_image as image
import host_settings

HERE = Path(__file__).resolve().parent
PINS = HERE / "bootstrap.pins.json"
MINIMAL = HERE / "profiles" / "minimal"
RUNNER_URL = "https://github.com/actions/runner/releases/download/v{v}/actions-runner-linux-x64-{v}.tar.gz"
# The commands the build and fcd's install run (firecracker_image.py, firecracker_host.py, install-fcd.sh), and the
# Ubuntu packages that hold them.
TOOLS = {"qemu-img": "qemu-utils", "gpgv": "gpgv", "e2fsck": "e2fsprogs", "resize2fs": "e2fsprogs",
         "lsinitramfs": "initramfs-tools-core", "losetup": "mount", "findmnt": "util-linux", "ip": "iproute2",
         "iptables": "iptables", "ip6tables": "iptables", "systemd-run": "systemd", "mkfs.xfs": "xfsprogs",
         "xfs_info": "xfsprogs", "xfs_bmap": "xfsprogs"}
KVM_FIX = ("/dev/kvm is missing: this machine cannot run Firecracker VMs. Fix: turn on hardware virtualization "
           "(VT-x or AMD-V) in the firmware, or use a cloud VM type with nested virtualization, then load the module "
           "(modprobe kvm_intel, or kvm_amd) and check that /dev/kvm exists")
HELPER_FILES = (("firecracker_host.py", 0o755), ("firecracker.py", 0o644), ("ci_names.py", 0o644))


class BootstrapError(RuntimeError):
    """A refusal: a fixed code, then what it is about and how to fix it."""


def say(text):
    """A progress line on stderr; the result stays the one JSON object on stdout."""
    print("bootstrap: " + text, file=sys.stderr, flush=True)


def require(ok, code, detail=""):
    if not ok:
        raise BootstrapError(code + (" " + detail if detail else ""))


class System:
    """What bootstrap reads from and does to the machine. Tests give a fake."""

    def euid(self):
        return os.geteuid()

    def kvm(self):
        return Path("/dev/kvm").is_char_device()

    def cgroup_v2(self):
        return Path("/sys/fs/cgroup/cgroup.controllers").is_file()

    def which(self, tool):
        return shutil.which(tool, path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")

    def user_exists(self, name):
        return subprocess.run(["getent", "passwd", name], capture_output=True).returncode == 0

    def group_exists(self, name):
        return subprocess.run(["getent", "group", name], capture_output=True).returncode == 0

    def slice_exists(self, name):
        return Path("/sys/fs/cgroup", name).is_dir()

    def ip_forward(self):
        return Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "1"

    def memory_gib(self):
        """MemTotal in GiB."""
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / (1024 * 1024)
        return 0.0

    def addresses(self):
        return host_settings.host_addresses(subprocess.run(["ip", "-j", "-4", "addr", "show"], check=True,
                                                           capture_output=True, text=True).stdout)

    def run(self, argv):
        subprocess.run([str(part) for part in argv], check=True)

    def write(self, path, text, mode=0o644):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        partial.write_text(text)
        os.chmod(partial, mode)
        os.replace(partial, path)

    def install(self, source, destination, mode):
        destination = Path(destination)
        partial = destination.with_name(destination.name + ".partial")
        shutil.copyfile(source, partial)
        os.chmod(partial, mode)
        os.replace(partial, destination)

    def directory(self, path, mode, group=None):
        """A root-owned directory at exactly `mode` (whatever the umask), its group `group` when named. A parent it
        makes (such as /usr/local/libexec) is 0755, as a package would make it, never this process's 0077."""
        for parent in reversed(Path(path).parents):
            if not parent.exists():
                parent.mkdir()
                os.chmod(parent, 0o755)
        Path(path).mkdir(mode=mode, exist_ok=True)
        if group is not None:
            shutil.chown(path, "root", group)
        os.chmod(path, mode)

    def copy(self, source, destination, mode, sparse):
        """A copy as install-fcd.sh makes it: `--reflink=auto --sparse=always`, or every byte written."""
        flags = ["--reflink=auto", "--sparse=always"] if sparse else ["--sparse=never"]
        self.run(["cp", *flags, "--", source, destination])
        os.chmod(destination, mode)


def load_pins(path=PINS):
    pins = json.loads(Path(path).read_text())
    require(pins.get("schema") == 1, "pins_schema", str(path))
    return pins


def sha256(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def layout(names, work):
    """Every path bootstrap writes outside <work>."""
    state = names.firecracker_state
    return {"libexec": Path(names.firecracker_libexec), "helper": Path(names.firecracker_libexec) / "firecracker_host.py",
            "build_root": Path(names.firecracker_build), "pool_assets": Path(state + "-pool") / "assets",
            "slice_unit": Path("/etc/systemd/system") / names.slice,
            "sysctl": Path("/etc/sysctl.d") / ("90-" + names.prefix + "-ip-forward.conf"),
            "work": Path(work)}


def preflight(system, names, settings, host_setup, dry_run=False):
    """Refusals that need no download, in the order an operator fixes them. Returns (the host pieces --host-setup
    makes, host-policy.json). A dry run reports the refusals instead of stopping at the first."""
    problems = []

    def check(ok, code, detail=""):
        if not ok:
            if not dry_run:
                require(False, code, detail)
            problems.append(code + (" " + detail if detail else ""))

    check(system.euid() == 0, "root_required", "run it with sudo")
    check(system.kvm(), "kvm_missing", KVM_FIX)
    check(system.cgroup_v2(), "cgroup_v2_required", "boot with the unified cgroup hierarchy (systemd.unified_cgroup_hierarchy=1)")
    missing = sorted(tool for tool in TOOLS if not system.which(tool))
    check(not missing, "commands_missing", ",".join(missing) + "; fix: apt-get install " +
          " ".join(sorted({TOOLS[tool] for tool in missing})))
    try:
        host_settings.memory_fits(settings, system.memory_gib())
    except host_settings.HostSettingsError as error:
        check(False, error.code, error.detail)
    setup = []
    if not system.group_exists(names.group):
        setup.append("group " + names.group)
    if not system.user_exists(names.user):
        setup.append("user " + names.user)
    if not system.slice_exists(names.slice):
        setup.append("slice " + names.slice)
    if not system.ip_forward():
        setup.append("ipv4_forwarding")
    check(host_setup or not setup, "host_setup_needed", ",".join(setup) + "; fix: run again with --host-setup "
          "(it makes them), or make them yourself")
    try:
        policy = host_settings.host_policy(settings, system.addresses())
    except host_settings.HostSettingsError as error:
        check(False, error.code, error.detail)
        policy = None
    return setup, policy, problems


def fetch_pinned(url, destination, digest, code, fetch):
    fetch(url, destination)
    require(sha256(destination) == digest, code, destination.name + " does not match its pinned sha256")
    return destination


def extract_firecracker(archive, member, destination):
    """The one Firecracker binary out of the release archive, as a regular file (no link, no path outside)."""
    with tarfile.open(archive) as tar:
        info = tar.getmember(member)
        require(info.isreg(), "firecracker_archive_member_invalid", member)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tar.extractfile(info) as source, open(destination, "wb") as target:
            shutil.copyfileobj(source, target)
    os.chmod(destination, 0o755)
    return destination


def build_args(args, pins, work, firecracker, helper, host_policy):
    return argparse.Namespace(
        profile=str(args.profile), release_date=pins["ubuntu"]["release_date"], work=str(work),
        keyring=args.keyring or pins["ubuntu"]["keyring"], firecracker=str(firecracker) if firecracker else None,
        firecracker_sha256=sha256(firecracker) if firecracker and Path(firecracker).is_file() else "0" * 64,
        runner_version=pins["runner"]["version"], runner_sha256=pins["runner"]["sha256"],
        pnpm_version=None, pnpm_sha256=None, helper=str(helper), classes="small", boots=1,
        build_seconds=args.build_seconds, dry_run=False, config=str(args.config), stop="build",
        host_policy=str(host_policy) if host_policy else None)


def slice_unit_text(names):
    """The slice unit every CI VM runs in (install.sh writes the same file)."""
    return f"[Unit]\nDescription={names.title} CI VMs\n\n[Slice]\n"


IP_FORWARD_SYSCTL = "net.ipv4.ip_forward = 1\n"


def setup_host(system, names, setup, paths):
    """Make what --host-setup was asked for, and only what is missing."""
    if "group " + names.group in setup:
        system.run(["groupadd", "--system", names.group])
    if "user " + names.user in setup:
        system.run(["useradd", "--system", "--gid", names.group, "--no-create-home", "--home-dir", "/nonexistent",
                    "--shell", "/usr/sbin/nologin", names.user])
    system.run(["usermod", "--append", "--groups", "kvm", names.user])
    if "slice " + names.slice in setup:
        system.write(paths["slice_unit"], slice_unit_text(names))
        system.run(["systemctl", "daemon-reload"])
        system.run(["systemctl", "start", names.slice])
    if "ipv4_forwarding" in setup:
        system.write(paths["sysctl"], IP_FORWARD_SYSCTL)
        system.run(["sysctl", "-w", "net.ipv4.ip_forward=1"])


def install_helper(system, names, paths):
    """The root helper with the names it refuses to run without beside it, every file and directory root's."""
    system.directory(paths["libexec"], 0o755)
    for name, mode in HELPER_FILES:
        system.install(HERE / name, paths["libexec"] / name, mode)
    system.write(paths["libexec"] / "names.json", json.dumps(names.dump(), indent=2) + "\n")
    system.directory(paths["build_root"], 0o755)
    # The builder VM's Firecracker runs as the CI user and reads its config in runs/<id> (root:<group> 0750, which
    # the helper makes), so runs itself must let the CI group through, and nobody else.
    system.directory(paths["build_root"] / "runs", 0o710, group=names.group)


def stage_pool_assets(system, paths, native, cfg, policy_file, sparse):
    """install-fcd.sh's FCD_ASSETS: the image, its boot files, the VMM and the host policy."""
    assets = paths["pool_assets"]
    system.directory(assets.parent, 0o755)
    system.directory(assets, 0o755)
    for name, source, mode in (("rootfs.ext4", native / "rootfs.ext4", 0o444), ("manifest.json", native / "manifest.json", 0o444),
                               ("vmlinux", cfg["kernel"]["file"], 0o444), ("initrd", cfg["initrd"]["file"], 0o444),
                               ("firecracker", cfg["firecracker"]["file"], 0o755), ("host-policy.json", policy_file, 0o444)):
        system.copy(source, assets / name, mode, sparse and name == "rootfs.ext4")
    return assets


def bootstrap(args, system=None, fetch=build_image.fetch, run=image.command, run_all=image.run_all):
    system = system or System()
    raw = json.loads(Path(args.config).read_text())
    names = ci_names.from_config(raw)
    profile = image.profiles.load(args.profile)
    try:
        settings = host_settings.settings(raw, profile)
    except host_settings.HostSettingsError as error:
        raise BootstrapError("host_settings_refused " + str(error)) from None
    pins = load_pins(args.pins)
    work = Path(args.work)
    require(work.is_absolute(), "absolute_work_directory_required")
    paths = layout(names, work)
    first = not paths["build_root"].joinpath("assets").exists()
    setup, policy, problems = preflight(system, names, settings, args.host_setup, args.dry_run)
    firecracker = work / "bin" / "firecracker"
    policy_file = work / "host-policy.json"
    steps = build_image.plan(build_args(args, pins, work, firecracker, paths["helper"], policy_file if first else None))
    if args.dry_run:
        return {"dry_run": True, "problems": problems, "host_setup": setup, "host_policy": policy,
                "settings": {**settings, "class_shapes": host_settings.fcd_class_shapes(settings)},
                "downloads": [{"file": str(work / "downloads" / Path(pins["firecracker"]["url"]).name),
                               "url": pins["firecracker"]["url"]},
                              {"file": str(work / "downloads" / ("actions-runner-" + pins["runner"]["version"] + ".tar.gz")),
                               "url": RUNNER_URL.format(v=pins["runner"]["version"])}] + steps["downloads"],
                "installs": {name: str(path) for name, path in paths.items() if name != "work"},
                "first_build": first, "build": steps}
    require(not (work / "build").exists(), "new_build_directory_required", str(work / "build"))

    # 2. Every download, checked, before anything is installed.
    say("downloading and checking Firecracker, the Actions runner and Ubuntu " + pins["ubuntu"]["release_date"])
    downloads = work / "downloads"
    archive = fetch_pinned(pins["firecracker"]["url"], downloads / Path(pins["firecracker"]["url"]).name,
                           pins["firecracker"]["sha256"], "firecracker_checksum_mismatch", fetch)
    fetch_pinned(RUNNER_URL.format(v=pins["runner"]["version"]),
                 downloads / ("actions-runner-" + pins["runner"]["version"] + ".tar.gz"),
                 pins["runner"]["sha256"], "runner_checksum_mismatch", fetch)
    extract_firecracker(archive, pins["firecracker"]["member"], firecracker)
    bargs = build_args(args, pins, work, firecracker, paths["helper"], policy_file if first else None)
    keyring = Path(bargs.keyring)
    require(keyring.is_file(), "keyring_missing", str(keyring) + "; fix: apt-get install ubuntu-cloudimage-keyring "
            "(or ubuntu-keyring), or pass --keyring")
    fetched = build_image.fetch_verified(bargs, build_image.plan(bargs), fetch, run)
    say("every download passed its checksum and signature checks")

    # 3. The host, now that every input passed.
    say("setting up the host: " + (", ".join(setup) if args.host_setup and setup else "nothing to make") +
        "; installing the root helper in " + str(paths["libexec"]))
    if args.host_setup:
        setup_host(system, names, setup, paths)
    install_helper(system, names, paths)
    system.write(policy_file, json.dumps(policy, indent=2) + "\n", 0o444)

    # 4. The image. The builder's own state paths are this config's names, not the package defaults.
    image.BUILD_ROOT = paths["build_root"]
    image.HELPER = str(paths["helper"])
    say("building the first image from profile " + profile["name"] + " (prepare, install, build)")
    # The builder prints its guest's stage markers on stdout; they are progress here, so they go to stderr.
    with contextlib.redirect_stdout(sys.stderr):
        result = build_image.build(bargs, fetch=fetch, run=run, run_all=run_all, fetched=fetched)

    # 5. What install-fcd.sh reads.
    say("staging fcd's assets in " + str(paths["pool_assets"]))
    cfg = json.loads((work / "config.json").read_text())
    native = work / "build" / "native"
    assets = stage_pool_assets(system, paths, native, cfg, policy_file, settings["image_copy"] == "sparse")
    return {"built": result, "host_setup": setup, "host_policy": policy, "pool_assets": str(assets),
            "next": f"sudo CI_RUNNERS_CONFIG={Path(args.config).resolve()} bash {HERE / 'fcd' / 'install-fcd.sh'}"}


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", required=True, help="the deployment's config.json (names, and the `host` sizes)")
    p.add_argument("--profile", default=str(MINIMAL), help="the toolchain profile (default %(default)s)")
    p.add_argument("--work", required=True, help="an absolute, new directory for the downloads and the build")
    p.add_argument("--pins", default=str(PINS), help="the pinned downloads (default %(default)s)")
    p.add_argument("--keyring", help="the keyring holding Ubuntu's cloud image signing key (default: the pins')")
    p.add_argument("--host-setup", action="store_true",
                   help="make the CI user and group, the slice and IPv4 forwarding when they are missing")
    p.add_argument("--build-seconds", type=int, default=5400)
    p.add_argument("--dry-run", action="store_true", help="print the plan and change nothing")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    if not args.dry_run:
        os.umask(0o077)
    try:
        result = bootstrap(args)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error) or type(error).__name__}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, default=str))
    built = result.get("built", {})
    return 0 if not isinstance(built, dict) or built.get("passed", True) else 1


if __name__ == "__main__":
    sys.exit(main())
