#!/usr/bin/python3
"""One-job Firecracker pilot contracts. No GitHub credential or shell RPC."""

import errno
import hashlib
import importlib.util
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time
import uuid


def _ci_names():
    """ci_names from beside this file (installed with it, and in the source tree). `python3 -I` puts no directory
    on sys.path, so it is loaded by path."""
    spec = importlib.util.spec_from_file_location("ci_names", Path(__file__).with_name("ci_names.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The host names: names.json beside this file (its installer writes it), else the defaults.
NAMES = _ci_names().installed(Path(__file__).resolve().parent)
GIB = 1024**3
MAX_FRAME = 65536
OPS = {"info", "prepare", "launch", "status", "shutdown"}
HELPER = NAMES.firecracker_libexec + "/firecracker_host.py"
# The transient unit of each VM is <UNIT_PREFIX><id>.service.
UNIT_PREFIX = NAMES.firecracker_unit_prefix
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


def require(condition, code):
    if not condition:
        raise RuntimeError(code)


def hex_id(value):
    require(
        isinstance(value, str) and re.fullmatch("[a-f0-9]{32}", value), "invalid_id"
    )
    return value


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def capacity(cpu, memory_gib, available_gib, total_disk_gib, free_disk_gib, large_host_checks=True, disk_gib=80,
             vm_memory_gib=8):
    """Reserve against the serving pool's FULL caps, never just its idle use.

    The checks are the large server's. With `large_host_checks` off (host-policy.json, host_settings.py) a failed one
    is a warning in the budget instead of a refusal, and only one VM's own needs must fit. `disk_gib` is the guest
    disk's size (host-policy.json `rootfs_size_gib`), `vm_memory_gib` the VM's memory (`builder_memory_gib`); the budget
    reserves it and 2 GiB more, and a small host must hold that much memory."""
    checks = (
        ("cpu_headroom", cpu >= 120 + 2),
        ("memory_headroom", memory_gib >= 192 + 10 + 48),
        ("available_memory_headroom", available_gib >= 10 + 48),
        ("disk_capacity", total_disk_gib >= 900 + 80 + 200),
        ("free_disk_headroom", free_disk_gib >= 80 + 200),
    )
    failed = [code for code, ok in checks if not ok]
    if large_host_checks:
        for code in failed:
            require(False, code)
        return {"cpu": 2, "memory_gib": vm_memory_gib + 2, "disk_gib": disk_gib}
    require(cpu >= 2, "cpu_headroom")
    require(memory_gib >= vm_memory_gib + 2, "memory_headroom")
    require(free_disk_gib >= disk_gib, "free_disk_headroom")
    budget = {"cpu": 2, "memory_gib": vm_memory_gib + 2, "disk_gib": disk_gib}
    if failed:
        budget["warnings"] = failed
    return budget


def policy_options(policy):
    """(require_global_host_cidr, large_host_checks, rootfs_size_gib, builder_memory_gib) of a host-policy.json. A
    policy written before the options existed means the large server's rules: a global /32, the checks on, 80 GiB
    disks, 8 GiB VMs."""
    require(isinstance(policy, dict), "host_policy_invalid")
    wanted = policy.get("require_global_host_cidr", True)
    checks = policy.get("large_host_checks", True)
    size = policy.get("rootfs_size_gib", 80)
    memory = policy.get("builder_memory_gib", 8)
    require(type(wanted) is bool and type(checks) is bool and type(size) is int and 1 <= size <= 80
            and type(memory) is int and 1 <= memory <= 64, "host_policy_invalid")
    return wanted, checks, size, memory


def host_address_listed(denied, require_global):
    """Whether host-policy.json denies the host's own address: a global IPv4 /32 when required, else any IPv4 /32
    (a host behind NAT has no global address)."""
    return isinstance(denied, list) and any(
        ipaddress.ip_network(value).version == 4 and ipaddress.ip_network(value).prefixlen == 32
        and (ipaddress.ip_network(value).is_global or not require_global) for value in denied)


def new_state(root, fc_id, manifest_hash, image, uid, gid, job_seconds, boot_id, now):
    hex_id(fc_id)
    require(isinstance(job_seconds, int) and 1 <= job_seconds <= 21600, "job_seconds")
    require(bool(boot_id) and math.isfinite(now), "host_boot_clock")
    run = Path(root) / "runs" / fc_id
    return {
        "schema": 1,
        "backend": "firecracker",
        "purpose": image.get("purpose", "ci-runner"),
        "jit_prohibited": image.get("purpose") == "image-builder",
        "id": fc_id,
        "phase": "reserved",
        "manifest_sha256": manifest_hash,
        "image_sha256": image["rootfs"]["sha256"],
        "parent_image": image["parent_image"],
        "boot_assets": {
            name: image[name]["sha256"]
            for name in ("kernel", "firecracker", "initrd")
            if name in image
        },
        "uid": uid,
        "gid": gid,
        "run": str(run),
        "disk": str(run / "vm/rootfs.ext4"),
        "api": str(run / "vm/api.sock"),
        "vsock": str(run / "vm/vsock.sock"),
        "tap": "fc" + fc_id[:12],
        "chain": "CFC" + fc_id[:12],
        "guest_ip": "172.31.254.2",
        "gateway": "172.31.254.1",
        "prefix": 30,
        "mac": "02:fc:" + ":".join(fc_id[i : i + 2] for i in (0, 2, 4, 6)),
        "cid": 1024 + int(fc_id[:6], 16),
        "unit": UNIT_PREFIX + fc_id + ".service",
        "cgroup": "/system.slice/" + UNIT_PREFIX + fc_id + ".service",
        "process": None,
        "host_boot_id": boot_id,
        "deadline_monotonic": now + job_seconds,
        "job_seconds": job_seconds,
        "reservation": {"cpu": 2, "memory_gib": 10, "disk_gib": 80},
    }


def configuration(state, kernel, initrd=None):
    config = {
        "boot-source": {
            "kernel_image_path": str(kernel),
            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw "
            "rootfstype=ext4 net.ifnames=0 ci.fc_id="
            + state["id"]
            + " ci.fc_ip="
            + state["guest_ip"]
            + "/30 ci.fc_gateway="
            + state["gateway"]
            + " ci.fc_dns=1.1.1.1,9.9.9.9 ci.fc_job_seconds="
            + str(state["job_seconds"]),
        },
        "drives": [
            {
                "drive_id": "rootfs",
                "path_on_host": state["disk"],
                "is_root_device": True,
                "is_read_only": False,
            }
        ],
        "machine-config": {
            "vcpu_count": state.get("vcpu", 2),
            "mem_size_mib": state.get("memory_gib", 8) * 1024,
            "smt": False,
        },
        "network-interfaces": [
            {
                "iface_id": "eth0",
                "host_dev_name": state["tap"],
                "guest_mac": state["mac"],
            }
        ],
        "vsock": {"guest_cid": state["cid"], "uds_path": state["vsock"]},
    }
    if initrd is not None:
        config["boot-source"]["initrd_path"] = str(initrd)
    if state.get("balloon"):
        config["balloon"] = balloon_config()
    return config


def balloon_config():
    """Memory balloon every elastic VM carries. Snapshots bake the device, so a cold boot must match.

    amount_mib 0 leaves the balloon deflated. Free-page reporting returns memory the guest frees to the
    host on its own, and deflate_on_oom lets the guest take pages back instead of OOM-killing a job.
    """
    return {
        "amount_mib": 0,
        "deflate_on_oom": True,
        "free_page_reporting": True,
        "stats_polling_interval_s": 5,
    }


def network_rules(state, denied, egress):
    """Only exact owned rules; no global policy/flush changes or private DNS hole."""
    tap, chain, ip = state["tap"], state["chain"], state["guest_ip"] + "/32"
    tag = ["-m", "comment", "--comment", UNIT_PREFIX + state["id"]]
    rules = [
        ("iptables", "filter", chain, ["!", "-s", ip, "-j", "DROP"]),
        (
            "iptables",
            "filter",
            chain,
            ["-m", "mac", "!", "--mac-source", state["mac"], "-j", "DROP"],
        ),
    ]
    rules += [
        ("iptables", "filter", chain, ["-d", cidr, "-j", "DROP"])
        for cidr in sorted(set(DENIED) | set(denied))
    ]
    for dns in ("1.1.1.1", "9.9.9.9"):
        for protocol in ("udp", "tcp"):
            rules.append(
                (
                    "iptables",
                    "filter",
                    chain,
                    [
                        "-d",
                        dns + "/32",
                        "-p",
                        protocol,
                        "--dport",
                        "53",
                        "-j",
                        "ACCEPT",
                    ],
                )
            )
    rules += [
        (
            "iptables",
            "filter",
            chain,
            ["-p", "tcp", "-m", "multiport", "--dports", "80,443", "-j", "ACCEPT"],
        ),
        ("iptables", "filter", chain, ["-j", "DROP"]),
        ("iptables", "filter", "INPUT", ["-i", tap, *tag, "-j", "DROP"]),
        ("iptables", "filter", "FORWARD", ["-i", tap, *tag, "-j", chain]),
        ("iptables", "filter", "FORWARD", ["-o", tap, *tag, "-j", "DROP"]),
        (
            "iptables",
            "filter",
            "FORWARD",
            [
                "-o",
                tap,
                "-d",
                ip,
                "-m",
                "conntrack",
                "--ctstate",
                "ESTABLISHED,RELATED",
                *tag,
                "-j",
                "ACCEPT",
            ],
        ),
        ("ip6tables", "filter", "INPUT", ["-i", tap, *tag, "-j", "DROP"]),
        ("ip6tables", "filter", "FORWARD", ["-i", tap, *tag, "-j", "DROP"]),
        ("ip6tables", "filter", "FORWARD", ["-o", tap, *tag, "-j", "DROP"]),
        (
            "iptables",
            "nat",
            "POSTROUTING",
            ["-s", ip, "-o", egress, *tag, "-j", "MASQUERADE"],
        ),
    ]
    return rules


def connect_no_follow(sock, path):
    """Connect `sock` to the unix socket named `path`, never through a link. The run folder that holds a VM's
    vsock.sock belongs to the VM user, who could put a link there. The name is opened O_PATH|O_NOFOLLOW, must be a
    socket, and is reached through /proc/self/fd, so the connect cannot follow anything."""
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "not a socket", path)
        sock.connect(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


class Client:
    def __init__(self, path, fc_id, connector=None, connect=connect_no_follow):
        self.path, self.fc_id = str(path), hex_id(fc_id)
        self.connect = connect
        self.connector = connector or (
            lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        )

    def request(self, op, request_id, timeout=30, **fields):
        require(op in OPS, "invalid_operation")
        hex_id(request_id)
        require(
            set(fields) == ({"jit_config", "runner_name"} if op == "launch" else set()),
            "invalid_operation_fields",
        )
        body = {"v": 1, "id": self.fc_id, "request_id": request_id, "op": op, **fields}
        raw = json.dumps(body, separators=(",", ":")).encode() + b"\n"
        require(len(raw) <= MAX_FRAME, "request_too_large")
        try:
            with self.connector() as sock:
                sock.settimeout(timeout)
                self.connect(sock, self.path)
                sock.sendall(b"CONNECT 9000\n")
                with sock.makefile("rb") as stream:
                    require(
                        re.fullmatch(rb"OK [0-9]+\n", stream.readline(128)),
                        "vsock_handshake",
                    )
                    sock.sendall(raw)
                    line = stream.readline(MAX_FRAME + 1)
                    require(
                        len(line) <= MAX_FRAME and line.endswith(b"\n"), "reply_frame"
                    )
                    reply = json.loads(line)
                    require(isinstance(reply, dict), "reply_object")
                    require(
                        all(
                            reply.get(k) == body[k]
                            for k in ("v", "id", "request_id", "op")
                        ),
                        "reply_identity",
                    )
                    require(
                        reply.get("ok") is True
                        and isinstance(reply.get("result"), dict),
                        "guest_operation_refused",
                    )
                    return reply["result"]
        except (OSError, ValueError, KeyError, TypeError):
            raise RuntimeError("guest_reply_uncertain") from None


class Pilot:
    """Durable once-only launch and terminal cleanup, with injectable effects."""

    def __init__(
        self, state, persist, host, client, monotonic=time.monotonic, boot_id=None
    ):
        self.state, self.persist, self.host, self.client = state, persist, host, client
        self.monotonic, self.boot_id = monotonic, boot_id

    def checkpoint(self, phase):
        self.state["phase"] = phase
        self.persist(self.state)

    def identity(self):
        require(
            self.state["host_boot_id"] == self.boot_id, "host_boot_changed_retained"
        )
        self.host.verify(self.state)

    def call(self, op, request_id=None, **fields):
        self.identity()
        try:
            return self.client.request(op, request_id or uuid.uuid4().hex, **fields)
        except RuntimeError:
            self.state["error"] = "guest_reply_uncertain"
            self.persist(self.state)
            raise

    def prepare(self):
        require(not self.state.get("launch_request_id"), "already_launched")
        self.checkpoint("preparing")
        result = self.call("prepare", timeout=300)
        self.state["prepared"] = True
        self.checkpoint("prepared")
        return result

    def launch(self, jit, runner_id, runner_name):
        require(
            self.state.get("prepared")
            and not self.state.get("jit_prohibited")
            and self.state["phase"] == "prepared"
            and not self.state.get("launch_request_id"),
            "launch_not_admissible",
        )
        require(isinstance(jit, str) and 0 < len(jit) < 60000, "invalid_jit")
        require(type(runner_id) is int and runner_id > 0, "runner_identity")
        require(
            re.fullmatch(r"fc-ci-[a-f0-9]{32}", runner_name)
            and runner_name == "fc-ci-" + self.state["id"],
            "runner_name",
        )
        self.identity()
        require(
            self.monotonic() < self.state["deadline_monotonic"], "job_deadline_retained"
        )
        request_id = uuid.uuid4().hex
        self.state.update(
            launch_request_id=request_id, runner_id=runner_id, runner_name=runner_name
        )
        self.checkpoint("launching")
        result = self.call(
            "launch", request_id, jit_config=jit, runner_name=runner_name
        )
        self.accept_status(result)
        return result

    def accept_status(self, result):
        require(
            result.get("state")
            in {"not_launched", "starting", "running", "terminal", "uncertain"},
            "invalid_job_status",
        )
        require(
            result.get("launch_request_id") == self.state.get("launch_request_id"),
            "launch_generation_mismatch",
        )
        self.state["guest"] = {
            k: result[k]
            for k in ("state", "launch_request_id", "result", "exit_code")
            if k in result
        }
        self.persist(self.state)

    def status(self):
        result = self.call("status")
        self.accept_status(result)
        return result

    def cleanup(self, receipt=None):
        require(
            self.state["host_boot_id"] == self.boot_id, "host_boot_changed_retained"
        )
        if self.state.get("runner_id"):
            require(
                isinstance(receipt, dict)
                and receipt.get("registration_absent") is True
                and all(
                    receipt.get(k) == self.state[k]
                    for k in ("id", "runner_id", "runner_name")
                ),
                "registration_absence_required",
            )
        guest = self.state.get("guest")
        if not self.state.get("launch_request_id") and not guest:
            require(
                not self.state.get("runner_id")
                and self.state["phase"]
                in (
                    "reserved",
                    "networking",
                    "vmm_starting",
                    "booting",
                    "preparing",
                    "prepared",
                ),
                "launch_identity_missing_retained",
            )
            # Durable host intent proves no JIT was ever sent, even if the VMM
            # failed before its agent could answer. Lost launches always have ID.
            guest = {"state": "not_launched", "launch_request_id": None}
            self.state["guest"] = guest
            self.persist(self.state)
        if not guest or guest["state"] not in ("terminal", "not_launched"):
            self.status()
            guest = self.state["guest"]
        require(
            guest["state"] == "terminal"
            or (
                guest["state"] == "not_launched"
                and not self.state.get("launch_request_id")
            ),
            "job_not_terminal_retained",
        )
        require(
            guest.get("launch_request_id") == self.state.get("launch_request_id"),
            "launch_generation_mismatch",
        )
        self.checkpoint("cleaning")
        self.host.stop(self.state)
        self.host.cleanup(self.state)
        self.state.pop("error", None)
        self.checkpoint("cleaned")


def main():
    # Root installs both files; this convenience wrapper never handles a host token.
    result = subprocess.run(["sudo", "--", HELPER, *sys.argv[1:]], check=False)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
