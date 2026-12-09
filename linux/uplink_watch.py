#!/usr/bin/env python3
"""Uplink self-heal and early warning for the CI server.

Once, a host-wide OOM stalled netlink, systemd-networkd marked the uplink `failed`, and networkd never
retried it: DHCPv4 renewals and IPv6 RA handling stopped silently until the lease ran out 18 hours later and the
host went offline for hours. This check runs every 60 s from a root system timer
(ci-server-uplink-watch.timer) and does one thing per run:

* reads the uplink's networkd state, its IPv4/IPv6 default routes, its addresses' valid_lft and a DNS lookup;
* when the uplink is unhealthy, runs `networkctl reconfigure <iface>` once, with exponential backoff
  (1, 2, 4, 8, then every 15 min) that resets after 10 min of health;
* warns, without acting, when the IPv4 lease has under 6 h left, there is no IPv6 default route, or the link
  is not `configured`;
* prints one JSON line (event ok / warn / repair / repair_failed) to stdout, which the unit sends to the
  journal, and writes the same record plus its counters to a state file.

It never edits netplan or networkd files, never brings a link down, never starts networkd and touches no
interface but the uplink. Every command goes through a runner so the tests can fake them.

    uplink_watch.py run [--dry-run] [--iface IFACE] [--state PATH]

Operational knobs (environment, production defaults in Config): UPLINK_WATCH_IFACE, UPLINK_WATCH_STATE,
UPLINK_WATCH_DNS_HOST, UPLINK_WATCH_DNS_TIMEOUT_S, UPLINK_WATCH_CONFIGURING_GRACE_S, UPLINK_WATCH_BACKOFF_S
(comma-separated seconds), UPLINK_WATCH_HEALTHY_RESET_S, UPLINK_WATCH_LEASE_WARN_S, UPLINK_WATCH_DNS_FAIL_LIMIT.
The default state file is /var/lib/<uplink_state>/state.json, from the names its installer wrote beside it
(names.json; ci_names.py).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence


def _ci_names():
    """ci_names.py from beside this file, where the installer puts it (and the source tree keeps it). `python3 -I`
    puts no directory on sys.path, so it is loaded by path, never from anywhere else."""
    spec = importlib.util.spec_from_file_location("ci_names", Path(__file__).resolve().parent / "ci_names.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_names = _ci_names()
# The names its installer wrote beside it (names.json), else the defaults.
NAMES = ci_names.installed(Path(__file__).resolve().parent)
# The last resort when no uplink is configured (UPLINK_WATCH_IFACE, --iface), the IPv4 default route names
# none and no run has seen one.
DEFAULT_IFACE = "eth0"
DEFAULT_STATE = f"/var/lib/{NAMES.uplink_state}/state.json"
STATE_VERSION = 1
# The kernel's "forever" lifetime; such an address never expires.
FOREVER = 0xFFFFFFFF
# Interfaces that are never the uplink: firecracker TAPs, bridges, containers, loopback.
NOT_UPLINK_PREFIXES = ("fcdt", "fcd", "br-", "docker", "veth", "virbr", "lo", "ci-server", "tap", "tun")


@dataclass(frozen=True)
class Config:
    iface: str | None = None
    state_path: str = DEFAULT_STATE
    dns_host: str = "api.github.com"
    dns_timeout_s: float = 3.0
    configuring_grace_s: float = 120.0
    backoff_s: tuple[float, ...] = (60.0, 120.0, 240.0, 480.0, 900.0)
    healthy_reset_s: float = 600.0
    lease_warn_s: float = 6 * 3600.0
    dns_fail_limit: int = 2
    command_timeout_s: float = 10.0

    # Knobs from the environment that were malformed and fell back to their defaults.
    bad_knobs: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Config":
        """A malformed knob falls back to its default and is reported, so a typo never turns the watch off."""
        base = cls()
        bad: list[str] = []

        def num(name: str, default: float) -> float:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                bad.append(name)
                return default
            if value != value or value < 0:
                bad.append(name)
                return default
            return value

        backoff = base.backoff_s
        backoff_raw = env.get("UPLINK_WATCH_BACKOFF_S", "").strip()
        if backoff_raw:
            try:
                parsed = tuple(float(p) for p in backoff_raw.split(",") if p.strip())
            except ValueError:
                parsed = ()
            if parsed and all(v > 0 for v in parsed):
                backoff = parsed
            else:
                bad.append("UPLINK_WATCH_BACKOFF_S")
        dns_fail_limit = int(num("UPLINK_WATCH_DNS_FAIL_LIMIT", base.dns_fail_limit)) or base.dns_fail_limit
        return cls(
            iface=env.get("UPLINK_WATCH_IFACE", "").strip() or None,
            state_path=env.get("UPLINK_WATCH_STATE", "").strip() or base.state_path,
            dns_host=env.get("UPLINK_WATCH_DNS_HOST", "").strip() or base.dns_host,
            dns_timeout_s=num("UPLINK_WATCH_DNS_TIMEOUT_S", base.dns_timeout_s),
            configuring_grace_s=num("UPLINK_WATCH_CONFIGURING_GRACE_S", base.configuring_grace_s),
            backoff_s=backoff,
            healthy_reset_s=num("UPLINK_WATCH_HEALTHY_RESET_S", base.healthy_reset_s),
            lease_warn_s=num("UPLINK_WATCH_LEASE_WARN_S", base.lease_warn_s),
            dns_fail_limit=dns_fail_limit,
            bad_knobs=tuple(bad),
        )


@dataclass(frozen=True)
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# A runner takes argv and a timeout and returns a Result; a timeout comes back as returncode 124.
Runner = Callable[[Sequence[str], float], Result]


def subprocess_runner(argv: Sequence[str], timeout: float) -> Result:
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return Result(124, "", f"timed out after {timeout:g}s")
    except OSError as exc:
        return Result(127, "", str(exc))
    return Result(proc.returncode, proc.stdout, proc.stderr)


@dataclass(frozen=True)
class Clock:
    """Wall time for the record, CLOCK_MONOTONIC plus the boot id for every interval."""

    wall: Callable[[], float] = time.time
    mono: Callable[[], float] = time.monotonic
    boot_id: Callable[[], str] = lambda: _read_boot_id()


def _read_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


@dataclass
class State:
    """What survives between runs. Monotonic timestamps are only valid within boot_id."""

    boot_id: str = ""
    iface: str | None = None
    dns_failures: int = 0
    configuring_since: float | None = None
    healthy_since: float | None = None
    repair_count: int = 0
    last_repair: float | None = None
    last: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "boot_id": self.boot_id,
            "iface": self.iface,
            "dns_failures": self.dns_failures,
            "configuring_since_mono": self.configuring_since,
            "healthy_since_mono": self.healthy_since,
            "repair_count": self.repair_count,
            "last_repair_mono": self.last_repair,
            "last": self.last,
        }

    @classmethod
    def from_json(cls, raw: Any) -> "State":
        if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
            raise ValueError("unknown state shape")

        def opt_num(key: str) -> float | None:
            v = raw.get(key)
            if v is None:
                return None
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(key)
            return float(v)

        def count(key: str) -> int:
            v = raw.get(key, 0)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(key)
            return v

        iface = raw.get("iface")
        last = raw.get("last", {})
        return cls(
            boot_id=str(raw.get("boot_id", "")),
            iface=iface if isinstance(iface, str) and iface else None,
            dns_failures=count("dns_failures"),
            configuring_since=opt_num("configuring_since_mono"),
            healthy_since=opt_num("healthy_since_mono"),
            repair_count=count("repair_count"),
            last_repair=opt_num("last_repair_mono"),
            last=last if isinstance(last, dict) else {},
        )


def load_state(path: str) -> tuple[State, str | None]:
    """Returns the saved state, or a fresh one and why (a missing file is not worth a note)."""
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return State(), None
    except OSError as exc:
        return State(), f"state_unreadable:{exc.__class__.__name__}"
    try:
        return State.from_json(json.loads(text)), None
    except (ValueError, TypeError):
        return State(), "state_corrupt"


def save_state(path: str, state: State) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state.", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(state.to_json(), fh, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def is_uplink_candidate(name: str) -> bool:
    return bool(name) and not name.startswith(NOT_UPLINK_PREFIXES)


def _json(result: Result) -> Any:
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout or "null")
    except ValueError:
        return None


def default_routes(runner: Runner, family: str, timeout: float) -> list[dict[str, Any]] | None:
    data = _json(runner(["ip", "-j", family, "route", "show", "default"], timeout))
    if not isinstance(data, list):
        return None
    return [r for r in data if isinstance(r, dict)]


def pick_iface(cfg: Config, state: State, v4_routes: list[dict[str, Any]] | None) -> tuple[str, str]:
    """The configured uplink, else the IPv4 default route's interface, else the last one seen, else DEFAULT_IFACE."""
    if cfg.iface:
        return cfg.iface, "config"
    candidates = [r for r in (v4_routes or []) if is_uplink_candidate(str(r.get("dev", "")))]
    if candidates:
        best = min(candidates, key=lambda r: r.get("metric", 0) if isinstance(r.get("metric"), int) else 0)
        return str(best["dev"]), "default_route"
    if state.iface:
        return state.iface, "state"
    return DEFAULT_IFACE, "fallback"


@dataclass
class Observation:
    iface: str
    iface_source: str
    link_exists: bool
    networkd_active: bool
    setup_state: str | None
    oper_state: str | None
    has_v4_default: bool
    has_v6_default: bool
    v4_valid_lft: int | None
    dns_ok: bool


def observe(cfg: Config, state: State, runner: Runner) -> Observation:
    t = cfg.command_timeout_s
    v4 = default_routes(runner, "-4", t)
    v6 = default_routes(runner, "-6", t)
    iface, source = pick_iface(cfg, state, v4)

    addr = _json(runner(["ip", "-j", "addr", "show", "dev", iface], t))
    link = addr[0] if isinstance(addr, list) and addr and isinstance(addr[0], dict) else None
    v4_lft: int | None = None
    if link is not None:
        lfts = [
            a.get("valid_life_time")
            for a in link.get("addr_info", [])
            if isinstance(a, dict) and a.get("family") == "inet" and a.get("scope", "global") == "global"
        ]
        lfts = [x for x in lfts if isinstance(x, int)]
        if lfts:
            v4_lft = max(lfts)

    # Ask systemd first: networkctl talks to networkd over D-Bus/varlink, which could activate a stopped
    # networkd. The watch never starts networkd, so it does not call networkctl when networkd is down.
    active = runner(["systemctl", "is-active", "--quiet", "systemd-networkd.service"], t).returncode == 0
    setup = oper = None
    if active and link is not None:
        status = _json(runner(["networkctl", "status", iface, "--json=short", "--no-pager"], t))
        if isinstance(status, dict):
            setup = status.get("AdministrativeState") or status.get("SetupState")
            oper = status.get("OperationalState")

    dns = runner(["getent", "ahosts", cfg.dns_host], cfg.dns_timeout_s)
    return Observation(
        iface=iface,
        iface_source=source,
        link_exists=link is not None,
        networkd_active=active,
        setup_state=setup if isinstance(setup, str) else None,
        oper_state=oper if isinstance(oper, str) else None,
        has_v4_default=any(r.get("dev") == iface for r in (v4 or [])),
        has_v6_default=any(r.get("dev") == iface for r in (v6 or [])),
        v4_valid_lft=v4_lft,
        dns_ok=dns.returncode == 0 and bool(dns.stdout.strip()),
    )


def backoff_for(cfg: Config, repairs_done: int) -> float:
    """Seconds that must pass after the n-th repair (n >= 1) before the next one."""
    steps = cfg.backoff_s
    return steps[min(max(repairs_done, 1), len(steps)) - 1]


def check(
    cfg: Config,
    runner: Runner,
    clock: Clock,
    *,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """One check: observe, decide, maybe repair, record. Returns the emitted record."""
    state, state_note = load_state(cfg.state_path)
    now = clock.mono()
    boot = clock.boot_id()
    if state.boot_id != boot:
        # Monotonic times from another boot mean nothing here; a reboot also restarted networkd.
        state = State(iface=state.iface)
    state.boot_id = boot

    obs = observe(cfg, state, runner)
    record: dict[str, Any] = {
        "ts": round(clock.wall(), 3),
        "iface": obs.iface,
        "iface_source": obs.iface_source,
        "setup_state": obs.setup_state,
        "oper_state": obs.oper_state,
        "networkd_active": obs.networkd_active,
        "v4_default": obs.has_v4_default,
        "v6_default": obs.has_v6_default,
        "v4_valid_lft": obs.v4_valid_lft,
        "dns_ok": obs.dns_ok,
    }
    if dry_run:
        record["dry_run"] = True
    notes: list[str] = [state_note] if state_note else []
    notes += [f"bad_knob:{name}" for name in cfg.bad_knobs]

    if not obs.link_exists:
        # A renamed or missing uplink: nothing here can be repaired safely. Keep the counters untouched.
        record.update(event="warn", warnings=["uplink_missing"] + notes, unhealthy=[])
        return _finish(cfg, state, record, dry_run, log)
    state.iface = obs.iface

    # Count consecutive DNS failures.
    state.dns_failures = 0 if obs.dns_ok else state.dns_failures + 1
    record["dns_failures"] = state.dns_failures

    # Track how long the link has been configuring.
    if obs.setup_state == "configuring":
        if state.configuring_since is None:
            state.configuring_since = now
    else:
        state.configuring_since = None

    unhealthy: list[str] = []
    if not obs.networkd_active:
        unhealthy.append("networkd_inactive")
    elif obs.setup_state in ("failed", "unmanaged"):
        unhealthy.append(f"link_{obs.setup_state}")
    elif (
        obs.setup_state == "configuring"
        and state.configuring_since is not None
        and now - state.configuring_since > cfg.configuring_grace_s
    ):
        unhealthy.append("link_configuring")
    if not obs.has_v4_default:
        unhealthy.append("no_v4_default_route")
    if state.dns_failures >= cfg.dns_fail_limit:
        unhealthy.append("dns_failing")

    warnings: list[str] = list(notes)
    if obs.v4_valid_lft is not None and obs.v4_valid_lft != FOREVER and obs.v4_valid_lft < cfg.lease_warn_s:
        warnings.append("v4_lease_short")
    if not obs.has_v6_default:
        warnings.append("no_v6_default_route")
    if obs.networkd_active and obs.setup_state != "configured":
        warnings.append(f"link_not_configured:{obs.setup_state or 'unknown'}")
    if not obs.dns_ok and not unhealthy:
        warnings.append("dns_failed_once")
    record["unhealthy"] = unhealthy
    record["warnings"] = warnings

    if not unhealthy:
        if state.healthy_since is None:
            state.healthy_since = now
        if state.repair_count and now - state.healthy_since >= cfg.healthy_reset_s:
            state.repair_count = 0
            state.last_repair = None
        record["event"] = "warn" if warnings else "ok"
        record["repair_count"] = state.repair_count
        return _finish(cfg, state, record, dry_run, log)

    state.healthy_since = None
    if state.last_repair is not None:
        wait = backoff_for(cfg, state.repair_count) - (now - state.last_repair)
        if wait > 0:
            record.update(event="warn", repair_count=state.repair_count, next_repair_in_s=round(wait, 1))
            record["warnings"] = warnings + ["repair_backoff"]
            return _finish(cfg, state, record, dry_run, log)

    argv = ["networkctl", "reconfigure", obs.iface]
    record["command"] = " ".join(argv)
    if not obs.networkd_active:
        # Never start networkd: a stopped networkd is a person's decision or a bigger failure.
        ok, detail = False, "networkd_not_running"
    elif dry_run:
        ok, detail = True, "dry_run"
    else:
        res = runner(argv, cfg.command_timeout_s)
        ok = res.returncode == 0
        detail = "" if ok else (res.stderr.strip() or f"exit {res.returncode}")[:300]
    state.repair_count += 1
    state.last_repair = now
    record["repair_count"] = state.repair_count
    record["next_repair_in_s"] = backoff_for(cfg, state.repair_count)
    record["event"] = "repair" if ok else "repair_failed"
    if dry_run:
        record["would_run"] = record.pop("command")
    if detail and detail != "dry_run":
        record["error"] = detail
    return _finish(cfg, state, record, dry_run, log)


def _finish(cfg: Config, state: State, record: dict[str, Any], dry_run: bool, log: Callable[[str], None]) -> dict[str, Any]:
    state.last = record
    if not dry_run:
        try:
            save_state(cfg.state_path, state)
        except OSError as exc:
            record["state_write_error"] = f"{exc.__class__.__name__}: {exc}"[:200]
    log(json.dumps(record, sort_keys=True))
    return record


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CI server uplink self-heal and early warning")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="one check (the timer runs this every 60 s)")
    run.add_argument("--dry-run", action="store_true", help="observe and report; run no repair, write no state")
    run.add_argument("--iface", help="the uplink interface (default: UPLINK_WATCH_IFACE, the IPv4 default route's)")
    run.add_argument("--state", help="state file (default: UPLINK_WATCH_STATE or " + DEFAULT_STATE + ")")
    args = parser.parse_args(argv)

    cfg = Config.from_env(os.environ)
    overrides: dict[str, Any] = {}
    if args.iface:
        overrides["iface"] = args.iface
    if args.state:
        overrides["state_path"] = args.state
    if overrides:
        cfg = Config(**{**cfg.__dict__, **overrides})
    record = check(cfg, subprocess_runner, Clock(), dry_run=args.dry_run)
    return 1 if record.get("event") == "repair_failed" else 0


if __name__ == "__main__":
    sys.exit(main())
