#!/usr/bin/env python3
"""Route guard: CI cannot be blocked by the server. Stdlib only.

Which jobs run on the server is decided by repository variables of the primary repository, the routes that
config.json's `route_guard.route_variables` names ({RUNNER_* variable: class}; there are no built-in routes, and a
config without them is refused with `missing_route_variables`): unset means the job's hosted fallback, set means
the server's labels for that class (`self-hosted`, `Linux`, `X64` and `<label_prefix>-<class>`, the label prefix
from config.json's names, ci_names.py). The guard unsets every route when the server is unhealthy or slow and sets
the configured classes back after a healthy stretch. It runs as its own user service, not inside the scheduler,
because the scheduler being down is one of the things it must notice.

Every tick it asks the scheduler's loopback `/status.json`, fcd's `health` op and
the public `/health` the tunnel serves (config.json `public_url`; unset, the public /health is not probed):

- the scheduler, fcd or tunnel unhealthy for `unhealthy_s` (60): unreachable, fcd
  `degraded`, an invalid status, no full reconcile for `reconcile_stale_s`, or the
  public `/health` (the one the off-host guard reads, and the path `workflow_job`
  webhooks take) unreachable or its heartbeat stale. Without the tunnel check a dead
  tunnel on a healthy host would make the two guards undo each other: the off-host
  one unsets, this one sets again;
- p95 queued -> first step over the last `latency_window_s` (600) above
  `latency_p95_max_s` (30), once at least `latency_min_samples` (10) jobs started
  in that window and at least `latency_min_slow` (3) of them waited over that threshold, so one
  or two slow jobs cannot flip the routes (below 20 starts a nearest-rank p95 is the slowest job
  alone: once one cold start of 87 s among 15 turned every route off; the count reads
  the scheduler's `longest` waits, and an older scheduler without them keeps the p95-only rule;
  the scheduler leaves out the time GitHub held a job beside a verified idle runner, a matrix's `max-parallel`; jobs that waited for
  room on a full server are slow starts too: while admission has refused a VM for want of
  room within that window plus p95, or a class was recently full, the p95 is capacity, not health);
- any queued job with no online runner for it for longer than `queued_unserved_s` (90),
  counted from its queueing or from when a verified idle runner was last there for it
  (the scheduler's `oldest_unserved_s`), unless the scheduler says that class is
  waiting for room (below), or the wait is pacing or one stranded job (`unserved_explained`):
  admission's latest refusal is `settle` within `capacity_restore_s` and the job has waited at
  most `queued_unserved_s + capacity_restore_s`, or longer while the class still binds jobs in
  `never_online_window_s` (pacing caps creates per round, so a deep burst outwaits any fixed
  grace; 2026-12-21 20:52 a small burst flipped every route at 214 s); or the class bound more jobs in
  `never_online_window_s` than it has unserved, with its queue-wait p90 over
  `latency_window_s` within `latency_p95_max_s`. Once one job GitHub never handed
  to a runner, during settle pacing, turned every route off while medium served p90 3 s.
  Neither applies to a class held for failures, and a status without those fields keeps
  this rule as it was;
- at least `never_online_min_samples` (6) runners of one class fail to come online
  in `never_online_window_s` (300), with no job bound to a runner of that class.
  The scheduler backs a class off after `never_online_threshold` (5) such runners and
  then probes at most once per 300 s or more, so this fires only on the burst before
  the backoff (reachable with warm 4, marginal with warm 2, not with warm 1); a class
  with queued jobs is still covered by `queued_unserved_s`. Keep the two in step.

The last three act at once. Routes come back after `restore_after_s` (600) of
unbroken health. Uncertainty always resolves to Blacksmith: the guard writes
"on" only after a successful read of the variables in the same tick and reports
success only after reading each write back, and a guard that cannot reach GitHub
changes nothing. Every flip is logged (journald, and `<root>/guard/flips.jsonl`
for the /status page); `<root>/guard/state.json` holds the live view.

A full server is not an unhealthy one. A class whose job has waited `queued_unserved_s`
while the scheduler's admission is refusing VMs for resources (a recent
`admission.last_capacity_refusal`, and no failure hold on the class: a mint/create backoff
counts only once `admission.failure_streak` shows `failure_hold_streak` (3) failures since the
class last handed a runner over, or a first one `failure_hold_s` (120) old) is full
(`full: {class: reason}` in the state). A full class keeps its routes: its jobs
wait on the server, and only ill health sends CI to Blacksmith. GitHub resolves
`vars.*` when a workflow run is created, so unsetting a route moves every later job of
the runs created while it is unset, minutes after the flip, and none of the runs already
going; once that turned 90-second spills into an all-day cycle.
Capacity spilling is retired; leftover `capacity_spill: true` is ignored with
a warning. Later pacing (`settle`) cannot mask the resource refusal or turn that
backlog into ill health; it stays
capacity until its queue has stayed drained for `capacity_restore_s` (one empty view, a
scheduler restarting, is no drain). The scheduler's per-class `runner_failure_hold`
requires its configured never-online breaker threshold (5), surviving failed-VM cleanup.
A single never-online runner does not turn a resource backlog into global ill health.
`capacity_restore_s` (120) is also how long a refusal keeps a known backlog's waiting jobs
capacity (the boot grace on a status without `last_capacity_refusal`, which retains the
older latest-overall-refusal behavior).
Anything the guard cannot positively call capacity, a status without the admission fields
included, is a health reason and unsets every route. The scheduler's per-class
`latency_windows_by_class` (queued -> first step p50/p90) goes to the state as
`queue_wait` and to journald every `queue_wait_log_s` (300): the wait a full class costs.
Install scheduler and guard together (scheduler first).

A maintenance hold (`ci-maint hold`, maintenance_hold.py: `<root>/maintenance/hold.json`) is a planned window in
which the server is expected to look sick: while it is valid the guard makes no "off" decision for any reason it
observes, and decides "on" if the routes are off, so runs queue on the server and wait for it. It logs
`maintenance_hold` (journald, `state.json`, `flips.jsonl`). A hold lasts at most an hour; once it expires the guard
logs `maintenance_hold_expired` and decides as before, on the same tick. A missing or invalid file is no hold.
A released hold (the file removed) leaves the jobs it queued: the scheduler started no VM for them, so they are
older than `queued_unserved_s` on the first tick and their waits fill the slow_start window. For
`queued_unserved_s + capacity_restore_s` after the release, a job queued before it is that backlog (`paced`,
`hold_backlog`), and the slow_start p95 is capacity for `latency_window_s + p95`; any other reason, a job
queued after the release included, acts as before. On 2026-12-10 an fcd install's hold was released at
01:05:37Z and the guard turned every route off 16 s later on `queued_unserved:small:450s` and
`queued_unserved:medium:499s`, while the server drained that queue within two minutes. An expired hold gets
no such grace: its window overran.

Root free space (`root_path`, `/`) is read every tick. Below `root_free_warn_gb` (default 476.5 GB: the nightly
image refresh's own root floor at the start of a build, 426.5 GB, plus 50 GB) the state carries a
`root_free_low:<free>GB:warn=<threshold>GB` warning in `warnings`, which a reporter can add to the guard's reason
and the /status page shows. A warning changes no route: CI on a healthy server keeps running there. Only below
`root_free_critical_gb` (5 GB, where the scheduler can no longer write its state) is
`root_free_critical:<free>GB:min=<threshold>GB` a health reason, waited out for `unhealthy_s` like a down scheduler,
which unsets the routes. A full root once kept a server's scheduler down until someone started it again. An
unreadable disk is the warning `root_free_unreadable`. Each change between ok, low, critical and unreadable is logged
once (`root_free`).

Controller-only mode (ci_runtime_config.host_mode: `host.mode` "controller", or no class of provider `local`): this
host runs no fcd, so fcd is never asked. In its place the plugin fleet's own health is read from the scheduler's
/status.json `remote` (the fleet's `health()`, providers.py): it must carry `"healthy": true`; `false` is the reason
`plugin_fleet_unhealthy[:<its "reason">]`, a missing `remote` is `plugin_fleet_missing` and a missing or non-boolean
`healthy` is `plugin_fleet_health_invalid`. Each is waited out for `unhealthy_s`, like fcd `degraded`. Every other
rule above is unchanged. On a controller a route of a plugin provider's class is set to that class's own registry
labels. A pool host's routes keep the label set above for every class, a plugin provider's included, exactly as before
this mode existed.

Does nothing unless `route_guard.enabled` is true in `<root>/config.json`.

A guard on the server cannot see the server die, so `offhost-probe` and
`offhost-unset` back it up from a scheduled workflow on a hosted runner
(.github/workflows/ci-route-guard.yml). That side can only unset, with a token it
mints itself that carries the repository-variables permission and nothing else.
Both read a copy of the server's config.json given with `--config`: its `repositories`, `public_url`,
`route_guard.route_variables`, `route_guard.offhost_extra_routes` and names. Without `--config`, or with a config
that lacks what the command needs, they log the refusal by name (`missing_config`, `missing_public_url`,
`missing_route_variables`, `missing_repositories`) and exit 2: they never report the server stale on a guess
and never unset a route of a repository they were not told about.
"""

import argparse
import dataclasses
import http.client
import json
import math
import os
from pathlib import Path
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import ci_classes
import ci_names
import ci_runtime_config
import github_app
import maintenance_hold

# The default of config.json's `route_guard.known_classes` (ci_runtime_config.py): the classes the guard can route.
# The routes themselves (`route_guard.route_variables`) have no default.
CLASSES = ci_runtime_config.DEFAULT_KNOWN_CLASSES
DEFAULT_ROOT = ci_runtime_config.DEFAULT_ROOT
FLIP_ERRORS_SHOWN = 8  # reasons kept on a flip record
# The reasons admission() gives for a host with no room for the next VM. Not here: `unknown_metrics`
# (the scheduler is blind, which says nothing about room) and `starting_limit` (VMs are slow to
# boot, which is the slow_start check's business).
DYNAMIC_CAPACITY_REFUSALS = ("slice_max", "cpu_idle", "cpu_vcpu_cap", "io_pressure", "disk_write", "memory_start_budget", "settle")
CAPACITY_REFUSALS = ("slice_growth", "slice_high", "available_memory", "agent_ceiling", "memory_pressure", "cpu_pressure",
                     *DYNAMIC_CAPACITY_REFUSALS)
# Older scheduler status classified pacing as capacity; preserve that reader contract only.
RESOURCE_CAPACITY_REFUSALS = tuple(reason for reason in CAPACITY_REFUSALS if reason != "settle")
RECENT_TICKS = 2  # a refusal is current if it is no older than this many guard ticks
HEARTBEAT_MAX_AGE_S = 120.0  # the scheduler's loop must have run this recently
# How many longest waits the scheduler lists per latency window (`LONGEST_WAITS` in scheduler.py):
# `latency_min_slow` can ask for no more slow jobs than that.
LONGEST_PUBLISHED = 5
# The free space the nightly image refresh requires on root (its builder's drive) before it builds, with its default
# budgets: (280 + 80) GiB + a 40 GB margin. A host whose refresh requires more sets GUARD_ROOT_FREE_WARN_GB.
REFRESH_ROOT_FLOOR_GB = 426.5
ROOT_FREE_WARN_MARGIN_GB = 50.0
GB = 1_000_000_000


def log(event, **fields):
    """One JSON line to stderr (journald). Never pass a token."""
    print(
        json.dumps({"event": event, **fields}, default=str), file=sys.stderr, flush=True
    )


def route_value(kind, label_prefix, labels=None):
    """The compact array the workflows compare against, standard spelling: the label set of a local class with
    this deployment's label prefix, or `labels[kind]` (a plugin provider's class: its registry labels)."""
    values = (labels or {}).get(kind) or ci_classes.linux_labels(kind, label_prefix)
    return json.dumps(list(values), separators=(",", ":"))


def wanted(desired, classes, routes, label_prefix, labels=None):
    """The value every route variable in `routes` ({variable: class}) must have; None means unset.

    `classes` names server classes (every route of that class) and/or single route variables, so one
    kind of job can come to the server while another of the same class stays on Blacksmith (for example
    RUNNER_LINUX_ARM_MEDIUM without RUNNER_LINUX_X64_MEDIUM)."""
    if desired == "on":
        return {
            name: route_value(kind, label_prefix, labels) if kind in classes or name in classes else None
            for name, kind in routes.items()
        }
    return dict.fromkeys(routes)


def configured(classes, kind, routes):
    """Whether `classes` brings any route of this class to the server."""
    return any(kind in classes or name in classes for name, k in routes.items() if k == kind)


# ---------------------------------------------------------------- configuration


@dataclasses.dataclass
class Config:
    repo: str
    app: dict
    root: Path
    status_url: str
    socket: str = "/run/fcd.sock"
    enabled: bool = False
    classes: tuple = ()  # route_guard.classes: the classes and single route variables the guard turns on
    known_classes: tuple = CLASSES  # route_guard.known_classes
    routes: dict = dataclasses.field(default_factory=dict)  # route_guard.route_variables (load_config requires them)
    token_path: str | None = None  # a file holding a token, instead of the App's
    public_url: str | None = None  # where the tunnel serves /health to the world; None: not probed
    names: ci_names.Names = ci_names.DEFAULT  # config.json's names: the route values' label prefix, the User-Agent
    # Controller-only (ci_runtime_config.host_mode): no fcd here; the plugin fleet's health is read instead.
    controller: bool = False
    labels: dict = dataclasses.field(default_factory=dict)  # a plugin provider's class -> its registry labels
    # Operational timers and thresholds; every one has a GUARD_<NAME> override.
    tick_s: float = 15.0
    unhealthy_s: float = 60.0
    restore_after_s: float = 600.0
    latency_window_s: int = 600
    latency_p95_max_s: float = 30.0
    latency_min_samples: int = 10
    latency_min_slow: int = 3  # starts over latency_p95_max_s needed before the p95 counts
    never_online_window_s: int = 300
    never_online_min_samples: int = 6
    queued_unserved_s: float = 90.0
    reconcile_stale_s: float = 900.0
    probe_timeout_s: float = 5.0
    capacity_restore_s: float = 120.0  # a refusal this recent keeps a known backlog's waiting jobs capacity
    # A mint/create backoff (blocked_until, no_create_until) holds a class off for failures only once the
    # scheduler's admission.failure_streak for it reaches this many, or began this long ago.
    failure_hold_streak: int = 3
    failure_hold_s: float = 120.0
    queue_wait_log_s: float = 300.0  # how often the per-class queue wait goes to journald
    root_path: str = "/"  # the filesystem whose free space is watched (the scheduler's state and the refresh's builder)
    root_free_warn_gb: float = REFRESH_ROOT_FLOOR_GB + ROOT_FREE_WARN_MARGIN_GB  # below: a warning, no route change
    root_free_critical_gb: float = 5.0  # below: a health reason, the routes go off


# The horizons the scheduler publishes in /status.json (`LATENCY_WINDOWS_S` and
# `RUNNER_HEALTH_WINDOWS_S` in scheduler.py); a window outside them is a config error.
PUBLISHED_WINDOWS_S = {
    "latency_window_s": (600, 900, 86400),
    "never_online_window_s": (300, 600, 900, 86400),
}

KNOBS = (
    "tick_s", "unhealthy_s", "restore_after_s", "latency_window_s",
    "latency_p95_max_s", "latency_min_samples", "latency_min_slow", "never_online_window_s", "never_online_min_samples",
    "queued_unserved_s", "reconcile_stale_s", "probe_timeout_s",
    "capacity_restore_s", "queue_wait_log_s", "failure_hold_streak", "failure_hold_s",
    "root_path", "root_free_warn_gb", "root_free_critical_gb",
)  # fmt: skip


def load_config(path, env=None, root=None):
    env = os.environ if env is None else env
    raw = ci_runtime_config.read(path)
    repository = ci_runtime_config.repositories(raw)[0]
    known, routes = ci_runtime_config.route_guard(raw)
    if not routes:
        raise ci_runtime_config.RuntimeConfigError(
            "missing_route_variables",
            "config.json must name the routes the guard owns: route_guard.route_variables {RUNNER_* variable: class}",
        )
    names = ci_names.from_config(raw)
    section = raw.get("route_guard") or {}
    if section.get("capacity_spill") is True:
        log("warning", message="route_guard.capacity_spill is retired and ignored; full classes keep their routes")
    classes = section.get("classes") or []
    if not isinstance(classes, list) or not set(classes) <= set(known) | set(routes):
        raise ValueError(f"route_guard.classes names {', '.join(known)}, or single route variables")
    controller, labels = host_view(raw)
    port = (raw.get("webhook") or {}).get("port", 8787)
    cfg = Config(
        repo=repository,
        app=raw["github_app"],
        root=Path(root or DEFAULT_ROOT),
        status_url=section.get("status_url") or f"http://127.0.0.1:{port}/status.json",
        socket=section.get("socket") or Config.socket,
        enabled=section.get("enabled") is True,  # not "false", not 1
        classes=tuple(classes),
        known_classes=known,
        routes=routes,
        token_path=section.get("token_path"),
        public_url=(section.get("public_url") or ci_runtime_config.public_url(raw) or "").rstrip("/") or None,
        names=names,
        controller=controller,
        labels=labels,
    )
    for name in KNOBS:
        value = section.get(name, getattr(cfg, name))
        override = env.get("GUARD_" + name.upper())
        if override not in (None, ""):
            value = override
        setattr(cfg, name, type(getattr(cfg, name))(value))
    if cfg.tick_s <= 0 or cfg.probe_timeout_s <= 0:
        raise ValueError("tick_s and probe_timeout_s must be positive")
    if cfg.failure_hold_streak < 1 or cfg.failure_hold_s < 0:
        raise ValueError("failure_hold_streak must be at least 1 and failure_hold_s not negative")
    if not 0 <= cfg.root_free_critical_gb <= cfg.root_free_warn_gb:
        raise ValueError("root_free_critical_gb must be between 0 and root_free_warn_gb")
    if not 1 <= cfg.latency_min_slow <= LONGEST_PUBLISHED:
        raise ValueError(f"latency_min_slow must be between 1 and {LONGEST_PUBLISHED}, the waits the scheduler lists")
    for name, published in PUBLISHED_WINDOWS_S.items():
        if getattr(cfg, name) not in published:
            raise ValueError(f"{name} must be one of the scheduler's published windows {published}")
    return cfg


def host_view(raw):
    """(controller-only, {plugin provider's class: its labels}) of config.json `raw`; the labels only on a controller,
    so a pool host's route values stay the label set above for every class. A registry ci_classes refuses
    is the scheduler's to report (the guard does not judge it): then only an explicit `host.mode` decides, and no
    class has labels of its own. A contradictory host.mode raises RuntimeConfigError (ci_runtime_config.host_mode)."""
    try:
        registry = ci_classes.from_config(raw)
    except ValueError:
        registry = None
    if registry is None:
        mode = ((raw.get("host") or {}) if isinstance(raw.get("host"), dict) else {}).get("mode")
        if mode is not None and mode not in ci_runtime_config.HOST_MODES:
            ci_runtime_config.host_mode(raw, ())  # raises invalid_host_mode
        return mode == "controller", {}
    controller = ci_runtime_config.controller_only(raw, registry.of_provider(ci_classes.LOCAL))
    if not controller:
        return False, {}
    labels = {spec.name: list(spec.labels) for spec in registry.classes if spec.provider != ci_classes.LOCAL}
    return True, labels


# ----------------------------------------------------------------- GitHub access


class GithubError(Exception):
    def __init__(self, status, detail=""):
        super().__init__(f"GitHub {status}")
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        self.status, self.detail = status, str(detail)[:300]


class Credential:
    """The App's installation token, or the contents of `token_path`."""

    def __init__(self, cfg, opener=urllib.request.urlopen, now=time.time):
        self.path = cfg.token_path
        self.app = None if self.path else github_app.AppToken(cfg.app, cfg.repo, opener, now)

    def get(self):
        if self.path:
            return Path(self.path).read_text().strip()
        return self.app.get()


class Variables:
    """The route variables of the repository, with readback on every write."""

    def __init__(self, repo, credential, opener=urllib.request.urlopen, routes=None):
        self.repo, self.credential, self.opener = repo, credential, opener
        self.routes = dict(routes or {})  # {variable: class}; none: this reads and writes no route

    def request(self, method, path, body=None):
        try:
            token = self.credential.get()
        except Exception as error:  # noqa: BLE001 - no token is GitHub unreachable
            raise GithubError(None, f"token: {error!r}") from None
        request = urllib.request.Request(
            github_app.API + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
            },
        )
        try:
            with self.opener(request, timeout=30) as response:
                raw = response.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            raise GithubError(error.code, error.read()) from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise GithubError(None, error) from None

    def read(self):
        """Name -> value (None when unset) for each route variable."""
        values, seen = {}, 0
        for page in range(1, 41):
            reply = self.request(
                "GET", f"/repos/{self.repo}/actions/variables?per_page=30&page={page}"
            )
            listed = reply["variables"]
            values.update({v["name"]: v["value"] for v in listed if v["name"] in self.routes})
            seen += len(listed)
            if not listed or seen >= reply["total_count"]:
                break
        return {name: values.get(name) for name in self.routes}

    def get(self, name):
        try:
            return self.request("GET", f"/repos/{self.repo}/actions/variables/{name}")["value"]
        except GithubError as error:
            if error.status == 404:
                return None
            raise

    def write(self, name, value, exists):
        path = f"/repos/{self.repo}/actions/variables"
        body = {"name": name, "value": value}
        try:
            if exists:
                self.request("PATCH", f"{path}/{name}", body)
            else:
                self.request("POST", path, body)
        except GithubError as error:
            # The variable appeared or vanished since the read: do the other one.
            if exists and error.status == 404:
                self.request("POST", path, body)
            elif not exists and error.status in (409, 422):
                self.request("PATCH", f"{path}/{name}", body)
            else:
                raise

    def delete(self, name):
        try:
            self.request("DELETE", f"/repos/{self.repo}/actions/variables/{name}")
        except GithubError as error:
            if error.status != 404:  # already gone is the goal
                raise

    def apply(self, current, want):
        """Make each variable equal `want` (None: unset) and read each back.
        Returns (routes as read back, changed {name: [before, after]}, errors)."""
        current = dict(current)
        changed, errors = {}, {}
        for name, value in want.items():
            before = current[name]
            if before == value:
                continue  # idempotent: nothing to write
            try:
                if value is None:
                    self.delete(name)
                else:
                    self.write(name, value, exists=before is not None)
                after = self.get(name)
            except GithubError as error:
                errors[name] = f"{error} {error.detail}".strip()
                continue
            current[name] = after
            if after != value:
                errors[name] = f"readback {after!r}"
                continue
            changed[name] = [before, after]
        return current, changed, errors


class StaticCredential:
    """A token already in hand: an App JWT, or the scoped token the off-host job minted."""

    def __init__(self, token):
        self.token = token

    def get(self):
        return self.token


# ------------------------------------------------------------------------ health


def probe_scheduler(cfg, opener=None):
    """(status, None) or (None, reason)."""
    # Never through a proxy: this is the loopback listener.
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        with opener(cfg.status_url, timeout=cfg.probe_timeout_s) as response:
            status = json.loads(response.read())
    except (OSError, ValueError, http.client.HTTPException):
        return None, "scheduler_unreachable"
    return (status, None) if isinstance(status, dict) else (None, "scheduler_status_invalid")


def probe_fcd(cfg):
    """None when fcd answers `health` with status ok, else the reason."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(cfg.probe_timeout_s)
            sock.connect(cfg.socket)
            sock.sendall(b'{"op":"health"}\n')
            reply = json.loads(sock.makefile("rb").readline(1 << 20))
    except (OSError, ValueError):
        return "fcd_unreachable"
    if not isinstance(reply, dict) or not reply.get("ok"):
        return "fcd_error"
    return None if reply.get("status") == "ok" else "fcd_degraded"


def fleet_health(status):
    """None when the scheduler's /status.json says its plugin fleet is healthy (`remote.healthy` true), else the
    reason (controller-only mode, where it stands in for fcd)."""
    remote = status.get("remote") if isinstance(status, dict) else None
    if not isinstance(remote, dict):
        return "plugin_fleet_missing"
    healthy = remote.get("healthy")
    if healthy is True:
        return None
    if healthy is False:
        reason = remote.get("reason")
        return "plugin_fleet_unhealthy" + (f":{reason}" if isinstance(reason, str) and reason else "")
    return "plugin_fleet_health_invalid"


def root_free(cfg, free_bytes):
    """(level, code) for root's free space: ("ok", None), ("low", warning) or ("critical", health reason).
    `free_bytes` None (unreadable) is ("unreadable", a warning): not knowing is no reason to move CI."""
    if free_bytes is None:
        return "unreadable", "root_free_unreadable"
    free = free_bytes / GB
    if free < cfg.root_free_critical_gb:
        return "critical", f"root_free_critical:{free:.1f}GB:min={cfg.root_free_critical_gb:g}GB"
    if free < cfg.root_free_warn_gb:
        return "low", f"root_free_low:{free:.1f}GB:warn={cfg.root_free_warn_gb:g}GB"
    return "ok", None


def probe_root_free(cfg):
    """Free bytes on `root_path` for an unprivileged user, or None when they cannot be read."""
    try:
        return shutil.disk_usage(cfg.root_path).free
    except OSError:
        return None


def admission_view(status, known=CLASSES, hold_streak=Config.failure_hold_streak, hold_s=Config.failure_hold_s):
    """(reason, age_s, held) from admission's latest capacity refusal (latest overall on older status;
    None and None if it never refused) and classes held after failures (including runner_failure_hold). None when
    the fields are not there: an older scheduler, or a status the guard cannot read, says nothing about room.

    A class under a mint/create backoff (`blocked_until` or `no_create_until` ahead) is held only when the failures
    behind it are sustained: the scheduler's `failure_streak` for it has `hold_streak` failures since the class last
    handed a runner over, or its first one is `hold_s` old. One transient GitHub error during a backlog (two
    such errors were seen 23 minutes apart in one) then leaves a full class full instead of turning every route off. A status
    without `failure_streak` (an older scheduler), or with an unreadable entry for the class, counts every backoff
    as a hold, as before. Everything comes from the status, so a guard restarted mid-hold judges the same."""
    try:
        block = status["admission"]
        refusal, blocked, no_create = block["last_refusal"], block["blocked_until"], block["no_create_until"]
        refusal = block.get("last_capacity_refusal", refusal)
        now = float(status["now"])
        reason = age = None
        if refusal is not None:
            reason, at = refusal
            age = max(0.0, now - float(at))
        # The scheduler owns failure lifetime across retirement and online recovery.
        # Missing on older status: preserve its behavior.
        runner_failure = block.get("runner_failure_hold", {}) if "last_capacity_refusal" in block else {}
        streaks = block.get("failure_streak")
        held = frozenset(k for k in known if runner_failure.get(k, False)
                         or ((float(blocked[k]) > now or float(no_create[k]) > now)
                             and sustained(streaks, k, now, hold_streak, hold_s)))
    except (KeyError, TypeError, ValueError):
        return None
    return reason, age, held


def sustained(streaks, kind, now, hold_streak, hold_s):
    """Whether a class's backoff stands for sustained failures; True when the status cannot say (older scheduler)."""
    if streaks is None:
        return True
    try:
        entry = streaks[kind]
        count, since = int(entry["count"]), entry["since"]
        return count >= hold_streak or (since is not None and now - float(since) >= hold_s)
    except (KeyError, TypeError, ValueError):
        return True


def refused_for_room(view, within_s):
    """Whether admission refused a VM for want of room (not for any other reason) within `within_s`."""
    return view is not None and view[0] in CAPACITY_REFUSALS and view[1] <= within_s


def unserved_explained(cfg, status, kind, age, view):
    """Why a class's job unserved past `queued_unserved_s` is no sign of a sick host, or None.

    "settle": on a status with `last_capacity_refusal`, admission's latest refusal of all
    (`last_refusal`) is `settle` pacing no older than `capacity_restore_s`, and the job has
    waited no longer than `queued_unserved_s + capacity_restore_s`, or longer while the class
    still binds jobs to runners in the last `never_online_window_s`. Pacing caps the VMs
    created per round, so a deep burst's last jobs wait past any fixed grace while the class
    serves; a class that stops binding loses this within `never_online_window_s`.
    "stranded": the class bound more jobs to runners in the last `never_online_window_s` than
    it has unserved now, and its queued -> first step p90 over `latency_window_s` is within
    `latency_p95_max_s`. The class is serving; its old job is one GitHub has not handed to an
    idle runner. A host that stops binding loses this within `never_online_window_s`.
    Neither applies to a class held off for failures, to a call without the admission fields,
    or to a status without the fields read (an older scheduler keeps the rule it had)."""
    if view is None or kind in view[2]:
        return None
    try:
        admission, now = status["admission"], float(status["now"])
        windows = status.get("runner_health_windows") or {}
        binding = int((windows.get(str(cfg.never_online_window_s)) or {}).get(kind, {}).get("job_bound") or 0) > 0
        if "last_capacity_refusal" in admission and admission.get("last_refusal") is not None:
            refusal, at = admission["last_refusal"]
            if (refusal == "settle" and 0.0 <= now - float(at) <= cfg.capacity_restore_s
                    and (age <= cfg.queued_unserved_s + cfg.capacity_restore_s or binding)):
                return "settle"
        bound = status["runner_health_windows"][str(cfg.never_online_window_s)][kind]["job_bound"]
        waits = status["latency_windows_by_class"][str(cfg.latency_window_s)][kind]
        unserved = status["queue"][kind]["unserved"]
        if (waits["count"] and waits["p90"] is not None and float(waits["p90"]) <= cfg.latency_p95_max_s
                and int(bound) > int(unserved)):
            return "stranded"
    except (KeyError, TypeError, ValueError):
        return None
    return None


def hold_backlog(cfg, now, released_at, age):
    """Whether a job unserved for `age` was queued under a maintenance hold released at `released_at`, and the
    scheduler has had no longer than `queued_unserved_s + capacity_restore_s` since to start a VM for it."""
    if released_at is None:
        return False
    since = now - released_at
    return 0.0 <= since <= cfg.queued_unserved_s + cfg.capacity_restore_s and age > since


def judge(cfg, status, capacity=None, full=(), last_full_at=None, released_at=None):
    """(service, immediate): reasons the scheduler is unhealthy, which are waited
    out for `unhealthy_s`, and reasons that already took long enough to observe.

    `capacity`, if a dict, is where the reasons that only mean the server is full go instead
    (`blocked`: class -> its queued_unserved reason; `slow`: the slow_start reason), and the
    queued_unserved reasons `unserved_explained` puts down to settle pacing or a job stranded
    at GitHub (`paced`: class -> reason; such a class is not full). A class
    is full when a job has waited and admission refused a VM for room within the last two
    ticks, and the class is not held off for failures. With the capacity-specific status,
    a known resource backlog keeps its waiting jobs as capacity until the queue drains.
    Older status retains `capacity_restore_s` of boot grace after the last refusal;
    a boot that outlasts that is a health reason again. The p95 is capacity when admission
    refused one or a full class was observed within latency_window_s + p95, or a class is
    already in `full`: the window selects starts, whose waits began earlier.
    `released_at`, when a maintenance hold was released: the jobs it queued are its backlog
    (see the module docstring), not a sick host, for a bounded grace.
    Older status retains the latency-window-only rule. Without `capacity`,
    or without the admission fields, every reason is a health reason."""
    service, immediate = [], []
    blocked, paced, slow = {}, {}, None
    try:
        now = float(status["now"])
        last = status["reconcile"]["last_at"]
        queue = status["queue"]
        window = status["latency_windows"][str(cfg.latency_window_s)]
        health_windows = status.get("runner_health_windows")
        health_window = health_windows[str(cfg.never_online_window_s)] if health_windows is not None else None
        # Before its first reconcile the scheduler's age is its uptime.
        since = float(last) if last is not None else now - float(status["uptime_s"])
        if now - since > cfg.reconcile_stale_s:
            service.append("scheduler_reconcile_stale")
        view = (admission_view(status, cfg.known_classes, cfg.failure_hold_streak, cfg.failure_hold_s)
                if capacity is not None else None)
        for kind in cfg.known_classes:
            if health_window is not None:
                health = health_window[kind]
                count = health["runner_never_online"]
                if count >= cfg.never_online_min_samples and health["job_bound"] == 0:
                    immediate.append(f"runners_never_online:{kind}:n={count}")
            age = queue[kind]["oldest_unserved_s"]
            if age is not None and age > cfg.queued_unserved_s:
                reason = f"queued_unserved:{kind}:{age:.0f}s"
                recent = max(RECENT_TICKS * cfg.tick_s, cfg.capacity_restore_s if kind in full else 0.0)
                # A known resource backlog does not become a sick host just because later
                # rounds only pace starts. Old status retains its bounded boot grace.
                resource = full.get(kind, "").rsplit(":", 1)[-1] if isinstance(full, dict) else None
                resource_backlog = (view is not None and "last_capacity_refusal" in status["admission"]
                                  and resource in RESOURCE_CAPACITY_REFUSALS)
                if (refused_for_room(view, recent) or resource_backlog) and kind not in view[2]:
                    resource = resource if resource_backlog else view[0]
                    if resource in DYNAMIC_CAPACITY_REFUSALS or "last_capacity_refusal" in status["admission"]:
                        reason += f":{resource}"
                    blocked[kind] = reason
                elif (why := unserved_explained(cfg, status, kind, age, view)) is not None:
                    paced[kind] = f"{reason}:{why}"
                elif hold_backlog(cfg, now, released_at, age):
                    paced[kind] = f"{reason}:hold_backlog"
                else:
                    immediate.append(reason)
        p95 = window["p95"]
        # Jobs over the threshold among the longest waits; None from a scheduler that predates the list.
        longest = window.get("longest")
        slow_jobs = None if longest is None else sum(float(wait) > cfg.latency_p95_max_s for wait in longest)
        if (
            p95 is not None
            and window["count"] >= cfg.latency_min_samples
            and p95 > cfg.latency_p95_max_s
            and (slow_jobs is None or slow_jobs >= min(cfg.latency_min_slow, window["count"]))
        ):
            reason = f"slow_start:p95={p95:.1f}s:n={window['count']}"
            modern = view is not None and "last_capacity_refusal" in status["admission"]
            span = cfg.latency_window_s + p95 if modern else cfg.latency_window_s
            recent_full = (modern and last_full_at is not None
                           and 0 <= now - last_full_at <= span)
            room = refused_for_room(view, span) and (not modern or view[0] in RESOURCE_CAPACITY_REFUSALS)
            after_hold = released_at is not None and 0 <= now - released_at <= cfg.latency_window_s + p95
            if full or room or recent_full or after_hold:
                slow = reason
            else:
                immediate.append(reason)
    except (KeyError, TypeError, ValueError):
        return ["scheduler_status_invalid"], []
    if capacity is not None:
        capacity.update(blocked=blocked, paced=paced, slow=slow)
    return service, immediate


@dataclasses.dataclass(frozen=True)
class Capacity:
    """What one look at the scheduler says about room, apart from its health."""

    blocked: dict  # class -> reason: a job has waited too long and admission is refusing for room
    busy: frozenset  # classes with any queued job still waiting for a runner
    slow: str | None = None  # a slow_start p95 that waiting for room explains
    paced: dict = dataclasses.field(default_factory=dict)  # class -> reason: settle pacing or a stranded job

    @property
    def reasons(self):
        return list(self.blocked.values()) + list(self.paced.values()) + ([self.slow] if self.slow else [])


def unknown_capacity(known=CLASSES):
    """Unknown queues cannot establish a drained backlog: every class counts as busy."""
    return Capacity({}, frozenset(known))


UNKNOWN_CAPACITY = unknown_capacity()


def read_capacity(status, explained, known=CLASSES):
    """The Capacity of a status `judge` could read; `explained` is what `judge` put in its `capacity`."""
    try:
        waits = {k: float(status["queue"][k]["oldest_unserved_s"]) for k in known
                 if status["queue"][k]["oldest_unserved_s"] is not None}
    except (KeyError, TypeError, ValueError):
        return unknown_capacity(known)
    busy = frozenset(waits)
    return Capacity(explained["blocked"], busy, explained["slow"], explained.get("paced", {}))


# ------------------------------------------------------------------------- guard


class Guard:
    def __init__(
        self, cfg, variables, clock=time.time, scheduler_probe=None, fcd_probe=None, public_probe=None,
        root_free_probe=None,
    ):
        self.cfg, self.variables, self.clock = cfg, variables, clock
        self.scheduler_probe = scheduler_probe or (lambda: probe_scheduler(self.cfg))
        self.fcd_probe = fcd_probe or (lambda: probe_fcd(self.cfg))
        self.public_probe = public_probe or self.probe_public
        self.root_free_probe = root_free_probe or (lambda: probe_root_free(self.cfg))
        self.warnings = []  # named conditions shown with the state that change no route (root_free_low)
        self.root_level = None  # the last root free level logged
        self.desired = None  # "on", "off", or None until the first decision
        self.healthy_since = None
        self.bad_since = None
        self.pending = None  # the flip being carried out
        self.settled = None  # the "on" values last verified in place
        self.full = self.load_full()  # class -> why: waiting for room, until drained for capacity_restore_s
        self.queue_wait = None  # the scheduler's latency_windows_by_class, when it publishes them
        self.wait_logged_at = None
        self.busy_at = dict.fromkeys(self.full, self.clock())  # class -> when it last had a job waiting for a runner
        self.last_full_at = self.load_full_at()  # last observed full class, across restarts
        self.capacity = unknown_capacity(cfg.known_classes)
        self.routes = None
        self.permission = "unknown"
        self.error = None
        self.logged_error = (None, 0.0)
        self.hold_seen = ("none", None, None)  # the last (status, hold, detail) read from the hold file
        self.hold_view = None  # the hold for state.json
        self.hold_suppressing = None  # the hold that last kept an "off" decision from being made
        self.released_at = None  # when a hold was last released (its file removed), for its backlog's grace

    def probe_public(self):
        """(stale, reason) of the public /health. One attempt: the tick repeats it, and the 60 s of doubt are the
        retry. A config without a public URL is not probed: never some other deployment's URL."""
        if not self.cfg.public_url:
            return False, "not_probed"
        return offhost_probe(self.cfg.public_url, HEARTBEAT_MAX_AGE_S, attempts=1, timeout=self.cfg.probe_timeout_s,
                             user_agent=self.cfg.names.user_agent)

    # --- files

    @property
    def directory(self):
        return self.cfg.root / "guard"

    def write_state(self, now, reasons):
        cfg = self.cfg
        self.save_state({
            "v": 1,
            "at": now,
            "enabled": cfg.enabled,
            "classes": list(cfg.classes),
            "desired": self.desired,
            "healthy": not reasons,
            "reasons": reasons,
            "warnings": list(self.warnings),
            "full": dict(self.full),
            "last_full_at": self.last_full_at,
            "capacity": self.capacity.reasons,
            "capacity_restore_s": cfg.capacity_restore_s,
            "queue_wait": self.queue_wait,
            "healthy_since": self.healthy_since,
            "restore_at": self.healthy_since + cfg.restore_after_s
            if self.healthy_since is not None and self.desired != "on"
            else None,
            "permission": self.permission,
            "routes": self.routes,
            "pending": self.pending is not None,
            "error": self.error,
            "maintenance_hold": self.hold_view,
        })  # fmt: skip

    def load_full(self):
        """The backlogs a guard that stopped moments ago knew of, so a restart (an install) does not read a
        paced backlog as ill health. Only state written within `capacity_restore_s` counts; it changes no
        route, only how a still-waiting class is judged; a full drain window forgets it."""
        try:
            state = json.loads((self.directory / "state.json").read_text())
            at = state["at"]
            if (not isinstance(at, (int, float)) or isinstance(at, bool)
                    or not 0 <= self.clock() - at <= self.cfg.capacity_restore_s):
                return {}
            known = state.get("full") or {}
            return {k: v for k, v in known.items()
                    if k in self.cfg.known_classes and isinstance(v, str)
                    and configured(self.cfg.classes, k, self.cfg.routes)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def load_full_at(self):
        """Older/missing state says nothing about past capacity; restore no routing decisions."""
        try:
            state = json.loads((self.directory / "state.json").read_text())
            # Keep the prior guard's capacity-wait history through an upgrade;
            # only the new name is written, and no routing decision is restored.
            at = state.get("last_full_at", state.get("last_spill_at"))
            if isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= at <= self.clock():
                return at
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return None

    def save_state(self, state):
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self.directory / "state.json.tmp"
            tmp.write_text(json.dumps(state))
            os.replace(tmp, self.directory / "state.json")
        except OSError as error:
            log("state_write_failed", error=repr(error)[:200])

    def record_flip(self, flip):
        log("flip", **flip)
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(self.directory / "flips.jsonl", "a") as handle:
                handle.write(json.dumps(flip, separators=(",", ":")) + "\n")
        except OSError as error:
            log("flip_record_failed", error=repr(error)[:200])

    # --- one pass

    def observe(self):
        """(service, immediate) reasons from the scheduler, fcd (controller-only: the plugin fleet) and the public
        tunnel. What only means the server is full is left out of them and kept in `self.capacity`."""
        service, immediate = [], []
        self.capacity = unknown_capacity(self.cfg.known_classes)
        self.queue_wait = None
        try:
            status, reason = self.scheduler_probe()
            if reason:
                service.append(reason)
            else:
                explained = {}
                service, immediate = judge(self.cfg, status, explained, self.full, self.last_full_at,
                                         self.released_at)
                if explained:
                    self.capacity = read_capacity(status, explained, self.cfg.known_classes)
                waits = status.get("latency_windows_by_class")
                self.queue_wait = waits if isinstance(waits, dict) else None
            if self.cfg.controller:
                # No fcd on a controller: the plugin fleet's health, from the same status (none when unreachable,
                # which is already the reason above).
                reason = fleet_health(status) if status is not None else None
            else:
                reason = self.fcd_probe()
            if reason:
                service.append(reason)
            stale, reason = self.public_probe()
            if stale:
                service.append(f"tunnel_unhealthy:{reason}")
        except Exception as error:  # noqa: BLE001 - a broken probe is an unhealthy server
            service.append(f"guard_error:{type(error).__name__}")
        self.warnings = []
        try:
            free = self.root_free_probe()
        except Exception:  # noqa: BLE001 - an unreadable disk is a warning, never a dead guard
            free = None
        level, code = root_free(self.cfg, free)
        if level == "critical":
            service.append(code)  # waited out for unhealthy_s: one tick's dip does not move CI
        elif code:
            self.warnings.append(code)
        if level != self.root_level:
            self.root_level = level
            log("root_free", level=level, code=code, path=self.cfg.root_path)
        return service, immediate

    def read_hold(self, now):
        """The active maintenance hold, or None. Every change of the file's status is logged once:
        to journald, and as a record in flips.jsonl for a hold that starts, expires or is released."""
        status, hold, detail = maintenance_hold.read(self.cfg.root, now)
        seen_status, seen_hold, _ = self.hold_seen
        if (status, hold, detail) != self.hold_seen:
            if status == "active":
                self.record_hold(now, "maintenance_hold", hold)
            elif status == "expired":
                self.record_hold(now, "maintenance_hold_expired", hold)
            elif status == "invalid":
                log("maintenance_hold_invalid", detail=detail, path=str(maintenance_hold.path(self.cfg.root)))
            if seen_status == "active" and status in ("none", "invalid"):
                self.record_hold(now, "maintenance_hold_released", seen_hold)
                # Only a removed file is a release; an invalid one is no hold, and no grace.
                self.released_at = now if status == "none" else None
            elif status == "active":
                self.released_at = None
            self.hold_seen = (status, hold, detail)
        self.hold_view = None if status == "none" else {
            "status": status, **(hold.view() if hold else {}), **({"detail": detail} if detail else {}),
        }
        return hold if status == "active" else None

    def record_hold(self, now, event, hold):
        log(event, **hold.view())
        self.record_flip({"t": now, "direction": event, "ok": True, "reasons": [f"maintenance_hold:{hold.reason}"],
                          "changed": {}, "expires_at": hold.expires_at})

    def tick(self):
        cfg, now = self.cfg, self.clock()
        if not cfg.enabled:
            self.full = {}  # nothing it knew while off can explain a queue later
            self.hold_view = None
            self.write_state(now, [])
            return
        if self.full:
            self.last_full_at = now
        hold = self.read_hold(now)
        service, immediate = self.observe()
        self.log_queue_wait(now)
        reasons = service + immediate
        if reasons:
            self.healthy_since = None
        elif self.healthy_since is None:
            self.healthy_since = now
        if service:
            self.bad_since = self.bad_since if self.bad_since is not None else now
        else:
            self.bad_since = None
        if immediate or (self.bad_since is not None and now - self.bad_since >= cfg.unhealthy_s):
            decision = "off"
        elif self.healthy_since is not None and now - self.healthy_since >= cfg.restore_after_s:
            decision = "on"
        else:
            decision = None
        if hold is not None:
            # A planned window: what it does to the server is expected. Keep the routes, and put them back.
            if decision == "off":
                if self.hold_suppressing != hold:
                    self.hold_suppressing = hold
                    log("maintenance_hold", reason=hold.reason, expires_at=hold.expires_at, suppressed=reasons)
                self.hold_view["suppressed"] = reasons
            decision = "on"
            reasons_for_flip = [f"maintenance_hold:{hold.reason}"]
        else:
            reasons_for_flip = reasons
        if decision and decision != self.desired:
            self.decide(now, decision, reasons_for_flip)
        self.track_full(now)
        self.converge(now)
        self.write_state(now, reasons)

    def converge(self, now):
        """Hold the variables at what was decided; with no decision yet, only look."""
        try:
            current = self.variables.read()
            if self.desired is None:
                self.routes, self.permission, self.error = current, "ok", None
                return
            want = wanted(self.desired, self.cfg.classes, self.cfg.routes, self.cfg.names.label_prefix, self.cfg.labels)
            if self.desired == "on" and self.settled == want and current != want:
                # Someone else changed routes the guard had verified (the off-host
                # guard, a person): that is a flip to Blacksmith, not a fight to win.
                names = sorted(n for n in want if current[n] != want[n])
                self.decide(now, "off", [f"external_change:{','.join(names)}"])
                if self.healthy_since is not None:
                    self.healthy_since = now  # and the healthy window starts again
                want = wanted("off", self.cfg.classes, self.cfg.routes, self.cfg.names.label_prefix)
            routes, changed, errors = self.variables.apply(current, want)
        except GithubError as error:
            self.permission = "forbidden" if error.status in (401, 403) else "error"
            self.error = f"{error} {error.detail}".strip()[:200]
            self.report_failure(now)
            return
        self.routes, self.permission = routes, "ok"
        self.error = "; ".join(f"{k}: {v}" for k, v in sorted(errors.items())) or None
        self.settled = want if self.desired == "on" and not errors else None
        if changed:
            log("routes_changed", direction=(self.pending or {}).get("direction", self.desired), changed=changed)
        if self.pending is not None:
            self.pending["changed"].update(changed)
            if errors:
                self.report_failure(now)
            else:
                self.pending.pop("failure_recorded")
                self.record_flip({**self.pending, "ok": True})
                self.pending = None

    def log_queue_wait(self, now):
        """Per-class queued -> first step, every `queue_wait_log_s`: the price of keeping full classes on the server."""
        if self.queue_wait is None:
            return
        if self.wait_logged_at is not None and now - self.wait_logged_at < self.cfg.queue_wait_log_s:
            return
        self.wait_logged_at = now
        log("queue_wait", windows=self.queue_wait, full=sorted(self.full))

    def decide(self, now, direction, reasons):
        """A health decision: every route."""
        self.desired = direction
        self.settled = None
        self.full = {}
        self.begin_flip(now, direction, reasons)

    def begin_flip(self, now, direction, reasons):
        """Open the flip record the next converge fills in."""
        self.pending = {
            "t": now, "direction": direction, "reasons": reasons[:FLIP_ERRORS_SHOWN],
            "changed": {}, "failure_recorded": False,
        }  # fmt: skip
        log("decision", direction=direction, reasons=reasons)

    def track_full(self, now):
        """Keep a full class's waiting jobs capacity until its queue stays drained; routing is unchanged."""
        cfg, capacity = self.cfg, self.capacity
        for kind in capacity.busy:
            self.busy_at[kind] = now
        # Full until the queue has stayed drained for `capacity_restore_s`: a backlog keeps its waiting jobs as
        # capacity, and one empty view (a scheduler restart before its first reconcile) is no drain.
        self.full = {k: v for k, v in (self.full | capacity.blocked).items()
                     if configured(cfg.classes, k, cfg.routes)
                     and (k in capacity.blocked or now - self.busy_at.get(k, now) < cfg.capacity_restore_s)}

    def report_failure(self, now):
        """A write that did not land is retried every tick; say so once per flip, and
        in the journal again only when the reason changes or a minute has passed."""
        last, at = self.logged_error
        if self.error != last or now - at >= 60:
            self.logged_error = (self.error, now)
            log("converge_failed", direction=self.desired, permission=self.permission, error=self.error)
        if self.pending is not None and not self.pending["failure_recorded"]:
            self.pending["failure_recorded"] = True
            self.record_flip({
                **{k: v for k, v in self.pending.items() if k != "failure_recorded"},
                "ok": False, "error": self.error,
            })  # fmt: skip


# --------------------------------------------------------------- off-host guard

OFFHOST_WORKFLOW = "ci-route-guard.yml"
OFFHOST_REFUSED = 2  # the exit status of an off-host command refused for its config: neither healthy nor stale


class OffhostConfig:
    """What an off-host command reads from its copy of config.json (`--config`). Each property raises a
    RuntimeConfigError naming what is missing, so a command asks only for what it uses."""

    def __init__(self, raw):
        self.raw = raw
        self.names = ci_names.from_config(raw)

    @classmethod
    def load(cls, path):
        if not path:
            raise ci_runtime_config.RuntimeConfigError(
                "missing_config", "pass --config with a copy of the server's config.json")
        try:
            raw = ci_runtime_config.read(path)
        except OSError as error:
            raise ci_runtime_config.RuntimeConfigError(
                "missing_config", f"{path}: {error.strerror or error}") from None
        return cls(raw)

    @property
    def repository(self):
        return ci_runtime_config.repositories(self.raw)[0]

    @property
    def public_url(self):
        url = ci_runtime_config.public_url(self.raw)
        if url is None:
            raise ci_runtime_config.RuntimeConfigError(
                "missing_public_url", "config.json names no public_url to probe")
        return url

    @property
    def routes_off(self):
        """The route variables and the off-host extra routes: every route this guard unsets."""
        _known, routes = ci_runtime_config.route_guard(self.raw)
        if not routes:
            raise ci_runtime_config.RuntimeConfigError(
                "missing_route_variables", "config.json names no route_guard.route_variables to unset")
        return {**routes, **ci_runtime_config.offhost_extra_routes(self.raw)}


def offhost_settings(args, command, *needs):
    """(OffhostConfig, {need: value}) for the `needs` of an off-host command ("repository", "public_url",
    "routes_off"); `--repo` and `--url` stand in for the config's. None, after one log line naming the refusal,
    when the config is missing or lacks one of them."""
    overrides = {"repository": getattr(args, "repo", None), "public_url": getattr(args, "url", None)}
    try:
        offhost = OffhostConfig.load(getattr(args, "config", None))
        values = {need: overrides.get(need) or getattr(offhost, need) for need in needs}
    except (ci_names.NamesError, ci_runtime_config.RuntimeConfigError) as error:
        log(f"{command}_refused", code=error.code, detail=str(error))
        return None
    return offhost, values


def fetch(url, timeout=15, opener=urllib.request.urlopen, user_agent=ci_names.DEFAULT.user_agent):
    """(HTTP status or None, body)."""
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        with opener(request, timeout=timeout) as response:
            return response.status, response.read(1 << 16)
    except urllib.error.HTTPError as error:
        return error.code, b""
    except (OSError, http.client.HTTPException):
        return None, b""


def offhost_probe(base, max_age_s, opener=urllib.request.urlopen, attempts=2, sleep=time.sleep, timeout=15,
                  user_agent=ci_names.DEFAULT.user_agent):
    """(stale, reason) for the server as seen from outside. /health carries the
    scheduler's heartbeat age; where the tunnel does not forward it (404), /healthz
    must at least answer."""
    reason = "unreachable"
    for attempt in range(attempts):
        if attempt:
            sleep(10)
        code, body = fetch(f"{base}/health", timeout, opener, user_agent)
        if code == 200:
            try:
                age = json.loads(body)["heartbeat_age_s"]
                if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age):
                    raise ValueError(age)
            except (KeyError, TypeError, ValueError):
                return True, "health_invalid"
            return age > max_age_s, f"heartbeat_age={age:.0f}s"
        if code == 404:
            code, _ = fetch(f"{base}/healthz", timeout, opener, user_agent)
            if code == 200:
                return False, "healthz_only"
        reason = f"unreachable:{code}"
    return True, reason


def previous_run_failed(repo, workflow, opener=urllib.request.urlopen):
    """Whether the last finished run of this workflow failed (True/False), or None
    when there is none or GitHub did not say. A run fails exactly when its probe
    found the server stale, so this is the first of two consecutive strikes."""
    request = urllib.request.Request(
        f"{github_app.API}/repos/{repo}/actions/workflows/{workflow}/runs?status=completed&per_page=10",
        headers={
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with opener(request, timeout=30) as response:
            runs = json.loads(response.read())["workflow_runs"]
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return None
    current = os.environ.get("GITHUB_RUN_ID")
    for run in runs:
        if str(run.get("id")) != current and run.get("conclusion") in ("success", "failure"):
            return run["conclusion"] == "failure"
    return None


def append_output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as handle:
            for name, value in values.items():
                handle.write(f"{name}={str(value).lower()}\n")


def offhost_probe_command(args, opener=urllib.request.urlopen):
    """Exit 1 when the server looks dead; `confirmed` when the run before it did too. Exit 2, with no output and no
    request, when the config does not say which server to probe (OFFHOST_REFUSED)."""
    settings = offhost_settings(args, "offhost_probe", "repository", "public_url")
    if settings is None:
        return OFFHOST_REFUSED
    offhost, values = settings
    stale, reason = offhost_probe(values["public_url"], args.max_age, opener, user_agent=offhost.names.user_agent)
    previous = previous_run_failed(values["repository"], args.workflow, opener) if stale else None
    confirmed = stale and previous is True
    log("offhost_probe", stale=stale, reason=reason, previous_failed=previous, confirmed=confirmed)
    append_output(stale=stale, confirmed=confirmed)
    return 1 if stale else 0


# GitHub's published REST description of this call lists no variables permission, and
# an unknown name is refused exactly like one the App was not granted. The name the
# permission goes by is the first; the second is the fallback if that is refused.
VARIABLES_PERMISSION_KEYS = ("actions_variables", "variables")


def mint_variables_token(app_id, key_pem, repo, opener=urllib.request.urlopen, jwt=github_app.app_jwt):
    """An installation token for `repo` that can only write its Actions variables.

    `actions/create-github-app-token` cannot do this (it has no input for the
    permission), and leaving the permission out would give the token every
    permission the App has, administration included. So the request always names
    exactly one permission and one repository, and what comes back is checked
    before it is used: a token that carries more is revoked and refused."""
    name = repo.split("/", 1)[1]
    with tempfile.NamedTemporaryFile("w", dir=os.environ.get("RUNNER_TEMP")) as key_file:
        key_file.write(key_pem)  # mkstemp creates it 0600; it is deleted on close
        key_file.flush()
        app = Variables(repo, StaticCredential(jwt(app_id, key_file.name)), opener)
    installation = app.request("GET", f"/repos/{repo}/installation")["id"]
    for key in VARIABLES_PERMISSION_KEYS:
        try:
            reply = app.request(
                "POST",
                f"/app/installations/{installation}/access_tokens",
                {"repositories": [name], "permissions": {key: "write"}},
            )
        except GithubError as error:
            if error.status == 422:  # not granted to this installation, or not its name
                continue
            raise
        token = reply["token"]
        granted = reply.get("permissions") or {}
        repositories = [r.get("name") for r in reply.get("repositories") or []]
        if granted.get(key) != "write" or set(granted) - {"metadata", key} or repositories != [name]:
            Variables(repo, StaticCredential(token), opener).request("DELETE", "/installation/token")
            raise GithubError(None, f"token is broader than asked: {sorted(granted)} on {repositories}")
        return token
    raise GithubError(422, "the installation has not been granted Variables: write")


def offhost_unset_command(args, opener=urllib.request.urlopen, jwt=github_app.app_jwt):
    """Unset every route of the config: `route_guard.route_variables` and `route_guard.offhost_extra_routes`. The
    App's id and key are in CI_APP_ID and CI_APP_PRIVATE_KEY. This is the only write the off-host guard has: it never
    sets a route. Exit 2, with no GitHub request, when the config does not name the repository or its routes."""
    settings = offhost_settings(args, "offhost_unset", "repository", "routes_off")
    if settings is None:
        return OFFHOST_REFUSED
    offhost, values = settings
    repo, routes_off = values["repository"], values["routes_off"]
    app_id, key_pem = os.environ.get("CI_APP_ID"), os.environ.get("CI_APP_PRIVATE_KEY")
    if not app_id or not key_pem:
        log("offhost_unset_failed", detail="CI_APP_ID or CI_APP_PRIVATE_KEY is empty")
        return 1
    try:
        token = mint_variables_token(app_id, key_pem, repo, opener, jwt)
        print(f"::add-mask::{token}", flush=True)  # before anything uses it
        variables = Variables(repo, StaticCredential(token), opener, routes=routes_off)
        routes, changed, errors = variables.apply(
            variables.read(), wanted("off", (), routes_off, offhost.names.label_prefix))
    except GithubError as error:
        log("offhost_unset_failed", status=error.status, detail=error.detail)
        return 1
    except Exception as error:  # noqa: BLE001 - say what failed, never the key or its text
        log("offhost_unset_failed", detail=f"{type(error).__name__} while minting the token")
        return 1
    log("offhost_unset", changed=changed, errors=errors, routes=routes)
    return 1 if errors else 0


# --------------------------------------------------------------------------- CLI


def run(root, config_path, stop):
    cfg = load_config(config_path, root=root)
    guard = Guard(cfg, Variables(cfg.repo, Credential(cfg), routes=cfg.routes))
    log("started", enabled=cfg.enabled, classes=cfg.classes)
    while not stop.is_set():
        try:
            fresh = load_config(config_path, root=root)  # edits apply without a restart
            guard.cfg = fresh
            guard.variables.repo, guard.variables.routes = fresh.repo, dict(fresh.routes)
        except (OSError, ValueError, KeyError) as error:
            log("config_unreadable", error=repr(error)[:200])  # keep the last good one
        try:
            guard.tick()
        except Exception as error:  # noqa: BLE001 - the loop must outlive a bad tick
            log("tick_failed", error=repr(error)[:300])
        stop.wait(guard.cfg.tick_s)
    log("stopped")


def check(root, config_path):
    """One read-only look: what the guard would see, and whether it may write."""
    cfg = load_config(config_path, root=root)
    guard = Guard(cfg, Variables(cfg.repo, Credential(cfg), routes=cfg.routes))
    service, immediate = guard.observe()
    guard.converge(guard.clock())
    print(json.dumps({
        "enabled": cfg.enabled, "classes": list(cfg.classes),
        "service": service, "immediate": immediate, "capacity": guard.capacity.reasons,
        "permission": guard.permission, "error": guard.error, "routes": guard.routes,
    }, indent=2))  # fmt: skip
    return 0


def main(argv=None, opener=urllib.request.urlopen, jwt=github_app.app_jwt):
    """`opener` and `jwt` are what the off-host commands reach GitHub and the public URL with."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "check"):
        command = sub.add_parser(name)
        command.add_argument("--root", default=str(DEFAULT_ROOT))
        command.add_argument("--config", help="default: <root>/config.json")
    # --config is checked by the commands, not by argparse, so that its absence is refused by name.
    config_help = "a copy of the server's config.json (needed)"
    probe = sub.add_parser("offhost-probe")
    probe.add_argument("--config", help=config_help)
    probe.add_argument("--repo", help="default: the config's primary repository")
    probe.add_argument("--url", help="default: the config's public_url")
    probe.add_argument("--workflow", default=OFFHOST_WORKFLOW)
    probe.add_argument("--max-age", type=float, default=HEARTBEAT_MAX_AGE_S, help="seconds of scheduler heartbeat age")
    unset = sub.add_parser("offhost-unset")
    unset.add_argument("--config", help=config_help)
    unset.add_argument("--repo", help="default: the config's primary repository")
    args = parser.parse_args(argv)
    if args.command == "offhost-probe":
        return offhost_probe_command(args, opener)
    if args.command == "offhost-unset":
        return offhost_unset_command(args, opener, jwt)
    root = Path(args.root)
    config_path = args.config or root / "config.json"
    if args.command == "check":
        return check(root, config_path)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    run(root, config_path, stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
