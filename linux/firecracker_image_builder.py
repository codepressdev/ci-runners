#!/usr/bin/env python3
"""Fixed one-shot native image provisioning, executed only inside the new guest."""
import hashlib
import importlib.util
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

PAYLOAD = Path("/usr/local/lib/ci-firecracker-build")
# Ubuntu's automatic upgrades must not run inside the builder: apt-daily-upgrade (06:00 + up to 60 min) collides with
# the nightly refresh window, holds the dpkg lock guest-setup needs, and its needrestart restarted this very service
# mid-build (build 20261110-1). The final image masks them too (guest-setup.sh mask_slim_guest_units).
APT_UNITS = ("apt-daily.timer", "apt-daily-upgrade.timer", "apt-daily.service", "apt-daily-upgrade.service",
             "unattended-upgrades.service")
# apt and dpkg take fcntl record locks on these; a holder that outlived the stop above still blocks apt-get.
APT_LOCKS = ("var/lib/dpkg/lock-frontend", "var/lib/dpkg/lock", "var/lib/apt/lists/lock", "var/cache/apt/archives/lock")
# Production bound on stopping the units and waiting for their locks; inputs["apt_quiesce_seconds"] overrides it.
APT_QUIESCE_SECONDS = 900


class BuilderAlreadyStarted(RuntimeError):
    """A second start of the one-shot builder in the same guest (a restart, or a manual start after a failure)."""


def claim_run(logdir):
    """The private log directory doubles as the once-per-guest claim; a second start fails by name, not FileExistsError."""
    try:
        logdir.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError:
        raise BuilderAlreadyStarted("builder_already_started") from None


def apt_lock_held(path):
    """True while another process holds the apt/dpkg fcntl lock at `path`; a missing lock file is never held."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return True
        raise
    else:
        fcntl.lockf(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def wait_for_apt_locks(root, seconds, clock, sleep=time.sleep, held=apt_lock_held):
    deadline = clock()+seconds
    while any(held(root/path) for path in APT_LOCKS):
        if clock() >= deadline:
            raise RuntimeError("apt_lock_still_held")
        sleep(1)


def sha(path):
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_result(path, value):
    temporary = path.with_suffix(".pending")
    with temporary.open("x") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def serial_marker(identity, stage, error_type=None):
    marker = "CI_FC_IMAGE_"+("FAIL" if error_type else "STAGE")+" id="+identity+" stage="+stage
    if error_type:
        marker += " error="+error_type
    print(marker, flush=True)


def provision(inputs, agent, root=Path("/"), run=None, clock=time.monotonic, emit=None, sleep=time.sleep,
              lock_held=apt_lock_held):
    """The injected command boundary supports cheap simulated failure tests."""
    emit = emit or serial_marker
    deadline = clock()+inputs["build_seconds"]
    result_path = root/"etc/ci-firecracker-build-result.json"
    if result_path.exists() or any(os.path.lexists(root/path) for path in ("opt/runner", "opt/actions-runner")):
        raise RuntimeError("dirty_builder_refused")
    stage = "source-verification"
    result = {"status": "FAIL", "sources": inputs["files"], "stage": stage}
    def execute(argv, timeout=30):
        remaining = deadline-clock()
        if remaining <= 0:
            raise RuntimeError("builder_deadline_expired")
        return run(argv, timeout=min(timeout, remaining))
    def mark(value):
        nonlocal stage
        stage = value
        emit(cfg["id"], stage)
    try:
        cfg = agent.boot_config((root/"proc/cmdline").read_text())
        result["id"] = cfg["id"]
        mark("source-verification")
        payload = root/str(PAYLOAD).lstrip("/")
        for name, digest in inputs["files"].items():
            if sha(payload/name) != digest:
                raise RuntimeError("installer_source_mismatch")
        result.update(id=cfg["id"], boot_id=(root/"proc/sys/kernel/random/boot_id").read_text().strip(),
                      inputs_sha256=sha(root/"etc/ci-server-inputs.json"))
        # Before the network is up and before any apt work: stop and mask Ubuntu's automatic upgrades (the overlay
        # already masks them in the rootfs; this also covers a unit that started anyway), then wait for any apt/dpkg
        # holder to exit. Stopping apt-daily-upgrade.service lets unattended-upgrade finish its current package.
        mark("apt-quiesce")
        quiesce = inputs.get("apt_quiesce_seconds", APT_QUIESCE_SECONDS)
        execute(["systemctl", "stop", *APT_UNITS], timeout=quiesce)
        execute(["systemctl", "mask", *APT_UNITS])
        wait_for_apt_locks(root, min(quiesce, max(0, deadline-clock())), clock, sleep, lock_held)
        mark("network")
        control = root/"run/ci-firecracker"
        control.mkdir(mode=0o755, parents=True, exist_ok=True)
        control.chmod(0o755)
        agent.configure_network(cfg, run=execute, resolver=control/"resolv.conf")
        mark("kernel-correspondence")
        if execute(["uname", "-r"], timeout=5) != inputs["kernel"]["release"]:
            raise RuntimeError("running_kernel_mismatch")
        mark("guest-setup")
        probe_dir = root/"usr/local/lib/ci-server"
        probe_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        # The image builder runs with UMask=0077, but guest-setup invokes this
        # probe as ci UID1001. Keep the installed tools traversable/readable.
        probe_dir.chmod(0o755)
        for probe in ("guest_client_probe.py", "guest_loopback_probe.py", "hostcache_preload.mjs"):
            shutil.copy2(payload/probe, probe_dir/probe)
            (probe_dir/probe).chmod(0o644)
        # Select before apt can auto-start Docker or the shared recipe starts it.
        for family in ("iptables", "ip6tables"):
            execute(["update-alternatives", "--set", family, "/usr/sbin/"+family+"-legacy"])
        # The pnpm pin only when the image installs pnpm (an image without a profile always does).
        pnpm = [inputs["pnpm"]["version"], inputs["pnpm"]["sha256"]] if "pnpm" in inputs else []
        execute(["bash", str(payload/"guest-setup.sh"), inputs["runner"]["version"], inputs["runner"]["sha256"], *pnpm],
                timeout=inputs["build_seconds"])
        mark("native-runtime")
        destination = root/"usr/local/lib/ci-server"
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copy2(payload/"firecracker_guest_agent.py", destination/"firecracker_guest_agent.py")
        # The job-start hook runs it as the ci user (job-start-check): readable, never writable, by that user.
        (destination/"firecracker_guest_agent.py").chmod(0o644)
        shutil.copy2(payload/"firecracker-guest-agent.service", root/"etc/systemd/system/ci-firecracker-agent.service")
        (root/"var/lib/ci-firecracker").mkdir(mode=0o700, parents=True, exist_ok=True)
        if root == Path("/"):
            agent.runtime_dirs()
        mark("actual-ci-docker-ipv6-service-readiness")
        guest = agent.Guest(cfg, result["boot_id"], state_dir=root/"var/lib/ci-firecracker",
                            run_dir=control/"runner", run=execute, etc_dir=root/"etc")
        smoke = guest.prepare()
        readiness = {**guest.info(), "prepare": smoke}
        # The profile says whether a ready guest runs Docker; an image without a profile always does.
        need_docker = (inputs.get("profile") or {}).get("readiness", {}).get("docker", True)
        if not readiness.get("ready") or (need_docker and not readiness.get("docker_ready")) or readiness.get("uid") != 1001:
            raise RuntimeError("builder_readiness_incomplete")
        result.update(status="READY_NOT_QUALIFIED", readiness=readiness, stage="complete")
        # Keep actual tooling and boot evidence; never inject JIT or register during baking.
        write_result(result_path, result)
        image = {"schema": 1, "backend": "firecracker", "origin": inputs["origin"],
                 "sources": inputs["files"], "kernel_sha256": inputs["kernel"]["sha256"],
                 "initrd_sha256": inputs["initrd"]["sha256"], "firecracker_sha256": inputs["firecracker"]["sha256"],
                 "build_result_sha256": sha(result_path),
                 "qualification": "UNQUALIFIED_NATIVE_IMAGE_CANDIDATE"}
        write_result(root/"etc/ci-firecracker-image.json", image)
        wants = root/"etc/systemd/system/multi-user.target.wants/ci-firecracker-agent.service"
        wants.symlink_to("../ci-firecracker-agent.service")
        execute(["systemctl", "daemon-reload"])
        execute(["systemctl", "start", "--no-block", "ci-firecracker-agent.service"])
        mark("complete")
        return result
    except BaseException as error:
        result.update(status="FAIL", stage=stage, error=type(error).__name__)
        write_result(result_path, result)
        # The host stops a failed builder without a clean shutdown and preserves its disk for diagnosis: put the
        # private setup logs on that disk before the failure marker tells the host to stop it.
        os.sync()
        if result.get("id"):
            emit(result["id"], stage, type(error).__name__)
        raise


def run_installer(argv, logdir, timeout):
    # Open private logs under the builder's 0077; only public tool installation
    # runs with 0022. POSIX subprocess applies this in the child, not the parent.
    with (logdir/"setup.stdout.raw").open("xb") as out, (logdir/"setup.stderr.raw").open("xb") as err:
        subprocess.run(argv, check=True, timeout=timeout, stdout=out, stderr=err, umask=0o022)
    return ""


def run_command(argv, logdir, timeout):
    # Raw command failures stay private; only fixed stage/error types reach serial.
    header = json.dumps({"program": Path(argv[0]).name}).encode()+b"\n"
    with (logdir/"commands.stderr.raw").open("ab") as err:
        err.write(b"\n"+header)
        err.flush()
        try:
            result = subprocess.run(argv, check=True, timeout=timeout, stdout=subprocess.PIPE, stderr=err)
        except (OSError, subprocess.SubprocessError) as error:
            err.flush()
            os.fsync(err.fileno())
            with (logdir/"commands.failed-stdout.raw").open("ab") as out:
                out.write(b"\n"+header+(getattr(error, "output", None) or b""))
                out.flush()
                os.fsync(out.fileno())
            directory = os.open(logdir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            raise
    return result.stdout.decode().strip()


def bootstrap_failure(identity, error_type, path=Path("/etc/ci-firecracker-build-result.json")):
    failure = {"status": "FAIL", "id": identity, "stage": "bootstrap", "error": error_type}
    try:
        if path.is_file():
            saved = json.loads(path.read_text())
            if saved.get("status") == "FAIL" and saved.get("id") == identity:
                failure = saved
        write_result(path, failure)
    except Exception:
        # A host stop must not race a diagnostic which failed to become durable.
        print("NATIVE_IMAGE_FAILURE_RECORD_UNSETTLED", flush=True)
        return
    serial_marker(identity, failure["stage"], failure["error"])


def main(logdir=Path("/var/log/ci-firecracker-build")):
    if os.geteuid() != 0:
        raise RuntimeError("new_root_vm_builder_required")
    os.umask(0o077)
    # First, before anything else: a second start (needrestart restarted this unit mid-build in 20261110-1) fails as
    # stage=bootstrap error=BuilderAlreadyStarted. The unit also refuses manual start/stop (RefuseManualStart).
    claim_run(logdir)
    inputs = json.loads(Path("/etc/ci-server-inputs.json").read_text())
    spec = importlib.util.spec_from_file_location("build_guest_agent", PAYLOAD/"firecracker_guest_agent.py")
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    def run(argv, timeout=30):
        if argv[0] == "bash":
            return run_installer(argv, logdir, timeout)
        return run_command(argv, logdir, timeout)
    provision(inputs, agent, run=run)
    print("NATIVE_IMAGE_PROVISIONED_READY_NOT_CI_QUALIFIED", flush=True)


if __name__ == "__main__":
    try:
        main()
    except BaseException as error:
        # Setup output stays in private files; never render argv or exception text.
        import re
        match = re.search(r"(?:^| )ci\.fc_id=([a-f0-9]{32})(?: |$)", Path("/proc/cmdline").read_text())
        if match:
            bootstrap_failure(match[1], type(error).__name__)
        raise SystemExit("native_image_builder_failed") from None
