#!/usr/bin/env python3
"""Boot a native image under Firecracker for snapshots and acceptance checks. Root-only tooling.

Never touches the serving pool: its own run directory under /run, a persistent TAP with no address
or route (nothing leaves the host), and an exactly-owned Firecracker process. Everything is torn down
by `FirecrackerVm.stop`, including after a failure.
"""
import http.client
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid


def _ci_names():
    """ci_names from beside this file. `python3 -I` puts no directory on sys.path, so it is loaded by path."""
    spec = importlib.util.spec_from_file_location("ci_names", Path(__file__).with_name("ci_names.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The host names: names.json beside this file, else the defaults.
NAMES = _ci_names().installed(Path(__file__).resolve().parent)
# The default shapes; fcd FCD_CLASS_SHAPES overrides. fast is built only when a snapshot call names it
# (fcd FCD_SNAPSHOT_CLASSES); the default class list stays small, medium and large.
CLASSES = {"small": (2, 8), "medium": (4, 16), "large": (8, 32), "fast": (2, 2)}
RUN_ROOT = Path(NAMES.image_run_root)
# Each image VM's TAP alias is <TAP_ALIAS><id>.
TAP_ALIAS = NAMES.image_tag + ":"
VSOCK_PORT = 9000
SCRATCH_DRIVE = "scratch.img"  # relative to the VM's directory, like disk.ext4: a snapshot records the path as given
MAX_FRAME = 65536
# Firecracker's documented fast-boot arguments for a guest without PS/2 hardware.
BOOT_ARGS = "i8042.noaux i8042.nomux i8042.nopnp i8042.dumbkbd random.trust_cpu=on"
CONSOLE_KEEP = 4000


# The memory balloon every elastic VM carries. Snapshots bake the device, so a cold boot must match. amount_mib 0 leaves
# it deflated; free-page reporting returns memory the guest frees to the host on its own, and deflate_on_oom lets the
# guest take pages back instead of OOM-killing a job. The serving pool's VMs carry the same device (fcd).
BALLOON = {"amount_mib": 0, "deflate_on_oom": True, "free_page_reporting": True, "stats_polling_interval_s": 5}
# The image VM's guest link and resolvers. The guest agent reads these boot arguments (firecracker_guest_agent.boot_config).
GUEST_IP, GATEWAY, DNS = "172.31.254.2", "172.31.254.1", "1.1.1.1,9.9.9.9"
JOB_SECONDS = 21600


def command(argv, timeout=120):
    return subprocess.run([str(x) for x in argv], check=True, timeout=timeout,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def percentile(values, fraction):
    """Nearest-rank percentile: the smallest value covering `fraction` of the samples."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(round(len(ordered) * fraction, 9)) - 1)]


def summarize(values):
    return {"count": len(values), "min": min(values), "p50": percentile(values, 0.5),
            "p95": percentile(values, 0.95), "max": max(values)}


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def api_request(path, method, route, body=None, timeout=60):
    """One Firecracker API call. A non-2xx answer carries Firecracker's own fault message."""
    connection = UnixHTTP(path, timeout)
    try:
        payload = None if body is None else json.dumps(body)
        connection.request(method, route, body=payload, headers={"Content-Type": "application/json", "Accept": "application/json"})
        response = connection.getresponse()
        raw = response.read()
    finally:
        connection.close()
    value = json.loads(raw) if raw else {}
    if not 200 <= response.status < 300:
        raise RuntimeError("firecracker_api_" + method + route + "_" + str(response.status) + ": " + str(value.get("fault_message", value))[:300])
    return value


def vsock_request(path, fc_id, op, timeout=30, **fields):
    """One guest-agent exchange through Firecracker's vsock socket. Raises OSError until the agent listens."""
    body = {"v": 1, "id": fc_id, "request_id": uuid.uuid4().hex, "op": op, **fields}
    raw = json.dumps(body, separators=(",", ":")).encode() + b"\n"
    if len(raw) > MAX_FRAME:
        raise RuntimeError("request_too_large")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(b"CONNECT " + str(VSOCK_PORT).encode() + b"\n")
        with sock.makefile("rb") as stream:
            if not re.fullmatch(rb"OK [0-9]+\n", stream.readline(128)):
                raise OSError("vsock_handshake")
            sock.sendall(raw)
            line = stream.readline(MAX_FRAME + 1)
    reply = json.loads(line)
    if reply.get("request_id") != body["request_id"] or reply.get("op") != op or reply.get("id") != fc_id:
        raise RuntimeError("guest_reply_identity")
    if reply.get("ok") is not True:
        raise RuntimeError("guest_refused_" + op + ": " + str(reply.get("error")))
    return reply["result"]


def vm_spec(name, disk, kernel, initrd, firecracker, network=True, fc_id=None, scratch_bytes=0, shape=None):
    """`scratch_bytes`: add a second, empty drive of this size (see vm_configuration); 0, the default, is no drive.
    `shape`: (vCPUs, GiB) instead of the class's CLASSES shape (firecracker_image.class_shapes, fcd FCD_CLASS_SHAPES)."""
    vcpu, memory_gib = shape or CLASSES[name]
    fc_id = fc_id or uuid.uuid4().hex
    return {"id": fc_id, "class": name, "vcpu": vcpu, "memory_gib": memory_gib, "disk": str(disk), "kernel": str(kernel),
            "initrd": str(initrd), "firecracker": str(firecracker), "network": network, "scratch_bytes": scratch_bytes}


def vm_configuration(spec):
    """The Firecracker config of one image VM, with the elastic balloon, and drive and vsock as RELATIVE paths.

    Firecracker 1.17 cannot override a restored drive's path, and a snapshot records it verbatim. A
    relative name lets a restore run in a per-VM directory holding its own `disk.ext4`.
    """
    fc_id = spec["id"]
    tap = "fci" + fc_id[:10]
    boot_args = ("console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw rootfstype=ext4 net.ifnames=0"
                 " ci.fc_id=" + fc_id + " ci.fc_ip=" + GUEST_IP + "/30 ci.fc_gateway=" + GATEWAY +
                 " ci.fc_dns=" + DNS + " ci.fc_job_seconds=" + str(JOB_SECONDS) + " " + BOOT_ARGS)
    config = {
        "boot-source": {"kernel_image_path": str(spec["kernel"]), "boot_args": boot_args},
        "drives": [{"drive_id": "rootfs", "path_on_host": "disk.ext4", "is_root_device": True, "is_read_only": False}],
        "machine-config": {"vcpu_count": spec["vcpu"], "mem_size_mib": spec["memory_gib"] * 1024, "smt": False},
        "network-interfaces": [{"iface_id": "eth0", "host_dev_name": tap,
                                "guest_mac": "02:fc:" + ":".join(fc_id[i:i + 2] for i in (0, 2, 4, 6))}],
        "vsock": {"guest_cid": 2000 + int(fc_id[:3], 16) % 1000, "uds_path": "vsock.sock"},
        "balloon": dict(BALLOON),
    }
    if spec.get("initrd") is not None:
        config["boot-source"]["initrd_path"] = str(spec["initrd"])
    if spec.get("scratch_bytes"):
        # The RAM scratch drive (fcd FCD_SCRATCH). A restored VM cannot be given a drive its snapshot lacks, so the
        # template has the second drive, empty, under the name fcd recognises (fcd.SCRATCH_DRIVE_NAME).
        config["drives"].append({"drive_id": "scratch", "path_on_host": SCRATCH_DRIVE, "is_root_device": False,
                                 "is_read_only": False})
    if not spec["network"]:
        # No network device and no address parameters: the agent must come up and idle.
        del config["network-interfaces"]
        boot = config["boot-source"]
        boot["boot_args"] = " ".join(x for x in boot["boot_args"].split() if not x.startswith(("ci.fc_ip=", "ci.fc_gateway=", "ci.fc_dns=")))
    return config, tap


class FirecrackerVm:
    """One VM and everything it owns. Use as a context manager so cleanup always runs."""

    def __init__(self, spec, run=command, clock=time.monotonic, wait=time.sleep, run_root=RUN_ROOT, keep_logs=None):
        self.spec, self.run, self.clock, self.wait = spec, run, clock, wait
        self.keep_logs = keep_logs  # (directory, name prefix) to receive the console and Firecracker logs
        self.dir = Path(run_root) / spec["id"]
        self.process = None
        self.tap = None
        self.console = []
        self.started = None
        self.reader = None
        self.errors = None

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.stop()

    @property
    def api_path(self):
        return self.dir / "api.sock"

    @property
    def vsock_path(self):
        return self.dir / "vsock.sock"

    def prepare_directory(self):
        self.dir.mkdir(mode=0o700, parents=True)
        (self.dir / "disk.ext4").symlink_to(self.spec["disk"])
        if self.spec.get("scratch_bytes"):
            with (self.dir / SCRATCH_DRIVE).open("xb") as scratch:
                scratch.truncate(self.spec["scratch_bytes"])  # sparse: no space until the guest writes

    def create_tap(self, tap):
        self.run(["ip", "tuntap", "add", "dev", tap, "mode", "tap"])
        self.tap = tap
        self.run(["ip", "link", "set", "dev", tap, "alias", TAP_ALIAS + self.spec["id"]])
        self.run(["ip", "link", "set", "dev", tap, "up"])

    def spawn(self, argv):
        # Firecracker's serial console is its stdout; timestamp each line as the host sees it.
        self.started = self.clock()
        self.errors = (self.dir / "firecracker.log").open("wb")
        self.process = subprocess.Popen(argv, cwd=self.dir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=self.errors, start_new_session=True)
        self.reader = threading.Thread(target=self.read_console, daemon=True)
        self.reader.start()

    def read_console(self):
        with (self.dir / "console.log").open("wb") as log:
            for raw in self.process.stdout:
                log.write(raw)
                log.flush()
                if len(self.console) < CONSOLE_KEEP:
                    self.console.append((self.clock() - self.started, raw.decode("utf-8", "replace").rstrip()))

    def start(self):
        """Cold boot from the config file."""
        config, tap = vm_configuration(self.spec)
        self.prepare_directory()
        if self.spec["network"]:
            self.create_tap(tap)
        (self.dir / "config.json").write_text(json.dumps(config))
        self.spawn([self.spec["firecracker"], "--api-sock", "api.sock", "--config-file", "config.json"])
        self.wait_for(lambda: self.api_path.exists(), 10, "api_socket")
        return config

    def start_for_restore(self, tap):
        """A bare Firecracker process; the caller loads a snapshot through the API."""
        self.prepare_directory()
        if self.spec["network"]:
            self.create_tap(tap)
        self.spawn([self.spec["firecracker"], "--api-sock", "api.sock"])
        self.wait_for(lambda: self.api_path.exists(), 10, "api_socket")

    def wait_for(self, predicate, seconds, label):
        deadline = self.clock() + seconds
        while not predicate():
            if self.process is not None and self.process.poll() is not None:
                raise RuntimeError("firecracker_exited_" + label)
            if self.clock() >= deadline:
                raise RuntimeError("timeout_" + label)
            self.wait(0.01)

    def request(self, op, timeout=30, **fields):
        return vsock_request(self.vsock_path, self.spec["id"], op, timeout=timeout, **fields)

    def wait_agent(self, seconds=60):
        """Seconds from process start until the agent first answers; the agent-ready time."""
        deadline = self.clock() + seconds
        while True:
            try:
                self.request("status", timeout=2)
                return self.clock() - self.started
            except (OSError, ValueError):
                pass
            if self.process.poll() is not None:
                raise RuntimeError("firecracker_exited_before_agent")
            if self.clock() >= deadline:
                raise RuntimeError("timeout_agent_ready")
            self.wait(0.01)

    def wait_docker(self, seconds=60):
        """Seconds from process start until the guest is ready: Docker answers, or, for an image whose profile asks for
        no Docker (the agent answers `docker_required: false`), the agent reports itself ready."""
        deadline = self.clock() + seconds
        while True:
            try:
                ready = self.request("ready", timeout=15)
                if ready.get("docker_ready") or (ready.get("docker_required") is False and ready.get("ready") is True):
                    return self.clock() - self.started, ready
            except (OSError, ValueError):
                pass
            if self.process.poll() is not None:
                raise RuntimeError("firecracker_exited_before_docker")
            if self.clock() >= deadline:
                raise RuntimeError("timeout_docker_ready")
            self.wait(0.05)

    def wait_runner_warm(self, ready, seconds=60):
        """The `ready` answer once the agent has finished reading the runner's files into the page cache (or failed to).

        An agent from before the warm step has no `runner_warm`; that answer is returned as it is, for the caller to refuse."""
        deadline = self.clock() + seconds
        while (ready.get("runner_warm") or {}).get("state") in ("pending", "running"):
            if self.process.poll() is not None:
                raise RuntimeError("firecracker_exited_before_runner_warm")
            if self.clock() >= deadline:
                raise RuntimeError("timeout_runner_warm")
            self.wait(0.05)
            ready = self.request("ready", timeout=15)
        return ready

    def api(self, method, route, body=None, timeout=60):
        return api_request(self.api_path, method, route, body, timeout)

    def rss_kib(self):
        """Host resident set of the Firecracker process: the memory this VM costs the host."""
        for line in Path("/proc/%d/status" % self.process.pid).read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
        raise RuntimeError("rss_unreadable")

    def console_marker(self, prefix):
        for at, line in self.console:
            if prefix in line:
                return at, line
        return None

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.reader is not None:
            self.reader.join(timeout=5)
        if self.errors is not None:
            self.errors.close()
        if self.tap is not None:
            # Persistent TAPs outlive the process; delete only the one this run created.
            self.run(["ip", "link", "del", "dev", self.tap])
            self.tap = None
        if self.dir.exists():
            if self.keep_logs is not None:
                directory, prefix = self.keep_logs
                Path(directory).mkdir(parents=True, exist_ok=True)
                for name in ("console.log", "firecracker.log"):
                    if (self.dir / name).exists():
                        shutil.copyfile(self.dir / name, Path(directory) / (prefix + "-" + name))
            shutil.rmtree(self.dir)
