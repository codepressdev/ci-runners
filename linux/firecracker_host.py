#!/usr/bin/python3 -I
"""Root-installed finite pilot helper. Never invoke from an untrusted checkout."""

import argparse
import errno
import fcntl
import grp
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time

COMMANDS = {name: "/usr/sbin/" + name for name in ("ip", "iptables", "ip6tables")}
COMMANDS.update(
    {name: "/usr/bin/" + name for name in ("cp", "systemctl", "systemd-run")}
)


def trusted(path, directory=False):
    """Root owns the complete chain; no writable ancestor or symlink."""
    path = Path(path)
    for item in [*reversed(path.parents), path]:
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("untrusted_root_path")
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise RuntimeError("wrong_root_path_type")
    return path


def reflink_only():
    return ROOT.is_relative_to(STORE)


def clone_file(src_fd, dst_fd):
    """FICLONE: reflink the whole source into the empty destination. The tests replace it."""
    fcntl.ioctl(dst_fd, FICLONE, src_fd)


def clone(source, destination, reason):
    """Reflink `source` into a new `destination`. No byte-copy fallback: a refusal raises RuntimeError("<reason>_<errno name>",
    lowercase, the helper's code form) and leaves no destination."""

    def refused(error):
        # Linux gives EOPNOTSUPP and ENOTSUP one number, which errno.errorcode calls ENOTSUP: name it eopnotsupp everywhere
        name = "EOPNOTSUPP" if error.errno == errno.EOPNOTSUPP else errno.errorcode.get(error.errno, "EUNKNOWN")
        return RuntimeError(reason + "_" + name.lower())

    try:
        src = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise refused(error) from None
    try:
        try:
            dst = os.open(
                destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except OSError as error:
            raise refused(error) from None
        try:
            clone_file(src, dst)
        except OSError as error:
            os.close(dst)
            os.unlink(destination)
            raise refused(error) from None
        os.close(dst)
    finally:
        os.close(src)


def _ci_names():
    """ci_names from beside this file (installed with it, and in the source tree). Run as root, the helper loads it
    only when root owns it, its names.json and every directory above them, as load_core requires of firecracker.py."""
    path = Path(__file__).with_name("ci_names.py")
    if __name__ == "__main__" and os.geteuid() == 0:
        trusted(Path(__file__))
        trusted(path)
        if path.with_name("names.json").exists():
            trusted(path.with_name("names.json"))
    spec = importlib.util.spec_from_file_location("ci_names", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The host names: names.json beside this file (its installer writes it), else the defaults.
NAMES = _ci_names().installed(Path(__file__).resolve().parent)
ROOT = Path(NAMES.firecracker_state + "-pilot")
BUILD_ROOT = Path(NAMES.firecracker_build)
# fcd's XFS store (fcd.Config.root). A root inside it clones the run disk and the sealed export by reflink only
# (firecracker_image.py: the image is never byte-copied there); a root elsewhere copies as it always did.
STORE = Path("/var/lib/fcd")
FICLONE = 0x40049409
# Each VM's tap alias and systemd unit Description, which identity and cleanup read back before touching either.
TAP_ALIAS = NAMES.firecracker_tag + ":"
DESCRIPTION = NAMES.title + " Firecracker pilot "


def load_core():
    trusted(Path(__file__))
    path = trusted(Path(__file__).with_name("firecracker.py"))
    spec = importlib.util.spec_from_file_location("fc_pilot_core", path)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    return core


def command(args, *, optional=False, timeout=60):
    result = subprocess.run(
        [COMMANDS[args[0]], *args[1:]],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )
    if result.returncode and not optional:
        raise RuntimeError("host_command_failed_" + args[0])
    return result


def memory():
    return {
        key: int(value.split()[0]) / (1024**2)
        for key, value in (
            line.split(":", 1)
            for line in Path("/proc/meminfo").read_text().splitlines()
        )
    }


def start_ticks(pid):
    raw = Path(f"/proc/{pid}/stat").read_text()
    return raw[raw.rfind(")") + 2 :].split()[19]


PF_EXITING = 0x4
# Readback codes Host.identity raises while systemd has not yet settled a VMM
# exit it will settle: the unit is gone but its cgroup or pid is still being
# torn down, or the unit is deactivating with MainPID already 0.
EXIT_SETTLING_CODES = frozenset(
    ("vmm_exit_unproved", "original_pid_not_absent", "original_cgroup_not_absent")
)


def process_exiting(process, proc=Path("/proc")):
    """True when the recorded VMM is gone or is that same process tearing down.

    From exit_mm() until systemd reaps it, an exiting process keeps its pid and
    systemd keeps reporting it as MainPID, but /proc/<pid>/cmdline reads empty
    (or ESRCH) for as long as the kernel takes to free its memory, about 0.4 s
    per resident GiB on this host. PF_EXITING or a zombie state with the
    recorded start time proves it is the original process exiting, not a new one.
    """
    if not process or not process.get("pid"):
        return False
    try:
        raw = (proc / str(process["pid"]) / "stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    fields = raw[raw.rfind(")") + 2 :].split()
    return fields[19] == process.get("start_ticks") and (
        fields[0] in ("Z", "X", "x") or bool(int(fields[6]) & PF_EXITING)
    )


def unit_properties(state, vm, run, kvm_group):
    """The VM unit's systemd properties: its user, limits, sandbox and console, and a builder's store write cap."""
    return [
        "User=" + NAMES.user,
        "Group=" + NAMES.group,
        "SupplementaryGroups=" + kvm_group,
        "CPUQuota=" + str(state.get("vcpu", 2) * 100) + "%",
        "CPUWeight=100",
        "CPUAccounting=yes",
        "MemoryMax="
        + str(state.get("memory_limit_gib", state["reservation"]["memory_gib"]))
        + "G",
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
        "TimeoutStopSec=45",
        "RemainAfterExit=yes",
        "ReadWritePaths=" + str(vm),
        # A builder on the store: the image scope's write cap (image_refresh.py REFRESH_STORE_WBPS). This unit is
        # outside that scope, so the guest's disk writes would otherwise be unpaced.
        *(
            ["IOWriteBandwidthMax=%s %d" % (ROOT, state["write_bps"])]
            if state.get("write_bps")
            else []
        ),
        "StandardOutput=append:" + str(run / "console.log"),
        "StandardError=append:" + str(run / "console.log"),
    ]


def make_run_directory(run, gid):
    run.mkdir(mode=0o750)
    os.chown(run, 0, gid)
    # mkdir's mode is filtered by the caller's umask. The VMM must traverse
    # this root-owned directory through the CI user's group under a 0077 umask.
    os.chmod(run, 0o750)


class Host:
    def __init__(self, core):
        self.core = core
        # The guest disk's size in GiB: host-policy.json's rootfs_size_gib, which preflight reads (80 until then).
        self.rootfs_gib = 80
        # Each VM's memory in GiB: host-policy.json's builder_memory_gib (8 until preflight reads it).
        self.vm_memory_gib = 8

    def show_unit(self, state):
        result = command(
            [
                "systemctl",
                "show",
                state["unit"],
                "--property=LoadState,ActiveState,SubState,MainPID,ControlGroup,InvocationID,Description,User,Transient",
            ],
            optional=True,
        )
        props = dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )
        self.core.require(
            props.get("LoadState") in ("loaded", "not-found"), "unit_readback_uncertain"
        )
        return props

    def identity(self, state, allow_exited=False, readonly=False):
        c = self.core
        props = self.show_unit(state)
        if props.get("LoadState") == "not-found":
            if not state.get("vmm_requested") and state.get("process") is None:
                # Durable create intent precedes materialization and the unit
                # request. Inventory and failed-create cleanup must be able to
                # observe that interval without inventing a stopped process.
                c.require(
                    allow_exited
                    and state.get("phase") in ("reserved", "networking", "cleaning")
                    and not state.get("launch_request_id")
                    and not state.get("runner_id"),
                    "unstarted_unit_identity_unproved",
                )
                c.require(
                    not Path("/sys/fs/cgroup" + state["cgroup"]).exists()
                    and not any(
                        path.exists() or path.is_symlink()
                        for path in (Path(state["api"]), Path(state["vsock"]))
                    ),
                    "unstarted_unit_endpoint_present",
                )
                return {**props, "MainPID": "0"}
            intent = state.get("stop_intent")
            c.require(
                allow_exited
                and intent
                and intent.get("process") == state.get("process")
                and intent.get("cgroup") == state["cgroup"]
                and state.get("process"),
                "unit_absence_unproved",
            )
            pid = state["process"]["pid"]
            c.require(
                not pid or not Path(f"/proc/{pid}").exists(), "original_pid_not_absent"
            )
            c.require(
                not Path("/sys/fs/cgroup" + state["cgroup"]).exists(),
                "original_cgroup_not_absent",
            )
            return {**props, "MainPID": "0"}
        c.require(
            props.get("Description") == DESCRIPTION + state["id"]
            and props.get("User") == NAMES.user
            and props.get("Transient") == "yes",
            "unit_owner_changed",
        )
        invocation = props.get("InvocationID", "")
        c.hex_id(invocation)
        pid = int(props.get("MainPID", "0"))
        previous = state.get("process")
        if previous:
            c.require(previous["invocation"] == invocation, "unit_generation_changed")
        if pid:
            c.require(props.get("ControlGroup") == state["cgroup"], "cgroup_changed")
            proc = Path(f"/proc/{pid}")
            args = (proc / "cmdline").read_bytes().split(b"\0")
            c.require(
                args[:2] == [str(ROOT / "assets/firecracker").encode(), b"--id"]
                and args[2:3] == [state["id"].encode()]
                and proc.stat().st_uid == state["uid"],
                "vmm_identity_changed",
            )
            actual = {
                "pid": pid,
                "start_ticks": start_ticks(pid),
                "invocation": invocation,
            }
            c.require(not previous or previous == actual, "vmm_generation_changed")
        else:
            c.require(
                allow_exited
                and props.get("ActiveState") in ("inactive", "failed", "active")
                and props.get("SubState") in ("dead", "failed", "exited"),
                "vmm_exit_unproved",
            )
            if previous and previous["pid"]:
                c.require(
                    not Path(f"/proc/{previous['pid']}").exists(),
                    "original_pid_not_absent",
                )
            actual = previous or {
                "pid": 0,
                "start_ticks": None,
                "invocation": invocation,
            }
        if not previous:
            # Read-only recovery after a lost systemd-run response; never replay start.
            c.require(not readonly, "process_identity_unrecorded")
            state["process"] = actual
            self.persist(state)
        for path in (Path(state["api"]), Path(state["vsock"])):
            if path.exists() or path.is_symlink():
                info = path.lstat()
                c.require(
                    stat.S_ISSOCK(info.st_mode) and info.st_uid == state["uid"],
                    "socket_owner_changed",
                )
                identity = [info.st_dev, info.st_ino]
                recorded = state.get("socket_identities", {}).get(str(path))
                c.require(
                    recorded is None or recorded == identity,
                    "socket_generation_changed",
                )
                if recorded is None and not readonly:
                    state.setdefault("socket_identities", {})[str(path)] = identity
                    self.persist(state)
        return props

    def persist(self, state):
        self.core.save(Path(state["run"]) / "state.json", state)

    def verify(self, state):
        self.identity(state)

    def stop(self, state):
        if not state.get("vmm_requested"):
            self.core.require(
                self.show_unit(state).get("LoadState") == "not-found", "unexpected_unit"
            )
            return
        props = self.identity(state, allow_exited=True)
        if props.get("LoadState") != "not-found":
            state["stop_intent"] = {
                "process": dict(state["process"]),
                "cgroup": state["cgroup"],
            }
            self.persist(state)
            command(["systemctl", "stop", state["unit"]])
        self.identity(state, allow_exited=True)
        self.core.require(
            int(self.show_unit(state).get("MainPID", "0")) == 0, "vmm_still_present"
        )

    def preflight(self, state=None):
        c = self.core
        for executable in COMMANDS.values():
            trusted(Path(executable).resolve(strict=True))
        c.require(
            Path("/sys/fs/cgroup/cgroup.controllers").is_file(), "cgroup_v2_required"
        )
        c.require(
            Path("/dev/kvm").is_char_device() and Path("/dev/net/tun").is_char_device(),
            "kvm_tun_required",
        )
        c.require(
            Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "1",
            "ipv4_forwarding_must_already_be_enabled",
        )
        policy = json.loads(trusted(ROOT / "assets/host-policy.json").read_text())
        # host-policy.json's options (host_settings.py): a policy without them keeps the large server's rules.
        require_global, large_host_checks, rootfs_gib, vm_memory_gib = c.policy_options(policy)
        self.rootfs_gib, self.vm_memory_gib = rootfs_gib, vm_memory_gib
        mem, disk = memory(), shutil.disk_usage(ROOT)
        if state is None:
            budget = c.capacity(
                len(os.sched_getaffinity(0)),
                mem["MemTotal"],
                mem["MemAvailable"],
                disk.total / c.GIB,
                disk.free / c.GIB,
                large_host_checks=large_host_checks,
                disk_gib=rootfs_gib,
                vm_memory_gib=vm_memory_gib,
            )
        else:
            budget = state["reservation"]
            c.require(len(os.sched_getaffinity(0)) >= budget["cpu"], "cpu_headroom")
            if large_host_checks:
                c.require(
                    mem["MemAvailable"] >= budget["memory_gib"] + 48,
                    "available_memory_headroom",
                )
                c.require(
                    disk.free / c.GIB >= budget["disk_gib"] + 200, "free_disk_headroom"
                )
            else:
                c.require(disk.free / c.GIB >= budget["disk_gib"], "free_disk_headroom")
        addresses = json.loads(command(["ip", "-j", "-4", "addr", "show"]).stdout)
        denied = policy["denied_cidrs"]
        c.require(
            c.host_address_listed(denied, require_global),
            "host_public_address_policy_required" if require_global else "host_address_policy_required",
        )
        denied = [str(ipaddress.ip_network(value, strict=True)) for value in denied]
        subnet = ipaddress.ip_network(
            (state["guest_ip"] + "/30") if state else "172.31.254.0/30", strict=False
        )
        for interface in addresses:
            for entry in interface.get("addr_info", []):
                network = ipaddress.ip_network(
                    f"{entry['local']}/{entry['prefixlen']}", strict=False
                )
                c.require(not subnet.overlaps(network), "pilot_subnet_overlap")
                denied.append(str(network))
        routes = json.loads(command(["ip", "-j", "-4", "route", "show"]).stdout)
        for route in routes:
            if route.get("dst") not in (None, "default"):
                network = ipaddress.ip_network(route["dst"], strict=False)
                c.require(not subnet.overlaps(network), "pilot_route_overlap")
                denied.append(str(network))
        egress = json.loads(
            command(["ip", "-j", "-4", "route", "get", "1.1.1.1"]).stdout
        )[0]["dev"]
        c.require(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,15}", egress), "egress_interface")
        # These no-op checks also fail early on unavailable firewall backends.
        command(["iptables", "-w", "-S"])
        command(["ip6tables", "-w", "-S"])
        return budget, denied, egress

    def create(self, state, image):
        c, run = self.core, Path(state["run"])
        # Observe all named host endpoints before the first resource mutation.
        chain = command(["iptables", "-w", "-S", state["chain"]], optional=True)
        c.require(chain.returncode == 1, "chain_not_proved_absent")
        c.require(self.tap(state) is None, "tap_already_exists")
        c.require(
            self.show_unit(state).get("LoadState") == "not-found", "unit_already_exists"
        )
        state["chain_absent_observed"] = True
        self.persist(state)
        vm = run / "vm"
        vm.mkdir(mode=0o700)
        if reflink_only():
            clone(ROOT / "assets/rootfs.ext4", state["disk"], "run_disk_reflink_refused")
        else:
            command(
                [
                    "cp",
                    "--reflink=auto",
                    "--sparse=always",
                    "--no-clobber",
                    str(ROOT / "assets/rootfs.ext4"),
                    state["disk"],
                ],
                timeout=600,
            )
        disk = Path(state["disk"])
        c.require(
            disk.stat().st_size == self.rootfs_gib * c.GIB and not disk.is_symlink(),
            "private_disk_shape",
        )
        state["disk_identity"] = [disk.stat().st_dev, disk.stat().st_ino]
        c.save(
            vm / "config.json",
            c.configuration(
                state,
                ROOT / "assets/vmlinux",
                ROOT / "assets/initrd" if "initrd" in image else None,
            ),
        )
        # Modes first, while the folder is still root's alone: once it is handed over, its owner could put a
        # link where either name was, and a chmod by path would follow it to a root file.
        os.chmod(disk, 0o600)
        os.chmod(vm / "config.json", 0o444)
        # The disk before its folder, while no one else can rename in that folder; neither through a link.
        for path in (disk, vm):
            os.chown(path, state["uid"], state["gid"], follow_symlinks=False)
        state["phase"] = "networking"
        self.persist(state)
        command(
            [
                "ip",
                "tuntap",
                "add",
                "dev",
                state["tap"],
                "mode",
                "tap",
                "user",
                str(state["uid"]),
            ]
        )
        command(
            [
                "ip",
                "link",
                "set",
                "dev",
                state["tap"],
                "alias",
                state.get("tap_alias", TAP_ALIAS + state["id"]),
            ]
        )
        state["tap_ifindex"] = self.tap(state)["ifindex"]
        self.persist(state)
        command(["ip", "addr", "add", state["gateway"] + "/30", "dev", state["tap"]])
        command(["iptables", "-w", "-N", state["chain"]])
        c.require(
            command(["iptables", "-w", "-S", state["chain"]]).stdout.strip()
            == "-N " + state["chain"],
            "new_chain_readback_uncertain",
        )
        state["chain_owned"] = True
        self.persist(state)
        # Install deny/allow chain before attaching it; keep the TAP down until all fences exist.
        for binary, table, chain, rule in state["network_rules"]:
            action = "-A" if chain == state["chain"] or table == "nat" else "-I"
            command(
                [
                    binary,
                    "-w",
                    "-t",
                    table,
                    action,
                    chain,
                    *(["1"] if action == "-I" else []),
                    *rule,
                ]
            )
        command(["ip", "link", "set", "dev", state["tap"], "up"])
        state.update(phase="vmm_starting", vmm_requested=True)
        self.persist(state)
        c.require(
            self.show_unit(state).get("LoadState") == "not-found", "unit_already_exists"
        )
        kvm_group = grp.getgrgid(Path("/dev/kvm").stat().st_gid).gr_name
        c.require(kvm_group == "kvm", "unexpected_kvm_device_group")
        properties = unit_properties(state, vm, run, kvm_group)
        command(
            [
                "systemd-run",
                "--unit=" + state["unit"],
                # Pool VMs share one slice so the kernel enforces the
                # aggregate memory cap (the slice's MemoryMax).
                *(["--slice=" + state["slice"]] if state.get("slice") else []),
                "--service-type=exec",
                "--description=" + DESCRIPTION + state["id"],
                *["--property=" + item for item in properties],
                str(ROOT / "assets/firecracker"),
                "--id",
                state["id"],
                "--api-sock",
                state["api"],
                "--config-file",
                str(vm / "config.json"),
            ]
        )
        self.verify(state)
        state["phase"] = "booting"
        self.persist(state)

    def tap(self, state):
        result = command(
            ["ip", "-j", "link", "show", "dev", state["tap"]], optional=True
        )
        if result.returncode:
            self.core.require(result.returncode == 1, "tap_absence_uncertain")
            return None
        info = json.loads(result.stdout)[0]
        self.core.require(
            info.get("ifalias")
            == state.get("tap_alias", TAP_ALIAS + state["id"]),
            "tap_owner_changed",
        )
        self.core.require(
            not state.get("tap_ifindex") or info["ifindex"] == state["tap_ifindex"],
            "tap_generation_changed",
        )
        return info

    def cleanup(self, state):
        c = self.core
        # Original VMM is gone before changing any endpoint or deleting its disk.
        if state.get("vmm_requested"):
            c.require(
                int(self.identity(state, allow_exited=True).get("MainPID", "0")) == 0,
                "vmm_not_terminal",
            )
        tap = self.tap(state)
        if tap:
            c.require(bool(state.get("tap_ifindex")), "tap_generation_unrecorded")
        disk = Path(state["disk"])
        disk_present = disk.exists() or disk.is_symlink()
        if disk_present:
            info = disk.lstat()
            c.require(
                stat.S_ISREG(info.st_mode)
                and [info.st_dev, info.st_ino] == state.get("disk_identity"),
                "disk_generation_changed",
            )
        sockets = []
        for path in (Path(state["api"]), Path(state["vsock"])):
            if path.exists() or path.is_symlink():
                info = path.lstat()
                c.require(
                    stat.S_ISSOCK(info.st_mode)
                    and info.st_uid == state["uid"]
                    and state.get("socket_identities", {}).get(str(path))
                    == [info.st_dev, info.st_ino],
                    "socket_generation_changed",
                )
                sockets.append(path)
        if not state.get("chain_owned"):
            c.require(
                command(
                    ["iptables", "-w", "-S", state["chain"]], optional=True
                ).returncode
                == 1,
                "chain_ownership_uncertain",
            )
        for binary, table, chain, rule in reversed(
            state["network_rules"] if state.get("chain_owned") else []
        ):
            check = command(
                [binary, "-w", "-t", table, "-C", chain, *rule], optional=True
            )
            c.require(check.returncode in (0, 1), "firewall_readback_uncertain")
            if check.returncode == 0:
                command([binary, "-w", "-t", table, "-D", chain, *rule])
            c.require(
                command(
                    [binary, "-w", "-t", table, "-C", chain, *rule], optional=True
                ).returncode
                == 1,
                "firewall_rule_retained",
            )
        chain = command(["iptables", "-w", "-S", state["chain"]], optional=True)
        c.require(chain.returncode in (0, 1), "firewall_chain_uncertain")
        if chain.returncode == 0:
            c.require(state.get("chain_owned"), "chain_ownership_uncertain")
            c.require(
                chain.stdout.strip() == "-N " + state["chain"], "firewall_chain_drift"
            )
            command(["iptables", "-w", "-X", state["chain"]])
        if tap:
            command(["ip", "link", "delete", "dev", state["tap"]])
        c.require(self.tap(state) is None, "tap_retained")
        if disk_present:
            disk.unlink()
        for path in sockets:
            path.unlink()
        c.require(not disk.exists() and not disk.is_symlink(), "disk_retained")

    def seal_image(self, state):
        """Root-only builder preservation; never an arbitrary export destination."""
        c = self.core
        c.require(
            ROOT == BUILD_ROOT
            and state.get("purpose") == "image-builder"
            and state.get("jit_prohibited") is True,
            "not_image_builder",
        )
        c.require(
            not any(
                state.get(key)
                for key in ("launch_request_id", "runner_id", "runner_name")
            ),
            "builder_launch_history",
        )
        destination = ROOT / "builds" / state["id"]
        c.require(
            not destination.exists() and not destination.is_symlink(),
            "builder_artifact_exists",
        )
        disk = Path(state["disk"])
        info = disk.lstat()
        c.require(
            stat.S_ISREG(info.st_mode)
            and [info.st_dev, info.st_ino] == state.get("disk_identity"),
            "disk_generation_changed",
        )
        initial = self.identity(state, allow_exited=True)
        stopped_before_seal = int(initial.get("MainPID", "0")) == 0
        if stopped_before_seal:
            state["builder_stopped_before_seal"] = True
        client = c.Client(state["vsock"], state["id"])
        try:
            status = client.request("status", c.uuid.uuid4().hex, timeout=10)
        except RuntimeError:
            # Root-only builder policy prohibited JIT before creation. An
            # unreachable installer is failed diagnostic preservation, not ready.
            state["builder_agent_unreachable"] = True
        else:
            c.require(
                status.get("state") == "not_launched"
                and status.get("launch_request_id") is None,
                "builder_launch_history",
            )
        state["builder_no_launch"] = True
        state["stop_intent"] = {
            "process": dict(state["process"]),
            "cgroup": state["cgroup"],
        }
        state["phase"] = "sealing"
        self.persist(state)
        graceful_shutdown = False
        if not state.get("builder_agent_unreachable") and not stopped_before_seal:
            try:
                client.request("shutdown", c.uuid.uuid4().hex, timeout=10)
            except RuntimeError:
                state["builder_shutdown_uncertain"] = True
                self.persist(state)
            else:
                graceful_shutdown = self.wait_shutdown(state)
        state["normal_shutdown"] = graceful_shutdown
        self.persist(state)
        self.stop(state)
        c.require(
            not Path("/sys/fs/cgroup" + state["cgroup"]).exists(),
            "original_cgroup_not_absent",
        )
        state["seal_artifact"] = str(destination / "rootfs.ext4")
        self.persist(state)
        builds = ROOT / "builds"
        builds.mkdir(mode=0o700, exist_ok=True)
        trusted(builds, directory=True)
        destination.mkdir(mode=0o700)
        if reflink_only():
            clone(disk, state["seal_artifact"], "seal_reflink_refused")
        else:
            command(
                [
                    "cp",
                    "--reflink=auto",
                    "--sparse=always",
                    "--no-clobber",
                    str(disk),
                    state["seal_artifact"],
                ],
                timeout=600,
            )
        artifact = trusted(state["seal_artifact"])
        os.chown(artifact, 0, 0)
        os.chmod(artifact, 0o444)
        current = disk.lstat()
        c.require(
            [current.st_dev, current.st_ino] == state["disk_identity"],
            "disk_generation_changed",
        )
        digest = c.sha256(artifact)
        c.require(digest == c.sha256(disk), "builder_copy_mismatch")
        self.cleanup(state)
        receipt = {
            "id": state["id"],
            "artifact": str(artifact),
            "sha256": digest,
            "no_launch_history": True,
            "process_absent": True,
            "cleanup_complete": True,
            "diagnostic_only": not graceful_shutdown,
            "normal_shutdown": graceful_shutdown,
        }
        state.update(phase="cleaned", seal_receipt=receipt)
        self.persist(state)
        return receipt

    def wait_shutdown(
        self, state, timeout=45, monotonic=time.monotonic, wait=time.sleep
    ):
        """Observe original guest exit before stopping a reusable builder unit.

        The guest powers off on request, so this loop watches the original VMM
        exit. Readbacks taken while that exit is in progress are retried, never
        accepted: only a clean identity readback with MainPID 0 and an
        unpopulated cgroup returns True, and any other identity failure raises.
        """
        deadline = monotonic() + timeout
        while True:
            try:
                props = self.identity(state, allow_exited=True, readonly=True)
                group = Path("/sys/fs/cgroup" + state["cgroup"])
                unpopulated = not group.exists()
                if not unpopulated:
                    events = dict(
                        line.split()
                        for line in (group / "cgroup.events").read_text().splitlines()
                    )
                    unpopulated = (
                        events.get("populated") == "0"
                        and not (group / "cgroup.procs").read_text().strip()
                    )
            except (FileNotFoundError, ProcessLookupError):
                # A /proc or cgroup file vanished between check and read.
                props, unpopulated = {}, False
            except RuntimeError as error:
                if not (
                    str(error) in EXIT_SETTLING_CODES
                    or (
                        str(error) == "vmm_identity_changed"
                        and process_exiting(state.get("process"))
                    )
                ):
                    raise
                props, unpopulated = {}, False
            if props and int(props.get("MainPID", "0")) == 0 and unpopulated:
                return True
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            wait(min(0.1, remaining))


def manifest(core, rootfs_gib=80):
    """The installed image's manifest and its hash, every asset checked; `rootfs_gib` is the disk size host-policy.json
    allows (80 GiB unless it says otherwise)."""
    path = trusted(ROOT / "assets/manifest.json")
    image = json.loads(path.read_text())
    core.require(
        image.get("schema") == 1 and image.get("backend") == "firecracker",
        "manifest_schema",
    )
    core.require(
        re.fullmatch("[a-f0-9]{64}", image.get("parent_image", "")), "parent_image"
    )
    assets = [
        ("rootfs", "rootfs.ext4"),
        ("kernel", "vmlinux"),
        ("firecracker", "firecracker"),
    ]
    if "initrd" in image:
        assets.append(("initrd", "initrd"))
    for field, name in assets:
        asset = trusted(ROOT / "assets" / name)
        receipt_path = ROOT / "assets/rootfs-receipt.json"
        if field == "rootfs" and (receipt_path.exists() or receipt_path.is_symlink()):
            receipt = json.loads(trusted(receipt_path).read_text())
            core.require(isinstance(receipt, dict), "rootfs_receipt_mismatch")
            info = asset.stat()
            core.require(
                not info.st_mode & 0o222
                and receipt.get("sha256") == image[field]["sha256"]
                and all(
                    receipt.get(key) == getattr(info, key)
                    for key in (
                        "st_dev",
                        "st_ino",
                        "st_size",
                        "st_mtime_ns",
                        "st_ctime_ns",
                    )
                ),
                "rootfs_receipt_mismatch",
            )
        else:
            core.require(
                core.sha256(asset) == image[field]["sha256"], "asset_hash_mismatch"
            )
    core.require(image["rootfs"]["logical_bytes"] == rootfs_gib * core.GIB, "image_disk_size")
    return image, core.sha256(path)


def main():
    global ROOT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "op",
        choices=(
            "create",
            "info",
            "prepare",
            "launch",
            "status",
            "cleanup",
            "show",
            "seal-image",
        ),
    )
    parser.add_argument("--id", required=True)
    parser.add_argument("--job-seconds", type=int, default=21600)
    parser.add_argument("--runner-id", type=int)
    parser.add_argument("--runner-name")
    parser.add_argument("--registration-receipt")
    parser.add_argument("--builder", action="store_true")
    parser.add_argument("--write-bps", type=int)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError("root_operator_required")
    core = load_core()
    core.require(
        args.write_bps is None
        or (args.op == "create" and args.builder and 0 < args.write_bps < 2**40),
        "write_bps_only_for_builder_create",
    )
    if args.builder or args.op == "seal-image":
        ROOT = BUILD_ROOT
        core.require(args.op != "launch", "builder_jit_forbidden")
    core.hex_id(args.id)
    trusted(ROOT, directory=True)
    with (ROOT / "operator.lock").open("a+") as lock:
        trusted(ROOT / "operator.lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        host = Host(core)
        run = ROOT / "runs" / args.id
        if args.op == "create":
            for path in (ROOT / "runs").glob("*/state.json"):
                trusted(path)
                core.require(
                    json.loads(path.read_text()).get("phase") == "cleaned",
                    "unsettled_pilot_exists",
                )
            core.require(not run.exists(), "pilot_id_already_used")
            budget, denied, egress = host.preflight()
            image, digest = manifest(core, host.rootfs_gib)
            if args.builder:
                core.require(
                    image.get("purpose") == "image-builder", "not_image_builder"
                )
            user = pwd.getpwnam(NAMES.user)
            make_run_directory(run, user.pw_gid)
            state = core.new_state(
                ROOT,
                args.id,
                digest,
                image,
                user.pw_uid,
                user.pw_gid,
                args.job_seconds,
                Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                time.monotonic(),
            )
            state["reservation"] = budget
            if args.write_bps:
                state["write_bps"] = args.write_bps
            state["memory_gib"] = host.vm_memory_gib
            state["network_rules"] = core.network_rules(state, denied, egress)
            host.persist(state)
            try:
                host.create(state, image)
            except BaseException:
                state["error"] = "create_uncertain"
                host.persist(state)
                raise
            result = state
        else:
            path = trusted(run / "state.json")
            state = json.loads(path.read_text())
            core.require(
                state.get("id") == args.id
                and state.get("backend") == "firecracker"
                and state.get("run") == str(run),
                "state_identity",
            )
            # Paths are generated, not caller-controlled. Validate durable endpoint binding.
            expected = core.new_state(
                ROOT,
                args.id,
                state["manifest_sha256"],
                {
                    "rootfs": {"sha256": state["image_sha256"]},
                    "parent_image": state["parent_image"],
                },
                state["uid"],
                state["gid"],
                state["job_seconds"],
                state["host_boot_id"],
                0,
            )
            core.require(
                all(
                    state[k] == expected[k]
                    for k in (
                        "disk",
                        "api",
                        "vsock",
                        "tap",
                        "chain",
                        "cid",
                        "unit",
                        "cgroup",
                    )
                ),
                "endpoint_binding_changed",
            )
            pilot = core.Pilot(
                state,
                host.persist,
                host,
                core.Client(state["vsock"], args.id),
                boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            )
            if args.builder or args.op == "seal-image":
                core.require(
                    state.get("purpose") == "image-builder", "not_image_builder"
                )
            if args.op == "seal-image":
                try:
                    result = host.seal_image(state)
                except BaseException:
                    state["error"] = "seal_uncertain"
                    host.persist(state)
                    raise
            elif args.op == "show":
                result = state
            elif args.op == "info":
                result = pilot.call("info")
            elif args.op == "prepare":
                result = pilot.prepare()
            elif args.op == "launch":
                raw = sys.stdin.buffer.read(core.MAX_FRAME + 1)
                core.require(len(raw) <= core.MAX_FRAME, "jit_input_too_large")
                if args.runner_id is None and args.runner_name is None:
                    response = json.loads(raw)
                    result = pilot.launch(
                        response["encoded_jit_config"],
                        response["runner"]["id"],
                        response["runner"]["name"],
                    )
                else:
                    result = pilot.launch(
                        raw.decode().strip(), args.runner_id, args.runner_name
                    )
            elif args.op == "status":
                result = pilot.status()
            else:
                receipt = (
                    json.loads(trusted(args.registration_receipt).read_text())
                    if args.registration_receipt
                    else None
                )
                pilot.cleanup(receipt)
                result = state
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        # Neither subprocess output, guest bytes nor JIT input enters diagnostics.
        code = (
            str(error)
            if isinstance(error, RuntimeError)
            and re.fullmatch(r"[a-z0-9_-]{1,100}", str(error))
            else "operation_uncertain"
        )
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": type(error).__name__,
                    "code": code,
                    "retained": True,
                }
            ),
            file=sys.stderr,
        )
        raise SystemExit(1)
