#!/usr/bin/env python3
"""Checks a Linux CI host and its config, and says how to fix what is wrong: what `doctor` runs. Stdlib only.

    sudo ./doctor --config /home/acme/ci-server/config.json [--fix] [--json]

One line per check: OK, WARN, FAIL or FIXED, what was found, and for a WARN or a FAIL the fix. The exit status is 1
when any check fails, else 0. Nothing is changed without --fix, and --fix changes only the two host pieces it names
(the VM slice and IPv4 forwarding), writing the same files bootstrap.py and install.sh write.

Checks, in order:
- config: config.schema.json and the loaders the runtime reads it with (install.sh refuses the same problems);
- kvm: /dev/kvm (bootstrap.py's fix when it is missing);
- firecracker: the installed Firecracker is at least MIN_FIRECRACKER (bootstrap.pins.json pins the release);
- reflink (warn only): fcd's volume is XFS with reflink, so each VM disk is a clone, not a copy;
- slice, ip_forward (fixable): the cgroup slice every VM runs in, and net.ipv4.ip_forward=1;
- host_memory: memory against host.builder_memory_gib + host.mem_reserve_gib (bootstrap.py's rule);
- host_address: with host.require_global_host_cidr (the default), a global IPv4 address on an interface;
- uplink_iface: with an uplink_watch section, its interface exists;
- app_key: github_app.private_key_path is there and signs an App token;
- app_installed: the App is installed on each configured repository (GitHub's /repos/OWNER/NAME/installation);
- retry_permission: with config.json `retry` on (the default with the ec2_spot provider), the App's installation on
  the primary repository has Actions at read and write, which re-running a job lost to a spot reclaim needs;
- delivery: webhook mode reaches the public /health through its tunnel, or polling mode, which needs no public URL;
- ports: the scheduler's listener and the host caches' ports are free or held by those services.

A controller-only config (ci_runtime_config.host_mode: no fcd pool on this host) says so in a `mode` line and runs
only config, uplink_iface, app_key, app_installed, retry_permission (while `retry` is on), delivery and ports (the
listener's port alone): a controller has no /dev/kvm, Firecracker, fcd volume, VM slice, IPv4 forwarding duty, builder
VM or host caches to check.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request

import bootstrap
import ci_install
import ci_names
import ci_runtime_config
import github_app
import host_settings

MIN_FIRECRACKER = (1, 17)
VERSION = re.compile(r"Firecracker v(\d+)\.(\d+)\.(\d+)")
FCD_ROOT = ci_install.FCD_ROOT
# Each port this host serves, and what its holder's command line names.
HOSTCACHE_PORTS = {8801: "gitmirror.py", 8802: "actions_cache.py", 8803: "cacheproxy.py", 8804: "turbo.py"}
DEFAULT_LISTENER_PORT = 8787


class System(bootstrap.System):
    """What doctor reads from the machine, and the two things --fix does to it. Tests give a fake."""

    def exists(self, path):
        return Path(path).exists()

    def capture(self, argv):
        """(exit status, stdout); 127 when the command is not there."""
        try:
            done = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            return 127, ""
        except subprocess.TimeoutExpired:
            return 124, ""
        return done.returncode, done.stdout

    def cmdline(self, pid):
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return ""

    def http_status(self, url):
        """The HTTP status of a GET, or the error that stopped it."""
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code
        except (urllib.error.URLError, OSError) as error:
            return f"unreachable ({getattr(error, 'reason', error)})"

    def app_jwt(self, app_id, key_path):
        return github_app.app_jwt(app_id, key_path)

    def github_status(self, path, bearer):
        return self.github_get(path, bearer)[0]

    def github_get(self, path, bearer):
        """(HTTP status or the error that stopped it, parsed JSON body or None) of a GET as the App."""
        request = urllib.request.Request(github_app.API + path, headers={
            "Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                try:
                    return response.status, json.loads(response.read() or b"null")
                except ValueError:
                    return response.status, None
        except urllib.error.HTTPError as error:
            return error.code, None
        except (urllib.error.URLError, OSError) as error:
            return f"unreachable ({getattr(error, 'reason', error)})", None


class Report:
    def __init__(self):
        self.checks = []

    def add(self, name, status, detail, fix=""):
        self.checks.append({"check": name, "status": status, "detail": detail, **({"fix": fix} if fix else {})})

    def ok(self, name, detail):
        self.add(name, "ok", detail)

    def warn(self, name, detail, fix=""):
        self.add(name, "warn", detail, fix)

    def fail(self, name, detail, fix):
        self.add(name, "fail", detail, fix)

    @property
    def failed(self):
        return any(check["status"] == "fail" for check in self.checks)

    def lines(self):
        for check in self.checks:
            fix = f" Fix: {check['fix']}" if check.get("fix") else ""
            yield f"{check['status'].upper():5} {check['check']}: {check['detail']}.{fix}"


def check_kvm(report, system):
    if system.kvm():
        report.ok("kvm", "/dev/kvm is there")
    else:
        detail, _, fix = bootstrap.KVM_FIX.partition(". Fix: ")
        report.fail("kvm", detail, fix)


def check_firecracker(report, system, names):
    candidates = [f"{names.fcd_libexec}/firecracker", f"{names.firecracker_state}-pool/assets/firecracker"]
    found = next((path for path in candidates if system.exists(path)), None)
    pinned = bootstrap.load_pins()["firecracker"]["version"]
    if found is None:
        report.fail("firecracker", f"no Firecracker at {' or '.join(candidates)}",
                    f"run install.sh (its bootstrap step downloads the pinned {pinned})")
        return
    status, out = system.capture([found, "--version"])
    match = VERSION.search(out or "")
    if status != 0 or not match:
        report.fail("firecracker", f"{found} --version did not answer with a version (exit {status})",
                    f"replace {found} with Firecracker {pinned} (bootstrap.pins.json) and re-run install.sh")
        return
    version = tuple(int(part) for part in match.groups())
    shown = "v" + ".".join(map(str, version))
    if version[:2] < MIN_FIRECRACKER:
        report.fail("firecracker", f"{found} is Firecracker {shown}, older than the minimum "
                                   f"v{MIN_FIRECRACKER[0]}.{MIN_FIRECRACKER[1]}",
                    f"install Firecracker {pinned} (bootstrap.pins.json) at {found}, then re-run install.sh "
                    "(fcd restarts once it holds no VMs)")
    elif version[:2] != MIN_FIRECRACKER:
        report.warn("firecracker", f"{found} is Firecracker {shown}; the VM snapshots are built and tested with "
                                   f"v{MIN_FIRECRACKER[0]}.{MIN_FIRECRACKER[1]}.x",
                    f"use {pinned} (bootstrap.pins.json) unless you have tested {shown}")
    else:
        report.ok("firecracker", f"{found} is Firecracker {shown}")


def check_reflink(report, system):
    status, out = system.capture(["xfs_info", FCD_ROOT])
    if status != 0:
        report.warn("reflink", f"{FCD_ROOT} is not an XFS mount yet", "run install.sh: install-fcd.sh makes fcd's "
                    "volume (the file /var/lib/fcd.img, on the root filesystem)")
    elif "reflink=1" not in out:
        report.warn("reflink", f"{FCD_ROOT} has no reflink: every VM disk is a full copy, which is slow and large",
                    "remake the volume with reflink (mkfs.xfs -m reflink=1); install-fcd.sh does on a new volume")
    else:
        report.ok("reflink", f"{FCD_ROOT} is XFS with reflink")


def check_slice(report, system, names, fix):
    if system.slice_exists(names.slice):
        report.ok("slice", f"{names.slice} exists")
        return
    if fix:
        system.write(ci_install.SYSTEM_UNITS / names.slice, bootstrap.slice_unit_text(names))
        system.run(["systemctl", "daemon-reload"])
        system.run(["systemctl", "start", names.slice])
        report.add("slice", "fixed", f"made and started {names.slice}")
    else:
        report.fail("slice", f"the VM slice {names.slice} does not exist",
                    "run doctor --fix (it writes the slice unit and starts it), or install.sh")


def check_ip_forward(report, system, names, fix):
    if system.ip_forward():
        report.ok("ip_forward", "net.ipv4.ip_forward is 1")
        return
    if fix:
        system.write(f"/etc/sysctl.d/90-{names.prefix}-ip-forward.conf", bootstrap.IP_FORWARD_SYSCTL)
        system.run(["sysctl", "-w", "net.ipv4.ip_forward=1"])
        report.add("ip_forward", "fixed", "set net.ipv4.ip_forward=1, now and at boot")
    else:
        report.fail("ip_forward", "net.ipv4.ip_forward is 0: VMs cannot reach the network",
                    "run doctor --fix (it sets it now and at boot), or install.sh")


def check_memory(report, system, settings):
    total = system.memory_gib()
    try:
        host_settings.memory_fits(settings, total)
    except host_settings.HostSettingsError as error:
        detail, _, fix = error.detail.partition("; fix: ")
        report.fail("host_memory", detail, fix)
        return
    report.ok("host_memory", f"{total:.1f} GiB holds builder_memory_gib {settings['builder_memory_gib']} + "
                             f"mem_reserve_gib {settings['mem_reserve_gib']:g}")


def check_address(report, system, settings):
    if not settings["require_global_host_cidr"]:
        report.ok("host_address", "host.require_global_host_cidr is false: private addresses are enough")
        return
    try:
        host_settings.host_policy(settings, system.addresses())
    except host_settings.HostSettingsError as error:
        report.fail("host_address", error.detail.split("; ")[0],
                    "set host.require_global_host_cidr to false for a host behind NAT, in a private network or on "
                    "a VPN; keep it true only on a host with a public IPv4 address of its own")
        return
    report.ok("host_address", "an interface holds a global IPv4 address")


def check_uplink(report, system, raw):
    iface = (raw.get("uplink_watch") or {}).get("iface")
    if "uplink_watch" not in raw:
        return
    if not iface:
        report.warn("uplink_iface", "uplink_watch has no iface: the watch picks the default route's interface",
                    "set uplink_watch.iface to the uplink's name (ip -br link)")
    elif system.exists(f"/sys/class/net/{iface}"):
        report.ok("uplink_iface", f"{iface} exists")
    else:
        report.fail("uplink_iface", f"uplink_watch.iface {iface} is not an interface of this host",
                    "set uplink_watch.iface to the uplink's name (ip -br link lists them) and re-run install.sh")


def check_app(report, system, raw, repositories):
    app = raw.get("github_app") or {}
    key = app.get("private_key_path")
    try:
        bearer = system.app_jwt(app.get("app_id"), key)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        report.fail("app_key", f"github_app.private_key_path {key} cannot sign an App token ({type(error).__name__})",
                    "download a private key from the App's settings (Private keys), put it there readable by the CI "
                    "user only (chmod 0400), and check github_app.app_id")
        report.fail("app_installed", "not checked: the App key failed", "fix app_key first")
        return
    report.ok("app_key", f"{key} signs an App token for App {app.get('app_id')}")
    for repository in repositories:
        status = system.github_status(f"/repos/{repository}/installation", bearer)
        if status == 200:
            report.ok("app_installed", f"the App is installed on {repository}")
        elif status == 404:
            report.fail("app_installed", f"the App is not installed on {repository}",
                        f"open the App's settings, Install App, and add {repository} to the installation's "
                        "repositories (docs/github-app.md)")
        elif status == 401:
            report.fail("app_installed", f"GitHub refused the App token ({status}) while checking {repository}",
                        "check github_app.app_id matches the private key's App, and the host clock")
        else:
            report.fail("app_installed", f"could not ask GitHub about {repository}: {status}",
                        "check this host reaches api.github.com, then run doctor again")
    if repositories:
        check_retry_permission(report, system, raw, repositories[0], bearer)


def check_retry_permission(report, system, raw, repository, bearer):
    """With `retry` on, the installation must grant Actions read and write: the re-run calls (reclaim_retry.py)
    POST …/actions/runs/{run_id}/rerun-failed-jobs and …/actions/jobs/{job_id}/rerun."""
    try:
        retry = ci_runtime_config.retry(raw)
    except ci_runtime_config.RuntimeConfigError:
        return  # the config check names it
    if not retry["enabled"]:
        return
    status, body = system.github_get(f"/repos/{repository}/installation", bearer)
    if status != 200:
        return  # app_installed names it
    access = ((body or {}).get("permissions") or {}).get("actions")
    if access == "write":
        report.ok("retry_permission", f"retry is on and the App has Actions: Read and write on {repository}")
        return
    report.fail("retry_permission", f"retry is on but the App has Actions: {access or 'no access'} on {repository}, "
                "so a job lost to a spot reclaim cannot be re-run",
                "in the App's settings, Permissions, set Actions to Read and write, then accept the new permission "
                "on the installation (docs/github-app.md); or set retry.enabled to false")


def check_delivery(report, system, raw):
    webhook = raw.get("webhook")
    if webhook is None:
        poll = (raw.get("scheduler") or {}).get("queued_poll_s", 15)
        report.ok("delivery", f"polling mode: no public URL needed; queued jobs are read every {poll:g} s")
        return
    secret = webhook.get("secret_path")
    if not secret or not system.exists(secret):
        report.fail("delivery", f"webhook.secret_path {secret} does not exist",
                    "write the App's webhook secret there (readable by the CI user only), or remove webhook to use "
                    "polling mode")
        return
    url = raw.get("public_url")
    if not url:
        report.warn("delivery", "webhook mode without public_url: doctor cannot check GitHub reaches the listener",
                    "set public_url to the tunnel's address (docs/tunnels-and-polling.md)")
        return
    status = system.http_status(url.rstrip("/") + "/health")
    if status == 200:
        report.ok("delivery", f"webhook mode: {url}/health answers through the tunnel")
    else:
        report.fail("delivery", f"webhook mode: {url}/health answered {status}",
                    "start the scheduler (install.sh) and check the tunnel (docs/tunnels-and-polling.md), or remove "
                    "webhook and public_url to use polling mode")


def check_ports(report, system, raw, controller=False):
    listener = (raw.get("webhook") or {}).get("port") or (raw.get("scheduler") or {}).get("port") or DEFAULT_LISTENER_PORT
    wanted = {listener: "scheduler.py", **({} if controller else HOSTCACHE_PORTS)}
    status, out = system.capture(["ss", "-H", "-ltnp"])
    if status != 0:
        report.warn("ports", "ss is not available, so the ports were not checked", "apt-get install iproute2")
        return
    held = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        port = fields[3].rsplit(":", 1)[-1]
        pid = re.search(r"pid=(\d+)", line)
        if port.isdigit():
            held.setdefault(int(port), set()).add(pid[1] if pid else None)
    problems = []
    for port, owner in sorted(wanted.items()):
        for pid in held.get(port, ()):
            command = system.cmdline(pid) if pid else ""
            if owner not in command:
                problems.append(f"{port} (wanted by {owner}) is held by {command.strip() or 'another process'}")
    if problems:
        report.fail("ports", "; ".join(problems), "stop what holds the port, or move the scheduler with "
                    "scheduler.port (webhook.port in webhook mode); the host caches' ports are fixed")
    else:
        report.ok("ports", "ports " + ", ".join(map(str, sorted(wanted))) + " are free or held by their services")


def doctor(raw, system, fix=False):
    report = Report()
    problems = ci_install.config_problems(raw)
    if problems:
        report.fail("config", "; ".join(problems), "correct each field named, against config.schema.json")
    else:
        report.ok("config", "config.json matches config.schema.json and loads")
    try:
        controller = ci_install.controller_only(raw)
    except (ValueError, KeyError, TypeError):
        controller = False  # the config check above names it; check the host as a pool host
    if controller:
        report.ok("mode", "controller-only (host.mode, or no class of provider local): no KVM, Firecracker or VM "
                          "slice is needed here")
    else:
        check_kvm(report, system)
    try:
        names = ci_names.from_config(raw)
        settings = host_settings.settings(raw)
    except (ValueError, TypeError):
        return report  # the config check above names it; nothing else can be read without the names
    if fix and system.euid() != 0:
        report.fail("fix", "--fix needs root", "run sudo doctor --fix")
        fix = False
    if not controller:
        check_firecracker(report, system, names)
        check_reflink(report, system)
        check_slice(report, system, names, fix)
        check_ip_forward(report, system, names, fix)
        check_memory(report, system, settings)
        check_address(report, system, settings)
    check_uplink(report, system, raw)
    repositories = []
    for entry in raw.get("repositories") or []:
        repositories.append(entry["repository"] if isinstance(entry, dict) else entry)
    check_app(report, system, raw, repositories)
    check_delivery(report, system, raw)
    check_ports(report, system, raw, controller)
    return report


def platform_name(platform=None):
    platform = sys.platform if platform is None else platform
    return {"darwin": "macOS", "win32": "Windows", "cygwin": "Windows"}.get(platform, platform)


def main(argv=None, system=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    parser.add_argument("--config", required=True, help="the deployment's config.json")
    parser.add_argument("--fix", action="store_true", help="make the slice and IPv4 forwarding when they are missing")
    parser.add_argument("--json", action="store_true", help="print the checks as one JSON array")
    args = parser.parse_args(argv)
    if system is None and not sys.platform.startswith("linux"):
        print(f"doctor: not available on {platform_name()}: it checks a Linux CI host (KVM, systemd, /proc and /sys); "
              "run it on that host", file=sys.stderr)
        return 2
    try:
        raw = ci_install.read_config(args.config)
    except ci_install.InstallError as error:
        print(f"FAIL  config: {error}. Fix: point --config at the deployment's config.json", file=sys.stderr)
        return 1
    report = doctor(raw, system or System(), args.fix)
    if args.json:
        print(json.dumps(report.checks, indent=2))
    else:
        for line in report.lines():
            print(line)
    return 1 if report.failed else 0


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main())
