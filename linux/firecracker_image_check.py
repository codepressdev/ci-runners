#!/usr/bin/env python3
"""Acceptance measurements for a native image, run as root against a real Firecracker.

Cold-boot timing, IPv6 loopback, an idle boot with no network or JIT, the memory balloon and the
runner start path. Each check boots from a fresh disk copy and reports measured values next to its
target; none of them registers a runner with GitHub or sends anything off the host.
"""
import base64
import json
from pathlib import Path
import re
import time

import firecracker_image_vm as vm_tools
from firecracker_image_snapshot import boot_inputs, copy_disk, save

AGENT_READY_P95_SECONDS = 5.0
BALLOON_ALLOCATE_MIB = 6144
BALLOON_TARGET_MIB = 2048
BALLOON_DEADLINE_SECONDS = 60
GUEST_MARKER = re.compile(r"CI_FC_AGENT_READY uptime=([0-9.]+)")


def boot_scratch(name, image_dir, scratch, make_vm, overrides, network=True, label=None):
    """A VM on a fresh copy of the pristine disk, like a real job's."""
    manifest, tools = boot_inputs(image_dir, overrides)
    scratch = Path(scratch)
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    disk = scratch / ((label or name) + ".ext4")
    copy_disk(Path(image_dir) / "rootfs.ext4", disk)
    spec = vm_tools.vm_spec(name, disk, tools["kernel"], tools["initrd"], tools["firecracker"], network=network)
    return spec, disk, make_vm(spec, keep_logs=(scratch / "logs", label or name))


def console_marks(vm):
    marks = {}
    for key, needle in (("kernel", "Linux version"), ("multi_user", "Reached target multi-user.target"),
                        ("agent", "CI_FC_AGENT_READY"), ("docker", "Started docker.service")):
        found = vm.console_marker(needle)
        if found:
            marks[key] = round(found[0], 3)
    return marks


def cold_boots(image_dir, make_vm, scratch, overrides=None, count=20, name="small"):
    """Boot the pristine image `count` times; the agent-ready time must have p95 <= 5 s."""
    boots, evidence = [], None
    for index in range(count):
        spec, disk, vm = boot_scratch(name, image_dir, scratch, make_vm, overrides, label="boot%02d" % index)
        try:
            with vm:
                vm.start()
                agent_seconds = vm.wait_agent()
                docker_seconds, ready = vm.wait_docker()
                guest = GUEST_MARKER.search(" ".join(line for _, line in vm.console))
                boots.append({"agent_ready_seconds": agent_seconds, "docker_ready_seconds": docker_seconds,
                              "guest_uptime_at_agent_ready": float(guest[1]) if guest else None, "console": console_marks(vm)})
                if evidence is None:
                    evidence = {"ready": ready, "loopback": vm.request("loopback", timeout=60)}
        finally:
            disk.unlink(missing_ok=True)
    agent = vm_tools.summarize([b["agent_ready_seconds"] for b in boots])
    return {"passed": agent["p95"] <= AGENT_READY_P95_SECONDS, "target": "agent-ready p95 <= %.1fs over %d boots" % (AGENT_READY_P95_SECONDS, count),
            "agent_ready_seconds": agent, "docker_ready_seconds": vm_tools.summarize([b["docker_ready_seconds"] for b in boots]),
            "boots": boots, "first_boot": evidence}


def ipv6_loopback(first_boot):
    """::1 is enabled, `localhost` resolves to both families and a ::1-only server answers curl http://localhost."""
    probe = first_boot["loopback"]
    passed = bool(probe.get("loopbackIPv6") and probe.get("curlLocalhostIPv6Only") and {2, 10} <= set(probe.get("localhostFamilies", [])))
    return {"passed": passed, "target": "::1 enabled; localhost -> IPv4+IPv6; ::1-only server answers curl http://localhost", "guest_output": probe}


def idle_without_network(image_dir, make_vm, scratch, overrides=None, wait=time.sleep, idle_seconds=10):
    """Boot with no network device and no JIT: the agent answers, idles, and no runner process starts."""
    spec, disk, vm = boot_scratch("small", image_dir, scratch, make_vm, overrides, network=False, label="idle")
    try:
        with vm:
            vm.start()
            agent_seconds = vm.wait_agent()
            wait(idle_seconds)
            ready = vm.request("ready", timeout=15)
            status = vm.request("status", timeout=15)
    finally:
        disk.unlink(missing_ok=True)
    passed = status["state"] == "not_launched" and status["pid"] is None and ready["runner_processes"] == 0
    return {"passed": passed, "target": "agent idles; no runner process; state not_launched", "agent_ready_seconds": agent_seconds,
            "idle_seconds": idle_seconds, "status": status, "runner_processes": ready["runner_processes"], "docker_ready": ready["docker_ready"]}


def balloon(image_dir, make_vm, scratch, overrides=None, wait=time.sleep, clock=time.monotonic):
    """A 8 GiB guest touches 6 GiB then frees it: host RSS must fall to <= 2 GiB within 60 s."""
    spec, disk, vm = boot_scratch("small", image_dir, scratch, make_vm, overrides, label="balloon")
    samples = []
    try:
        with vm:
            vm.start()
            vm.wait_docker()
            wait(5)
            baseline = vm.rss_kib() // 1024
            vm.request("memory_probe", timeout=300, mib=BALLOON_ALLOCATE_MIB)
            # Free-page reporting starts seconds after the guest frees memory, so this still sees the peak.
            peak_mib = vm.rss_kib() // 1024
            started = clock()
            reached = None
            while True:
                rss = vm.rss_kib() // 1024
                samples.append({"seconds": round(clock() - started, 1), "rss_mib": rss})
                if rss <= BALLOON_TARGET_MIB:
                    reached = clock() - started
                    break
                if clock() - started >= BALLOON_DEADLINE_SECONDS:
                    break
                wait(1)
            statistics = None
            try:
                statistics = vm.api("GET", "/balloon/statistics")
            except RuntimeError:
                pass
    finally:
        disk.unlink(missing_ok=True)
    valid = peak_mib >= BALLOON_ALLOCATE_MIB * 0.9
    return {"passed": bool(valid and reached is not None), "target": "RSS <= %d MiB within %ds after freeing %d MiB" % (
        BALLOON_TARGET_MIB, BALLOON_DEADLINE_SECONDS, BALLOON_ALLOCATE_MIB),
        "baseline_rss_mib": baseline, "peak_rss_mib": peak_mib, "allocation_registered": valid,
        "seconds_to_target": reached, "samples": samples, "balloon_statistics": statistics}


def synthetic_jit():
    """Structurally valid JIT configuration pointing nowhere; it cannot register with GitHub."""
    settings = {"agentId": 1, "agentName": "fc-image-check", "poolId": 1, "poolName": "Default", "ephemeral": True,
                "serverUrl": "http://127.0.0.1:9/", "gitHubUrl": "http://127.0.0.1:9/owner/repo", "workFolder": "_work"}
    files = {".runner": settings, ".credentials": {"scheme": "OAuth", "data": {"clientId": "x", "authorizationUrl": "http://127.0.0.1:9/"}},
             ".credentials_rsaparams": {"d": "", "dp": "", "dq": "", "exponent": "", "inverseQ": "", "modulus": "", "p": "", "q": ""}}
    return base64.b64encode(json.dumps({k: base64.b64encode(json.dumps(v).encode()).decode() for k, v in files.items()}).encode()).decode()


def runner_start(image_dir, make_vm, scratch, overrides=None, clock=time.monotonic, wait=time.sleep, job_seconds=20, poll=0.05):
    """start_runner launches the preinstalled runner as ci and reports its pid, then its exit.

    The runner has nowhere to register, so it either fails or runs until the job deadline kills it. Either
    way the check must have SEEN Runner.Listener alive, so a runner that crashes the moment it starts (a
    missing dependency, a bad path) fails. Online-in-GitHub timing needs a real JIT configuration and
    network, which this check does not have.
    """
    spec, disk, vm = boot_scratch("small", image_dir, scratch, make_vm, overrides, network=False, label="runner")
    try:
        with vm:
            vm.start()
            vm.wait_agent()
            sent = clock()
            started = vm.request("start_runner", timeout=30, jit_config=synthetic_jit(), runner_name="fc-image-check", job_seconds=job_seconds)
            reply_seconds = clock() - sent
            listener_seen, agent_reports_comms = False, True
            deadline = clock() + job_seconds + 30
            while True:
                status = vm.request("status", timeout=15)
                agent_reports_comms = agent_reports_comms and "runner_comms" in status
                listener_seen = listener_seen or "Runner.Listener" in status.get("runner_comms", [])
                if status["state"] == "terminal" or clock() >= deadline:
                    break
                wait(poll)
    finally:
        disk.unlink(missing_ok=True)
    exited = status["state"] == "terminal" and (status["exit_code"] is not None or status["signal"] is not None)
    report = {"passed": bool(started.get("pid") and started["pid"] > 0 and listener_seen and exited),
              "target": "runner pid reported; Runner.Listener observed running; exit or deadline kill reported",
              "start_runner_reply_seconds": reply_seconds, "started": started, "listener_observed": listener_seen, "final_status": status}
    if not agent_reports_comms:
        # An image built before status carried runner_comms can never show the listener: name that, not a runner fault.
        report.update(passed=False, error="guest_agent_lacks_runner_comms: the image predates this check; rebuild it from this head")
    return report


def run_checks(image_dir, make_vm, scratch, overrides=None, boots=20, **seams):
    image_dir = Path(image_dir)
    report = {"schema": 1, "image_manifest": str(image_dir / "manifest.json")}
    report["cold_boot"] = cold_boots(image_dir, make_vm, scratch, overrides, boots)
    report["ipv6_loopback"] = ipv6_loopback(report["cold_boot"]["first_boot"])
    report["idle_without_network"] = idle_without_network(image_dir, make_vm, scratch, overrides, **{k: v for k, v in seams.items() if k == "wait"})
    report["balloon"] = balloon(image_dir, make_vm, scratch, overrides, **seams)
    report["runner_start"] = runner_start(image_dir, make_vm, scratch, overrides, **seams)
    report["passed"] = all(report[name]["passed"] for name in ("cold_boot", "ipv6_loopback", "idle_without_network", "balloon", "runner_start"))
    save(Path(scratch) / "report.json", report)
    return report
