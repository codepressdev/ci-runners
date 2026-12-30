#!/usr/bin/env python3
"""Webhook-driven CI scheduler on fcd: a VM and a runner for every queued server-label job.

Stdlib asyncio, one process. `workflow_job` webhooks (github_app.py's loopback
listener) say what is queued; a full API listing every few minutes catches a
missed delivery. For each queued job whose labels equal a class's labels exactly
it takes a ready VM or asks fcd to `create` one, mints a JIT runner config with the
GitHub App, and `assign`s it. A per-class warm target keeps that many runners
registered and idle ahead of demand, so a job that arrives starts in seconds. A
finished job, a runner exit or a lost VM destroys the VM and removes any
registration left behind. Admission follows the host's measured memory, pressure
and slice usage, never a static reservation. A maintenance hold (`ci-maint hold`,
maintenance_hold.py) stops every create on this host, warm runners included, until it is
released or expires; runners already up keep taking jobs.

Every finished job gets a timeline (queued, vm_ready, runner_online, first_step,
done) and a resource record (peak guest RSS, CPU seconds, disk bytes written) in
`<root>/sched/timelines.jsonl`; `/status.json` on the webhook listener serves the
live view and `/status` the same for people (status_page.py). route_guard.py reads
that view to decide whether the routes stay on the server.
"""

import argparse
import asyncio
import calendar
import collections
import concurrent.futures
from copy import copy as shallow_copy, deepcopy
import dataclasses
import functools
import gzip
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

import capacity
import ci_classes
import ci_names
import ci_runtime_config
import dynamic_admission
import github_app
import host_samples
import host_settings
import live_resources
import maintenance_hold
import placement
import providers
import reclaim_retry
import route_guard
import router_oidc
import status_page

GIB = 1024**3
# There is no module-level class list: a scheduler reads its classes from cfg.classes (ci_classes.py), so a
# configured registry is never ignored. The fast lane is a label, not a size: its VMs are small-class
# VMs that fcd creates from the small snapshot, registered with only the fast label so a regular small job can
# never take one.
DEFAULT_ROOT = Path(ci_names.DEFAULT.root)
PAGE_TIMELINES = 50  # timelines on the /status page
SEED_BYTES = 32 << 20  # tail of timelines.jsonl read at start: a day of jobs, with room
RUNNER_PREFIX = "fc-ci-"  # fcd names a VM's runner fc-ci-<vm id>
RANK = {"queued": 0, "waiting": 0, "pending": 0, "in_progress": 1, "completed": 2}
# Job statuses in which GitHub holds a job back from every runner: "pending" behind a job-level
# concurrency group (`queue: max` keeps a line of them), "waiting" for an environment approval.
# Such a job is not demand: a VM booted for it would sit idle until GitHub lets it go. GitHub says
# nothing at all while it holds one (no delivery when such a job was created, its run listed as
# neither queued nor in progress); the "queued" delivery comes when it is let go, minutes later, with the creation time as its only timestamp.
HELD = ("waiting", "pending")
# Run statuses listed as active. A run with a held job is itself "pending" (or "waiting") and is not in
# the queued or in-progress listing (checked 2026-11-12 on a two-run concurrency group: the second run
# was listed only under status=pending until its job was let go), so without these its held jobs are
# first seen when GitHub lets them go, with their whole hold looking like a wait for a runner.
ACTIVE_RUN_STATUSES = ("queued", "in_progress", *HELD)
# VM states in which a VM is on its way to taking a job.
PIPELINE = ("creating", "ready", "minting", "assigning", "assigned")
CLAIMED = ("minting", "assigning", "assigned")
# oldest_unserved's ordering key for a job of a lower priority than the class's highest: its queue time
# plus this per rank below, so every planner that orders classes by `oldest` (and holds younger ones behind a
# refused older one) puts a higher-priority job first, whatever its age. Far beyond any span between two times.
PRIORITY_SPAN_S = 1e12
SPANS = {
    "queued_to_vm_ready": ("queued", "vm_ready"),
    "vm_ready_to_runner_online": ("vm_ready", "runner_online"),
    "runner_online_to_first_step": ("runner_online", "first_step"),
    "queued_to_first_step": ("queued", "first_step"),
    "first_step_to_done": ("first_step", "done"),
}
# Horizons (seconds) of the queued -> first-step percentiles in /status.json: the
# route guard reads 600, the status page 900 and 86400.
LATENCY_WINDOWS_S = (600, 900, 86400)
# /health's and /status.json's `starts` (Scheduler.starts_view): how often the main loop reads the route guard's state for
# it, and how old the last queue view may get before the loop takes one. A view also notes which jobs GitHub holds back
# (class_queues), so the loop adds none while the guard's poll of /status.json takes one every 15 s.
GUARD_READ_S = 5.0
QUEUE_VIEW_MAX_AGE_S = 60.0
NO_GUARD = {"age_s": None, "stall_mode": None, "stall_since": None}
CLOCK_SKEW_S = 60.0  # a guard state written further ahead of this clock is a bad file
# How many of each window's longest waits /status.json lists (`longest`, ascending): the route guard
# counts the jobs over its threshold among them, so one slow job cannot flip every route (its
# `LONGEST_PUBLISHED`). Below 20 starts a nearest-rank p95 is the single slowest job.
LONGEST_WAITS = 5
RUNNER_HEALTH_WINDOWS_S = (300, *LATENCY_WINDOWS_S)
FAILURE_RUN_GAP_S = capacity.FAILURE_RUN_GAP_S  # when a failure starts a new failure_streak run
# A runner mint (generate-jitconfig) that fails on a transient network error is tried again before the booted VM is
# thrown away: at most MINT_ATTEMPTS calls per VM, waiting MINT_RETRY_S[n] after the (n+1)th failure. Everything
# from the first call to the last answer (calls, waits, a 409's clean-up) fits in MINT_RETRY_BUDGET_S: an attempt
# that could not finish inside it is not started, so a booted VM never idles longer than that on its mint.
MINT_ATTEMPTS = 3
MINT_RETRY_S = (1.0, 3.0)
MINT_RETRY_BUDGET_S = 20.0
# One mint POST's own timeout: a healthy generate-jitconfig answers in well under a second, and a timeout is
# ambiguous anyway (the 409 clean-up covers a runner it did register). Every other request keeps REQUEST_TIMEOUT_S.
MINT_TIMEOUT_S = 8.0
REQUEST_TIMEOUT_S = 30
# What is worth another try: no answer at all (a connect or TLS timeout, a connection reset or closed without a
# response) or a gateway error. Any other answer, a rate limit's included, is GitHub's decision and stands.
MINT_TRANSIENT_STATUSES = (None, 502, 503, 504)
# A plugin fleet that stalls (its optional stalled(), providers.py): the scheduler exits with this status, and
# systemd (Restart=always) starts it again with fresh state. EX_TEMPFAIL: a temporary failure, try again.
STALL_EXIT_CODE = 75
# A stall this soon after a stall exit (sched/stall-exit.json) does not exit again: /health stays 503 and the process
# stays up, for an off-host check or the Auto Scaling group to act on. No restart loop.
STALL_REPEAT_S = 900.0
STALL_RECORD = "stall-exit.json"
# After a stall exit is decided, the normal shutdown gets this long; then the process exits regardless (a worker
# thread stuck in a call is one way a fleet stalls, and would otherwise hold the interpreter's exit).
STALL_EXIT_GRACE_S = 20.0


def log(event, **fields):
    """One JSON line to stderr (journald). Never pass a JIT config or token."""
    print(
        json.dumps({"event": event, **fields}, default=str), file=sys.stderr, flush=True
    )


def labels(kind):
    """A default-registry class's labels."""
    return ci_classes.DEFAULT.labels(kind)


def size_of(kind):
    """The fcd class (VM size) a default-registry class is created as."""
    return ci_classes.DEFAULT.size_of(kind)


def class_of(requested):
    """The default-registry class whose labels equal `requested` (case-insensitive, any order)."""
    return ci_classes.DEFAULT.class_of(requested)


def percentile(sorted_values, pct):
    """Nearest-rank, so the result is a latency some job actually saw."""
    if not sorted_values:
        return None
    rank = (pct * len(sorted_values) + 99) // 100
    return sorted_values[max(rank, 1) - 1]


def parse_time(value):
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


# Job statuses that mean no runner has taken the job yet.
ORPHANABLE = ("queued", "waiting", "pending", "requested")


def parse_job(job, run=None):
    """A workflow_job webhook object or an Actions API job, as one flat record."""
    steps = job.get("steps") or []
    first_step = next(
        (parse_time(s["started_at"]) for s in steps if s.get("started_at")), None
    )
    status = job.get("status")
    if first_step is None and status in ("in_progress", "completed"):
        first_step = parse_time(job.get("started_at"))
    run = run or {}
    return {
        "id": job.get("id"),
        "run_id": job.get("run_id"),
        "run_attempt": job.get("run_attempt") or run.get("run_attempt"),
        "name": job.get("name"),
        "workflow": job.get("workflow_name") or run.get("name"),
        "labels": [str(v) for v in job.get("labels") or []],
        "status": status,
        "conclusion": job.get("conclusion"),
        "runner_id": job.get("runner_id"),
        "runner_name": job.get("runner_name"),
        "queued_at": parse_time(job.get("created_at")),
        "first_step_at": first_step,
        "completed_at": parse_time(job.get("completed_at")),
        "head_repo": (run.get("head_repository") or {}).get("full_name")
        if run
        else None,
        "path": run.get("path"),
        # For the host services' caller lookup (callers.json): the job's ref and the run's event, once GitHub says.
        "head_branch": job.get("head_branch") or run.get("head_branch"),
        "event": run.get("event"),
        "repository_id": (run.get("repository") or {}).get("id"),
        # owner/name of the repository the job belongs to: the run's, or the webhook's (on_webhook). None in a record
        # that does not say, which the scheduler reads as the repository it asked (records and state from before multi-repository serving).
        "repository": (run.get("repository") or {}).get("full_name"),
    }


def span_values(t):
    return {
        name: round(max(0.0, t[end] - t[start]), 3)
        for name, (start, end) in SPANS.items()
        if t.get(start) is not None and t.get(end) is not None
    }


def running_peak(current, reading, pick):
    """`pick` (max or min) of a running value and a new reading; a reading that is not a non-negative number is ignored."""
    if isinstance(reading, bool) or not isinstance(reading, (int, float)) or reading < 0:
        return current
    return int(reading) if current is None else pick(current, int(reading))


def stats(values):
    ordered = sorted(values)
    return {
        "max": ordered[-1],
        "p95": percentile(ordered, 95),
        "p50": percentile(ordered, 50),
    } if ordered else None


# The guest-reported peaks `summarize` adds up (a high percentile of a minimum, guest_available_min_bytes, means little).
GUEST_KEYS = ("guest_anon_peak_bytes", "guest_cache_peak_bytes")


def summarize(records):
    """Resource records grouped by workflow and job name, for right-sizing."""
    groups = {}
    for record in records:
        resources = record.get("resources")
        if not resources:
            continue
        group = groups.setdefault(
            (record.get("workflow") or "", record.get("job_name") or ""),
            collections.defaultdict(list),
        )
        group["jobs"].append(1)
        for key in ("peak_rss_bytes", "cpu_seconds", "disk_written_bytes", "scratch_bytes", *GUEST_KEYS):
            if resources.get(key) is not None:
                group[key].append(resources[key])
    return [
        {
            "workflow": workflow,
            "job_name": name,
            "jobs": len(group["jobs"]),
            **{
                key: stats(group[key])
                for key in ("peak_rss_bytes", "cpu_seconds", "disk_written_bytes")
            },
            # Only jobs that ran with RAM scratch have it; a server without scratch reports what it always did.
            **({"scratch_bytes": stats(group["scratch_bytes"])} if group["scratch_bytes"] else {}),
            # Likewise the guest's own memory accounting, which only the jobs of a build that reads it have.
            **{key: stats(group[key]) for key in GUEST_KEYS if group[key]},
        }
        for (workflow, name), group in sorted(groups.items())
    ]


# ---------------------------------------------------------------- configuration


DEFAULT_WORK_FOLDER = "_work"  # the runner's work folder under its own directory, as every JIT config had it
# Config.work_folder: a relative path without a `..` part, or an absolute path, that is neither the runner's own
# directory (".") nor the root ("/"); no control characters, no leading or trailing space. config.schema.json's
# scheduler.work_folder pattern is this one.
WORK_FOLDER = re.compile(
    r"^(?!/*(?:\.(?:/+|$))*$)(?!\s)(?!(?:.*/)?\.\.(?:/|$))[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f]$")


@dataclasses.dataclass
class Config:
    repo: str
    app: dict
    # config.json `webhook.secret_path` (ci_runtime_config.webhook). None: polling mode (no webhook is delivered; the
    # queued poll below reads every repository's jobs instead, and the listener answers every delivery 404).
    secret_path: str | None
    root: Path
    # config.json `repositories` (ci_runtime_config.py): `repo` is the first; every one may ask /place. There is no
    # default: a hand-built Config without it serves its `repo` alone.
    repositories: tuple = ()
    # Each repository's `priority` and per-class `max_vms` from its `repositories` entry
    # (ci_runtime_config.repository_policies). Unset priorities: the primary above every other, the rest at 0.
    repository_priority: dict = dataclasses.field(default_factory=dict)
    repository_max_vms: dict = dataclasses.field(default_factory=dict)
    # Each repository's per-class `min_vms` floor (ci_runtime_config.repository_floors), clamped to max_vms.
    repository_min_vms: dict = dataclasses.field(default_factory=dict)
    repository_hosted_off: tuple = ()  # entries with `"hosted": false`: /place answers server for them
    router: dict = dataclasses.field(default_factory=placement.validate_config)
    config_path: Path | None = None  # reload only the operator's spill switch per fresh decision
    host: str = "127.0.0.1"
    port: int = 8787
    socket: str = "/run/fcd.sock"
    # The cgroup slice the VMs run in: config.json's names (ci_names.py), unless `scheduler.slice` overrides it.
    slice: str = ci_names.DEFAULT.slice
    # Where the host caches' installer puts their code (config.json's names): /status compares the git mirror's copy of
    # ci_runtime_config.py there with the scheduler's own.
    hostcache_libexec: str = ci_names.DEFAULT.hostcache_libexec
    # Operational timers and thresholds; every one has a SCHED_<NAME> override.
    reconcile_s: float = 300.0
    # A GitHub response can be cut off mid-body (the connection closes early: a 350 KB runs list
    # was, 12 times in 30 minutes, while CI was routed here). A GET is tried github_attempts times,
    # github_retry_s apart and doubling, before it fails; the runs lists are read runs_per_page at
    # a time (a run is about 15 KB, so a page of 100 was up to 1.5 MB).
    github_attempts: int = 4
    github_retry_s: float = 0.5
    runs_per_page: int = 30
    tick_s: float = 1.0
    sample_s: float = 3.0
    orphan_s: float = 180.0
    completed_ttl_s: float = 3600.0
    create_timeout_s: float = 120.0
    assign_timeout_s: float = 240.0
    # An assigned runner is only counted on once GitHub lists it online. One that is still not
    # listed this long after its assign cannot reach GitHub (name resolution, egress), so its VM
    # is replaced instead of being counted as an idle runner while the jobs behind it wait.
    runner_online_s: float = 60.0
    runner_check_s: float = 10.0
    # GitHub's runner listing can report a healthy, connected runner offline for tens of seconds at a
    # time (on two nights all idle fc-ci runners alternated offline/online every ~30 s
    # while jobs still reached them in 2-5 s). One offline reading is not proof: from runner_online_s
    # on, the runner is looked up every runner_check_s and any online reading verifies it; only one
    # still unverified this long after its assign is replaced and counted as never online.
    runner_never_online_s: float = 180.0
    # Repeated successful boots without a reachable runner need a separate circuit breaker:
    # the create/assign failure streak resets before the runner reaches GitHub. The route
    # guard's never-online reason needs 6 in 300 s, which after this backoff (one probe per
    # never_online_backoff_s or more) only the burst before it can reach; keep the two in step.
    never_online_threshold: int = 5
    never_online_backoff_s: float = 300.0
    never_online_backoff_max_s: float = 3600.0
    # Webhooks can be minutes late (GitHub's webhook delivery was 10-20 minutes behind for hours
    # once, and a burst waited for them), so demand is also read directly: the repository's
    # queued and running runs are listed every poll_s (every poll_busy_s while a server job is
    # waiting for a runner or a run of a server workflow is under poll_hot_s old, so its jobs are
    # about to appear, unless the rate limit is under poll_rate_floor), and the jobs of each run
    # that may hold a server job are read when the run changes. Runs of poll_workflows (file names
    # under .github/workflows) are always such runs; any other workflow becomes one the first time
    # a run of it is seen with a server job, and a run of an unknown one is looked at again as it
    # changes for its first poll_young_s seconds (its server jobs may come after a hosted first stage).
    # poll_workflows is optional and empty by default, in both modes: it only seeds the workflows watched closely from
    # their first run, and polling mode's queued poll reads every workflow's jobs anyway.
    poll_s: float = 3.0
    poll_busy_s: float = 0.5
    poll_hot_s: float = 20.0
    poll_rescan_s: float = 2.0
    poll_young_s: float = 120.0
    poll_scan_cap: int = 30
    poll_rate_floor: int = 2000
    poll_workflows: list = dataclasses.field(default_factory=list)
    # The Actions runner's work folder, sent as `work_folder` in every JIT config this scheduler mints: a relative
    # name under the runner's own directory (the default `_work`, as every deployment had before the setting) or an
    # absolute path, which the runner uses as given (it resolves Path.Combine(<runner dir>, work_folder)). A path
    # that must match another runner pool's (build output that bakes in the absolute workspace path, replayed from a
    # shared cache) is set here. The runner creates the folder as the job user when a job starts, so that user must
    # be able to create it. Refused at load (`invalid_work_folder`): anything but such a name or path (empty, a `..`
    # part, the runner directory itself (`.`), the root, control characters, surrounding spaces).
    work_folder: str = DEFAULT_WORK_FOLDER
    # Polling mode only (no `webhook`): every queued_poll_s, every configured repository's queued, running and held
    # runs are listed and all of their jobs read (ETag-conditional: an unchanged answer is a 304, which GitHub does not
    # count), so a queued job of any workflow is seen within one interval. README, "Without a public webhook URL",
    # states the request budget. Webhook mode never runs it.
    queued_poll_s: float = 15.0
    # A "queued" webhook for a job created longer ago than this was delivered late (they normally
    # arrive in seconds): the job has probably started or finished since, and counting it as demand
    # would start a VM for a job that is gone. Its current state is read from GitHub first.
    webhook_stale_s: float = 30.0
    # GitHub hands a queued job to an idle runner with its labels in seconds. One that sat queued beside a
    # verified idle runner this long is held back by GitHub (a matrix's `max-parallel`), and GitHub lets
    # such a job go only when a job of its matrix finishes: until one does, its wait is not unserved.
    held_proof_s: float = 30.0
    destroy_retry_s: float = 2.0
    # callers.json (the host services' guest address -> job lookup) is rewritten on every change and at least this
    # often, so its `written_at` proves the scheduler is alive; the git mirror distrusts it after 120 s.
    callers_heartbeat_s: float = 15.0
    backoff_min_s: float = 1.0
    backoff_max_s: float = 30.0
    mint_concurrency: int = 48
    window: int = 2000
    # Admission: the host's measured state, not a sum of guest sizes.
    mem_reserve_gib: float = 48.0
    # The agents' memory ceiling: a cgroup under /sys/fs/cgroup, for example
    # user.slice/user-1000.slice/user@1000.service/app.slice, whose memory.max caps the agents on this host.
    # Set, admission also reserves what the agents may still claim (memory.max - memory.current) on top of
    # mem_reserve_gib (and dynamic_admission.reserve_gib), refusing with `agent_ceiling`. Optional: unset (None, or an
    # empty string), no cgroup is read, admission is unchanged, and neither the host snapshot nor status.json carries
    # an agent ceiling key. SCHED_AGENT_CEILING_CGROUP overrides it.
    agent_ceiling_cgroup: str | None = None
    mem_psi_max: float = 20.0
    cpu_psi_max: float = 50.0
    max_creating: int = 64
    # What a VM that is still booting is expected to add before MemAvailable shows it.
    charge_gib: dict = dataclasses.field(default_factory=lambda: ci_classes.DEFAULT.defaults("charge_gib"))
    # A VM keeps growing after it is admitted (its job touches guest RAM, and the host never
    # gets it back), so a burst admitted while the VMs were small overran memory.high minutes
    # later, when they all grew at once. Every VM on its way to a job or running one owes
    # `peak - its RSS`. The peak is the peak_quantile of the peak RSS of the VM's job's last
    # peak_job_runs runs when it has peak_min_jobs of them, else of its class's last `window`
    # jobs (a class is bimodal: a small job is 0.5 GiB or 8, so a class-wide figure reserves for
    # the 8 every time); refreshed every peak_refresh_s. A class with fewer than peak_min_jobs
    # such jobs expects peak_default_gib, about its p95. A create waits unless the slice's working
    # set + everything owed + this VM's own peak stays growth_margin_gib under memory.high.
    peak_quantile: int = 90
    peak_min_jobs: int = 20
    peak_job_runs: int = 50
    peak_refresh_s: float = 300.0
    peak_default_gib: dict = dataclasses.field(default_factory=lambda: ci_classes.DEFAULT.defaults("peak_default_gib"))
    growth_margin_gib: float = 12.0
    # What a VM's expected peak is measured in, for the growth above and for dynamic admission's pending
    # memory (dynamic_admission.GROWTH_ESTIMATES). "rss" (the default): host peak RSS, which counts the guest's
    # page cache. "guest_in_use": the guest's own peak in-use memory (VM size less guest_available_min) of the
    # same job's runs, else its class's, wherever that history has peak_min_jobs (dynamic: min_samples) runs that
    # reported it; anywhere else, and for a VM whose guest has sent no statistics for guest_stale_s since its job
    # started, exactly the "rss" figure. A VM about to start is still charged its class's peak RSS (`own`, and
    # dynamic admission's candidate p90). Read at start: a change needs a scheduler restart.
    growth_estimate: str = "rss"
    guest_stale_s: float = 60.0
    # config.json `admission.priority_room` (ci_runtime_config.priority_room): while a higher-priority
    # repository's job is refused for room, no VM is started for a lower-priority repository (its min_vms floor
    # excepted; nothing running is touched). False: admission as before the priority room, the rollback. Read at start.
    priority_room: bool = True
    # A higher-priority job queued longer than this no longer holds lower priorities back: by then the route guard's
    # hosted fallback applies, and a job stuck for another reason must not starve them.
    priority_room_max_wait_s: float = 900.0
    # Enforcement is opt-in at admission.dynamic.classes in the root config.
    dynamic_classes: list = dataclasses.field(default_factory=list)
    dynamic_admission: dict = dataclasses.field(default_factory=lambda: dict(dynamic_admission.DEFAULTS))
    # The fast lane's VMs peak at 1-2 GiB for seconds and give it back, so the growth model (what the
    # other VMs still owe) never holds one back or makes it wait behind a bigger class's held job,
    # while the fleet has fewer than this many fast VMs: the warm target of 2 plus 2 serving jobs.
    # They still obey every host limit. 0: fast waits for room like any class.
    fast_reserve_vms: int = 4
    # RAM scratch (fcd's FCD_SCRATCH): a VM with a scratch drive also owes the host memory its job writes
    # there, which is charged to the VM's cgroup like its guest memory but is not in its RSS. Counted with the
    # growth above, once: the same quantile of what the VM's job (else class) used in its last runs with scratch
    # (`resources.scratch_bytes`), and until a class has peak_min_jobs such runs this much (provisional, about the
    # p90 of the bytes the disk writes of the same jobs came to; measure and set).
    scratch_default_gib: dict = dataclasses.field(default_factory=lambda: ci_classes.DEFAULT.defaults("scratch_default_gib"))
    # Idle registered runners kept per class: a job that arrives starts without a
    # boot or an assign. They are the first thing a burst uses and the last to be cut.
    # `fast` is the lane for jobs that run seconds: its VMs are small-class VMs
    # charged like small ones, expected to peak at 2 GiB (its jobs' p90 peaks are under that;
    # a job's own history replaces it) and to fill 1 GiB of scratch (measured p90 0.2).
    warm: dict = dataclasses.field(default_factory=lambda: ci_classes.DEFAULT.defaults("warm"))
    # The runner classes (config.json `classes`, ci_classes.py): labels, provider, placement class, and
    # the defaults of the per-class settings above. Without the key: today's four Linux classes.
    classes: ci_classes.Registry = dataclasses.field(default_factory=lambda: ci_classes.DEFAULT)
    # Why config.json's `classes` was refused when the scheduler is running its last good registry instead
    # (None: it runs what config.json says). /health and /status.json say so while it lasts.
    classes_refused: str | None = None
    # The listener and fleet settings a capacity provider plugin's machines use (providers.py). The plugin reads
    # its own settings (token issuer, key set, allowed machines) from its config.json entry; these are generic:
    # a plugin's token key set is cached host_jwks_cache_s; a long-poll is held up to host_poll_hold_s; a
    # machine that has not polled for host_lost_after_s is lost; a start the machine has not listed as running
    # host_start_deadline_s after it was queued is dropped. host_auth_slots token checks run at once (more are
    # refused, never queued), each machine may send host_rate_burst requests refilled at host_rate_per_s, and a
    # client socket that stalls for host_request_timeout_s is closed (every request on the listener).
    host_jwks_cache_s: float = 300.0
    host_poll_hold_s: float = 25.0
    host_lost_after_s: float = 60.0
    host_start_deadline_s: float = 180.0
    host_auth_slots: int = 8
    host_rate_per_s: float = 5.0
    host_rate_burst: int = 20
    host_request_timeout_s: float = 60.0
    # Every host_fork_check_s the repository's fork PR workflow setting is read again; remote starts need it off.
    host_fork_check_s: float = 300.0
    # Long-polls parked at once, across all hosts: each holds a listener thread. More are refused with 503.
    host_parked_max: int = 64
    # config.json `providers.plugins`, loaded (providers.load): the capacity provider plugin whose fleet serves the
    # classes of its provider. Empty (the default): no fleet; the scheduler runs its local fcd pool alone.
    plugins: tuple = ()
    # config.json `scorecard.path` (ci_runtime_config.scorecard_path): the hosted-runner comparison the status page
    # and the router's hosted start marks read. None (the default): no such file is read.
    scorecard_path: Path | None = None
    # config.json `router_oidc.audience` (ci_runtime_config.router_audience): this deployment's /place token
    # audience. No default: unset (or refused), every /place request is 401.
    router_audience: str | None = None
    # Each `repositories` entry's `repository_id` and `repository_owner_id` (ci_runtime_config.repository_identities):
    # a /place token must carry them as well as the name. An entry without them is checked by name, with one warning.
    repository_identities: dict = dataclasses.field(default_factory=dict)
    # config.json `public_url` (ci_runtime_config.public_url), read in polling mode only, where /place is served only
    # while it is set. Webhook mode serves /place as it always did.
    public_url: str | None = None
    # The route guard's settings (route_guard.load_config), whose stall rule `starts` answers with. None: the defaults.
    stall_rule: route_guard.Config | None = None
    # config.json `retry` (ci_runtime_config.retry): the automatic re-run of jobs lost to a spot reclaim. None: off.
    retry: dict | None = None

    @property
    def polling(self):
        """No webhook configured: demand is read from GitHub on the queued poll's timer, never delivered."""
        return self.secret_path is None


def stall_rule(path, root):
    """The route guard's settings as the guard itself reads them, guard.env included. None (its defaults) when it would
    refuse them: what /health says of a stall never keeps the scheduler down."""
    try:
        return route_guard.load_config(path, env=route_guard.guard_env(root) or {}, root=root)
    except Exception as error:  # noqa: BLE001 - whatever is wrong with them is the guard's to report
        if getattr(error, "code", None) != "missing_route_variables":  # no route: no guard here
            log("stall_settings_default", error=repr(error)[:200])
        return None


def read_guard_stall(root):
    """(when the route guard last wrote <root>/guard/state.json, its stall_mode, since when its stall switch is on), or
    None when the file is missing or garbled. The guard writes no `stall` block while the mode is off."""
    try:
        state = json.loads((Path(root) / "guard" / "state.json").read_text())
        at, stall = state["at"], state.get("stall", {"mode": "off"})
        mode, since = stall["mode"], stall.get("since") if stall.get("active") is True else None
        if not route_guard.is_number(at) or mode not in route_guard.STALL_MODES:
            return None
        return at, mode, since if route_guard.is_number(since) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return None


def load_config(path, env=None, root=None, importer=None):
    """The Config of config.json at `path`. A configured plugin is imported here (`importer`: providers.load's), so
    one that does not load refuses the start with its PluginError."""
    env = os.environ if env is None else env
    raw = json.loads(Path(path).read_text())
    repositories = ci_runtime_config.repositories(raw)
    try:
        names = ci_names.from_config(raw)
    except ci_names.NamesError as error:
        raise ValueError(str(error)) from None
    priorities, caps = ci_runtime_config.repository_policies(raw)
    try:
        secret_path, port = ci_runtime_config.webhook(raw)
        # Read in polling mode only, where it decides /place: webhook mode loads exactly as before polling mode.
        public_url = ci_runtime_config.public_url(raw) if secret_path is None else None
    except ci_runtime_config.RuntimeConfigError as error:
        raise ValueError(str(error)) from None
    cfg = Config(
        repo=repositories[0],
        repositories=repositories,
        repository_priority=priorities,
        repository_max_vms=caps,
        repository_min_vms=ci_runtime_config.repository_floors(raw),
        repository_hosted_off=ci_runtime_config.repository_hosted_off(raw),
        app=raw["github_app"],
        secret_path=secret_path,
        port=port,
        public_url=public_url,
        root=Path(root or DEFAULT_ROOT),
        config_path=Path(path),
        slice=names.slice,
        hostcache_libexec=names.hostcache_libexec,
    )
    cfg.stall_rule = stall_rule(path, cfg.root)
    plugin_entries = ci_runtime_config.plugins(raw)
    cfg.plugins = (providers.load(plugin_entries) if importer is None
                   else providers.load(plugin_entries, importer=importer))
    cfg.scorecard_path = ci_runtime_config.scorecard_path(raw, cfg.root)
    cfg.repository_identities = ci_runtime_config.repository_identities(raw)
    try:
        cfg.router_audience = ci_runtime_config.router_audience(raw)
    except ci_runtime_config.RuntimeConfigError as error:
        log("router_oidc_config_refused", error=str(error))  # treated as unset: /place refused, local runs
    try:
        cfg.classes = ci_classes.from_config(raw)
    except ValueError as error:
        # A bad registry never replaces the one the scheduler last started with: keep that one
        # (written by serve_forever) and say why. With none saved yet there is nothing to keep.
        last_good = ci_classes.read_last_good(cfg.root / "sched" / ci_classes.LAST_GOOD,
                                              ci_runtime_config.plugin_providers(raw))
        if last_good is None:
            raise ValueError(f"invalid classes: {error}") from None
        log("class_registry_refused", error=str(error), using=ci_classes.LAST_GOOD)
        cfg.classes, cfg.classes_refused = last_good, str(error)
    # A contradictory host.mode refuses the start (controller_mode_local_class, ...); the mode itself needs no setting:
    # a registry without local classes is a controller-only host (Scheduler.controller).
    ci_runtime_config.host_mode(raw, cfg.classes.of_provider(ci_classes.LOCAL))
    for setting in ci_classes.SETTINGS:
        setattr(cfg, setting, cfg.classes.defaults(setting))
    names = cfg.classes.names
    # host.mem_reserve_gib (host_settings.py) is the default reserve; the scheduler section still overrides it.
    try:
        reserve = host_settings.settings(raw)["mem_reserve_gib"]
    except host_settings.HostSettingsError as error:
        raise ValueError(str(error)) from None
    cfg.mem_reserve_gib = reserve
    cfg.dynamic_admission = {**cfg.dynamic_admission, "reserve_gib": reserve}
    section = raw.get("scheduler") or {}
    for field in dataclasses.fields(Config):
        value = getattr(cfg, field.name)
        if field.name in ("repo", "repositories", "repository_priority", "repository_max_vms", "repository_min_vms", "repository_hosted_off", "app", "secret_path", "root", "dynamic_classes", "priority_room", "router", "classes", "classes_refused", "config_path", "plugins", "scorecard_path", "router_audience", "repository_identities", "public_url", "hostcache_libexec", "retry", "stall_rule"):
            continue
        value = section.get(field.name, value)
        override = env.get("SCHED_" + field.name.upper())
        if override not in (None, ""):
            value = (
                {**value, **json.loads(override)}
                if isinstance(value, dict)
                else json.loads(override)
                if isinstance(value, list)
                else override
                if value is None  # an optional text setting (agent_ceiling_cgroup)
                else type(value)(override)
            )
        if isinstance(value, dict):
            value = {**getattr(cfg, field.name), **value}
        setattr(cfg, field.name, value)
    if cfg.agent_ceiling_cgroup is not None and not isinstance(cfg.agent_ceiling_cgroup, str):
        raise ValueError("agent_ceiling_cgroup must be a cgroup path under /sys/fs/cgroup, or unset")
    cfg.agent_ceiling_cgroup = cfg.agent_ceiling_cgroup or None  # an empty string is unset too
    admission_config = raw.get("admission") or {}
    dynamic_config = admission_config.get("dynamic", {}) if isinstance(admission_config, dict) else None
    if not isinstance(dynamic_config, dict):
        raise ValueError("admission.dynamic.classes must be a list of known runner classes")
    cfg.dynamic_classes = dynamic_config.get("classes", [])
    try:
        cfg.priority_room = ci_runtime_config.priority_room(raw)
        cfg.retry = ci_runtime_config.retry(raw)
    except ci_runtime_config.RuntimeConfigError as error:
        raise ValueError(str(error)) from None
    if not math.isfinite(cfg.priority_room_max_wait_s) or cfg.priority_room_max_wait_s < 0:
        raise ValueError("priority_room_max_wait_s must be a number of seconds, 0 or more")
    if (not isinstance(cfg.dynamic_classes, list)
            or any(not isinstance(kind, str) or kind not in names for kind in cfg.dynamic_classes)):
        raise ValueError("admission.dynamic.classes must be a list of known runner classes")
    if set(cfg.charge_gib) != set(names) or not set(cfg.warm) <= set(names):
        raise ValueError("charge_gib needs every class; warm only names classes")
    if set(cfg.peak_default_gib) != set(names):
        raise ValueError("peak_default_gib needs every class")
    if set(cfg.scratch_default_gib) != set(names):
        raise ValueError("scratch_default_gib needs every class")
    if cfg.growth_estimate not in dynamic_admission.GROWTH_ESTIMATES:
        raise ValueError(f"growth_estimate must be one of {', '.join(dynamic_admission.GROWTH_ESTIMATES)}")
    if not math.isfinite(cfg.guest_stale_s) or cfg.guest_stale_s <= 0:
        raise ValueError("guest_stale_s must be a positive number of seconds")
    if (not isinstance(cfg.poll_workflows, list)
            or any(not isinstance(name, str) or not name.strip() for name in cfg.poll_workflows)):
        raise ValueError("invalid_poll_workflows: scheduler.poll_workflows must be a list of workflow file names "
                         "(under .github/workflows), for example [\"ci.yml\"]")
    if not isinstance(cfg.work_folder, str) or not WORK_FOLDER.fullmatch(cfg.work_folder):
        raise ValueError("invalid_work_folder: scheduler.work_folder must be a folder name under the runner's directory "
                         "without `..` (default \"_work\") or an absolute path such as \"/home/runner/_work\", "
                         f"not {cfg.work_folder!r}")
    dynamic_admission.validate_settings(cfg.dynamic_admission)
    cfg.router = placement.validate_config(raw.get("router", {}))
    return cfg


def log_dynamic_admission(cfg):
    """Log the effective dynamic admission settings once at startup. Unknown keys stay merged and
    ignored, as load_config has always done, but are named so a misspelled knob is no longer silent."""
    unknown = sorted(set(cfg.dynamic_admission) - set(dynamic_admission.DEFAULTS))
    if unknown:
        log("dynamic_admission_unknown_keys", keys=unknown)
    settings = dynamic_admission.validate_settings(cfg.dynamic_admission)
    log("dynamic_admission_settings", cpu_reserve_cores=settings["cpu_reserve_cores"],
        max_active_vcpus=settings["max_active_vcpus"])


# ------------------------------------------------------------------- host probes

# The agents' app.slice of every signed-in user, when agent_ceiling_cgroup does not name one.
APP_SLICES = "user.slice/user-*.slice/user@*.service/app.slice"
# Each host sample's pressure of single groups: field -> (pressure file, stall kind), as mem_psi, mem_full_psi and
# io_full_psi are for the whole host. Prefixed ci_ (the VMs' slice) and app_ (the agents').
GROUP_PRESSURE = {"mem_psi": ("memory", "some"), "mem_full_psi": ("memory", "full"), "io_full_psi": ("io", "full")}
NO_GROUP_PRESSURE = {f"{group}_{field}": None for group in ("ci", "app") for field in GROUP_PRESSURE}


class Host:
    """Host usage read straight from procfs and cgroup v2; no helper, no root."""

    def __init__(self, cfg, proc="/proc", cgroup="/sys/fs/cgroup"):
        self.cgroup = Path(cgroup)
        self.slice = Path(cgroup) / cfg.slice
        self.proc = Path(proc)
        # Unset (None or empty): no agent ceiling is read and the snapshot carries none of its keys.
        self.agent_ceiling = Path(cgroup) / cfg.agent_ceiling_cgroup if cfg.agent_ceiling_cgroup else None

    @staticmethod
    def read(path):
        try:
            return Path(path).read_text()
        except OSError:
            return None

    def number(self, name):
        text = (self.read(self.slice / name) or "").strip()
        return int(text) if text.isdigit() else None  # "max" and unreadable are None

    def pressure(self, resource, stall="some"):
        match = re.search(
            rf"^{stall} avg10=([0-9.]+)", self.read(self.proc / "pressure" / resource) or "", re.M
        )
        return float(match.group(1)) if match else None

    def working_set(self):
        """Slice memory the kernel cannot hand back: memory.current less the idle, clean
        page cache of the VM disks, which fills to memory.high however few VMs run. Dirty
        and writeback pages stay in the working set: they must be written before they can
        go, and the host holds ephemeral VM writes dirty for minutes (docs: fcd-disk-io)."""
        current = self.number("memory.current")
        stat = self.read(self.slice / "memory.stat") or ""

        def field(name):
            match = re.search(rf"^{name} (\d+)", stat, re.M)
            return int(match[1]) if match else None

        inactive = field("inactive_file")
        if current is None or inactive is None:
            return current
        busy = (field("file_dirty") or 0) + (field("file_writeback") or 0)
        return max(0, current - max(0, inactive - busy))

    def agent_unclaimed(self):
        """(GiB the agents may still claim under their ceiling, state). memory.max "max" (no ceiling) or a file
        that cannot be read reserves 0 and says so; it never makes admission blind (`unknown_metrics`)."""
        limit = (self.read(self.agent_ceiling / "memory.max") or "").strip()
        current = (self.read(self.agent_ceiling / "memory.current") or "").strip()
        if limit == "max":
            return 0.0, "unlimited"
        if not (limit.isdigit() and current.isdigit()):
            return 0.0, "unreadable"
        return max(0, int(limit) - int(current)) / GIB, "limited"

    def snapshot(self):
        match = re.search(r"^MemAvailable:\s+(\d+) kB", self.read(self.proc / "meminfo") or "", re.M)
        agent = {}
        if self.agent_ceiling is not None:
            unclaimed, state = self.agent_unclaimed()
            agent = {"agent_unclaimed_gib": unclaimed, "agent_ceiling_state": state}
        return {
            "mem_available_gib": int(match.group(1)) / (1 << 20) if match else None,
            "mem_psi": self.pressure("memory"),
            "cpu_psi": self.pressure("cpu"),
            "mem_full_psi": self.pressure("memory", "full"),
            "io_full_psi": self.pressure("io", "full"),
            "slice_raw_current": self.number("memory.current"),
            "slice_current": self.working_set(),
            "slice_high": self.number("memory.high"),
            "slice_max": self.number("memory.max"),
            "slice_peak": self.number("memory.peak"),
            **agent,
        }

    def group_pressure(self):
        """NO_GROUP_PRESSURE's fields: avg10 stall percentages of CI's own slice and of the agents' app.slice (the
        highest, if several users have one). None for a file that is missing or unreadable. For the host samples only:
        no admission decision reads it, so it is not part of snapshot()."""
        try:
            apps = [self.agent_ceiling] if self.agent_ceiling is not None else sorted(self.cgroup.glob(APP_SLICES))
        except OSError:
            apps = []
        out = {}
        for group, scopes in (("ci", [self.slice]), ("app", apps)):
            for field, (resource, stall) in GROUP_PRESSURE.items():
                values = []
                for scope in scopes:
                    try:
                        text = (scope / f"{resource}.pressure").read_text()
                    except (OSError, ValueError):  # ValueError: not text
                        continue
                    match = re.search(rf"^{stall} avg10=(\d+(?:\.\d+)?)\s", text, re.M)
                    if match:
                        values.append(float(match[1]))
                out[f"{group}_{field}"] = max(values, default=None)
        return out

    def usage(self, pid):
        """Peak RSS and bytes written to storage of a VMM process, from /proc/<pid>."""
        out = {"rss_peak": None, "disk_written": None}
        status = self.read(self.proc / str(pid) / "status") or ""
        match = re.search(r"^VmHWM:\s+(\d+) kB", status, re.M)
        if match:
            out["rss_peak"] = int(match.group(1)) * 1024
        match = re.search(r"^write_bytes: (\d+)", self.read(self.proc / str(pid) / "io") or "", re.M)
        if match:
            out["disk_written"] = int(match.group(1))
        return out


class RssFallback(tuple):
    """A fleet entry's job key for a VM whose guest reports are missing or stale: peak_of charges it the peak-RSS
    figure under the guest_in_use estimate. It is the same job (equal and hashed as the plain key)."""


def expected_peaks(cfg, by_class, by_job=None, scratch_by_class=None, scratch_by_job=None,
                   guest_by_class=None, guest_by_job=None):
    """GiB a VM is expected to reach: the cfg.peak_quantile of the peak RSS of recent jobs
    (`by_class`: class -> GiB values; `by_job`: (workflow, job name) -> GiB values). A class with
    fewer than cfg.peak_min_jobs of them expects cfg.peak_default_gib, never less than its boot
    charge, so never 0. A job with fewer is expected to reach what its class does. Pure.

    A VM with RAM scratch also owes what its job writes there, which is not in its RSS: the same quantile of
    the scratch bytes of recent runs that had scratch (`scratch_by_class`, `scratch_by_job`, the same shapes),
    else cfg.scratch_default_gib, under the "scratch" key. It is there only when the histories are given, so
    a scheduler that never sees scratch holds exactly the figures it always did.

    cfg.growth_estimate "guest_in_use", given the guest in-use peaks of the same jobs (`guest_by_class`,
    `guest_by_job`, the same shapes): wherever the figure above comes from a history (the job's, else the
    class's) that has peak_min_jobs guest peaks too, the same quantile of those is used instead, never below the
    boot charge; anywhere else the peak-RSS figure stands. The peak-RSS figures stay under "rss" (peak_of uses
    them for a VM whose guest reports are missing) and the class's under "rss_class" (a new VM's own peak)."""

    def quantile(values):
        values = sorted(values)
        return percentile(values, cfg.peak_quantile) if len(values) >= cfg.peak_min_jobs else None

    # Growth is this host's memory: only the classes fcd runs here have peaks (a remote host admits its own).
    local = cfg.classes.of_provider("local")
    classes = {}
    for kind in local:
        peak = quantile(by_class.get(kind) or ())
        if peak is None:
            peak = cfg.peak_default_gib[kind]
        classes[kind] = max(peak, cfg.charge_gib[kind])
    jobs = {job: peak for job, values in (by_job or {}).items() if (peak := quantile(values))}
    peaks = {"class": classes, "job": jobs}
    if getattr(cfg, "growth_estimate", "rss") == "guest_in_use" and (guest_by_class is not None or guest_by_job is not None):
        guest_classes = dict(classes)
        for kind in local:
            if quantile(by_class.get(kind) or ()) is not None and (guest := quantile((guest_by_class or {}).get(kind) or ())) is not None:
                guest_classes[kind] = max(guest, cfg.charge_gib[kind])
        guest_jobs = {job: guest if (guest := quantile((guest_by_job or {}).get(job) or ())) is not None else peak
                      for job, peak in jobs.items()}
        peaks = {"class": guest_classes, "job": guest_jobs, "rss": peaks, "rss_class": classes}
    if scratch_by_class is not None or scratch_by_job is not None:
        scratch_classes = {}
        for kind in local:
            used = quantile((scratch_by_class or {}).get(kind) or ())
            scratch_classes[kind] = cfg.scratch_default_gib[kind] if used is None else used
        scratch_jobs = {
            job: used for job, values in (scratch_by_job or {}).items() if (used := quantile(values)) is not None
        }
        peaks["scratch"] = {"class": scratch_classes, "job": scratch_jobs}
    return peaks


def peak_of(peaks, kind, job=None):
    if isinstance(job, RssFallback) and "rss" in peaks:
        peaks = peaks["rss"]
    return peaks["job"].get(job) or peaks["class"][kind]


def scratch_of(peaks, kind, job=None):
    """GiB of scratch a VM with a scratch drive is expected to fill; 0 when scratch is not tracked."""
    scratch = peaks.get("scratch")
    if not scratch:
        return 0.0
    return scratch["job"][job] if job in scratch["job"] else scratch["class"][kind]


def growth_owed(fleet, peaks):
    """GiB the fleet has yet to add: what each VM is expected to reach less its RSS now (none
    known yet: none reached), and for a VM with scratch what it is expected to fill less what it has
    (host RAM, charged to the same slice, and counted here once: it is not in the RSS). `fleet`: (class, job,
    RSS in bytes or None) per VM, the job a (workflow, name) pair or None; a fourth item, the scratch bytes
    in use, says the VM has scratch (None or absent: it has none). Pure."""
    owed = 0.0
    for kind, job, rss, *scratch in fleet:
        owed += max(0.0, peak_of(peaks, kind, job) - (rss or 0) / GIB)
        if scratch and scratch[0] is not None:
            owed += max(0.0, scratch_of(peaks, kind, job) - scratch[0] / GIB)
    return owed


def admission(cfg, snap, pending_gib, creating, kind, fleet=None, peaks=None):
    """Why a new VM of this class must wait, or None. Pure.

    `fleet` and `peaks` (see growth_owed and expected_peaks) add the growth check; without them
    only the host's state at this moment counts. An empty fleet is never held back by it: a
    single VM is always admissible, whatever the expected peaks."""
    if (
        snap.get("mem_available_gib") is None
        or snap.get("mem_psi") is None
        or snap.get("cpu_psi") is None
    ):
        return "unknown_metrics"
    charge = cfg.charge_gib[kind]
    if creating >= cfg.max_creating:
        return "starting_limit"
    if snap["mem_available_gib"] < cfg.mem_reserve_gib + pending_gib + charge:
        return "available_memory"
    # What the agents may still claim under their ceiling is not free for a VM. Absent unless
    # cfg.agent_ceiling_cgroup is set, and 0 when the ceiling is unlimited or unreadable.
    agent = snap.get("agent_unclaimed_gib") or 0
    if agent and snap["mem_available_gib"] < cfg.mem_reserve_gib + pending_gib + charge + agent:
        return "agent_ceiling"
    if snap["mem_psi"] >= cfg.mem_psi_max:
        return "memory_pressure"
    if snap["cpu_psi"] >= cfg.cpu_psi_max:
        return "cpu_pressure"
    limit = snap.get("slice_high") or (
        snap["slice_max"] * 0.9 if snap.get("slice_max") else None
    )
    current = snap.get("slice_current")
    if limit and current is not None and current + (pending_gib + charge) * GIB >= limit:
        return "slice_high"
    if fleet and peaks and limit and current is not None:
        own = max(peaks.get("rss_class", peaks["class"])[kind], charge)  # a new VM owes its whole expected peak
        ceiling = limit - cfg.growth_margin_gib * GIB
        if current + (growth_owed(fleet, peaks) + own) * GIB > ceiling:
            return "slice_growth"
    return None


RESOURCE_REFUSALS = frozenset((
    "slice_growth", "available_memory", "memory_pressure", "cpu_pressure", "slice_high",
    "slice_max", "cpu_idle", "cpu_vcpu_cap", "io_pressure", "disk_write", "memory_start_budget", "agent_ceiling",
))


@dataclasses.dataclass(frozen=True)
class PriorityEntry:
    """What one create of a class would serve, for plan_creates' priority room: `rank` is its repository's
    (Scheduler.rank, 0 the highest); `floor`, a job its repository's min_vms puts first, never held; `trigger`, a job
    queued no longer than scheduler.priority_room_max_wait_s ago, whose refusal holds lower ranks (a warm target or
    an older job never does: a job stuck for another reason must not starve the rest)."""

    repository: str
    rank: int
    floor: bool = False
    trigger: bool = False


class PriorityRoom:
    """plan_creates' bookkeeping for the priority room: which entry each class's next create serves, the
    highest rank refused for room so far this round, and what was held for it."""

    def __init__(self, queues):
        self.queues = {kind: list(entries) for kind, entries in queues.items()}
        self.next = collections.Counter()  # class -> entries served by this round's creates so far
        self.refused_rank = None  # the highest priority (lowest rank) of a triggering job refused for room
        self.deferring = True
        self.held = collections.Counter()  # (repository, class) -> creates held

    def entry(self, kind):
        entries = self.queues.get(kind, ())
        return entries[self.next[kind]] if self.next[kind] < len(entries) else None

    def remaining(self, kind, count=None):
        start = self.next[kind]
        return self.queues.get(kind, [])[start:None if count is None else start + count]

    def lower(self, entry, rank):
        return entry is not None and not entry.floor and rank is not None and entry.rank > rank

    def holds(self, kind):
        return self.lower(self.entry(kind), self.refused_rank)

    def defers(self, kind, missing):
        """Whether `kind`'s next create would serve a lower priority than a triggering job another class, still
        wanting a VM this round, has yet to be planned for: that one goes first, so it is never left without room."""
        entry = self.entry(kind)
        if not self.deferring or entry is None or entry.floor:
            return False
        ahead = [other.rank for other_kind, count in missing.items() if other_kind != kind and count > 0
                 for other in self.remaining(other_kind, count) if other.trigger]
        return self.lower(entry, min(ahead, default=None))

    def refused(self, kind, count):
        """`kind` was refused for room with `count` creates still wanted: its triggering jobs hold lower ranks from
        now on, and its own lower-priority entries behind them count as held for them too."""
        ranks = [entry.rank for entry in self.remaining(kind) if entry.trigger]
        if ranks:
            self.refused_rank = min(ranks + ([] if self.refused_rank is None else [self.refused_rank]))
            self.hold(kind, count)

    def hold(self, kind, count):
        for entry in self.remaining(kind, count):
            if self.lower(entry, self.refused_rank):
                self.held[(entry.repository, kind)] += 1

    def served(self, kind):
        self.next[kind] += 1

    def held_view(self):
        return [{"repository": repository, "class": kind, "count": count}
                for (repository, kind), count in sorted(self.held.items())]


def plan_creates(cfg, snap, wanted, oldest, fleet, booting, peaks, scratch=(), scratch_out=None, candidate=None,
                 priority=None, held_out=None):
    """The classes to create a VM for, in order, and the reasons that stopped the rest. Pure.

    `wanted`: class -> VMs short; `oldest`: class -> when its oldest job still without a VM was
    queued (absent: only the warm target wants a VM); `fleet`: (class, job, RSS) as for growth_owed;
    `booting`: the class of each VM still being created. One create per class per round, so a
    flood of small jobs cannot starve a large one, the class whose job has waited longest first.
    When the growth reserve has no room for that job's VM, nothing younger takes the room that
    frees up (a smaller class, or a warm VM no job asked for yet), or small VMs would keep
    filling it and the larger class would wait for ever.

    The fast class is the exception while the fleet has fewer than cfg.fast_reserve_vms fast VMs (its
    reserve): it is planned first, whatever its oldest job, and neither the hold nor the growth check
    stops it, as a fast VM peaks at 1-2 GiB for seconds. It still obeys every other limit, and its VMs stay in
    `fleet`, so the other classes see what they use. Past the reserve it is planned like any class.

    `scratch`: the classes whose VMs can have a RAM scratch drive. Scratch never changes which VMs are
    created: that is decided first, without it, exactly as if there were none; then each create that can
    keep scratch does if what it is expected to fill still fits below the ceiling with every other
    guest's growth (grant_scratch), and `scratch_out`, if given, gets one True/False per create, in order.
    A VM the host cannot spare the RAM for is created without, never held back for it.

    An optional `candidate(kind, hard_reason, legacy_reason, creates)` callback returns
    (refusal reason, resource fairness hold). The hard reason excludes only legacy growth; `creates` is
    the already planned prefix, so dynamic reservations include every earlier new VM.
    Without the callback this is the unchanged legacy planner.

    An optional `priority` (Scheduler.priority_room_queues): class -> the PriorityEntry each of its next creates
    would serve, in order. With it, once a higher-priority repository's job is refused for room (a RESOURCE_REFUSALS
    reason, or the growth hold above), no create in any class goes to a lower-priority repository's job or warm
    target for the rest of the round (all classes share the host's memory and CPU), and a create for a lower-priority
    entry waits while a class with a higher-priority job still has its turn ahead in the round. A repository's floor
    (min_vms) entries are never held. A held class is not a refusal: `held_out`, if given, gets one
    {repository, class, count} per held repository and class, counting too the lower-priority creates the refused
    class itself had behind its higher-priority job. Without `priority` nothing here changes.
    """
    missing, fleet, booting = dict(wanted), list(fleet), list(booting)
    creates, refused, hold, first = [], [], None, len(fleet)
    room = PriorityRoom(priority) if priority is not None else None
    # The fast reserve is planned first: the host's limits apply (admission is given no fleet, so it makes no
    # growth check) and the growth hold cannot stop it. Whatever fast still wants past the reserve is planned below.
    # The priority room applies here too: a fast create for a lower priority after a higher-priority job was
    # refused is held, and a higher-priority fast job refused for room holds every lower priority for the round.
    while missing.get("fast", 0) > 0 and sum(1 for entry in fleet if entry[0] == "fast") < cfg.fast_reserve_vms:
        if room is not None and room.holds("fast"):
            room.hold("fast", missing["fast"])
            missing["fast"] = 0
            break
        resource_hold = False
        reason = admission(cfg, snap, sum(cfg.charge_gib[k] for k in booting), len(booting), "fast")
        if candidate is not None:
            reason, resource_hold = candidate("fast", reason, reason, creates)
        if reason:
            refused.append(reason)
            if room is not None and (reason in RESOURCE_REFUSALS or resource_hold):
                room.refused("fast", missing["fast"])
            missing["fast"] = 0
        else:
            creates.append("fast")
            fleet.append(("fast", None, None))
            booting.append("fast")
            missing["fast"] -= 1
            if room is not None:
                room.served("fast")
    order = sorted(missing, key=lambda kind: (oldest.get(kind, float("inf")), cfg.classes.names.index(kind)))
    while any(count > 0 for count in missing.values()):
        progressed = False
        for kind in [k for k in order if missing[k] > 0]:
            if room is not None:
                if room.defers(kind, missing):
                    continue  # a higher-priority job of another class plans first; this class's turn comes back
                if room.holds(kind):
                    room.hold(kind, missing[kind])
                    missing[kind], progressed = 0, True
                    continue
            progressed = True
            resource_hold = False
            if hold is not None and oldest.get(kind, float("inf")) >= hold[0]:
                reason = hold[1]
            else:
                reason = admission(
                    cfg, snap, sum(cfg.charge_gib[k] for k in booting), len(booting), kind,
                    fleet, peaks,
                )  # fmt: skip
                if candidate is not None:
                    hard = admission(cfg, snap, sum(cfg.charge_gib[k] for k in booting), len(booting), kind)
                    reason, resource_hold = candidate(kind, hard, reason, creates)
            if reason:
                refused.append(reason)
                if room is not None and (reason in RESOURCE_REFUSALS or resource_hold):
                    room.refused(kind, missing[kind])
                missing[kind] = 0
                if kind in oldest and (reason == "slice_growth" or resource_hold):
                    if candidate is None:
                        hold = (min((hold[0] if hold else None) or oldest[kind], oldest[kind]), "slice_growth")
                    elif hold is None or oldest[kind] < hold[0]:
                        hold = (oldest[kind], reason)
            else:
                creates.append(kind)
                fleet.append((kind, None, None))
                booting.append(kind)
                missing[kind] -= 1
                if room is not None:
                    room.served(kind)
        if room is not None and not progressed:
            room.deferring = False  # every class left was waiting on another: plan them as without deferral
    if room is not None and held_out is not None:
        held_out.extend(room.held_view())
    if scratch_out is not None:
        scratch_out.extend(grant_scratch(cfg, snap, fleet, first, creates, peaks, scratch))
    return creates, refused


def grant_scratch(cfg, snap, fleet, first, creates, peaks, scratch):
    """Which of `creates` (the entries of `fleet` from `first` on, in order) are given scratch: those of a class
    in `scratch` for which `current + everything owed` still stays below the growth ceiling with the
    scratch they are expected to fill added, one at a time in the order of the creates (the oldest job's first).
    Without a limit or a reading there is nothing to protect and every one of them is. Grants are written into
    `fleet`, so the caller's later arithmetic sees them. Pure but for that."""
    limit = snap.get("slice_high") or (snap["slice_max"] * 0.9 if snap.get("slice_max") else None)
    current = snap.get("slice_current")
    ceiling = limit - cfg.growth_margin_gib * GIB if limit else None
    granted = []
    for index, kind in enumerate(creates):
        if kind not in scratch:
            granted.append(False)
            continue
        entry = (*fleet[first + index][:3], 0)  # it holds none yet and owes what its job is expected to fill
        trial = [*fleet[: first + index], entry, *fleet[first + index + 1 :]]
        if ceiling is not None and current is not None and peaks and current + growth_owed(trial, peaks) * GIB > ceiling:
            granted.append(False)
        else:
            fleet[first + index] = entry
            granted.append(True)
    return granted


# ---------------------------------------------------------------------- clients


class FcdError(capacity.ProviderError):
    """An fcd request that failed: `code` is fcd's error (or unavailable/timeout)."""


class FcdClient:
    """One connection per request: closing it cancels fcd's work on that request,
    so a timeout here never leaves a half-made VM behind."""

    def __init__(self, path):
        self.path = path

    async def call(self, op, timeout, **fields):
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.path, limit=1 << 23), 5
            )
        except (OSError, asyncio.TimeoutError) as error:
            raise FcdError("unavailable", error) from None
        try:
            writer.write(json.dumps({"op": op, **fields}).encode() + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout)
        except asyncio.TimeoutError:
            raise FcdError("timeout", op) from None
        except (OSError, ValueError) as error:
            raise FcdError("unavailable", error) from None
        finally:
            writer.close()
        if not line:
            raise FcdError("unavailable", "connection closed before a reply")
        reply = json.loads(line)
        if not reply.get("ok"):
            raise FcdError(reply.get("error", "internal"), reply.get("detail", ""))
        return reply


# Everything that can go wrong between sending a request and having its body parsed. A response
# cut off mid-body is http.client.IncompleteRead, which is an HTTPException, not an OSError.
TRANSPORT_ERRORS = (OSError, ValueError, http.client.HTTPException, EOFError, zlib.error)


class GithubError(Exception):
    """`path` is the request's URL path and query (never a header, so never the token)."""

    def __init__(self, status, detail="", path=None, reset_at=None):
        super().__init__(f"GitHub {status}" + (f" {path}" if path else ""))
        self.status, self.detail, self.path = status, str(detail)[:300], path
        self.reset_at = reset_at  # a rate-limit answer: when GitHub takes requests again (epoch seconds); else None

    @property
    def ambiguous(self):
        """The request may have succeeded: no answer, or a server error."""
        return self.status is None or self.status >= 500


class RateLimit:
    """When the App installation's rate limit lets requests through again (epoch seconds), as GitHub last said, and
    how many holds have begun. Every repository's client and every reader thread updates it, under its lock, so a
    shorter reset never replaces a longer one."""

    def __init__(self):
        self.until = None
        self.holds = 0  # holds begun: an answer that limited requests while none was in force
        self.lock = threading.Lock()

    def note(self, reset_at, now):
        if reset_at is None:
            return
        with self.lock:
            new = self.until is None or self.until <= now
            if self.until is None or reset_at > self.until:
                self.until = reset_at
            if new:
                self.holds += 1  # a new hold, even one that ends before the scheduler next looks; `until` is set first

    def holding(self, now):
        until = self.until
        return until is not None and now < until

    def snapshot(self):
        """(holds begun, reset) read together, never half-way through a note from another thread."""
        with self.lock:
            return self.holds, self.until


class GitHub:
    """Blocking REST client authenticated as the App installation."""

    work_folder = DEFAULT_WORK_FOLDER  # every mint's `work_folder`; __init__ sets Config.work_folder

    def __init__(self, cfg, opener=urllib.request.urlopen, now=time.time, sleep=time.sleep):
        self.repo, self.opener, self.now, self.sleep = cfg.repo, opener, now, sleep
        # When GitHub takes requests again after its last rate-limit answer (epoch seconds; None: never limited). One
        # object for every repository's client: the installation's token, so its limit, is theirs together.
        self.limit = RateLimit()
        # Polling mode: while limited, a request is refused here (GithubError 429) instead of being sent, the token's
        # own requests (its mint) included. Webhook mode sends every request as it always did.
        self.hold_while_limited = cfg.polling
        token_opener = opener
        if self.hold_while_limited:
            def token_opener(request, timeout=None):
                self.held(urllib.parse.urlsplit(request.full_url).path)
                return opener(request, timeout=timeout)
        self.token = github_app.AppToken(cfg.app, cfg.repo, token_opener, now)
        self.attempts, self.retry_s = max(1, cfg.github_attempts), cfg.github_retry_s
        self.runs_per_page = cfg.runs_per_page
        self.classes = cfg.classes
        self.work_folder = cfg.work_folder
        self.memo = {}  # path -> (ETag, parsed body, last used)
        self.rate_remaining = None  # from the last response that said
        # {"last": {"status", "path", "detail", "at"}}: the last request that failed, for the scheduler_stall line.
        # One dict for every repository's client (for_repository copies the reference).
        self.errors = {"last": None}
        self.unreadable_runs = set()  # runs whose job listing failed in the last active_jobs()

    def for_repository(self, repository):
        """The same client for another configured repository: one installation token (no `repositories` scope, so it
        covers every repository the App is installed on), one memo and one opener. Its own `repo` and listings."""
        if repository == self.repo:
            return self
        sibling = shallow_copy(self)
        sibling.repo, sibling.unreadable_runs = repository, set()
        return sibling

    def request(self, method, path, body=None, memo=False, deadline=None):
        """`memo`: a GET sent with the last answer's ETag. An unchanged answer is a 304, which GitHub
        does not count against the rate limit, and the remembered body is returned.
        A GET whose answer never fully arrived (no reply, a 5xx, a body cut off mid-way) is tried
        again after a backoff; any other request may already have taken effect, so it is not.
        `deadline` (self.now() seconds): the request is sent once and must be answered by then (the
        scheduler's mint budget); None waits up to REQUEST_TIMEOUT_S, as every other request does."""
        attempts = self.attempts if method == "GET" and deadline is None else 1
        for attempt in range(attempts):
            try:
                return self.send(method, path, body, memo, deadline)
            except GithubError as error:
                if not error.ambiguous or attempt == attempts - 1:
                    raise
                log("github_retry", path=path, attempt=attempt + 1, status=error.status,
                    detail=error.detail)  # fmt: skip
                self.sleep(self.retry_s * 2**attempt)

    def rate_limit_reset(self, status, headers, detail):
        """When a 403 or 429 answer says the rate limit lets requests through again (epoch seconds), or None when it
        is not a rate-limit answer: the primary limit's x-ratelimit-reset once x-ratelimit-remaining is 0, a secondary
        limit's retry-after, else a minute for a secondary limit that names no time (GitHub's advice)."""
        if status not in (403, 429):
            return None
        headers = headers or {}
        retry_after = headers.get("retry-after")
        if retry_after is not None and str(retry_after).isdigit():
            return self.now() + int(retry_after)
        if str(headers.get("x-ratelimit-remaining")) == "0" and headers.get("x-ratelimit-reset") is not None:
            try:
                return float(headers.get("x-ratelimit-reset"))
            except ValueError:
                pass
        text = detail.decode("utf-8", "replace") if isinstance(detail, bytes) else str(detail)
        return self.now() + 60 if status == 429 or "rate limit" in text.lower() else None

    def held(self, path):
        """Polling mode: refuse a request while a rate-limit hold is in force, checked just before it would be sent."""
        if self.hold_while_limited and self.limit.holding(self.now()):
            raise GithubError(429, "rate limited: held until the reset", path, reset_at=self.limit.until)

    def send(self, method, path, body, memo, deadline=None):
        cached = self.memo.get(path) if memo else None
        for attempt in range(2):
            self.held(path)  # (the token's own mint requests are checked by its opener)
            token = self.token.get()
            # Measured after the token, which a refresh can take time to get: a deadline counts that time too.
            timeout = REQUEST_TIMEOUT_S if deadline is None else deadline - self.now()
            if timeout <= 0:
                raise GithubError(None, "not sent: its time budget is spent", path)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Accept-Encoding": "gzip",  # a runs list is 375 KB plain and 41 KB compressed
                "X-GitHub-Api-Version": "2022-11-28",
            }
            if cached:
                headers["If-None-Match"] = cached[0]
            self.held(path)  # a hold that began while the token was minted, or after a 401, still stops it
            request = urllib.request.Request(
                github_app.API + path,
                data=None if body is None else json.dumps(body).encode(),
                method=method,
                headers=headers,
            )
            try:
                with self.opener(request, timeout=timeout) as response:
                    raw = response.read()
                    seen = getattr(response, "headers", None) or {}
                    if seen.get("x-ratelimit-remaining") is not None:
                        self.rate_remaining = int(seen["x-ratelimit-remaining"])
                        if self.rate_remaining == 0 and self.hold_while_limited:
                            self.limit.note(self.rate_limit_reset(403, seen, ""), self.now())  # the next one would be refused
                    etag = seen.get("etag")
                    if raw and seen.get("content-encoding") == "gzip":
                        raw = gzip.decompress(raw)
                parsed = json.loads(raw) if raw else None
                if memo and etag:
                    self.memo[path] = (etag, parsed, self.now())
                return parsed
            except urllib.error.HTTPError as error:
                if error.code == 304 and cached:
                    self.memo[path] = (cached[0], cached[1], self.now())
                    return cached[1]
                if error.code == 401 and attempt == 0:
                    self.token.expires_at = 0  # expired early: mint a new token
                    continue
                try:
                    detail = error.read()
                except TRANSPORT_ERRORS:
                    detail = error.reason
                reset_at = self.rate_limit_reset(error.code, getattr(error, "headers", None), detail)
                self.limit.note(reset_at, self.now())
                self.note_error(error.code, path, detail)
                raise GithubError(error.code, detail, path, reset_at=reset_at) from None
            except TRANSPORT_ERRORS as error:
                self.note_error(None, path, repr(error))
                raise GithubError(None, repr(error), path) from None

    def note_error(self, status, path, detail):
        text = detail.decode("utf-8", "replace") if isinstance(detail, bytes) else str(detail)
        self.errors["last"] = {"status": status, "path": path.split("?", 1)[0], "detail": text[:200], "at": self.now()}

    def pages(self, path, key, memo=False, per_page=100, deadline=None):
        joiner = "&" if "?" in path else "?"
        values = []
        for page in range(1, 51):
            chunk = self.request("GET", f"{path}{joiner}per_page={per_page}&page={page}", memo=memo,
                                 **({} if deadline is None else {"deadline": deadline}))[key]
            values += chunk
            if len(chunk) < per_page:
                break
        return values

    def forget_memo(self, older_than):
        """Drop remembered answers nobody has asked for in `older_than` seconds."""
        for path, (_etag, _body, used) in list(self.memo.items()):
            if self.now() - used > older_than:
                self.memo.pop(path, None)

    def mint(self, name, kind, extra_labels=(), timeout=None):
        """A JIT runner config for `name`: (encoded config, runner id). `timeout`: seconds the one POST may take."""
        reply = self.request(
            "POST",
            f"/repos/{self.repo}/actions/runners/generate-jitconfig",
            {
                "name": name,
                "runner_group_id": 1,
                "labels": self.classes.labels(kind) + list(extra_labels),
                "work_folder": self.work_folder,
            },
            **({} if timeout is None else {"deadline": self.now() + timeout}),
        )
        return reply["encoded_jit_config"], reply["runner"]["id"]

    def runners(self, timeout=None):
        """Every registered runner. `timeout`: seconds the whole listing may take, each page sent once."""
        deadline = None if timeout is None else self.now() + timeout
        return self.pages(f"/repos/{self.repo}/actions/runners", "runners", deadline=deadline)

    def delete_runner(self, runner_id, timeout=None):
        try:
            self.request("DELETE", f"/repos/{self.repo}/actions/runners/{runner_id}",
                         **({} if timeout is None else {"deadline": self.now() + timeout}))
        except GithubError as error:
            if error.status != 404:  # already gone is the goal
                raise

    def run(self, run_id):
        return self.request("GET", f"/repos/{self.repo}/actions/runs/{run_id}")

    def fork_pr_workflows(self):
        """Whether fork pull requests' workflows can run in this repository: always (True) for a public one, where
        GitHub runs them for anyone; for a private or internal one its fork PR workflow setting (the App's
        administration permission reads it). Anything but a boolean is returned as is, and the caller refuses on it."""
        repository = self.request("GET", f"/repos/{self.repo}") or {}
        if repository.get("private") is not True:
            return True
        reply = self.request("GET", f"/repos/{self.repo}/actions/permissions/fork-pr-workflows-private-repos")
        return (reply or {}).get("run_workflows_from_fork_pull_requests")

    def job(self, job_id):
        try:
            job = self.request("GET", f"/repos/{self.repo}/actions/jobs/{job_id}")
        except GithubError as error:
            if error.status == 404:
                return None
            raise
        run = self.run(job["run_id"]) or {}
        rec = parse_job(job, run)
        # Once: after a GitHub Actions outage, jobs of runs that had already completed stayed
        # "queued" on GitHub for hours. No runner can ever take one, yet each was kept as queued
        # demand: it held an idle VM and read as hours of queue age. A job that has not started
        # in a run GitHub calls completed is finished: record it as cancelled, as GitHub would.
        if rec["status"] in ORPHANABLE and run.get("status") == "completed":
            log("job_orphaned", job=rec["id"], run=rec["run_id"], status=rec["status"])
            rec = {**rec, "status": "completed", "conclusion": "cancelled",
                   "completed_at": parse_time(run.get("updated_at")) or rec["completed_at"]}
        return rec

    def active_runs(self):
        """Every queued, running or held run of the repository, newest listing: one cheap call per
        ACTIVE_RUN_STATUSES (each a 304 while nothing changed), made together. Fields used: id,
        run_attempt, status, path, created_at, updated_at, name, head_repository."""
        with concurrent.futures.ThreadPoolExecutor(len(ACTIVE_RUN_STATUSES)) as pool:
            lists = pool.map(
                lambda status: self.pages(
                    f"/repos/{self.repo}/actions/runs?status={status}",
                    "workflow_runs",
                    memo=True,
                    per_page=self.runs_per_page,
                ),
                ACTIVE_RUN_STATUSES,
            )
            return list({run["id"]: run for chunk in lists for run in chunk}.values())

    def run_jobs(self, run):
        """The latest attempt's jobs of one run, as flat records (a 304 while the run is unchanged)."""
        return [
            parse_job(job, run)
            for job in self.pages(
                f"/repos/{self.repo}/actions/runs/{run['id']}/jobs?filter=latest", "jobs", memo=True
            )
        ]

    def active_jobs(self):
        """Every job of this repository's queued, running or held runs, as flat records. Each page is
        ETag-conditional like the polls' (same paths): a page the polls have just read, or this
        listing's own earlier try read before another page failed, is a free 304."""
        jobs, self.unreadable_runs = self.listed_jobs()
        return jobs

    def queued_jobs(self):
        """Polling mode's read: the same listing as active_jobs (the same requests, so the same free 304s), without
        touching the reconcile's `unreadable_runs`. A run whose jobs could not be read is read again next time."""
        return self.listed_jobs()[0]

    def listed_jobs(self):  # -> (job records, ids of the runs whose job listing failed)
        runs = {}
        for status in ACTIVE_RUN_STATUSES:
            for run in self.pages(
                f"/repos/{self.repo}/actions/runs?status={status}",
                "workflow_runs",
                memo=True,
                per_page=self.runs_per_page,
            ):
                runs[run["id"]] = run
        # One run whose job listing GitHub cannot serve (a 5xx on that run alone, seen for a
        # Web E2E run) must not fail the whole listing: that left the reconcile
        # stale for good and the route guard sent every class to Blacksmith. Its jobs are left
        # as they were (webhooks still update them) and listed in `unreadable_runs`. When
        # every run fails, GitHub itself is down: raise as before.
        jobs, unreadable = [], set()
        for run in runs.values():
            try:
                listed = self.pages(
                    f"/repos/{self.repo}/actions/runs/{run['id']}/jobs?filter=latest", "jobs", memo=True
                )
            except GithubError as error:
                if not error.ambiguous:
                    raise
                unreadable.add(run["id"])
                log("run_jobs_unreadable", run=run["id"], error=repr(error)[:200])
                continue
            jobs += [parse_job(job, run) for job in listed]
        if len(runs) > 1 and len(unreadable) == len(runs):
            raise GithubError(None, "every run's job listing failed", f"/repos/{self.repo}/actions/runs")
        return jobs, unreadable


# ---------------------------------------------------------------------- state


@dataclasses.dataclass
class Job:
    id: int
    kind: str
    seen_at: float
    run_id: int | None = None
    run_attempt: int | None = None
    name: str | None = None
    workflow: str | None = None
    status: str = "queued"
    conclusion: str | None = None
    trusted: bool | None = None
    tools_required: bool = False
    # When the job became a runner's to take: GitHub's creation time, or, for a job GitHub held
    # back (HELD), when it let it go (`released_at`). Queue ages and waits are counted from it.
    queued_at: float | None = None
    created_at: float | None = None  # GitHub's creation time
    released_at: float | None = None
    first_status: str | None = None  # the status the scheduler first saw it in
    first_step_at: float | None = None
    completed_at: float | None = None
    runner_name: str | None = None
    head_branch: str | None = None  # GitHub's head_branch for the job's run, once reported
    event: str | None = None  # the run's event (push, pull_request, ...), once a run listing or lookup says
    repository: str | None = None  # owner/name (config.json spelling) it belongs to; set by observe
    vm: "Vm | None" = None
    recorded_at: float | None = None
    start_counted: bool = False  # its queued -> first-step wait is in Scheduler.starts
    # Seconds it sat queued while a verified idle runner that could take it was there, between two
    # queue_view observations (a matrix's `max-parallel` sends every job "queued" and holds some back):
    # GitHub's hold, not a wait for the server. `covered_t` is the last observation that saw it covered.
    held_s: float = 0.0
    covered_t: float | None = None
    # The re-run of a job lost to a spot reclaim (reclaim_retry.py): launched on-demand, and its timeline names the call.
    retry: bool = False
    reclaim_retry: dict | None = None


@dataclasses.dataclass
class Vm:
    kind: str
    created_t: float
    id: str | None = None
    provider: str = "local"  # the capacity provider running it; state.json rows from before it are local
    tools_ready: bool = False  # its registration also carries its class's tools_label (ci_classes.py)
    runner_name: str | None = None
    state: str = "creating"  # PIPELINE, then destroying, then gone
    ready_t: float | None = None
    claimed_t: float | None = None
    assigned_t: float | None = None
    runner_id: int | None = None
    job_id: int | None = None
    phases_ms: dict = dataclasses.field(default_factory=dict)
    pid: int | None = None
    peak_rss: int = 0
    rss: int | None = None  # at the last sample; not saved, the next sample refills it
    shape: dict | None = None  # actual fcd VM size, not a scheduler-side copy of class sizes
    # Requested shape and accepted p90 owned by a concrete job or a class/warm target.
    # This is a reservation, never an actual VM shape or a training observation.
    admission_reservation: dict | None = None
    cpu_usec: int = 0
    disk_written: int = 0
    # What the guest itself reports (fcd's `guest`, from the balloon's statistics): the most its processes and
    # kernel held, the most its page cache held, the least the kernel called available. None until a report
    # arrives, which is every VM until fcd runs the build that reads them.
    guest_anon_peak: int | None = None
    guest_cache_peak: int | None = None
    guest_available_min: int | None = None
    # fcd's NUMA placement of the VM ({policy, node, share}) and how it booted; None from an fcd that does not say.
    placement: dict | None = None
    boot: str | None = None
    memory_by_node: dict | None = None  # {node: bytes} as the job ended; None: not read
    guest_at: float | None = None  # when fcd last brought a guest report; not saved (the next sample refills it)
    # RAM scratch: bytes in use at the last sample (None: the VM has none, or has not been sampled), the most it
    # has held (None: it never had any), and that this VM was created without it because the host could not spare it.
    scratch: int | None = None
    peak_scratch: int | None = None
    no_scratch: bool = False
    reason: str | None = None
    exit: dict | None = None
    registration_unknown: bool = False  # a mint whose outcome we never saw
    pending_reason: str | None = None  # destroy requested while a task owned the VM
    releasing: bool = False  # an idle runner's registration is being removed
    online_t: float | None = None  # GitHub listed its runner online (or it has a job)
    never_online_counted: bool = False  # a refused registration delete must not count this VM twice
    offline_seen: bool = False  # a listing after runner_online_s showed it offline; not persisted (rechecked)
    retry_at: float = 0.0  # do not try to release it again before this
    guest_ip: str | None = None  # the local slot's guest address, from fcd's create reply (callers.json's key)
    repository: str | None = None  # owner/name its runner was minted for; None until a mint succeeds

    PERSISTED = (
        "kind", "created_t", "id", "provider", "runner_name", "state", "ready_t",
        "claimed_t", "assigned_t", "runner_id", "job_id", "phases_ms", "pid",
        "peak_rss", "cpu_usec", "disk_written", "peak_scratch",
        "guest_anon_peak", "guest_cache_peak", "guest_available_min", "shape", "admission_reservation",
        "placement", "boot", "memory_by_node", "online_t", "never_online_counted", "tools_ready", "guest_ip", "repository",
    )  # fmt: skip

    def dump(self):
        return {key: getattr(self, key) for key in self.PERSISTED}


class RunKeys(dict):
    """A table keyed by (repository, run id). A bare run id is the primary repository's: GitHub's run ids are unique
    across repositories, and every record and caller from before multi-repository serving (one repository) names a run by id alone."""

    def __init__(self, primary):
        super().__init__()
        self.primary = primary

    def key(self, key):
        return key if isinstance(key, tuple) else (self.primary, key)

    def __getitem__(self, key):
        return super().__getitem__(self.key(key))

    def __setitem__(self, key, value):
        super().__setitem__(self.key(key), value)

    def __delitem__(self, key):
        super().__delitem__(self.key(key))

    def __contains__(self, key):
        return super().__contains__(self.key(key))

    def get(self, key, default=None):
        return super().get(self.key(key), default)

    def pop(self, key, *default):
        return super().pop(self.key(key), *default)

    def setdefault(self, key, default=None):
        return super().setdefault(self.key(key), default)


class RepositorySignals:
    """Another served repository's own health signals, under the names the Scheduler keeps for the primary:
    the starts its latency windows read, its runner events, and its never-online breaker. They never feed the primary's
    (status.json's top-level queue, latency and runner-health windows, which the route guard reads, and the class's
    breaker), so another repository's failures never pull the primary repository's routes or throttle its runners."""

    def __init__(self, names):
        self.starts = {}
        self.runner_events = {
            kind: {event: collections.deque() for event in ("runner_never_online", "job_bound")} for kind in names
        }
        self.last_start = dict.fromkeys(names)  # as the Scheduler's
        self.never_online_streak = dict.fromkeys(names, 0)
        self.never_online_until = dict.fromkeys(names, 0.0)
        self.never_online_delay = dict.fromkeys(names, 0.0)
        # When the class's current hold episode began (0: none, or a state file from before only failed probes escalated, which escalates
        # as before). Only a probe, a runner assigned at or after it, escalates the hold (runner_never_online).
        self.never_online_hold_t = dict.fromkeys(names, 0.0)


class RunSet(set):
    """A set of (repository, run id); a bare run id is the primary repository's (RunKeys)."""

    def __init__(self, primary):
        super().__init__()
        self.primary = primary

    def key(self, key):
        return key if isinstance(key, tuple) else (self.primary, key)

    def add(self, key):
        super().add(self.key(key))

    def discard(self, key):
        super().discard(self.key(key))

    def __contains__(self, key):
        return super().__contains__(self.key(key))


class _PlacementCall:
    """Linearize the HTTP deadline against the synchronous decision/save."""

    def __init__(self):
        self.lock = threading.Lock()
        self.aborted = False
        self.response = None


def router_view(decisions, timelines, now, cap, hosted_jobs=(), hosted_observed_at=None, registry=ci_classes.DEFAULT):
    """Last-hour placement answers joined to start marks by run, attempt and class.

    The durable ledger is the source of router_decision events, so HTTP retries
    count once. Old timelines lack attempts: choose the latest answer preceding
    the job's queue mark. Never join a job queued before placement (the entry job).
    Hosted start marks come from the scorecard's existing jobs API cache. A server job's
    actual wait leaves out its `held_s` mark, the time GitHub held it queued beside an idle runner.
    """
    classes = {
        kind: {"decisions": {"server": 0, "hosted": 0}, "waits": {
            route: {"predicted": [], "actual": []} for route in ("server", "hosted")
        }} for kind in registry.placement_classes
    }
    by_run = collections.defaultdict(list)
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    hosted_today = 0
    for entry in decisions.values():
        request, answer = entry["request"], entry["answer"]
        moved = placement.PlacementRouter.spilled_counts(request, answer)
        if entry["utc_date"] == day:
            hosted_today += placement.PlacementRouter.hosted_count(
                request, answer["routes"], answer.get("spills"), answer.get("tool_spills"))
        for kind, result in answer["routes"].items():
            if kind not in classes:
                continue  # a class the registry no longer has
            if now - 3600 <= entry["created_at"] <= now:
                if moved.get(kind, 0):
                    classes[kind]["decisions"].setdefault("remote", 0)
                    classes[kind]["waits"].setdefault("remote", {"predicted": [], "actual": []})
                    classes[kind]["decisions"]["remote"] += 1
                classes[kind]["decisions"][result["route"]] += 1
        if now - 3600 <= entry["created_at"] <= now:
            by_run[str(request["run_id"])].append(entry)

    seen = set()
    rows = [(row, "server") for row in timelines]
    rows += [({**row, "t": {"queued": row.get("queued_at"), "first_step": row.get("first_step_at")}}, "hosted")
             for row in hosted_jobs]
    for row, source in rows:
        job_id, kind = row.get("job_id"), row.get("class")
        kind = registry.placement_of(kind) or kind  # a fast job is routed with small
        marks = row.get("t") or {}
        queued, started = marks.get("queued"), marks.get("first_step")
        if (job_id is None or str(job_id) in seen or kind not in classes
                or queued is None or started is None or not queued <= started <= now):
            continue
        candidates = [entry for entry in by_run.get(str(row.get("run_id")), ())
                      if entry["created_at"] <= queued
                      and str(job_id) not in entry.get("preexisting_job_ids", ())
                      and (row.get("run_attempt") is None
                           or str(row["run_attempt"]) == entry["request"]["run_attempt"])]
        if not candidates:
            continue
        entry = max(candidates, key=lambda entry: entry["created_at"])
        moved = placement.PlacementRouter.spilled_counts(entry["request"], entry["answer"])
        if source == "server":
            spills = [candidate for candidate, count in moved.items()
                      if count
                      and entry.get("inputs", {}).get(candidate, {}).get("spill_class") == kind]
            if spills:
                if len(spills) != 1 or entry["answer"]["routes"].get(kind, {}).get("route") == "server":
                    continue  # the shared runner label cannot distinguish two spilling source classes
                kind, source = spills[0], "remote"
        if source == "hosted" and row.get("classes"):
            matches = [candidate for candidate in row["classes"]
                       if entry["answer"]["routes"].get(candidate, {}).get("route") == "hosted"
                       and entry["request"]["counts"][candidate] > moved.get(candidate, 0)]
            if len(matches) != 1:
                continue  # jobs API cannot identify which cross-size route a selector used
            kind = matches[0]
        result = entry["answer"]["routes"].get(kind)
        spilled = moved.get(kind, 0) > 0
        remote_arrival = source == "remote" and spilled
        if result is None or (result["route"] != source and not remote_arrival):
            continue
        if source != "remote" and spilled and entry["request"]["counts"][kind] <= moved[kind]:
            continue
        seen.add(str(job_id))
        waits = classes[kind]["waits"][source]
        # A server job's wait leaves out the time GitHub held it beside an idle runner (`held_s`).
        held = marks.get("held_s") if source == "server" else None
        held = held if isinstance(held, (int, float)) and not isinstance(held, bool) and held > 0 else 0
        waits["actual"].append(max(0.0, started - queued - held))
        if remote_arrival:
            waits["predicted"].append(0)
        elif result["expected_wait_s"] is not None:
            waits["predicted"].append(result["expected_wait_s"])

    for row in classes.values():
        for waits in row["waits"].values():
            for name, values in waits.items():
                ordered = sorted(values)
                waits[name] = {"n": len(values), "p50": percentile(ordered, 50), "p90": percentile(ordered, 90)}
    return {"window_s": 3600, "classes": classes,
            "hosted_today": {"utc_date": day, "jobs": hosted_today, "cap": cap},
            "hosted_observed_at": hosted_observed_at}


class Scheduler:
    def __init__(
        self,
        cfg,
        fcd,
        github,
        host,
        clock=time.time,
        sleep=asyncio.sleep,
        blocking=None,
        sink=None,
        host_sink=None,
    ):
        self.cfg, self.github = cfg, github
        self.classes = cfg.classes
        # The repositories served, the primary (cfg.repo) first: config.json `repositories`. A hand-built
        # Config whose list does not start with its `repo` serves that `repo` alone, as every scheduler did before.
        self.repositories = (tuple(cfg.repositories) if cfg.repositories and cfg.repositories[0] == cfg.repo
                             else (cfg.repo,))
        self.served = {name.lower(): name for name in self.repositories}  # GitHub's spelling -> config.json's
        # Waiting jobs are served by (priority, age), higher priority first: repository -> priority, and
        # repository -> {class: the most claimed or running VMs it may hold}.
        self.priority = ci_runtime_config.effective_priorities(
            self.repositories, {name: value for name, value in (cfg.repository_priority or {}).items()
                                if name in self.repositories})
        self.max_vms = {name: dict(caps) for name, caps in (cfg.repository_max_vms or {}).items()
                        if name in self.repositories and caps}
        # repository -> {class: floor}: while it holds fewer VMs of the class, that many of its oldest queued
        # jobs go ahead of every other repository's. Clamped to max_vms here too for a hand-built Config.
        self.min_vms = {name: {kind: min(floor, self.max_vms.get(name, {}).get(kind, floor))
                               for kind, floor in floors.items()}
                        for name, floors in (cfg.repository_min_vms or {}).items()
                        if name in self.repositories and floors}
        self.hosted_off = frozenset(name for name in cfg.repository_hosted_off or () if name in self.repositories)
        self.clients = {}  # repository -> its GitHub client (client()); the primary's is always `self.github`
        self.ignored_repositories = set()  # unconfigured repositories already logged once
        # A repository other than the primary whose mint failed waits on its own: repository -> (until, streak).
        # The App not installed there must not hold back the class for the other repositories (fail() would).
        self.repository_backoff = {}
        # kind -> the blocked_until a failed mint for the primary set. That block is the class's, as before multi-repository serving
        # (/status.json and the route guard read it unchanged), but it holds only the primary's mints (held()).
        self.mint_block = {}
        # Every registry class names its provider; this build has the local fcd pool only.
        # plan_creates is looked up when called, so a patched module function is the one used.
        self.providers = {
            "local": capacity.LocalFcdProvider(cfg, fcd, host, lambda *args, **kw: plan_creates(*args, **kw)),
        }
        self.local = self.providers["local"]
        # A controller-only host (ci_runtime_config.host_mode: no class of provider local) has no fcd: the local pool
        # is not a provider at all, so adoption never waits for fcd, fcd's metrics are never read and /status.json
        # lists no local provider. Its classes are the plugin fleet's.
        self.controller = not cfg.classes.of_provider("local")
        if self.controller:
            del self.providers["local"]
        self.clock, self.sleep = clock, sleep
        self.router = placement.PlacementRouter(cfg.router, now=clock, classes=self.classes.placement_classes,
                                                spills=self.classes.spills())
        self.pool_speed_tracker = placement.PoolSpeedTracker(cfg.router.get("pool_speed"))
        self.router_timelines = {}
        self.oidc = router_oidc.GitHubOIDC(
            now=clock, repositories=self.repositories, audience=getattr(cfg, "router_audience", None),
            identities=getattr(cfg, "repository_identities", None) or {},
            # A config from before repository ids were checked names no repository_id: the token's name alone is checked, said once.
            warn=lambda repository: log("router_oidc_name_only", repository=repository,
                                        fix="add repository_id (and repository_owner_id) to its repositories entry"))
        self.loop = asyncio.get_running_loop()
        self.executor = concurrent.futures.ThreadPoolExecutor(
            cfg.mint_concurrency + 8, thread_name_prefix="gh"
        )
        # Public OIDC verification must never occupy GitHub/minting workers.
        # Permits cap unfinished verifier futures, including work whose HTTP
        # caller timed out, so authentication cannot accumulate a queued backlog.
        self.oidc_executor = concurrent.futures.ThreadPoolExecutor(4, thread_name_prefix="oidc")
        self.oidc_slots = threading.BoundedSemaphore(4)
        # The classes of a plugin provider (every class that is not local) are served by the configured plugin's
        # fleet (providers.py), which adds a provider per machine it drives ("<provider>:<machine id>"). Local
        # admission (host memory, fcd) never sees them. No plugin configured: no fleet, and the local pool alone.
        self.local_classes = self.classes.of_provider("local")
        self.remote_classes = tuple(kind for kind in self.classes.names if kind not in self.local_classes)
        self.remote = None
        self.remote_provider = None
        # The re-run of jobs lost to a spot reclaim, for a plugin fleet that reports interrupts (config.json `retry`).
        self.retry = None
        if getattr(cfg, "plugins", ()) and (getattr(cfg, "retry", None) or {}).get("enabled"):
            self.retry = reclaim_retry.ReclaimRetry(cfg.retry, lambda: self.github, lambda *a: self.blocking(*a),
                                                    self.spawn, clock, log, lambda: setattr(self, "dirty", True))
        for plugin in getattr(cfg, "plugins", ()):  # providers.load allows one
            self.remote = providers.create(plugin, providers.Context(
                cfg=cfg, settings=plugin.settings, provider=plugin.provider, classes=self.classes,
                providers=self.providers, loop=self.loop, clock=clock, vm_gone=self.remote_vm_gone,
                runner_prefix=RUNNER_PREFIX, log=log, jobs=lambda: list(self.jobs.values()), github=self.github,
                interrupted=self.retry.record if self.retry is not None else None))
            self.remote_provider = plugin.provider
        self.untrusted_jobs = set()  # ids of untrusted jobs that asked for a remote class (counted once)
        self.verify_retry_at = RunKeys(cfg.repo)  # run -> when a remote-bound job's trust may be looked up again
        # Whether the primary repository's fork PR workflows can run (public, or its setting on), once read: remote
        # starts and warm runners need False. Unknown (None) counts as on.
        self.fork_runs = None
        self.fork_check, self.fork_check_at = None, 0.0
        self.blocking = blocking or self.run_blocking
        self.sink = sink or (lambda line: None)
        self.host_sink = host_sink
        self.host_sampled_at = -float("inf")
        self.last_decision = {}
        self.priority_room_holding = []  # (repository, class) the priority room held at the last plan
        self.hold = None  # the maintenance hold that stopped the last plan's local creates, if any
        self.hold_ended = None  # when the last hold this process saw ended,
        self.hold_released = None  # and the same only if it was released: an expired one gets no grace (route_guard.py)
        self.shapes = {}
        # Until fcd's first reading says it serves a class's configured size, the class is created at its built-in one.
        self.size_fallbacks = {
            kind: {"configured": self.classes.size_of(kind), "serving": self.classes.built_in_size_of(kind),
                   "reason": "fcd_not_read_yet"}
            for kind in self.classes.of_provider("local")
            if self.classes.size_of(kind) != self.classes.built_in_size_of(kind)
        }
        # A class created at its built-in size is that size's VM: admission charges it, and expects its peak, at the
        # built-in class's figures (`fast` at small: 2 GiB and 2.0, not the 1 and 1.5 configured for a 2 GiB VM).
        self.configured_charge_gib, self.configured_peak_default_gib = dict(cfg.charge_gib), dict(cfg.peak_default_gib)
        self.apply_size_fallback_figures()
        self.forecasts = dynamic_admission.Forecasts(cfg.dynamic_admission, cfg.growth_estimate)
        self.shadow_policy = dynamic_admission.Policy(cfg.dynamic_admission)
        self.dynamic_policy = dynamic_admission.Policy(cfg.dynamic_admission)
        self.pressure_rules = dynamic_admission.PressureRules(cfg.dynamic_admission)
        # What the last host sample adds to its row for comparing pressure rules (sample_pressure); never read back.
        self.pressure_record = {**NO_GROUP_PRESSURE, "pressure_rules": None, "uncovered_jobs": None}
        self.resource_reader = live_resources.LiveResources()
        self.host_sample = {}
        # (from, to, busy CPU threads between) of the host samples: 6 h of jobs and more, at 15 s each.
        self.busy_threads = collections.deque(maxlen=2048)
        self.host_pipeline = []
        self.host_active_vcpus = 0
        self.shadow_view = {}
        # The effective reserve and vCPU cap the policy charges, before the first round rebuilds this view.
        self.dynamic_view = {"cpu_reserve_cores": self.dynamic_policy.cfg["cpu_reserve_cores"],
                             "max_active_vcpus": self.dynamic_policy.cfg["max_active_vcpus"],
                             "active_vcpus": 0}
        self.host_record_due = False
        self.state_path = None
        self.stall_path = None  # sched/stall-exit.json: when the last stall exit was (watch_stall); None: not kept
        self.stall = None  # the plugin fleet's current stall ({"since", "classes", "action"}), while it lasts
        self.exit_code = None  # set to stop the main loop and exit with it (a stall exit)
        self.callers_path = None  # sched/callers.json when serving; None writes nothing (most tests)
        self.callers_written = (None, -float("inf"))  # (callers, when) of the last write
        self.repository_ids = {}  # owner/name (lower case) -> GitHub's repository id, as webhooks and runs report it
        self.mint_gate = asyncio.Semaphore(cfg.mint_concurrency)
        self.wake = asyncio.Event()
        self.started = clock()
        # What starts_view answers from, kept by the main loop (watch_starts) so that /health reads and scans nothing.
        self.stall_rule = cfg.stall_rule or route_guard.Config(repo=cfg.repo, app={}, root=cfg.root, status_url="")
        self.regular = tuple(kind for kind in self.stall_rule.stall_classes if kind in self.classes.names)
        self.queue_viewed_at, self.guard_read_at = self.started, -float("inf")
        self.waiting = None  # regular class -> the primary's jobs there that have no runner: (since when, id), oldest first
        # Since when this process has run its main loop. Nothing is planned, nor a hold noticed, before adopt() is done.
        self.watching_since = self.started
        self.guard_stall = None  # read_guard_stall's
        self.starts_error = None  # the last failure logged
        self.jobs = {}
        self.runs = RunKeys(cfg.repo)  # (repository, run id) -> the run's head repository is that repository
        self.verifying = RunSet(cfg.repo)
        self.vms = []
        self.by_runner = {}
        # Queued job id -> when queue_view last saw a verified idle runner there for it. GitHub can hold a
        # queued job back from an idle runner (a matrix's `max-parallel` sends every job "queued" at once);
        # when a newer job takes that runner, the held job's wait for a runner starts again from here.
        self.covered_at = {}
        self.gone = collections.OrderedDict()  # runner name -> a VM that has just left
        self.sample_lock = asyncio.Lock()
        self.tasks = set()
        names = self.classes.names
        self.blocked_until = dict.fromkeys(names, 0.0)  # no hand-outs, no creates
        self.no_create_until = dict.fromkeys(names, 0.0)  # ready VMs still go out
        self.streak = dict.fromkeys(names, 0)
        # kind -> [consecutive create/mint/assign/serve failures, when the first of them happened]. Unlike
        # `streak` (the backoff, which a ready VM resets), only a runner handed over to GitHub ends it, so a mint
        # failing again and again counts up even while new VMs boot. Published as admission.failure_streak: the route
        # guard tells one transient failure from a sustained one by it.
        self.failure_streak = {kind: [0, None] for kind in names}
        self.last_failure_t = dict.fromkeys(names)  # when the class last failed; internal, never published
        self.never_online_streak = dict.fromkeys(names, 0)
        self.never_online_until = dict.fromkeys(names, 0.0)
        self.never_online_delay = dict.fromkeys(names, 0.0)
        # When the class's current hold episode began (0: none, or a state file from before only failed probes escalated, which escalates
        # as before). Only a probe, a runner assigned at or after it, escalates the hold (runner_never_online).
        self.never_online_hold_t = dict.fromkeys(names, 0.0)
        self.runner_events = {
            kind: {event: collections.deque() for event in ("runner_never_online", "job_bound")}
            for kind in names
        }
        # Class -> when a job of it last started, for starts_view: saved, and unlike `job_bound` (which the route guard
        # reads) without the jobs that a restarted scheduler finds on the VMs it adopts.
        self.last_start = dict.fromkeys(names)
        # The other served repositories' own signals; the attributes above are the primary's (signals()).
        self.other_signals = {repository: RepositorySignals(names) for repository in self.repositories[1:]}
        self.stray_signals = RepositorySignals(names)  # a repository config.json no longer lists: kept, never read
        self.window = collections.deque(maxlen=cfg.window)
        # job id -> (first step at, seconds it waited, class): one entry per job, at
        # the moment it starts, so a wait shows while the job still runs.
        self.starts = {}
        # job id -> when a late "queued" delivery said GitHub let a job go that the scheduler had not
        # seen waiting for a runner (see note_release); applied when the job is first observed.
        self.released = {}
        self.latency = {name: collections.deque(maxlen=cfg.window) for name in SPANS}
        self.counters = collections.Counter()
        self.refusals = collections.Counter()
        # Peak RSS in GiB of the last `window` finished jobs of a class and of the last
        # peak_job_runs runs of a job (seeded from the timelines). Jobs are kept least recently
        # run first and at most `window` of them, so one-off job names do not pile up.
        self.peak_samples = {kind: collections.deque(maxlen=cfg.window) for kind in names}
        self.job_peaks = collections.OrderedDict()
        # The same for the scratch bytes of jobs that ran with RAM scratch, and the classes fcd says it has
        # scratch for now (none until its first reading, so a server without scratch never changes).
        self.scratch_samples = {kind: collections.deque(maxlen=cfg.window) for kind in names}
        self.job_scratch = collections.OrderedDict()
        self.scratch_classes = frozenset()
        # The same for the guest in-use peak (VM size less guest_available_min) of the jobs that reported one,
        # read only under the guest_in_use growth estimate.
        self.guest_samples = {kind: collections.deque(maxlen=cfg.window) for kind in names}
        self.job_guest = collections.OrderedDict()
        self.peaks = expected_peaks(cfg, self.peak_samples, None, self.scratch_samples, self.job_scratch,
                                    *self.guest_histories())
        self.peaks_at = clock()
        self.last_refusal = None
        self.last_capacity_refusal = None
        self.last_snapshot = {}
        self.fcd_view = {}
        self.fcd_vms = None  # until the first reading of fcd's VMs
        self.sampled_at = 0.0
        self.heartbeat_at = clock()  # the last pass of the main loop
        self.reconcile_at = 0.0
        self.reconciled_at = None
        self.dirty = False
        self.adoption_pending = False
        self.online_check = None  # the task listing runners, while one runs
        self.online_check_at = 0.0
        self.polling = None  # the task reading runs and their jobs, while one runs
        self.poll_at = 0.0
        self.poll_busy = False  # a server job is queued, or a server workflow's run is brand new
        self.runs_seen = {}  # (run id, attempt) -> {"updated": run.updated_at when its jobs were read, "t": when}
        self.server_paths = {f".github/workflows/{name}" for name in cfg.poll_workflows}
        self.queued_polling = None  # polling mode: the task reading every repository's jobs, while one runs
        self.queued_poll_at = 0.0
        self.rate_limit_logged = 0  # polling mode: the rate-limit holds logged so far (RateLimit.holds)

    # ------------------------------------------------------------ plumbing

    async def run_blocking(self, fn, *args):
        return await self.loop.run_in_executor(self.executor, fn, *args)

    def spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.finished)
        return task

    def finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            self.counters["task_errors"] += 1
            log("task_failed", error=repr(task.exception())[:300])

    async def idle(self):
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
            # A gather of tasks that are all done already completes without yielding (Python 3.12), so a task
            # whose `finished` callback is still queued would keep this loop spinning: let the callbacks run.
            await asyncio.sleep(0)

    def kick(self):
        self.wake.set()

    # ----------------------------------------------------------- repositories

    def client(self, repository=None):
        """The GitHub client for a served repository (the primary's when None)."""
        repository = repository or self.cfg.repo
        if repository == self.cfg.repo:
            return self.github
        client = self.clients.get(repository)
        if client is None:
            client = self.clients[repository] = self.github.for_repository(repository)
        return client

    def repository_of(self, name):
        """config.json's spelling of a served repository, or None when `name` is not one of them."""
        return self.served.get(name.lower()) if isinstance(name, str) else None

    def ignore_repository(self, name):
        """A job of a repository that is not configured: dropped, and logged once per name (no VM is minted). The
        counter is status.json's only with several repositories: with one, status.json stays as main's, which drops
        such a job unremarked."""
        if len(self.repositories) > 1:
            self.counters["ignored_repository"] += 1
        name = name if isinstance(name, str) else None
        if name not in self.ignored_repositories and len(self.ignored_repositories) < 1000:
            self.ignored_repositories.add(name)
            log("repository_ignored", repository=name, served=list(self.repositories))

    def vm_repository(self, vm):
        """The repository a VM's runner was minted (or is being minted) for. A claimed VM saved before per-repository runner records
        names none: every runner then was the primary's. An unminted VM has none."""
        if vm.repository is not None:
            return vm.repository
        return self.cfg.repo if vm.state in CLAIMED or vm.runner_id is not None else None

    def repository_failed(self, step, repository, error):
        """One repository's GitHub call in `step` failed. The primary's failure is the step's failure, exactly as it
        was before multi-repository serving (a failed reconcile leaves /health's reconcile age stale, so the route guard reacts as it
        always has); another repository's is logged and counted, and the step goes on for the others."""
        if repository == self.cfg.repo:
            raise error
        self.counters[f"{step}_repository_failed"] += 1
        if not self.quiet(error):
            log(f"{step}_repository_failed", repo=repository, status=getattr(error, "status", None),
                path=getattr(error, "path", None))

    def signals(self, repository):
        """The health signals of `repository`'s jobs and runners: the Scheduler's own for the primary (None too), as
        before multi-repository serving; another served repository's RepositorySignals."""
        if repository is None or repository == self.cfg.repo:
            return self
        return self.other_signals.get(repository, self.stray_signals)

    def held(self, kind, repository, own_probe=None):
        """Whether `repository`'s VMs of `kind` wait instead of being minted. The primary waits on the class's block
        (any failure, its own mints included), as every VM did before multi-repository serving. Another repository waits on its own
        mint backoff, its own never-online backoff, and the class's block, except a block its mints do not share: the
        primary's failed mint. Nothing of another repository's holds the primary. `own_probe`: the never-online hold
        the asking VM's own mint armed (mint_runner), which holds the others but not that VM's retries."""
        if repository == self.cfg.repo:
            return self.blocked(kind)
        never_online_until = self.signals(repository).never_online_until[kind]
        probe_hold = self.clock() < never_online_until and (own_probe is None or never_online_until != own_probe)
        if self.repository_waits(repository) or probe_hold:
            return True  # its own mint backoff, or its own runners' never-online backoff
        return self.blocked(kind) and self.blocked_until[kind] != self.mint_block.get(kind)

    def repository_waits(self, repository, now=None):
        """A non-primary repository whose last mint failed is not minted for until its backoff ends."""
        until, _streak = self.repository_backoff.get(repository, (0.0, 0))
        return (self.clock() if now is None else now) < until

    def on_webhook(self, event, payload):
        """Runs on the loop thread; github_app's listener thread hands events here."""
        if event != "workflow_job":
            return
        name = (payload.get("repository") or {}).get("full_name")
        repository = self.repository_of(name)
        if repository is None:
            self.ignore_repository(name)
            return
        self.counters["webhooks"] += 1
        self.note_repository_id(payload.get("repository"))
        rec = {**parse_job(payload.get("workflow_job") or {}), "repository": repository}
        if (
            rec["status"] in ("queued", *HELD)
            and rec["queued_at"] is not None
            and self.clock() - rec["queued_at"] > self.cfg.webhook_stale_s
        ):
            self.counters["webhook_stale"] += 1
            if rec["status"] == "queued":
                self.note_release(rec["id"])
            self.spawn(self.refresh_job(rec))
            return
        self.observe(rec)

    def note_release(self, job_id):
        """A "queued" delivery for a job created more than webhook_stale_s ago is either late or the
        moment GitHub let a held job go (HELD). It is a release when the scheduler has not seen the job
        waiting for a runner: it never saw the job, saw it held, or first saw it already started. The
        poll reads queued and held runs within seconds, so a job that waited for a runner was seen
        queued, and a held one held (whose release the poll may also see first, in observe). The
        release is when the job's wait for a runner began; release() drops one that comes too long
        after the job started to be one, which is a late delivery."""
        if type(job_id) is not int:
            return
        job = self.jobs.get(job_id)
        if job is None:
            self.released.setdefault(job_id, self.clock())
        elif job.status in HELD or job.first_status != "queued":
            self.release(job, self.clock())

    def release(self, job, at):
        """Count `job`'s wait for a runner from `at`, when GitHub let it go, not from its creation."""
        if job.released_at is not None:
            return
        if job.status == "completed" and job.first_step_at is None:
            return  # cancelled or skipped while held: never let go to a runner
        if job.first_step_at is not None and at - job.first_step_at > self.cfg.webhook_stale_s:
            return  # a delivery this late after the start is a late webhook, not a release
        job.released_at = at
        self.set_queued_at(job)
        self.counters["jobs_released"] += 1
        log("job_released", job=job.id, run=job.run_id, kind=job.kind,
            held_s=round(job.queued_at - job.created_at, 1) if job.created_at is not None else None)  # fmt: skip
        starts = self.signals(self.job_repository(job)).starts
        if job.start_counted and job.id in starts:
            starts[job.id] = (job.first_step_at, self.start_wait(job), job.kind)
            self.dirty = True

    @staticmethod
    def start_wait(job):
        """A started job's queued -> first step, less the time GitHub held it beside a verified idle runner
        (`held_s`: a matrix's `max-parallel` sends every job "queued" and holds some back). The route guard's
        slow_start p95 reads these: on 2026-11-21 the nightly's seven held shards (18-21 min beside idle
        runners) made it 1045 s on a healthy server and sent every route to Blacksmith."""
        return max(0.0, job.first_step_at - job.queued_at - job.held_s)

    @staticmethod
    def set_queued_at(job):
        """GitHub's creation time, or the release when it came later, though never after the first step."""
        if job.created_at is None:
            return
        release = job.released_at
        if release is not None and job.first_step_at is not None:
            release = min(release, job.first_step_at)
        job.queued_at = max(job.created_at, release) if release is not None else job.created_at

    async def refresh_job(self, rec):
        """A late webhook's job as GitHub has it now; the webhook's own words if GitHub cannot say."""
        repository = rec.get("repository") or self.cfg.repo
        try:
            fresh = await self.blocking(self.client(repository).job, rec["id"])
        except GithubError:
            fresh = rec  # the next listing corrects it
        if fresh is not None:
            self.observe(self.stamped(fresh, repository))

    @staticmethod
    def stamped(rec, repository):
        """A record read from `repository`'s client, naming it when GitHub's answer did not."""
        return rec if rec.get("repository") else {**rec, "repository": repository}

    # ----------------------------------------------------------------- jobs

    def observe(self, rec):
        if type(rec.get("id")) is not int:
            return
        kind = self.classes.class_of(rec["labels"])
        if kind is None:
            self.counters["ignored_label_mismatch"] += 1
            return
        # A record that names no repository is the primary's (every record before multi-repository serving was).
        repository = self.repository_of(rec.get("repository")) if rec.get("repository") else self.cfg.repo
        if repository is None:
            self.ignore_repository(rec.get("repository"))
            return
        if repository != self.cfg.repo and kind not in self.local_classes:
            # A plugin provider's classes serve the primary repository only: another repository's job of such a
            # class is not demand here, and the router sends it to a hosted runner.
            self.counters["ignored_remote_repository"] += 1
            return
        status = rec["status"] if rec["status"] in RANK else "queued"
        job = self.jobs.get(rec["id"])
        released = None
        if job is None:
            job = self.jobs[rec["id"]] = Job(id=rec["id"], kind=kind, seen_at=self.clock(), first_status=status,
                                             repository=repository)
            log("job_seen", job=job.id, run=rec["run_id"], kind=kind, status=status,
                **({"repository": repository} if repository != self.cfg.repo else {}))
            released = self.released.pop(job.id, None)
        elif RANK[job.status] > RANK[status]:
            return  # deliveries arrive out of order; never move a job backwards
        elif job.status in HELD and status not in HELD:
            released = self.clock()  # seen held, now let go
        for key in ("run_id", "run_attempt", "name", "workflow", "conclusion",
                    "first_step_at", "completed_at", "runner_name", "head_branch", "event"):  # fmt: skip
            if rec.get(key) is not None:
                setattr(job, key, rec[key])
        if rec.get("queued_at") is not None:
            job.created_at = rec["queued_at"]
        self.set_queued_at(job)
        job.status = status
        if released is not None:
            self.release(job, released)
        tools_label = self.classes.tools_label_of(kind)
        job.tools_required = bool(tools_label) and tools_label.lower() in {str(label).lower() for label in rec["labels"]}
        if type(rec.get("repository_id")) is int:
            self.repository_ids.setdefault(repository.lower(), rec["repository_id"])
        if rec.get("head_repo") is not None and rec["run_id"] is not None:
            self.runs[repository, rec["run_id"]] = self.same_repository(rec["head_repo"], repository)
        job.trusted = self.runs.get((repository, job.run_id))
        was_observed = self.router.observed_decision(job.id) is not None
        if (self.router.observe(job.run_id, job.run_attempt, job.id, job.kind)
                or (not was_observed and self.router.observed_decision(job.id) is not None)):
            self.dirty = True
        if (
            not job.start_counted
            and job.queued_at is not None
            and job.first_step_at is not None
            and job.trusted is not False  # a fork's wait says nothing about the server
        ):
            job.start_counted = True
            self.signals(self.job_repository(job)).starts[job.id] = (job.first_step_at, self.start_wait(job), job.kind)
        if (
            job.trusted is None
            and status in ("queued", *HELD)
            and job.run_id is not None
            and (repository, job.run_id) not in self.verifying
        ):
            self.verifying.add((repository, job.run_id))
            self.spawn(self.verify_run(job.run_id, repository))
        vm = self.by_runner.get(job.runner_name or "") or self.gone.get(job.runner_name)
        if vm and vm.job_id in (None, job.id) and job.vm is None:
            known = vm.job_id is not None  # an adopted VM's job, seen again after a restart: it started before that
            vm.job_id, job.vm = job.id, vm
            signals = self.signals(self.job_repository(job))
            signals.runner_events[job.kind]["job_bound"].append(self.clock())
            if not known:  # it may be seen long after it started: a restart, a lost delivery
                started = min(self.clock(), job.first_step_at or self.clock())
                signals.last_start[job.kind] = max(started, signals.last_start[job.kind] or started)
            self.dirty = True
            log("job_bound", job=job.id, vm=vm.id)
        self.guard_remote(job)
        if vm and vm.state == "assigned" and status in ("in_progress", "completed"):
            self.runner_online(vm, self.clock())
        if self.retry is not None:
            self.retry.observe(job)
        if status == "completed":
            self.job_completed(job)
        self.kick()

    @staticmethod
    def same_repository(head_repo, repository):
        """A run is trusted only when its head repository is its own repository: a fork's is not."""
        return isinstance(head_repo, str) and head_repo.lower() == repository.lower()

    def job_repository(self, job):
        return job.repository or self.cfg.repo

    async def verify_run(self, run_id, repository=None):
        """Only runs of a served repository's own branches are served; a fork's are not."""
        repository = repository or self.cfg.repo
        try:
            run = await self.blocking(self.client(repository).run, run_id)
            self.runs[repository, run_id] = self.same_repository(
                (run.get("head_repository") or {}).get("full_name"), repository)
            self.note_repository_id(run.get("repository"))
            for job in self.jobs.values():
                if job.run_id == run_id and self.job_repository(job) == repository:
                    job.event = job.event or run.get("event")
                    job.head_branch = job.head_branch or run.get("head_branch")
        except GithubError as error:
            log("run_lookup_failed", run=run_id, status=error.status,
                **({"repository": repository} if repository != self.cfg.repo else {}))
        finally:
            self.verifying.discard((repository, run_id))
        for job in self.jobs.values():
            if job.run_id == run_id and self.job_repository(job) == repository:
                job.trusted = self.runs.get((repository, run_id))
                self.guard_remote(job)
        self.kick()

    def job_completed(self, job):
        vm = job.vm
        if vm is None:
            self.record(job)
        elif vm.state == "gone":
            self.record(job)
        else:
            self.vm_done(vm, "job_completed")

    # ------------------------------------------------------------- planning

    def demand(self, kind, repository=None):
        """Queued trusted jobs of a class: of every served repository, or of one (`repository`)."""
        return sum(
            1
            for job in self.jobs.values()
            if job.kind == kind and job.status == "queued" and job.trusted
            and (repository is None or self.job_repository(job) == repository)
        )

    def claimed(self, kind, repository, states=CLAIMED):
        """VMs of a class with no job yet whose runner is (being) minted for `repository`, less the doubted ones."""
        now = self.clock()
        return sum(1 for vm in self.vms if vm.kind == kind and vm.state in states and vm.job_id is None
                   and self.vm_repository(vm) == repository and not self.doubted(vm, now))

    def doubted(self, vm, now):
        """A runner GitHub has not verified online within runner_online_s that a listing since read offline. It is
        no supply: its replacement is created, claimed and reaped as when such a runner was released at once. It is
        itself judged never online (and released) only at runner_never_online_s, by check_online, since the listing
        can show a live runner offline for a while; an online reading before then makes it supply again."""
        return vm.offline_seen and self.unverified(vm, now)

    def wanted_runners(self, kind, repository):
        """Idle runners a repository needs for a local class: its queued trusted jobs, plus the warm target for the
        primary. Warm runners are minted ahead for the primary only; another repository's job gets a VM minted for it
        when it arrives (claim_local), never a runner registered for the primary."""
        if self.held(kind, repository):
            return 0
        wanted = self.demand(kind, repository) + (self.warm(kind) if repository == self.cfg.repo else 0)
        if self.probing(kind, repository):
            wanted = min(wanted, self.claimed(kind, repository) + 1)
        room = self.cap_room(kind, repository)
        if room is not None:
            wanted = min(wanted, self.claimed(kind, repository) + room)
        return wanted

    def rank(self, repository):
        """How many distinct priorities are above `repository`'s: 0 for the highest (the primary by default)."""
        mine = self.priority.get(repository, 0)
        return len({value for value in self.priority.values() if value > mine})

    def holding(self, kind, repository):
        """VMs of a class whose runner is (being) minted for `repository`, idle or running its job: what max_vms caps."""
        return sum(1 for vm in self.vms if vm.kind == kind and vm.state in CLAIMED and self.vm_repository(vm) == repository)

    def cap_room(self, kind, repository):
        """More VMs of a class `repository` may be minted, under its max_vms; None when it has no cap for the class."""
        cap = self.max_vms.get(repository, {}).get(kind)
        return None if cap is None else max(0, cap - self.holding(kind, repository))

    def local_wants(self, kind):
        """The queued trusted jobs of a local class that want a ready VM, most deserving first, as
        (warm, rank, queued at, order, repository): each repository's oldest jobs are its claimed VMs' (dropped here),
        jobs before the warm target, a higher priority (lower rank) before a lower one, then the oldest. A repository
        held by its backoff wants nothing; one probing wants one VM; one at its max_vms wants no more than its room.
        A repository holding fewer than its min_vms of the class puts that many of its oldest queued jobs
        ahead of every other repository's (rank -1); warm entries never get that rank, and nothing is preempted.
        Also returns {repository: jobs past its max_vms}."""
        wants, capped = [], {}
        for order, repository in enumerate(self.repositories):
            if self.held(kind, repository):
                continue
            queued = sorted(job.queued_at or job.seen_at for job in self.jobs.values()
                            if job.kind == kind and job.status == "queued" and job.trusted
                            and self.job_repository(job) == repository)
            warm = self.warm(kind) if repository == self.cfg.repo else 0
            rank = self.rank(repository)
            want = [(at == float("inf"), rank, at, order, repository)
                    for at in [*queued, *[float("inf")] * warm][self.claimed(kind, repository):]]
            below_floor = max(0, self.min_vms.get(repository, {}).get(kind, 0) - self.holding(kind, repository))
            want = [(entry[0], -1, *entry[2:]) if index < below_floor and not entry[0] else entry
                    for index, entry in enumerate(want)]
            if self.probing(kind, repository):
                want = want[:1]
            room = self.cap_room(kind, repository)
            if room is not None:
                capped[repository] = sum(1 for entry in want[room:] if not entry[0])
                want = want[:room]
            wants += want
        return sorted(wants), capped

    def probing(self, kind, repository):
        """Another repository whose runners keep never coming online gets one runner at a time once its backoff
        ends, as the class does for the primary (plan's `missing` capped at 1)."""
        return (repository != self.cfg.repo
                and self.signals(repository).never_online_streak[kind] >= self.cfg.never_online_threshold)

    def claim_local(self, kind, ready):
        """Mint the ready (unminted) VMs a local class's repositories need, oldest ready VM first. With one
        repository this is the claim it always was: as many as its demand and warm target exceed its claimed VMs.
        With several, the ready VMs go to the unserved queued jobs by priority, then age, the warm target
        last: a lower-priority repository's job gets one only while no higher-priority job of the class waits for it.
        A repository at its max_vms for the class gets none; its jobs stay queued on GitHub."""
        wants, _capped = self.local_wants(kind)
        for vm, (*_key, repository) in zip(ready, wants):
            self.claim(vm, repository)

    def waiting_reasons(self, kind, repository):
        """(jobs of `repository` that wait because a higher-priority repository's job of the class waits too, jobs
        that wait because it holds its max_vms of the class): status.json `repositories.<name>.waiting`."""
        wants, capped = self.local_wants(kind)
        jobs = [entry for entry in wants if not entry[0]]
        mine = [entry for entry in jobs if entry[-1] == repository]
        behind = sum(1 for entry in mine if any(other[1] < entry[1] for other in jobs))
        return behind, capped.get(repository, 0)

    def uncovered_jobs(self, kind):
        """Queued jobs of a local class with no VM coming, of the VMs missing_local counts: the rest of those are
        warm top-ups. A job its repository's backoff, probe or max_vms holds back is not one. Only sample_pressure
        reads it."""
        wants, _capped = self.local_wants(kind)
        jobs = sum(1 for warm, *_ in wants if not warm)
        return max(0, jobs - self.count(kind, ("creating", "ready"), job_id=None))

    def missing_local(self, kind):
        """VMs a local class still needs created: what its repositories want beyond their claimed VMs, less the
        unclaimed VMs on their way (any of them can be minted for any repository). Doubted runners are no supply."""
        if len(self.repositories) == 1 and not self.max_vms:
            return self.demand(kind) + self.warm(kind) - self.count(kind, PIPELINE, job_id=None) + self.doubts(kind)
        wanted = sum(max(0, self.wanted_runners(kind, repository) - self.claimed(kind, repository))
                     for repository in self.repositories)
        return wanted - self.count(kind, ("creating", "ready"), job_id=None)

    def doubts(self, kind):
        now = self.clock()
        return sum(1 for vm in self.vms if vm.kind == kind and self.doubted(vm, now))

    def count(self, kind, states, **match):
        return sum(
            1
            for vm in self.vms
            if vm.kind == kind
            and vm.state in states
            and all(getattr(vm, k) == v for k, v in match.items())
        )

    def blocked(self, kind):
        return self.clock() < self.blocked_until[kind]

    def fail(self, kind, why):
        self.streak[kind] += 1
        now = self.clock()
        failures, last = self.failure_streak[kind], self.last_failure_t[kind]
        if failures[0] and last is not None and now - last > FAILURE_RUN_GAP_S:
            failures[:] = [0, None]  # the previous failure is too old to belong to this run
        failures[:] = [failures[0] + 1, failures[1] if failures[0] else now]
        self.last_failure_t[kind] = now
        self.counters["failed_" + why] += 1
        delay = min(
            self.cfg.backoff_max_s,
            self.cfg.backoff_min_s * 2 ** (self.streak[kind] - 1),
        )
        # A VM that failed to boot says nothing about the ones already running.
        until = self.no_create_until if why == "create" else self.blocked_until
        until[kind] = self.clock() + delay

    def step(self):
        """One planning pass: reconcile when due, claim, create, reap. Never blocks."""
        now = self.clock()
        limited = self.rate_limited(now)  # polling mode only: every timed GitHub read waits for the reset
        if now >= self.reconcile_at and not limited:
            self.reconcile_at = now + self.cfg.reconcile_s
            self.spawn(self.reconcile())
        self.sample_host(now)
        if self.remote is not None:
            self.remote.tick(now)
        if not limited:
            self.watch_fork_setting(now)
            if self.retry is not None:
                self.retry.tick(now)
        self.plan(now)
        self.watch_stall(now)
        self.record_host(now)
        self.reap(now)
        if not limited:
            self.watch_online(now)
            self.watch_demand(now)
            self.watch_queued(now)
        self.prune(now)
        if self.router.expire(now):
            self.dirty = True
        if self.dirty:
            self.save()
        self.publish_callers()
        self.watch_starts(now)

    def plan(self, now):
        self.last_decision = {"at": now, "wanted": {}, "creates": [], "refused": []}
        missing = {}
        tools_missing = {}
        for kind in self.classes.names:
            if self.blocked(kind) and (kind not in self.local_classes
                                       or all(self.held(kind, repository) for repository in self.repositories)):
                continue  # with one repository: whenever the class is blocked, as always
            if kind not in self.local_classes and (not self.remote_starts_allowed() or self.untrusted_hold(kind)):
                continue
            # The warm target is demand that has not arrived yet: those runners are
            # registered and idle, so a job that does arrive starts in seconds.
            demand = self.demand(kind) + self.warm(kind)
            ready = sorted(
                (vm for vm in self.vms if vm.kind == kind and vm.state == "ready"),
                key=lambda vm: vm.ready_t,
            )
            if kind in self.local_classes:
                # Each repository's runners are its own (GitHub gives a job only to its repository's runners).
                self.claim_local(kind, ready)
                if self.clock() >= self.no_create_until[kind]:
                    missing[kind] = self.missing_local(kind)
                    if now < self.never_online_until[kind]:
                        missing[kind] = 0
                    elif self.never_online_streak[kind] >= self.cfg.never_online_threshold:
                        missing[kind] = min(missing[kind], 1)
                continue
            if self.classes.tools_label_of(kind):
                tools_demand = sum(1 for job in self.jobs.values()
                                   if job.tools_required and job.kind == kind and job.status == "queued" and job.trusted)
                tools_claimed = self.count(kind, CLAIMED, job_id=None, tools_ready=True)
                for vm in [vm for vm in ready if vm.tools_ready][:max(0, tools_demand - tools_claimed)]:
                    self.claim(vm)
                ready = [vm for vm in ready if vm.state == "ready"]
                # An old idle runner cannot cover a job requesting the qualified label.
                generic_demand = demand - tools_demand
                claimed = self.count(kind, CLAIMED, job_id=None)
                tools_claimed = self.count(kind, CLAIMED, job_id=None, tools_ready=True)
                generic_missing = max(0, generic_demand - max(0, claimed - min(tools_demand, tools_claimed)))
                for vm in ready[:generic_missing]:
                    self.claim(vm)
                ready = []
            for vm in ready[: max(0, demand - self.count(kind, CLAIMED, job_id=None))]:
                self.claim(vm)
            if self.clock() >= self.no_create_until[kind]:
                missing[kind] = demand - self.count(kind, PIPELINE, job_id=None)
                if self.classes.tools_label_of(kind):
                    tools_missing[kind] = max(0, tools_demand - self.count(kind, PIPELINE, job_id=None, tools_ready=True))
                    missing[kind] = max(missing[kind], tools_missing[kind])
                if now < self.never_online_until[kind]:
                    missing[kind] = 0
                elif self.never_online_streak[kind] >= self.cfg.never_online_threshold:
                    missing[kind] = min(missing[kind], 1)
        wanted = {kind: count for kind, count in missing.items() if count > 0}
        remote_wanted = {kind: wanted.pop(kind) for kind in list(wanted) if kind not in self.local_classes}
        if self.held_for_maintenance(now):
            # A planned window: no VM starts on this host, warm or for a job. Ready runners were claimed above.
            self.last_decision["maintenance_hold"] = {**self.hold.view(), "wanted": wanted}
            wanted = {}
        if remote_wanted and self.remote is not None:
            for kind, provider in self.remote.plan(remote_wanted, self.oldest_unserved(remote_wanted), tools_missing):
                self.create(kind, provider=provider)
        self.dynamic_view = {"mode": "enforced" if self.cfg.dynamic_classes else "disabled",
                             "classes": list(self.cfg.dynamic_classes), "at": now, "per_class": {}, "selected": [],
                             "growth_estimate": self.cfg.growth_estimate,
                             "cpu_reserve_cores": self.dynamic_policy.cfg["cpu_reserve_cores"],
                             "max_active_vcpus": self.dynamic_policy.cfg["max_active_vcpus"],
                             "active_vcpus": self.active_vcpus()}
        if self.cfg.dynamic_classes:
            self.last_decision["dynamic"] = self.dynamic_view
        if wanted:
            granted = []
            snap, oldest, fleet = self.snapshot(), self.oldest_unserved(wanted), self.fleet(now)
            booting = self.booting()
            candidate = None
            queues = self.priority_room_queues(wanted, now)
            priority = {} if queues is None else {"priority": queues}
            if self.cfg.dynamic_classes:
                legacy_creates, legacy_refused = self.local.plan(self.cfg, snap, wanted, oldest, fleet, booting, self.peaks,
                                                                 **priority)
                self.last_decision["legacy"] = {"creates": legacy_creates, "refused": legacy_refused}
                candidate = self.dynamic_candidate(self.dynamic_policy, now, self.dynamic_view["per_class"], self.cfg.dynamic_classes,
                                                   max_creates=self.cfg.dynamic_admission["max_creates_per_round"])
            held = []
            creates, refused = self.local.plan(
                self.cfg, snap, wanted, oldest, fleet, booting, self.peaks,
                self.scratch_classes, granted, candidate, **priority, **({"held_out": held} if priority else {}),
            )  # fmt: skip
            self.last_decision.update(wanted=wanted, creates=creates, refused=refused)
            if priority:
                self.last_decision["priority_room_hold"] = held
                self.note_priority_room_hold(held)
            self.compare_shadow(now, wanted)
            for reason in refused:
                self.refusals[reason] += 1
                self.last_refusal = (reason, now)
                if reason in RESOURCE_REFUSALS:
                    self.last_capacity_refusal = (reason, now)
                    self.dirty = True
            start_charges = []
            if self.cfg.dynamic_admission["memory_start_limit_gib"]:
                for index, kind in enumerate(creates):
                    start_charges.append(self.start_memory_charge(kind, creates=creates[:index]))
            for index, (kind, scratch) in enumerate(zip(creates, granted)):
                self.create(kind, scratch)
                if start_charges:
                    self.dynamic_policy.commit_start(now, start_charges[index], pace=kind in self.cfg.dynamic_classes)
                    self.dirty = True
                if kind in self.cfg.dynamic_classes:
                    if not start_charges:
                        self.dynamic_policy.commit_start(now)
                    self.dynamic_view["selected"].append(kind)
        else:
            self.note_priority_room_hold([])
        self.dynamic_view["active_vcpus"] = self.active_vcpus()
        self.dynamic_view["policy"] = self.dynamic_policy.status(now)

    def priority_room_queues(self, kinds, now):
        """class -> the PriorityEntry each next create of a local class would serve, in the order the ready
        VMs would be claimed (local_wants), less those the unclaimed VMs already on their way take. None when
        admission.priority_room is off or every served repository has the same priority: plan_creates then plans
        exactly as before."""
        if not self.cfg.priority_room or len(set(self.priority.values())) < 2:
            return None
        window, queues = self.cfg.priority_room_max_wait_s, {}
        for kind in kinds:
            if kind not in self.local_classes:
                continue
            wants, _capped = self.local_wants(kind)
            entries = [PriorityEntry(repository, self.rank(repository), floor=rank < 0,
                                     trigger=not warm and now - at <= window)
                       for warm, rank, at, _order, repository in wants]
            queues[kind] = entries[self.count(kind, ("creating", "ready"), job_id=None):]
        return queues

    def note_priority_room_hold(self, held):
        """Log when the priority room starts holding a repository's creates, changes what it holds, and ends."""
        holding = sorted((entry["repository"], entry["class"]) for entry in held)
        if holding != self.priority_room_holding:
            if held:
                log("priority_room_hold", holds=held)
            else:
                log("priority_room_hold_ended")
            self.priority_room_holding = holding

    def held_for_maintenance(self, now):
        """Whether a maintenance hold is active now (maintenance_hold.py); logs when one starts and ends."""
        status, hold, _detail = maintenance_hold.read(self.cfg.root, now)
        hold = hold if status == "active" else None
        if hold != self.hold:
            self.hold_ended = now if hold is None else None
            self.hold_released = now if status == "none" else None
            if hold is not None:
                log("maintenance_hold", **hold.view())
            else:
                log("maintenance_hold_ended", reason=self.hold.reason)
            self.hold = hold
        return hold is not None

    def warm(self, kind):
        """Idle runners kept for a class (the primary repository's; no other repository has a warm target). Never
        for a remote class, whatever config says: a runner waiting with no queued trusted job would take whichever
        job queues next, trusted or not. For a local class only while the primary repository is known to run no
        fork pull request's workflow: GitHub hands a queued job to an idle registered runner before any
        webhook reaches the scheduler, so a warm runner is open to a fork's job. A public repository always runs
        them; unknown (not read yet, or a failed first read) counts as on."""
        if kind not in self.local_classes or self.fork_runs is not False:
            return 0
        return self.cfg.warm.get(kind, 0)

    def booting(self):
        """The class of each local VM still being created (remote hosts' VMs use none of this host)."""
        return [v.kind for v in self.vms if v.state == "creating" and v.provider == "local"]

    def untrusted_hold(self, kind):
        """A remote class serves trusted jobs only (Job.trusted: a push, schedule, dispatch or same-repo PR run).
        GitHub hands a queued job to any idle runner with its labels, so while a job of the class is queued
        that is not known to be trusted no runner of it is started, and once one is known untrusted (a fork's)
        the idle runners of the class are taken out of service. Nothing cancels the run: each untrusted job is
        counted once on /status (remote_untrusted_jobs, remote.classes.<class>.untrusted_runs) and logged as
        remote_untrusted_hold with its run, for a person to cancel; the hold lifts when the job is gone."""
        held = [job for job in self.jobs.values()
                if job.kind == kind and job.status == "queued" and job.trusted is not True]
        if not held:
            return False
        for job in held:
            if job.trusted is False and job.id not in self.untrusted_jobs:
                self.untrusted_jobs.add(job.id)
                self.counters["remote_untrusted_jobs"] += 1
                log("remote_untrusted_hold", job=job.id, run=job.run_id, kind=kind,
                    run_url=f"https://github.com/{self.cfg.repo}/actions/runs/{job.run_id}",
                    message="remote starts for this class are held until this untrusted job is gone; cancel its run")
        if any(job.trusted is False for job in held):
            for vm in self.vms:
                if vm.kind == kind and vm.state == "assigned" and vm.job_id is None and not vm.releasing:
                    vm.releasing = True
                    self.spawn(self.release_idle(vm, "untrusted_hold"))
        return True

    def remote_starts_allowed(self):
        """Remote hosts get starts only while the repository is known to refuse fork PR workflows
        (`run_workflows_from_fork_pull_requests: false`), as read at start and every host_fork_check_s.
        Unknown (not read yet) or true: no remote start at all, and /place answers hosted for remote classes."""
        return self.fork_runs is False

    def watch_fork_setting(self, now):
        """Read the fork PR setting at start and every host_fork_check_s: remote starts and the
        local warm targets depend on it, so it is read with or without remote hosts."""
        if self.fork_check is not None or now < self.fork_check_at:
            return
        self.fork_check_at = now + self.cfg.host_fork_check_s
        self.fork_check = self.spawn(self.check_fork_setting())

    async def check_fork_setting(self):
        """Read the repository's fork PR workflow setting. A failed read keeps the last answer (none at start:
        remote starts stay refused) and is tried again after backoff_max_s."""
        try:
            try:
                enabled = await self.blocking(self.github.fork_pr_workflows)
            except GithubError as error:
                self.counters["remote_fork_check_failed"] += 1
                self.fork_check_at = min(self.fork_check_at, self.clock() + self.cfg.backoff_max_s)
                if not self.quiet(error):
                    log("remote_fork_check_failed", status=error.status, detail=error.detail)
                return
            enabled = enabled is not False  # anything but a plain false refuses
            if enabled and self.fork_runs is not True:
                self.counters["remote_fork_runs_enabled"] += 1
                log("remote_fork_runs_enabled", message="fork PR workflows are allowed: every remote start is "
                    "refused and no warm runner is kept")
                for vm in self.vms:  # and no idle remote runner is left for a fork job to take
                    if vm.provider != "local" and vm.state == "assigned" and vm.job_id is None and not vm.releasing:
                        vm.releasing = True
                        self.spawn(self.release_idle(vm, "fork_runs_enabled"))
            self.fork_runs = enabled
            if enabled:
                self.release_warm_runners()
        finally:
            self.fork_check = None
            self.kick()

    def release_warm_runners(self):
        """Take the primary repository's idle local runners beyond its queued trusted jobs out of service now, not
        after orphan_s: they are the warm targets warm() no longer keeps while fork PR workflows can run.
        A runner a queued trusted job still needs stays; the guest's job-start check fails a fork's job on it."""
        repository = self.cfg.repo
        for kind in self.local_classes:
            idle = sorted((vm for vm in self.vms
                           if vm.kind == kind and vm.state == "assigned" and vm.job_id is None and not vm.releasing
                           and self.vm_repository(vm) == repository),
                          key=lambda vm: vm.assigned_t)
            for vm in idle[:max(0, len(idle) - self.demand(kind, repository))]:
                vm.releasing = True
                self.spawn(self.release_idle(vm, "fork_runs_enabled"))

    def guard_remote(self, job):
        """An untrusted job that a remote runner took anyway (it was idle when the job arrived) is stopped."""
        vm = job.vm
        if (vm is not None and vm.provider != "local" and job.trusted is None and job.run_id is not None
                and job.status != "completed" and job.run_id not in self.verifying
                and self.clock() >= self.verify_retry_at.get(job.run_id, 0.0)):
            # A job first seen running: learn its trust now, not at the next listing. At most once per
            # backoff_max_s per run, so a lookup GitHub keeps failing never becomes a loop on the executor.
            self.verify_retry_at[job.run_id] = self.clock() + self.cfg.backoff_max_s
            self.verifying.add(job.run_id)
            self.spawn(self.verify_run(job.run_id))
        if vm is not None and vm.provider != "local" and job.trusted is False and vm.state not in ("destroying", "gone"):
            self.counters["remote_untrusted_stopped"] += 1
            log("remote_untrusted_stopped", job=job.id, vm=vm.id)
            self.vm_done(vm, "untrusted_job")

    def remote_vm_gone(self, provider, vm_id, reason, exit=None):
        """A remote host's VM left without the scheduler asking: its runner exited, it is missing from the
        host's poll, its start was never taken up, or the host was lost."""
        vm = next((vm for vm in self.vms if vm.id == vm_id and vm.provider == provider), None)
        if vm is None:
            return
        if exit is not None:
            vm.exit = exit
        log("remote_vm_gone", vm=vm_id, provider=provider, reason=reason)
        self.vm_done(vm, reason)
        self.kick()

    def count_all(self, state):
        return sum(1 for vm in self.vms if vm.state == state)

    @staticmethod
    def remote_unserved_jobs(jobs, vms):
        """Match generic jobs to old runners first, preserving qualified runners for tools jobs."""
        available = sorted(vms, key=lambda vm: vm.tools_ready)
        unserved = []
        for job in sorted(jobs, key=lambda job: job.queued_at or job.seen_at):
            match = next((vm for vm in available if not job.tools_required or vm.tools_ready), None)
            if match is None:
                unserved.append(job)
            else:
                available.remove(match)
        return unserved

    def oldest_unserved(self, kinds):
        """class -> when the oldest queued job no VM is on its way to was queued (the VMs on
        their way take the oldest jobs); a class that is only short of its warm target is absent."""
        oldest = {}
        for kind in kinds:
            if kind in self.local_classes and (len(self.repositories) > 1 or self.max_vms):
                # By priority, then age: a lower-priority job's key is pushed PRIORITY_SPAN_S per rank later,
                # so the planner never orders, or holds the room for, a lower-priority class's job ahead of a higher
                # one's. Each repository's claimed VMs take its own oldest jobs; jobs past its max_vms want no VM.
                entries = []
                for repository in self.repositories:
                    queued = sorted(job.queued_at or job.seen_at for job in self.jobs.values()
                                    if job.kind == kind and job.status == "queued" and job.trusted
                                    and self.job_repository(job) == repository)
                    start, room = self.claimed(kind, repository), self.cap_room(kind, repository)
                    rank = self.rank(repository)
                    entries += [(rank, at) for at in queued[start:None if room is None else start + room]]
                unserved = sorted(entries)[self.count(kind, ("creating", "ready"), job_id=None):]
                if unserved:
                    oldest[kind] = unserved[0][1] + unserved[0][0] * PRIORITY_SPAN_S
                continue
            queued = sorted(
                job.queued_at or job.seen_at
                for job in self.jobs.values()
                if job.kind == kind and job.status == "queued" and job.trusted
            )
            unserved = queued[self.count(kind, PIPELINE, job_id=None) :]
            if self.classes.tools_label_of(kind):
                jobs = [job for job in self.jobs.values()
                        if job.kind == kind and job.status == "queued" and job.trusted]
                vms = [vm for vm in self.vms if vm.kind == kind and vm.state in PIPELINE and vm.job_id is None]
                unserved = [job.queued_at or job.seen_at for job in self.remote_unserved_jobs(jobs, vms)]
            if unserved:
                oldest[kind] = unserved[0]
        return oldest

    def fleet(self, now):
        """(class, job, RSS) of every VM that is, or is about to be, running a job: the memory
        the slice still has to find for them is what admission reserves. Also keeps the
        expected peaks current."""
        if now - self.peaks_at >= self.cfg.peak_refresh_s:
            self.refresh_peaks(now)
        return self.fleet_now()

    def fleet_now(self):
        fleet = []
        now = self.clock()
        for vm in self.vms:
            if vm.state in PIPELINE and vm.provider == "local":
                job = self.job_key(vm)
                if job is not None and not self.guest_reporting(vm, now):
                    job = RssFallback(job)
                entry = (vm.kind, job, vm.rss)
                scratch = self.vm_scratch(vm)
                fleet.append(entry if scratch is None else (*entry, scratch))
        return fleet

    def vm_scratch(self, vm):
        """Bytes of RAM scratch the VM holds, or None when it has none. A VM fcd has not reported yet is
        taken to have it if its class does and it was not created without: that is the reservation that
        is made for it, and the sample that follows corrects it."""
        if vm.rss is None:
            return 0 if vm.kind in self.scratch_classes and not vm.no_scratch else None
        return vm.scratch

    def job_key(self, vm):
        job = self.jobs.get(vm.job_id)
        return (job.workflow, job.name) if job else None

    def guest_reporting(self, vm, now):
        """Whether the guest_in_use growth estimate may charge this VM from guest history: always under
        "rss" (nothing reads it then) and before the VM's job has started (no guest reports before that); after
        that only while fcd has brought a guest report in the last guest_stale_s, or the job started that
        recently. A guest that never reports (its agent died, an image without statistics) or stopped is charged
        the peak-RSS figure, as is every VM right after a restart until its first sample."""
        if self.cfg.growth_estimate != "guest_in_use":
            return True
        job = self.jobs.get(vm.job_id)
        started = job.first_step_at if job else None
        if started is None or now - started <= self.cfg.guest_stale_s:
            return True
        return vm.guest_at is not None and now - vm.guest_at <= self.cfg.guest_stale_s

    def guest_histories(self):
        """(guest_by_class, guest_by_job) for expected_peaks: only under the guest_in_use estimate, so "rss"
        computes exactly what it always did."""
        if self.cfg.growth_estimate != "guest_in_use":
            return None, None
        return self.guest_samples, self.job_guest

    def refresh_peaks(self, now):
        self.peaks = expected_peaks(
            self.cfg, self.peak_samples, self.job_peaks, self.scratch_samples, self.job_scratch,
            *self.guest_histories(),
        )
        self.peaks_at = now

    def seed_peaks(self, records):
        """Peak RSS of jobs that finished before this process started, from the timelines."""
        for row in records:
            self.note_peak(row)
        self.refresh_peaks(self.clock())

    def note_peak(self, row):
        self.forecasts.note(row)
        peak = (row.get("resources") or {}).get("peak_rss_bytes")
        if peak and row.get("class") in self.peak_samples:
            self.peak_samples[row["class"]].append(peak / GIB)
            key = (row.get("workflow"), row.get("job_name"))
            runs = self.job_peaks.pop(key, None)
            if runs is None:
                runs = collections.deque(maxlen=self.cfg.peak_job_runs)
            runs.append(peak / GIB)
            self.job_peaks[key] = runs
            while len(self.job_peaks) > self.cfg.window:
                self.job_peaks.popitem(last=False)
        guest = dynamic_admission.guest_in_use_gib(row)
        if guest is not None and row.get("class") in self.guest_samples:
            self.guest_samples[row["class"]].append(guest)
            key = (row.get("workflow"), row.get("job_name"))
            runs = self.job_guest.pop(key, None)
            if runs is None:
                runs = collections.deque(maxlen=self.cfg.peak_job_runs)
            runs.append(guest)
            self.job_guest[key] = runs
            while len(self.job_guest) > self.cfg.window:
                self.job_guest.popitem(last=False)
        scratch = (row.get("resources") or {}).get("scratch_bytes")
        if scratch is not None and row.get("class") in self.scratch_samples:
            self.scratch_samples[row["class"]].append(scratch / GIB)
            key = (row.get("workflow"), row.get("job_name"))
            runs = self.job_scratch.pop(key, None)
            if runs is None:
                runs = collections.deque(maxlen=self.cfg.peak_job_runs)
            runs.append(scratch / GIB)
            self.job_scratch[key] = runs
            while len(self.job_scratch) > self.cfg.window:
                self.job_scratch.popitem(last=False)

    def snapshot(self):
        self.last_snapshot = self.local.snapshot()
        return self.last_snapshot

    def sample_host(self, now):
        if now - self.host_sampled_at < self.cfg.dynamic_admission["sample_s"]:
            return
        self.host_sampled_at = now
        self.host_record_due = True
        self.host_pipeline = []
        self.host_active_vcpus = None
        try:
            self.host_pipeline = [
                {"vm": vm.id, "class": vm.kind, "state": vm.state,
                 "shape": dict(vm.shape) if isinstance(vm.shape, dict) else None,
                 "job_id": vm.job_id,
                 "first_step": self.jobs[vm.job_id].first_step_at if vm.job_id in self.jobs else None}
                for vm in self.vms if vm.state in PIPELINE and vm.provider == "local"
            ]
            self.host_active_vcpus = self.active_vcpus()
            before = self.host_sample.get("sample_at")
            self.host_sample = {**self.local.snapshot(), **self.resource_reader.read(now), "sample_at": now}
            cores, idle = self.host_sample.get("cpu_cores"), self.host_sample.get("cpu_idle_cores")
            if before is not None and cores is not None and idle is not None:
                self.busy_threads.append((before, now, cores - idle))
            self.shadow_policy.observe(self.host_sample, now)
            self.dynamic_policy.observe(self.host_sample, now)
            self.pool_speed_tracker.observe_host(self.host_sample, active_vcpus=self.host_active_vcpus)
        except Exception as error:
            # Enabled classes fail closed on this sample; the legacy path remains independent.
            self.host_sample = {"sample_at": now, "resource_error": type(error).__name__}
            self.pool_speed_tracker.observe_host(self.host_sample, active_vcpus=None)
            self.counters["host_probe_failed"] += 1
            log("host_probe_failed", error=str(error)[:300])
        self.sample_pressure(now)

    def host_busy_threads(self, start, end):
        """The host's average busy CPU threads from `start` to `end`: the host samples, each weighted by how much of
        the time it is about lies in there. None when they cover less than half of it: a restart in the middle, or
        a job so short that no sample after its start had been taken when it ended."""
        if start is None or end is None or end <= start:
            return None
        parts = [(min(to, end) - max(since, start), busy) for since, to, busy in self.busy_threads
                 if to > start and since < end]
        covered = sum(seconds for seconds, _ in parts)
        if covered < (end - start) / 2:
            return None
        return round(sum(seconds * busy for seconds, busy in parts) / covered, 1)

    def sample_pressure(self, now):
        """CI's own and the agents' pressure, what each pressure rule would decide on this sample
        (dynamic_admission.PressureRules), and the queued jobs no VM is coming for, by class (classes with none are
        left out), taken before planning so it sees the inputs the decision sees. Only
        record_host reads it: no live or shadow decision does, and a failure here leaves nulls in the row."""
        self.pressure_record = {**NO_GROUP_PRESSURE, "pressure_rules": None, "uncovered_jobs": None}
        try:
            groups = self.local.host.group_pressure()
            self.pressure_record.update(groups)
            booting = self.booting()
            charge = sum(self.cfg.charge_gib[kind] for kind in booting)
            self.pressure_record["pressure_rules"] = self.pressure_rules.compare(
                {kind: (self.candidate_forecast(kind), self.candidate_vcpus(kind)) for kind in self.local_classes},
                self.host_sample, groups["ci_mem_psi"], groups["ci_io_full_psi"],
                sum(vm["class"] != "fast" for vm in self.host_pipeline),
                self.shadow_pending(now, update=False), now,
                hard=lambda kind, snap: admission(self.cfg, snap, charge, len(booting), kind),
                active_vcpus=self.host_active_vcpus)
            uncovered = {kind: self.uncovered_jobs(kind) for kind in self.local_classes}
            self.pressure_record["uncovered_jobs"] = {kind: count for kind, count in uncovered.items() if count}
        except Exception as error:
            self.counters["pressure_rules_failed"] += 1
            log("pressure_rules_failed", error=str(error)[:300])

    def shadow_pending(self, now, update=True):
        """Pending demand of every local pipeline VM, for enforced and shadow admission and the router.

        Each VM is charged dynamic_admission.pending_demand of its accepted reservation or fresh
        forecast: the memory it is expected to still grow (Forecasts.expected_remaining of its
        job/class cohort at its current RSS, recomputed every call) until it leaves PIPELINE, and
        its CPU, disk and scratch until a host sample taken at or after first step + ramp_s. The
        memory charges are then scaled together to dynamic_admission.fleet_growth_gib: what the
        fleet is expected to add over the next growth_horizon_s, net of VMs expected to finish.
        The candidate keeps its p90 in decide(); the reserve covers the variance.
        """
        pending, growth = [], []
        disk_ceiling = ...  # Forecasts.disk_write_ceiling, read once and only when a VM needs it
        for kind in self.local_classes:
            queued = iter(self.queued_work(kind))
            unbound = self.unbound_supply(kind)
            bound = [vm for vm in self.vms if vm.kind == kind and vm.state in PIPELINE and vm.job_id is not None]
            # Logical FIFO coverage reserves work before GitHub identifies its actual runner.
            # It never writes vm.job_id or treats the requested size as an actual shape.
            for vm in [*unbound, *bound]:
                actual = self.jobs.get(vm.job_id)
                job = next(queued, None) if vm.job_id is None else actual
                started = actual.first_step_at if actual else None
                ramped_at = started + self.cfg.dynamic_admission["ramp_s"] if started is not None else None
                ramped = ramped_at is not None and self.host_sampled_at >= ramped_at
                work = ({"job_id": vm.job_id if vm.job_id is not None else job.id}
                        if vm.job_id is not None or job else {"class": kind})
                reservation = vm.admission_reservation
                shape = vm.shape
                if shape is None and vm.state == "creating" and reservation is not None:
                    shape = reservation.get("shape")
                # Only the same concrete work owns an accepted forecast. Cancellation,
                # reuse and warm targets resolve fresh demand for their current FIFO owner.
                key = (job.workflow, job.name) if job else None
                if (reservation is not None and "job_id" in work and reservation.get("work") == work
                        and reservation.get("shape") == shape and reservation.get("demand") is not None):
                    demand = reservation.get("demand")
                else:
                    scratch_gib = self.cfg.scratch_default_gib.get(kind) if self.vm_scratch(vm) is not None else 0.0
                    forecast = self.forecasts.forecast(kind, key, shape, scratch_gib)
                    demand = forecast.get("p90")
                    source = forecast.get("source")
                    if source == dynamic_admission.SHAPE_CEILING:
                        demand = {**demand, "source": source}  # counted as pending_shape_ceiling in decide()
                    if not (isinstance(demand, dict) and all(dynamic_admission._number(demand.get(resource))
                                                             for resource in dynamic_admission.RESOURCES)):
                        # No history and no usable VM shape (forecast() already charges a known shape its
                        # ceiling): charge its class's configured shape's ceiling instead of unknown demand,
                        # which refused every class's create as unknown_forecast.
                        if disk_ceiling is ...:
                            disk_ceiling = self.forecasts.disk_write_ceiling()
                        ceiling = dynamic_admission.shape_ceiling_demand(
                            shape if dynamic_admission._shape(shape) else self.shapes.get(kind),
                            scratch_gib, disk_ceiling)
                        if ceiling is not None:
                            demand, source = ceiling, dynamic_admission.SHAPE_CEILING
                    # Only create() establishes a requested-shape reservation. A later
                    # observation can transfer its work, never manufacture provisional size.
                    # A shape ceiling is not history: it is shown as the source, never kept as demand.
                    if update and reservation is not None and isinstance(shape, dict):
                        vm.admission_reservation = {"shape": dict(shape), "work": work, "source": source,
                                                    "demand": forecast.get("p90") if source in dynamic_admission.FORECAST_SOURCES else None}
                    elif update:
                        vm.admission_reservation = None
                rss_gib = vm.rss / GIB if vm.rss is not None else None
                expected = self.forecasts.expected_remaining(kind, key, shape, rss_gib, guest=self.guest_reporting(vm, now))
                charge = dynamic_admission.pending_demand(demand, vm.rss, ramped, expected)
                if charge is not None:
                    pending.append(charge)
                    if isinstance(charge, dict) and dynamic_admission._number(charge.get("memory_gib")):
                        # Only a forecast job's own cohort says how long it runs; without one the
                        # VM is charged its whole growth at once and never released, as before.
                        known = expected is not None and started is not None
                        growth.append((charge, {
                            "expected_gib": charge["memory_gib"],
                            "elapsed_s": max(0.0, now - started) if known else None,
                            "durations": self.forecasts.cohort_durations(kind, key, shape) if known else None,
                            "rss_gib": rss_gib}))
        # fleet_growth: the sum assumes every VM peaks at once and none finishes first.
        # Scale each memory charge so the pending memory is the fleet's expected growth.
        total = sum(entry["expected_gib"] for _, entry in growth)
        if total > 0:
            fleet = dynamic_admission.fleet_growth_gib([entry for _, entry in growth], self.cfg.dynamic_admission)
            scale = max(self.cfg.dynamic_admission["growth_floor"], min(1.0, fleet / total))
            for charge, _ in growth:
                charge["memory_gib"] *= scale
        return pending

    def queued_work(self, kind):
        bound = {vm.job_id for vm in self.vms if vm.state in PIPELINE and vm.job_id is not None}
        return sorted((job for job in self.jobs.values() if job.kind == kind and job.status == "queued"
                       and job.trusted and job.id not in bound),
                      key=lambda job: (job.queued_at or job.seen_at, job.id))

    def unbound_supply(self, kind):
        return sorted((vm for vm in self.vms if vm.kind == kind and vm.state in PIPELINE and vm.job_id is None),
                      key=lambda vm: vm.created_t)

    def candidate_job(self, kind, creates=()):
        """The next FIFO job after supply-covered work and this pass's planned prefix."""
        queued = self.queued_work(kind)
        supply = len(self.unbound_supply(kind)) + creates.count(kind)
        return queued[supply] if supply < len(queued) else None

    def candidate_forecast(self, kind, creates=()):
        """The next FIFO job's forecast. Without history it is the class shape's ceiling (Forecasts.forecast),
        with the scratch the class is configured to fill when its VMs get a scratch drive."""
        job = self.candidate_job(kind, creates)
        scratch_gib = self.cfg.scratch_default_gib.get(kind) if kind in self.scratch_classes else 0.0
        return self.forecasts.forecast(kind, (job.workflow, job.name) if job else None, self.shapes.get(kind),
                                       scratch_gib)

    @staticmethod
    def _shape_vcpus(shape):
        if not isinstance(shape, dict):
            return None
        vcpus = shape.get("vcpus")
        return vcpus if dynamic_admission._number(vcpus) and vcpus > 0 else None

    def candidate_vcpus(self, kind):
        """Allocated vCPUs of one new local VM of `kind`, from fcd's reported shape, or None if unknown."""
        return self._shape_vcpus(self.shapes.get(kind))

    def active_vcpus(self):
        """Total allocated vCPUs across all local non-destroying pipeline VMs, or None if any VM's shape is unknown."""
        total = 0
        for vm in self.vms:
            if vm.state not in PIPELINE or vm.provider != "local":
                continue
            vcpus = self._shape_vcpus(vm.shape)
            if vcpus is None and vm.shape is None and isinstance(vm.admission_reservation, dict):
                vcpus = self._shape_vcpus(vm.admission_reservation.get("shape"))
            if vcpus is None and vm.shape is None:
                vcpus = self._shape_vcpus(self.shapes.get(vm.kind))
            if vcpus is None:
                return None
            total += vcpus
        return total

    def start_memory_charge(self, kind, forecast=None, creates=()):
        try:
            forecast = forecast if forecast is not None else self.candidate_forecast(kind, creates)
        except Exception:
            forecast = {}
        demand = forecast.get("p90") or {}
        values = [demand.get(key) for key in ("memory_gib", "scratch_gib")]
        if all(type(value) in (int, float) and math.isfinite(value) and value >= 0 for value in values):
            return sum(values)
        # Legacy creates remain allowed without forecasts. Charge the whole budget
        # so no dynamic start can follow unknown legacy demand inside the window.
        return self.cfg.dynamic_admission["memory_start_limit_gib"]

    def dynamic_candidate(self, policy, now, decisions, enabled, max_creates=1, pending=None):
        """Reserve each planned prefix; commit pacing after the round. Shadow stays single-start."""
        selected = 0
        considered = set()

        def decide(kind, hard, legacy, creates):
            nonlocal pending, selected
            if kind not in enabled:
                return legacy, False
            try:
                if pending is None:
                    pending = self.shadow_pending(now)
                planned = []
                planned_start_gib = 0
                active = self.active_vcpus()
                prefix = []
                for previous in creates:
                    previous_forecast = self.candidate_forecast(previous, prefix)
                    planned.append(previous_forecast.get("p90"))
                    if policy.cfg["memory_start_limit_gib"]:
                        planned_start_gib += self.start_memory_charge(previous, previous_forecast)
                    if active is not None:
                        previous_vcpus = self.candidate_vcpus(previous)
                        active = active + previous_vcpus if previous_vcpus is not None else None
                    prefix.append(previous)
                forecast = self.candidate_forecast(kind, creates)
                decision = policy.decide(kind, forecast, self.host_sample, [*pending, *planned], now,
                                         hard_reason=hard or ("settle" if selected >= max_creates else None),
                                         planned_start_gib=planned_start_gib,
                                         active_vcpus=active, candidate_vcpus=self.candidate_vcpus(kind))
            except Exception as error:
                decision = {"allowed": False, "signal": hard or "dynamic_error", "error": type(error).__name__}
            if kind not in considered:
                decisions[kind] = decision
                considered.add(kind)
            if decision["allowed"]:
                selected += 1
                return None, False
            return decision["signal"], decision["signal"] in RESOURCE_REFUSALS

        return decide

    def compare_shadow(self, now, wanted):
        try:
            self._compare_shadow(now, wanted)
        except Exception as error:
            self.counters["shadow_failed"] += 1
            self.shadow_view = {"mode": "shadow", "at": now, "signal": "shadow_error", "error": type(error).__name__}
            log("admission_shadow_failed", error=str(error)[:300], enforced=self.last_decision)

    def _compare_shadow(self, now, wanted):
        snap = self.host_sample
        pending = self.shadow_pending(now)
        booting = self.booting()
        active = self.active_vcpus()
        decisions = {}
        for kind in self.local_classes:
            forecast = self.candidate_forecast(kind)
            hard = admission(self.cfg, snap, sum(self.cfg.charge_gib[k] for k in booting), len(booting), kind)
            decisions[kind] = self.shadow_policy.decide(kind, forecast, snap, pending, now, hard_reason=hard,
                                                        active_vcpus=active, candidate_vcpus=self.candidate_vcpus(kind))
        creates, _ = self.local.plan(self.cfg, snap, wanted, self.oldest_unserved(wanted), self.fleet_now(), booting, self.peaks,
                                     candidate=self.dynamic_candidate(self.shadow_policy, now, decisions, self.local_classes))
        selected = creates[0] if creates else None
        if selected is not None:
            charge = self.start_memory_charge(selected) if self.cfg.dynamic_admission["memory_start_limit_gib"] else 0
            self.shadow_policy.commit_start(now, charge)
        self.shadow_view = {"mode": "shadow", "at": now, "per_class": decisions, "selected": selected,
                            "policy": self.shadow_policy.status(), "history": self.forecasts.status()}

    def record_host(self, now):
        if not self.host_record_due:
            return
        self.host_record_due = False
        # Refresh explanations on idle passes too, so /status.json and samples never retain
        # an obsolete queue decision just because no VM is currently wanted.
        if self.shadow_view.get("at") != now:
            self.compare_shadow(now, {})
        log("admission_shadow", at=now, enforced=self.last_decision, dynamic=self.shadow_view)
        row = {"v": 1, "at": now, **self.host_sample, **self.pressure_record,
               "vms": {kind: sum(vm["class"] == kind for vm in self.host_pipeline) for kind in self.local_classes},
               "active_vcpus": self.host_active_vcpus,
               "max_active_vcpus": self.dynamic_policy.cfg["max_active_vcpus"],
               "pipeline_vms": self.host_pipeline,
               "decision": self.last_decision, "shadow": self.shadow_view, "refusals": dict(self.refusals)}
        if self.host_sink is not None:
            try:
                if not self.host_sink.write(row):
                    self.counters["host_sample_skipped"] += 1
            except (OSError, ValueError) as error:
                self.counters["host_sample_failed"] += 1
                log("host_sample_failed", error=str(error)[:300])

    def create(self, kind, scratch=True, provider=None):
        """`provider`: the remote host planned for it (a local class's VM is fcd's). `scratch` False: the host cannot spare the RAM for this VM's scratch drive, so fcd is told to
        create it without. Otherwise fcd decides for itself, as it does for a warm VM no create asked for."""
        if self.never_online_streak[kind] >= self.cfg.never_online_threshold:
            self.never_online_until[kind] = self.clock() + self.never_online_delay[kind]
            self.dirty = True
        reservation = None
        try:
            shape = self.shapes.get(kind)
            if isinstance(shape, dict):
                job = self.candidate_job(kind)
                forecast = self.candidate_forecast(kind)
                reservation = {"shape": dict(shape), "work": {"job_id": job.id} if job else {"class": kind},
                               "source": forecast.get("source"),
                               "demand": forecast.get("p90") if forecast.get("source") in dynamic_admission.FORECAST_SOURCES else None}
        except Exception:
            # Forecast observation cannot change legacy creates. Enabled admission already
            # checked its forecast; an unavailable reservation remains unknown to later passes.
            pass
        vm = Vm(kind=kind, created_t=self.clock(), provider=provider or self.classes.provider_of(kind),
                no_scratch=not scratch, admission_reservation=reservation)
        if provider is not None:
            vm.tools_ready = self.providers[provider].supports_tools(kind)
        self.vms.append(vm)
        self.spawn(self.provision(vm))

    def claim(self, vm, repository=None):
        """Mint `vm`'s runner for `repository` (the primary's when None) and hand it over."""
        vm.state, vm.claimed_t = "minting", self.clock()
        vm.repository = repository or self.cfg.repo
        self.spawn(self.serve(vm))

    def reap(self, now):
        """Destroy runners no queued job needs: a cancelled job leaves its runner idle."""
        for kind in self.classes.names:
            idle = sorted(
                (
                    vm
                    for vm in self.vms
                    if vm.kind == kind
                    and vm.state == "assigned"
                    and vm.job_id is None
                    and now - vm.assigned_t >= self.cfg.orphan_s
                    and not self.doubted(vm, now)  # check_online judges it; a reap would hide a dead runner
                ),
                key=lambda vm: vm.assigned_t,
            )
            surplus = self.count(kind, ("assigned",), job_id=None) - self.doubts(kind) - (
                self.demand(kind) + self.warm(kind)
            )
            retire = idle[:max(0, surplus)]
            if kind in self.local_classes and len(self.repositories) > 1:
                # A runner serves only its own repository's jobs: each repository's surplus is its own.
                retire = []
                for repository in self.repositories:
                    own = [vm for vm in idle if self.vm_repository(vm) == repository]
                    extra = self.claimed(kind, repository, ("assigned",)) - (
                        self.demand(kind, repository) + (self.warm(kind) if repository == self.cfg.repo else 0))
                    retire += own[:max(0, extra)]
                # A runner of a repository no longer configured (adopted after config.json dropped it) serves no
                # job here: retire it, as an idle surplus runner.
                retire += [vm for vm in idle if self.vm_repository(vm) not in self.repositories]
            if self.classes.tools_label_of(kind):
                generic_demand = sum(1 for job in self.jobs.values() if job.kind == kind and job.status == "queued"
                                     and job.trusted and not job.tools_required)
                obsolete = max(0, self.count(kind, ("assigned",), job_id=None, tools_ready=False) - generic_demand)
                retire = [vm for vm in idle if not vm.tools_ready][:obsolete]
                retire += [vm for vm in idle if vm not in retire][:max(0, surplus - len(retire))]
            for vm in retire:
                if not vm.releasing and now >= vm.retry_at:
                    vm.releasing = True
                    self.spawn(self.release_idle(vm))

    def rate_limited(self, now):
        """Polling mode: whether GitHub's last rate-limit answer still holds (its reset is ahead), when the scheduler
        starts none of its timed reads (polls, reconcile, runner and fork-setting checks) and the client sends no
        request. Each hold is logged once, with its reset. Webhook mode: never, as before polling mode."""
        limit = getattr(self.github, "limit", None)
        if not self.cfg.polling or limit is None:
            return False
        holds, until = limit.snapshot()
        if holds > self.rate_limit_logged:  # a hold began since the last look, even one already over
            self.counters["github_rate_limited"] += holds - self.rate_limit_logged
            self.rate_limit_logged = holds
            log("github_rate_limited", until=until, wait_s=round(max(0.0, until - now), 1))
        return until is not None and now < until

    def quiet(self, error):
        """A rate-limit answer in polling mode: the hold's own log line says it, so the failed read logs nothing."""
        return self.cfg.polling and getattr(error, "reset_at", None) is not None

    def watch_queued(self, now):
        """Polling mode: read every repository's queued jobs every queued_poll_s (no webhook will say them)."""
        if self.cfg.polling and self.queued_polling is None and now >= self.queued_poll_at:
            self.queued_polling = self.spawn(self.poll_queued())

    async def poll_queued(self):
        """Every configured repository's queued, running and held runs and all of their jobs (GitHub.queued_jobs),
        whatever their workflow: the demand poll reads only runs it expects a server job in, and a webhook
        deployment learns of the rest by delivery. A repository whose read fails is read again next interval. The next
        read starts queued_poll_s after this one started (at once when a read took longer), so a slow read does not
        stretch the interval."""
        started = self.clock()
        try:
            for repository in self.repositories:
                try:
                    listed = await self.blocking(self.client(repository).queued_jobs)
                except GithubError as error:
                    self.counters["queued_poll_failed"] += 1
                    if not self.quiet(error):
                        log("queued_poll_failed", repo=repository, status=error.status, path=error.path,
                            detail=error.detail)
                    continue
                for rec in listed:
                    if self.classes.class_of(rec["labels"]):  # a hosted job is not ours
                        self.observe(self.stamped(rec, repository))
            self.counters["queued_polls"] += 1
        finally:
            self.queued_poll_at = started + self.cfg.queued_poll_s
            self.queued_polling = None
            self.kick()

    def watch_demand(self, now):
        """Read demand directly on a short timer, so it does not wait for webhooks."""
        if self.polling is None and now >= self.poll_at:
            self.polling = self.spawn(self.poll_demand())

    def runs_to_read(self, runs, now):
        """The listed runs whose jobs are worth reading now: a run not seen before; a run of a
        workflow known to use server labels that changed since its jobs were read (at most every
        poll_rescan_s); a run of any other workflow that changed while it is young. Runs that may
        hold a server job first, newest first, at most poll_scan_cap. A young held run is read again
        even unchanged: its jobs may have been created after the first read, and a held job must be
        seen held, before GitHub lets it go (each read is a free 304 while nothing changed)."""
        c, wanted = self.cfg, []
        for run in runs:
            seen = self.runs_seen.get((run["id"], run.get("run_attempt", 1)))
            known = run.get("path") in self.server_paths
            young = now - (parse_time(run.get("created_at")) or now) <= c.poll_young_s
            if seen is None:
                pass
            elif now - seen["t"] < c.poll_rescan_s:
                continue
            elif seen["updated"] == run.get("updated_at") and not (run.get("status") in HELD and young):
                continue
            elif not known and not young:
                continue
            wanted.append((not known, -(parse_time(run.get("created_at")) or 0), run))
        return [run for *_key, run in sorted(wanted, key=lambda w: w[:2])[: c.poll_scan_cap]]

    async def listed_runs(self):  # -> (runs, run id -> repository, the primary's listing error or None)
        """Every served repository's active runs, as (runs, run id -> repository, error). The primary's failed listing
        is returned for the poll to raise once the other repositories' runs are read: the poll fails as it always
        did. Another repository's is counted and read again next poll (repository_failed)."""
        runs, owner, primary_error = [], {}, None
        for repository in self.repositories:
            try:
                listed = await self.blocking(self.client(repository).active_runs)
            except GithubError as error:
                if repository == self.cfg.repo:
                    primary_error = error  # the poll's failure, raised once the others' runs are read
                else:
                    self.repository_failed("poll", repository, error)
                continue
            for run in listed:
                owner[run["id"]] = repository
            runs += listed
        return runs, owner, primary_error

    async def poll_demand(self):
        try:
            runs, owner, primary_error = await self.listed_runs()
            now = self.clock()
            wanted = self.runs_to_read(runs, now)
            read = await asyncio.gather(
                *(self.blocking(self.client(owner[run["id"]]).run_jobs, run) for run in wanted),
                return_exceptions=True,
            )
            for run, recs in zip(wanted, read):
                if isinstance(recs, GithubError):
                    self.counters["poll_run_failed"] += 1
                    continue
                if isinstance(recs, BaseException):
                    raise recs
                self.runs_seen[(run["id"], run.get("run_attempt", 1))] = {
                    "updated": run.get("updated_at"), "t": now,
                }  # fmt: skip
                if any(self.classes.class_of(rec["labels"]) for rec in recs):
                    self.server_paths.add(run.get("path"))
                for rec in recs:
                    if self.classes.class_of(rec["labels"]):  # a hosted job of a mixed workflow is not ours
                        self.observe(self.stamped(rec, owner[run["id"]]))
            if primary_error is not None:
                raise primary_error  # a failed poll, as before multi-repository serving (nothing pruned); the others were read
            live = {(run["id"], run.get("run_attempt", 1)) for run in runs}
            self.runs_seen = {k: v for k, v in self.runs_seen.items() if k in live}
            self.github.forget_memo(300)  # one memo for every repository's client
            self.poll_busy = any(
                job.status == "queued" for job in self.jobs.values()
            ) or any(
                run.get("path") in self.server_paths
                and now - (parse_time(run.get("created_at")) or now) < self.cfg.poll_hot_s
                for run in runs
            )
            self.counters["polls"] += 1
        except GithubError as error:
            self.counters["poll_failed"] += 1
            self.poll_busy = False
            if not self.quiet(error):
                log("poll_failed", status=error.status, path=error.path, detail=error.detail)
        finally:
            # The next look is quick while a server job waits for a runner or one is about to
            # appear, not while jobs merely run, and not when the rate limit is nearly spent.
            remaining = self.rate_remaining()
            quick = self.poll_busy and (remaining is None or remaining > self.cfg.poll_rate_floor)
            self.poll_at = self.clock() + (self.cfg.poll_busy_s if quick else self.cfg.poll_s)
            self.polling = None
            self.kick()

    def rate_remaining(self):
        """The installation's remaining rate limit, as the last client to hear it said (one token for every
        repository, so the lowest answer is the freshest)."""
        seen = [value for value in (getattr(client, "rate_remaining", None)
                                    for client in (self.github, *self.clients.values()))
                if value is not None]
        return min(seen) if seen else None

    async def listed_runners(self, repositories):
        """({runner name: runner} of every repository in `repositories`, {repository: error} of those whose listing
        failed). A failed repository's runners are unknown, not unregistered: the caller judges none of them. Another
        repository's failure is counted here; the primary's is the caller's failure, as it always was."""
        listed, failed = {}, {}
        for repository in repositories:
            try:
                listed.update({r.get("name"): r for r in await self.blocking(self.client(repository).runners)})
            except GithubError as error:
                if repository != self.cfg.repo:
                    self.repository_failed("runners_listing", repository, error)
                failed[repository] = error
        return listed, failed

    def watch_online(self, now):
        """Look at GitHub when an idle runner has been assigned long enough to be online."""
        if self.online_check is not None or now < self.online_check_at:
            return
        if any(self.unverified(vm, now) for vm in self.vms):
            self.online_check_at = now + self.cfg.runner_check_s
            self.online_check = self.spawn(self.check_online())

    def unverified(self, vm, now):
        return (
            vm.state == "assigned"
            and vm.online_t is None
            and vm.job_id is None
            and not vm.releasing
            and now - (vm.assigned_t or now) >= self.cfg.runner_online_s
        )

    def listing_stale(self, listed):
        """GitHub's runner listing lists none of our VMs' runners online, yet one with an in-progress job (GitHub's own
        job event) offline and not busy. 2026-12-02 03:22-03:30Z it showed every fc-ci runner so, a busy one too, for
        8 minutes: trusting it counted 12 healthy small runners never online and backed small creates off for an hour.
        One runner that died mid-job, beside any runner listed online, leaves the listing trusted."""
        ours = [(vm, listed[vm.runner_name]) for vm in self.vms if vm.runner_name in listed]
        if any(runner.get("status") == "online" for _vm, runner in ours):
            return False
        return any(
            runner.get("status") == "offline" and not runner.get("busy")
            and vm.job_id in self.jobs and self.jobs[vm.job_id].status == "in_progress"
            for vm, runner in ours
        )  # fmt: skip

    def runner_online(self, vm, now):
        if vm.online_t is None:
            vm.online_t = now
            signals = self.signals(self.vm_repository(vm))  # its own repository's breaker, not the primary's
            signals.never_online_streak[vm.kind] = 0
            signals.never_online_until[vm.kind] = 0.0
            signals.never_online_delay[vm.kind] = 0.0
            signals.never_online_hold_t[vm.kind] = 0.0
            # Any served repository's runner of this class coming online proves this host and GitHub can
            # bring one online, so it also clears the primary's tripped breaker. Otherwise a probe the primary's
            # breaker paid for (create()) can go to another repository (local_wants: its min_vms ranks first), and
            # the primary re-arms its hold for ever. Only a success crosses over: another repository's failures
            # still never throttle the primary, and the primary's runners never clear another's breaker.
            if signals is not self and self.never_online_streak[vm.kind] >= self.cfg.never_online_threshold:
                log("never_online_cleared", kind=vm.kind, streak=self.never_online_streak[vm.kind],
                    repository=self.vm_repository(vm))
                self.never_online_streak[vm.kind] = 0
                self.never_online_until[vm.kind] = 0.0
                self.never_online_delay[vm.kind] = 0.0
                self.never_online_hold_t[vm.kind] = 0.0
            self.dirty = True

    def runner_never_online(self, vm, now):
        if vm.never_online_counted:
            return
        vm.never_online_counted = True
        kind = vm.kind
        # The runner's own repository's events and breaker: another repository's never throttle the primary's.
        repository = self.vm_repository(vm)
        signals = self.signals(repository)
        signals.runner_events[kind]["runner_never_online"].append(now)
        self.counters["runner_never_online"] += 1
        tripped = signals.never_online_streak[kind] >= self.cfg.never_online_threshold
        signals.never_online_streak[kind] += 1
        self.dirty = True
        if signals.never_online_streak[kind] < self.cfg.never_online_threshold:
            return
        extra = {"repository": repository} if signals is not self else {}
        # Only a probe, a runner assigned at or after the hold episode began, escalates it. The runners
        # already booting when the breaker trips fail of the same cause for up to runner_never_online_s after it;
        # counting each as a fresh escalation took the hold to its maximum before any probe ran. Such a runner
        # still counts in the streak and its events, and re-arms a hold that has run out at the first step, but
        # never doubles the delay or moves a running hold later. An episode start of 0 (a state file from
        # before it was saved) judges every runner a probe: the escalation before only failed probes escalated.
        if tripped and vm.assigned_t is not None and vm.assigned_t < signals.never_online_hold_t[kind]:
            if now < signals.never_online_until[kind]:
                return
            delay = self.cfg.never_online_backoff_s
            signals.never_online_until[kind] = now + delay
            log("never_online_backoff", kind=kind, count=signals.never_online_streak[kind], delay_s=delay,
                in_flight=True, **extra)
            return
        # Every escalation starts a new episode: a ready VM handed out during the hold it replaces (the hold stops
        # creates, not hand-outs) is in flight for the next step, so one round of hand-outs doubles it at most once.
        signals.never_online_hold_t[kind] = now
        delay = min(self.cfg.never_online_backoff_max_s,
                    signals.never_online_delay[kind] * 2 or self.cfg.never_online_backoff_s)
        signals.never_online_delay[kind] = delay
        signals.never_online_until[kind] = now + delay
        log("never_online_backoff", kind=kind, count=signals.never_online_streak[kind], delay_s=delay, **extra)

    async def check_online(self):
        """Replace the VM of every runner GitHub still does not list online: a job it was
        counted for would otherwise wait for ever behind an idle runner that is not there."""
        try:
            try:
                listed, unlisted = await self.listed_runners(sorted(
                    {self.vm_repository(vm) for vm in self.vms if vm.state == "assigned" and vm.online_t is None}
                    - {None}, key=lambda name: (name not in self.repositories, name)) or [self.cfg.repo])
            except GithubError as error:
                self.counters["online_check_failed"] += 1
                if not self.quiet(error):
                    log("online_check_failed", status=error.status)
                return
            if self.cfg.repo in unlisted:
                # The check's failure, as before multi-repository serving: none of the primary's runners is judged. The other
                # repositories' runners still are.
                self.counters["online_check_failed"] += 1
                if not self.quiet(unlisted[self.cfg.repo]):
                    log("online_check_failed", status=unlisted[self.cfg.repo].status)
            if self.listing_stale(listed):
                # A listing GitHub's own job events contradict judges nothing, as a failed one: looked at next check.
                self.counters["online_check_stale"] += 1
                log("online_check_stale")
                return
            now = self.clock()
            for vm in list(self.vms):
                if vm.state != "assigned" or vm.online_t is not None:
                    continue
                if self.vm_repository(vm) in unlisted:
                    continue  # its repository's listing failed: unknown, not unregistered; looked at next check
                runner = listed.get(vm.runner_name)
                if runner and (runner.get("status") == "online" or runner.get("busy")):
                    self.runner_online(vm, now)
                elif not self.unverified(vm, now) or now < vm.retry_at:
                    continue
                elif now - vm.assigned_t < max(self.cfg.runner_online_s, self.cfg.runner_never_online_s):
                    vm.offline_seen = True  # its replacement is planned now; it may yet come online
                else:
                    self.runner_never_online(vm, now)
                    log(
                        "runner_never_online", vm=vm.id, kind=vm.kind,
                        registered=bool(runner), age_s=round(now - vm.assigned_t, 1),
                    )  # fmt: skip
                    # Registration first, like any idle runner: GitHub refuses to delete one that
                    # has a job (it came online after this listing), and then the VM stays.
                    vm.releasing = True
                    self.spawn(self.release_idle(vm, "runner_never_online"))
        finally:
            self.online_check = None
            self.kick()

    async def release_idle(self, vm, reason="no_job"):
        """Take a surplus idle runner out of service without losing a job. GitHub
        hands a job to any matching idle runner, possibly before our webhook says so,
        and refuses to delete a runner that has one: so remove the registration
        first, and keep the VM if that is refused."""
        try:
            try:
                runner_id = vm.runner_id
                client = self.client(self.vm_repository(vm))
                if runner_id is None:
                    named = [
                        r for r in await self.blocking(client.runners)
                        if r["name"] == vm.runner_name
                    ]  # fmt: skip
                    runner_id = named[0]["id"] if named else None
                if runner_id is not None:
                    await self.blocking(client.delete_runner, runner_id)
                    vm.runner_id = None  # gone: retire need not delete it again
            except GithubError as error:
                vm.retry_at = self.clock() + self.cfg.backoff_max_s
                self.counters["idle_runner_kept"] += 1
                log("idle_runner_kept", vm=vm.id, status=error.status)
                return
            if vm.state == "assigned" and vm.job_id is None:
                vm.state = "destroying"
                await self.retire(vm, reason)
        finally:
            vm.releasing = False

    def prune(self, now):
        for job_id, at in list(self.released.items()):
            if now - at > self.cfg.completed_ttl_s:  # GitHub never named the job again
                del self.released[job_id]
        for job_id, job in list(self.jobs.items()):
            if job.recorded_at is not None and now - job.recorded_at > self.cfg.completed_ttl_s:
                del self.jobs[job_id]
                self.untrusted_jobs.discard(job_id)
                if not any(j.run_id == job.run_id for j in self.jobs.values()):
                    self.runs.pop((self.job_repository(job), job.run_id), None)
                    self.verify_retry_at.pop((self.job_repository(job), job.run_id), None)

    # ---------------------------------------------------------- VM lifecycle

    def provider_of(self, vm):
        return self.providers[vm.provider]

    async def provision(self, vm):
        try:
            options = {"tools": vm.tools_ready} if vm.provider != "local" else {}
            if vm.provider == "local" and vm.kind in self.size_fallbacks:
                options["size"] = self.size_fallbacks[vm.kind]["serving"]
            reply = await self.provider_of(vm).create(
                vm.kind, scratch=False if vm.no_scratch and vm.kind in self.scratch_classes else None, **options
            )
            vm.id, vm.runner_name = reply["vm"], reply["runner_name"]
            if vm.provider == "local" and isinstance(reply.get("guest_ip"), str):
                vm.guest_ip = reply["guest_ip"]  # remote hosts' guests do not use this host's services
            vm.tools_ready = reply.get("tools_ready", False)
            vm.shape = reply.get("shape")
            vm.placement, vm.boot = reply.get("placement"), reply.get("boot")
            if vm.admission_reservation is not None and vm.shape != vm.admission_reservation.get("shape"):
                vm.admission_reservation = None
        except (capacity.ProviderError, KeyError, ValueError) as error:
            # fcd destroys a VM whose create failed or was cancelled.
            self.vms.remove(vm)
            code = error.code if isinstance(error, capacity.ProviderError) else "bad_reply"
            if code == "capacity":
                self.refusals["fcd_capacity" if vm.provider == "local" else "remote_capacity"] += 1
                self.no_create_until[vm.kind] = self.clock() + self.cfg.backoff_min_s
            elif code != "tools_not_available":
                self.fail(vm.kind, "create")
                log("create_failed", kind=vm.kind, error=code, detail=getattr(error, "detail", ""))
            self.kick()
            return
        vm.phases_ms = dict(reply.get("phases_ms") or {})
        vm.state, vm.ready_t = "ready", self.clock()
        self.by_runner[vm.runner_name] = vm
        self.streak[vm.kind] = 0
        self.dirty = True
        self.publish_callers()  # a new VM in a reused slot ends whatever that address meant before
        log("vm_ready", vm=vm.id, kind=vm.kind, phases_ms=vm.phases_ms)
        self.kick()

    async def serve(self, vm):
        try:
            await self.hand_over(vm)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - never leave a claimed VM behind
            log("serve_failed", vm=vm.id, error=repr(error)[:200])
            vm.registration_unknown = True
            self.fail(vm.kind, "serve")
            await self.retire(vm, "internal_error")

    async def hand_over(self, vm):
        """Mint a JIT config for a claimed VM and assign it."""
        try:
            jit = await self.mint_runner(vm)
        except GithubError as error:
            # mint_runner set vm.registration_unknown: whether any attempt's runner may still be registered.
            if vm.repository not in (None, self.cfg.repo):
                await self.mint_failed_elsewhere(vm, error)
                return
            self.fail(vm.kind, "mint")
            self.mint_block[vm.kind] = self.blocked_until[vm.kind]  # holds the primary's mints, not the others'
            log("mint_failed", vm=vm.id, status=error.status, detail=error.detail,
                **({"repo": self.cfg.repo} if len(self.repositories) > 1 else {}))
            await self.retire(vm, "mint_failed")
            return
        if jit is None:
            return  # back to the ready pool, or retired, while it waited to mint again
        self.repository_backoff.pop(vm.repository, None)
        vm.state = "assigning"
        # Before the runner starts: the guest reads the mirror's /repositories.json as it starts the runner.
        self.publish_callers()
        try:
            reply = await self.provider_of(vm).assign(vm, jit)
        except capacity.ProviderError as error:
            if error.code not in ("host_lost", "tools_not_available"):
                self.fail(vm.kind, "assign")
            log("assign_failed", vm=vm.id, error=error.code, detail=error.detail)
            await self.retire(vm, "assign_failed")
            return
        finally:
            del jit
        vm.phases_ms.update(reply.get("phases_ms") or {})
        vm.state, vm.assigned_t = "assigned", self.clock()
        self.streak[vm.kind] = 0
        self.failure_streak[vm.kind] = [0, None]
        self.dirty = True
        log("vm_assigned", vm=vm.id, runner=vm.runner_name, phases_ms=vm.phases_ms)
        if vm.pending_reason:
            await self.retire(vm, vm.pending_reason)
        self.kick()

    async def mint_runner(self, vm):
        """A claimed VM's JIT config, minted for its repository in at most MINT_ATTEMPTS calls, all of it inside
        MINT_RETRY_BUDGET_S. Returns the config; None when the VM went back to the ready pool (its class or repository
        became held) or was retired (it went away) before it could try again; raises the last GithubError once the
        attempts or the budget are spent or an answer is not worth another try. Sets vm.registration_unknown before
        it raises or retires.

        mint_gate is held for each call alone, never across a wait, so one VM's retries never stall another's mint.
        Whether the VM is gone or held is checked under the gate just before each call. A POST with no answer or a
        5xx may have registered the runner. A later attempt GitHub refuses with 409 (the name is in use) then finds
        that runner by name and deletes it: its JIT config never reached the VM, so it never ran. The next attempt
        mints it afresh."""
        deadline = self.clock() + MINT_RETRY_BUDGET_S
        unknown = False  # an earlier attempt may have registered this runner, and it has not been deleted since
        failure = None
        own_probe = None  # the never-online hold this VM's own first attempt armed: it does not stop its retries
        for attempt in range(1, MINT_ATTEMPTS + 1):
            stop = None
            async with self.mint_gate:
                repository = vm.repository or self.cfg.repo
                if attempt > 1 and vm.pending_reason is not None:
                    stop = "gone"
                elif self.held(vm.kind, repository, own_probe) and vm.pending_reason is None:
                    if not unknown:
                        vm.state, vm.claimed_t, vm.repository = "ready", None, None  # a sibling just failed: wait
                        return None
                    stop = "held"  # handled below, once the gate is released
                elif attempt > 1 and self.clock() + MINT_TIMEOUT_S > deadline:
                    stop = "budget"
                else:
                    jit, failure, armed = await self.mint_once(vm, arm_probe=attempt == 1)
                    own_probe = armed if attempt == 1 else own_probe
                    if failure is None:
                        if attempt > 1:
                            self.counters["mint_recovered"] += 1
                            log("mint_recovered", vm=vm.id, attempts=attempt)
                        return jit
            # The gate is released: the clean-ups and waits below never hold another VM's mint.
            if stop == "gone":
                # It went away (its host lost, say) while it minted or waited: stop, as hand_over does once assigned.
                vm.registration_unknown = unknown
                await self.retire(vm, vm.pending_reason)
                return None
            if stop == "held":
                # Held after an unanswered attempt: its runner may be registered under this name in this repository.
                # Remove it before the VM goes back to the pool for any repository; retire the VM if that fails or if
                # the VM went away meanwhile.
                deleted = await self.drop_mint_attempt(vm, deadline)
                if not deleted:
                    vm.registration_unknown = True  # retire looks it up once more
                if not deleted or vm.pending_reason is not None:
                    await self.retire(vm, vm.pending_reason or "mint_failed")
                    return None
                vm.state, vm.claimed_t, vm.repository = "ready", None, None
                return None
            if stop == "budget":
                vm.registration_unknown = unknown
                raise failure
            now = self.clock()
            last = attempt == MINT_ATTEMPTS
            if failure.status == 409 and unknown and not last:
                # Our own earlier attempt registered the name: remove that never-used runner and mint it again
                # (the next pass checks the budget, the hold and whether the VM is gone first).
                if not await self.drop_mint_attempt(vm, deadline, found_by_409=True):
                    vm.registration_unknown = True
                    raise failure
                unknown = False
                self.counters["mint_retry"] += 1
                log("mint_retry", vm=vm.id, attempt=attempt, status=failure.status, detail=failure.detail)
                continue
            unknown = unknown or failure.ambiguous
            delay = MINT_RETRY_S[min(attempt, len(MINT_RETRY_S)) - 1]
            if (last or failure.status not in MINT_TRANSIENT_STATUSES or failure.reset_at is not None
                    or now + delay + MINT_TIMEOUT_S > deadline):
                vm.registration_unknown = unknown
                raise failure
            if vm.pending_reason is None:
                self.counters["mint_retry"] += 1
                log("mint_retry", vm=vm.id, attempt=attempt, status=failure.status, detail=failure.detail)
                await self.sleep(delay)
        raise AssertionError("unreachable: the last attempt returns or raises")  # pragma: no cover

    async def mint_once(self, vm, arm_probe=True):
        """One generate-jitconfig call of at most MINT_TIMEOUT_S, made under mint_gate: (JIT config, None, armed) or
        (None, the GithubError, armed). `armed`: the never-online hold this call set for its repository's probe."""
        armed = None
        signals = self.signals(vm.repository)
        if (arm_probe and signals is not self
                and signals.never_online_streak[vm.kind] >= self.cfg.never_online_threshold):
            # This runner is another repository's probe: re-arm its backoff as it is minted (create() does
            # the class's for the primary), so the next probe waits for this one's outcome.
            armed = signals.never_online_until[vm.kind] = self.clock() + signals.never_online_delay[vm.kind]
        tools_label = self.classes.tools_label_of(vm.kind)
        mint_args = ([tools_label],) if vm.tools_ready and tools_label else ()
        try:
            # POST /repos/<vm.repository>/actions/runners/generate-jitconfig: the repository claim() chose.
            jit, vm.runner_id = await self.blocking(
                functools.partial(self.client(vm.repository).mint, timeout=MINT_TIMEOUT_S),
                vm.runner_name, vm.kind, *mint_args)
        except GithubError as error:
            return None, error, armed
        return jit, None, armed

    async def drop_mint_attempt(self, vm, deadline, found_by_409=False):
        """Delete the runner an earlier, unanswered mint may have registered under vm.runner_name in its repository,
        within what is left of the mint budget (`deadline`, on self.clock()). True when it is gone. Not finding it is
        True too, unless a 409 just said the name is in use (`found_by_409`): a listing that lags proves nothing."""
        client = self.client(vm.repository)
        match = None
        try:
            left = deadline - self.clock()
            if left <= 0:
                raise GithubError(None, "not sent: the mint budget is spent")
            match = next((r for r in await self.blocking(functools.partial(client.runners, timeout=left))
                          if r["name"] == vm.runner_name), None)
            if match is None and found_by_409:
                raise KeyError(f"{vm.runner_name} not listed although GitHub said its name is in use")
            if match is not None:
                left = deadline - self.clock()
                if left <= 0:
                    raise GithubError(None, "not sent: the mint budget is spent")
                # A 404 counts as gone.
                await self.blocking(functools.partial(client.delete_runner, timeout=left), match["id"])
                self.counters["registrations_deleted"] += 1
        except (GithubError, KeyError, TypeError, ValueError) as error:
            self.counters["registration_delete_failed"] += 1
            log("mint_cleanup_failed", vm=vm.id, status=getattr(error, "status", None), detail=str(error)[:200])
            return False
        log("mint_cleanup", vm=vm.id, runner_id=match and match["id"])
        return True

    async def mint_failed_elsewhere(self, vm, error):
        """A mint for a repository other than the primary failed (the App is not installed there, say). That
        repository waits out its own backoff while the others are served; its job stays queued on GitHub until the
        router's fallback. A refusal leaves no registration, so the VM goes back to the ready pool for any
        repository; one whose outcome is unknown may have registered a runner and is retired as any failed mint."""
        repository = vm.repository
        _until, streak = self.repository_backoff.get(repository, (0.0, 0))
        delay = min(self.cfg.backoff_max_s, self.cfg.backoff_min_s * 2 ** streak)
        self.repository_backoff[repository] = (self.clock() + delay, streak + 1)
        self.counters["failed_mint"] += 1
        self.counters["failed_mint_repository"] += 1
        log("mint_failed", vm=vm.id, repo=repository, status=error.status, detail=error.detail, retry_s=delay)
        if vm.registration_unknown or vm.pending_reason is not None:
            await self.retire(vm, vm.pending_reason or "mint_failed")
            return
        vm.state, vm.claimed_t, vm.repository, vm.runner_id = "ready", None, None, None
        self.dirty = True
        self.kick()

    def vm_done(self, vm, reason):
        """The VM has nothing left to do. A task still working on it finishes the job."""
        if vm.state in ("minting", "assigning"):
            vm.pending_reason = vm.pending_reason or reason
        elif vm.state not in ("destroying", "gone"):
            vm.state = "destroying"
            self.spawn(self.retire(vm, reason))

    async def retire(self, vm, reason):
        """Destroy the VM, remove its registration, and finish its job's record."""
        if vm.state == "gone":
            return
        vm.state, vm.reason = "destroying", vm.reason or reason
        self.dirty = True
        self.publish_callers()  # the address stops naming this job before fcd can hand the slot to another VM
        if vm.id is not None:
            if reason == "job_completed":
                # last readings while the VMM exists
                await asyncio.gather(self.sample(max_age=1.0), self.read_memory_nodes(vm))
                job = self.jobs.get(vm.job_id)
                if job and job.status == "completed":
                    self.record(job)  # do not make the record wait for the teardown
            await self.destroy(vm)
        await self.drop_registration(vm)
        self.forget(vm)

    async def read_memory_nodes(self, vm):
        """Which NUMA nodes hold the VM's memory, asked of fcd once, for its job's record. fcd bounds the read; a
        failure leaves None. Not asked while the switch was at 0, or of an fcd that reports no placement: then a
        job's end is what it always was."""
        if not (vm.placement or {}).get("share") or vm.provider != "local":
            return
        try:
            vm.memory_by_node = await self.local.memory_nodes(vm)
        except Exception as error:  # noqa: BLE001 - an observation
            log("memory_nodes_failed", vm=vm.id, error=repr(error)[:200])

    async def destroy(self, vm):
        while True:
            try:
                await self.provider_of(vm).destroy(vm)
                self.counters["destroyed"] += 1
                return
            except (capacity.ProviderError, ValueError) as error:  # fcd keeps retrying; so do we
                log("destroy_retry", vm=vm.id, error=getattr(error, "code", "bad_reply"))
                await self.sleep(self.cfg.destroy_retry_s)

    async def drop_registration(self, vm):
        """Delete the runner registration if it is still there."""
        try:
            runner_id = vm.runner_id
            # The repository its runner was minted for; a row from before per-repository runner records names none: the primary.
            client = self.client(self.vm_repository(vm) or self.cfg.repo)
            if runner_id is None and vm.registration_unknown:
                match = next(
                    (r for r in await self.blocking(client.runners)
                     if r["name"] == vm.runner_name),
                    None,
                )  # fmt: skip
                runner_id = match and match["id"]
            if runner_id is not None:
                await self.blocking(client.delete_runner, runner_id)
                self.counters["registrations_deleted"] += 1
        except (GithubError, KeyError, ValueError) as error:
            # The periodic sweep removes what is left once this VM is known gone.
            self.counters["registration_delete_failed"] += 1
            log("registration_delete_failed", vm=vm.id, status=getattr(error, "status", None))

    def forget(self, vm):
        vm.state = "gone"
        if vm in self.vms:
            self.vms.remove(vm)
        self.by_runner.pop(vm.runner_name or "", None)
        self.publish_callers()
        if vm.runner_name:
            self.gone[vm.runner_name] = vm
            while len(self.gone) > 4 * self.cfg.window:
                self.gone.popitem(last=False)
        self.dirty = True
        log("vm_gone", vm=vm.id, reason=vm.reason)
        job = self.jobs.get(vm.job_id)
        if job and job.status == "completed":
            self.record(job)
        self.kick()

    # ------------------------------------------------------------- sampling

    async def sample(self, max_age=0.0):
        """Read fcd's metrics: resource counters, and which VMs fcd has destroyed. A controller-only host has no fcd
        to read: nothing is asked, and nothing fails."""
        if self.controller:
            return
        async with self.sample_lock:  # concurrent callers share one fresh reading
            requested = self.clock()
            if requested - self.sampled_at < max_age:
                return
            self.sampled_at = requested
            try:
                reply = await self.local.metrics()
            except capacity.ProviderError as error:
                self.counters["sample_failed"] += 1
                log("sample_failed", error=error.code)
                return
        present = {v["vm"]: v for v in reply.get("vms", [])}
        self.note_served_sizes(reply)
        self.shapes = {kind: (reply.get("shapes") or {}).get(self.create_size(kind)) for kind in self.classes.names}
        self.fcd_vms = set(present)
        self.fcd_view = {
            key: reply.get(key) for key in ("slice", "slots", "clone_ms", "counters")
        }
        scratch = reply.get("scratch")  # absent: fcd runs without scratch
        if isinstance(scratch, dict):
            self.fcd_view["scratch"] = {
                **scratch,
                "per_vm": [
                    {"vm": v["vm"], "class": v.get("class"), **v["scratch"]}
                    for v in reply.get("vms", [])
                    if isinstance(v.get("scratch"), dict)
                ],
            }
        drives = frozenset(
            size
            for size, cap in ((scratch or {}).get("caps_bytes") or {}).items()
            if scratch.get("ready") and cap
        )  # fcd's classes with a scratch drive
        self.scratch_classes = frozenset(kind for kind in self.classes.names if self.create_size(kind) in drives)
        gone = {r["vm"]: r for r in reply.get("recent", [])}
        for vm in list(self.vms):
            if vm.id is None or vm.provider != "local":
                continue
            seen = present.get(vm.id)
            if seen:
                self.usage(vm, seen)
            elif (
                vm.state in ("ready", "assigned")  # a task owns the other states
                and vm.ready_t <= requested  # known before this reading was taken
            ):
                # Destroyed by fcd: its runner exited, or the VMM or fcd itself died.
                last = gone.get(vm.id) or {}
                vm.exit = last.get("runner")
                vm.memory_by_node = last.get("memory_by_node")
                vm.state = "destroying"
                self.spawn(self.retire(vm, last.get("reason") or "vm_lost"))

    def usage(self, vm, seen):
        vm.shape = seen.get("shape")  # an older fcd omits it: no extra admission on unknown size
        vm.pid = seen.get("pid") or vm.pid
        vm.cpu_usec = max(vm.cpu_usec, seen.get("cpu_usec") or 0)
        vm.peak_rss = max(vm.peak_rss, seen.get("rss_bytes") or 0)
        if seen.get("rss_bytes") is not None:
            vm.rss = seen["rss_bytes"]
        guest = seen.get("guest")  # fcd reports it for a VM running a job, once the guest has sent statistics
        if isinstance(guest, dict):
            vm.guest_at = self.clock()
            vm.guest_anon_peak = running_peak(vm.guest_anon_peak, guest.get("anon_bytes"), max)
            vm.guest_cache_peak = running_peak(vm.guest_cache_peak, guest.get("cache_bytes"), max)
            vm.guest_available_min = running_peak(vm.guest_available_min, guest.get("available_bytes"), min)
        scratch = seen.get("scratch")  # fcd reports it only when it runs with scratch
        if isinstance(scratch, dict) and scratch.get("state") in ("pending", "on"):
            vm.scratch = scratch.get("used_bytes") or 0
            vm.peak_scratch = max(vm.peak_scratch or 0, vm.scratch)
        else:
            vm.scratch = None  # none for this VM: not granted, or the guest could not use it
        if vm.pid:
            proc = self.provider_of(vm).usage(vm)
            vm.peak_rss = max(vm.peak_rss, proc["rss_peak"] or 0)
            vm.disk_written = max(vm.disk_written, proc["disk_written"] or 0)

    # ------------------------------------------------------------ reconcile

    async def reconcile(self):
        """The full listing: catches missed deliveries, adopts what webhooks never said."""
        try:
            # Each served repository's listing. Another repository's failure (the App not installed there, say)
            # leaves that repository's jobs as they were and is logged (repository_failed). The primary's is the
            # reconcile's failure, exactly as before multi-repository serving, raised once the other repositories are reconciled.
            listings, primary_error = {}, None
            for repository in self.repositories:
                client = self.client(repository)
                try:
                    listings[repository] = [self.stamped(rec, repository)
                                            for rec in await self.blocking(client.active_jobs)]
                except GithubError as error:
                    if repository == self.cfg.repo:
                        primary_error = error
                        continue
                    self.repository_failed("reconcile", repository, error)
            for listed in listings.values():
                for rec in listed:
                    self.observe(rec)
            for repository, listed in listings.items():
                seen = {rec["id"] for rec in listed}
                unreadable = getattr(self.client(repository), "unreadable_runs", None) or set()
                for job in [j for j in self.jobs.values() if j.status != "completed"
                            and self.job_repository(j) == repository]:
                    if job.id not in seen and job.run_id not in unreadable:  # finished since the last look
                        try:
                            rec = await self.blocking(self.client(repository).job, job.id)
                        except GithubError as error:
                            # Like a failed listing: the primary's fails the reconcile once the others are done
                            # (main stopped at it too); another repository's is logged and its jobs wait for the
                            # next reconcile.
                            if repository == self.cfg.repo:
                                primary_error = primary_error or error
                            else:
                                self.repository_failed("reconcile", repository, error)
                            break
                        if rec is None:
                            del self.jobs[job.id]
                        else:
                            self.observe(self.stamped(rec, repository))
            if primary_error is not None:
                raise primary_error  # no sweep and no fresh reconcile age, as before multi-repository serving
            # Another repository whose listing failed is logged and counted, not a failed reconcile: /health reads
            # the reconcile's age, and one repository the App cannot read must not take the server off the primary.
            await self.sweep_registrations()
            self.reconciled_at = self.clock()
            self.counters["reconciles"] += 1
        except Exception as error:  # whatever it was, look again soon, not a whole interval from now
            self.counters["reconcile_failed"] += 1
            if not self.quiet(error):
                log("reconcile_failed", error=repr(error)[:300], path=getattr(error, "path", None),
                    detail=getattr(error, "detail", None))  # fmt: skip
            self.reconcile_at = self.clock() + self.cfg.tick_s * 10
        self.kick()

    async def sweep_registrations(self):
        """Offline runners of VMs that no longer exist are leaks: remove them."""
        await self.sample(max_age=self.cfg.sample_s)
        if self.fcd_vms is None and not self.controller:
            return  # without fcd's view, a runner of a live VM could look orphaned
        known = {vm.id for vm in self.vms} | (self.fcd_vms or set())  # a controller has no fcd: its own VMs alone
        primary_error = None
        for repository in self.repositories:  # each repository's runners are registered there
            client = self.client(repository)
            try:
                for runner in await self.blocking(client.runners):
                    name = runner.get("name", "")
                    if (
                        name.startswith(RUNNER_PREFIX)
                        and runner.get("status") == "offline"
                        and not runner.get("busy")
                        and name[len(RUNNER_PREFIX):] not in known
                    ):
                        await self.blocking(client.delete_runner, runner["id"])
                        self.counters["registrations_swept"] += 1
                        log("registration_swept", runner=name,
                            **({"repository": repository} if repository != self.cfg.repo else {}))
            except GithubError as error:
                if repository == self.cfg.repo:
                    primary_error = error  # the reconcile's failure, as before; the others are still swept
                    continue
                self.repository_failed("sweep", repository, error)
        if primary_error is not None:
            raise primary_error

    # ------------------------------------------------------------- records

    def record(self, job):
        """A finished job's timeline and resources; written once."""
        if job.recorded_at is not None:
            return
        job.recorded_at = self.clock()
        vm = job.vm
        if vm is None:  # ran elsewhere, was cancelled, or ended before we saw it
            self.counters["finished_unserved"] += 1
            return
        # A runner that was waiting when the job arrived was ready and online at that
        # moment: marks never fall before the job's own queue time.
        queued = job.queued_at or 0
        ready = max(vm.ready_t or 0, vm.claimed_t or 0, queued)
        online = max(vm.assigned_t or 0, ready) if vm.assigned_t else None
        t = {
            "queued": job.queued_at,
            # GitHub's creation time, only for a job GitHub held back: "queued" is when it let it go.
            **({"created": job.created_at} if job.created_at is not None and job.created_at != job.queued_at else {}),
            "seen": round(job.seen_at, 3),
            "vm_ready": round(ready, 3) if vm.ready_t and vm.claimed_t else None,
            "runner_online": round(online, 3) if online else None,
            "first_step": job.first_step_at,
            "done": job.completed_at,
            # Of its queued -> first_step, the time GitHub held it beside an idle runner (Job.held_s).
            **({"held_s": round(job.held_s, 1)} if job.held_s else {}),
        }
        # The re-run call that started this job, when it re-runs a job lost to a spot reclaim (reclaim_retry.py).
        retry = {"reclaim_retry": job.reclaim_retry} if job.reclaim_retry else {}
        spans = span_values(t)
        row = {
            "v": 1,
            "job_id": job.id,
            "run_id": job.run_id,
            "run_attempt": job.run_attempt,
            # owner/name of another served repository's job; the reporter sends it as the job's repository.
            # A row without it is the primary's, as every row was before, so one repository's rows are unchanged.
            **({"repository": self.job_repository(job)} if self.job_repository(job) != self.cfg.repo else {}),
            "workflow": job.workflow,
            "job_name": job.name,
            "class": job.kind,
            "shape": vm.shape,
            "conclusion": job.conclusion,
            "vm": vm.id,
            "runner": vm.runner_name,
            # A runner assigned before the job was queued was waiting for it.
            "origin": "warm"
            if vm.assigned_t and job.queued_at and vm.assigned_t <= job.queued_at
            else "created",
            "t": t,
            "span_s": spans,
            "fcd_phases_ms": vm.phases_ms,
            "vm_end": {"reason": vm.reason, "runner": vm.exit},
            **({"boot": vm.boot} if vm.boot else {}),
            **({"placement": {**vm.placement, "memory_by_node": vm.memory_by_node}} if vm.placement else {}),
            **({"host_busy_threads": self.host_busy_threads(job.first_step_at or online, job.completed_at)}
               if vm.provider == "local" else {}),
            **retry,
            "resources": {
                "peak_rss_bytes": vm.peak_rss or None,
                "cpu_seconds": round(vm.cpu_usec / 1e6, 3),
                "disk_written_bytes": vm.disk_written,
                # The guest's own accounting, the split the host-side RSS above cannot make; only for a job
                # whose guest reported (a page cache is not process memory: cut the first, not the second).
                **{
                    key: value
                    for key, value in (
                        ("guest_anon_peak_bytes", vm.guest_anon_peak),
                        ("guest_cache_peak_bytes", vm.guest_cache_peak),
                        ("guest_available_min_bytes", vm.guest_available_min),
                    )
                    if value is not None
                },
                # Host RAM the job's scratch drive held, which is not in the RSS above: only for a job that had one.
                **({"scratch_bytes": vm.peak_scratch} if vm.peak_scratch is not None else {}),
            },
        }
        for name, value in spans.items():
            self.latency[name].append(value)
        self.window.append(row)
        self.router_timelines[str(job.id)] = row
        self.router.note_timeline(row)
        self.pool_speed_tracker.note_timeline(row)
        self.note_peak(row)
        self.sink(json.dumps(row, separators=(",", ":")))
        self.counters["recorded"] += 1
        log("job_done", job=job.id, conclusion=job.conclusion, span_s=spans)

    # ------------------------------------------------------------- caller lookup

    def note_repository_id(self, repository):
        repository = repository or {}
        if isinstance(repository.get("full_name"), str) and type(repository.get("id")) is int:
            self.repository_ids[repository["full_name"].lower()] = repository["id"]

    def callers(self):
        """{guest address: what the job there may read}: callers.json's `callers`. Only local VMs whose runner was
        minted and that are not being torn down. When fcd has reused an address (a VM we have not yet seen leave),
        the newest VM there decides, so an address never keeps a previous job's repository."""
        newest = {}
        # fcd reuses a slot only for a VM it then hands over in a create reply (provision publishes at once) or a warm
        # VM, which runs no job. Each runner is minted for its job's repository (claim): the address names that one
        # repository from its mint until retire() clears it, no later than fcd can reuse the slot.
        for vm in self.vms:
            if vm.provider != "local" or not vm.guest_ip or vm.state in ("destroying", "gone"):
                continue
            if vm.guest_ip not in newest or vm.created_t >= newest[vm.guest_ip].created_t:
                newest[vm.guest_ip] = vm
        callers = {}
        for address, vm in sorted(newest.items()):
            if vm.repository is None or vm.state not in ("assigning", "assigned"):
                continue  # a warm or ready VM has no job yet
            job = self.jobs.get(vm.job_id) if vm.job_id is not None else None
            callers[address] = {
                "repository": vm.repository,
                "repository_id": self.repository_ids.get(vm.repository.lower()),
                "runner_name": vm.runner_name,
                "vm": vm.id,
                "job_id": vm.job_id,
                "head_branch": job.head_branch if job else None,
                "event": job.event if job else None,
            }
        return callers

    def publish_callers(self, force=False):
        """Rewrite callers.json (atomically) when the lookup changed or the heartbeat is due. Not before adoption
        has finished: the file written by the previous run stays until it goes stale."""
        if self.callers_path is None or self.adoption_pending:
            return
        callers, now = self.callers(), self.clock()
        last, at = self.callers_written
        if not force and callers == last and now - at < self.cfg.callers_heartbeat_s:
            return
        tmp = self.callers_path.with_name(self.callers_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"version": 1, "written_at": now, "callers": callers}, sort_keys=True))
            os.replace(tmp, self.callers_path)
        except OSError as error:
            log("callers_write_failed", error=repr(error)[:200])
            return
        self.callers_written = (callers, now)

    # ------------------------------------------------------------- state file

    def save(self):
        self.dirty = False
        if self.state_path is None or self.adoption_pending:
            return
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        state = {"v": 1, "vms": [vm.dump() for vm in self.vms if vm.id], "last_refusal": self.last_refusal,
                 "last_capacity_refusal": self.last_capacity_refusal}
        state["router"] = self.router.dump_view()  # live entries, serialized below under the router lock
        if self.retry is not None:
            state["reclaim_retry"] = self.retry.dump()
        if self.cfg.dynamic_admission["memory_start_limit_gib"]:
            state["memory_starts"] = self.dynamic_policy.memory_starts(self.clock())
        self.runner_health_windows(self.clock())  # do not carry expired events across a restart
        state["runner_health"] = {
            kind: {"streak": self.never_online_streak[kind], "until": self.never_online_until[kind],
                   "delay": self.never_online_delay[kind], "hold_t": self.never_online_hold_t[kind],
                   "last_start": self.last_start[kind], **{event: list(times) for event, times in events.items()}}
            for kind, events in self.runner_events.items()
        }
        with self.router.lock:
            text = json.dumps(state)
        tmp.write_text(text)
        os.replace(tmp, self.state_path)

    def restore_refusal(self):
        """After a restart, admission's last refusals from state.json, before the first status is served: the
        latency window still holds the waits of a backlog, and the route guard reads those as a sick server
        unless it also sees admission was refusing for room. Keep the resource refusal separately so
        subsequent pacing cannot hide it. Older state seeds it only from a real resource refusal;
        missing or garbled refusals leave None, as at a first start."""
        try:
            state = json.loads(self.state_path.read_text())
        except (AttributeError, OSError, ValueError):
            return
        if not isinstance(state, dict):
            return
        self.router.load(state.get("router"))
        if self.retry is not None:
            self.retry.load(state.get("reclaim_retry"))
        self.dynamic_policy.restore_memory_starts(state.get("memory_starts"), self.clock())
        for name in ("last_refusal", "last_capacity_refusal"):
            try:
                reason, at = state[name]
            except (ValueError, KeyError, TypeError):
                continue
            if (type(reason) is str and type(at) in (int, float)
                    and (name == "last_refusal" or reason in RESOURCE_REFUSALS)):
                setattr(self, name, (reason, at))
        if ("last_capacity_refusal" not in state and self.last_refusal
                and self.last_refusal[0] in RESOURCE_REFUSALS):
            self.last_capacity_refusal = self.last_refusal

    async def adopt(self, stop=None):
        """After a restart, take back the VMs this scheduler made and nobody else's."""
        try:
            state = json.loads(self.state_path.read_text())
            saved = state["vms"]
        except (AttributeError, OSError, ValueError, KeyError):
            return
        # Restore the circuit breaker before the first planning pass or status request.
        # Older state files have no runner_health and keep the startup defaults.
        for kind, health in (state.get("runner_health") or {}).items():
            if kind not in self.classes.names:
                continue
            self.never_online_streak[kind] = health["streak"]
            self.never_online_until[kind] = health["until"]
            self.never_online_delay[kind] = health["delay"]
            self.never_online_hold_t[kind] = health.get("hold_t", 0.0)  # before only failed probes escalated: escalates as before
            for event, times in self.runner_events[kind].items():
                times.extend(health[event])
            self.last_start[kind] = health.get("last_start", max(health["job_bound"], default=None))  # older files have none
        self.runner_health_windows(self.clock())
        self.adoption_pending = True  # state.json stays as it is until every provider answers
        rows = [Vm(**{k: item[k] for k in Vm.PERSISTED if k in item}) for item in saved]
        if self.remote is not None:
            # A plugin machine's rows wait for it to say hello again (its provider is created now, with no
            # headroom); it lists them as running, or they are lost with it after host_lost_after_s.
            for vm in rows:
                if vm.provider.startswith(f"{self.remote_provider}:") and vm.id is not None:
                    self.remote.restore(vm)
        listed = {}
        for name, provider in list(self.providers.items()):
            while True:
                try:
                    listed[name] = await provider.list()
                    break
                except capacity.ProviderError as error:
                    log("adopt_waiting_for_fcd", provider=name, error=error.code)
                    if stop is not None and stop.is_set():
                        return
                    await self.sleep(self.cfg.destroy_retry_s)
        self.adoption_pending = False
        self.watching_since = self.clock()
        for vm in rows:
            if vm.state == "minting" and vm.runner_id is None:
                # Stopped mid-mint (between retries, say): an unanswered attempt may have registered its runner.
                vm.registration_unknown = True
            # A row written before providers existed has no `provider`: it is the local pool's.
            if vm.id not in listed.get(vm.provider, ()):
                self.spawn(self.drop_registration(vm))  # lost while we were away, or its provider is gone
                continue
            if vm.kind not in self.classes.names:
                # Its class has left the registry (Mac classes removed from config, say): never kept, and
                # destroyed through the provider that still has it. Saved while it goes, so a restart retries.
                log("vm_class_removed", vm=vm.id, kind=vm.kind, provider=vm.provider)
                self.counters["adopt_class_removed"] += 1
                vm.state = "destroying"
                self.vms.append(vm)
                self.spawn(self.retire(vm, "class_removed"))
                continue
            self.vms.append(vm)
            self.by_runner[vm.runner_name] = vm
            if vm.state in ("minting", "assigning", "destroying") or (vm.provider != "local" and vm.state != "assigned"):
                # No runner was launched, or it was leaving (a remote host's start is planned again afresh).
                vm.state = "destroying"
                self.spawn(self.retire(vm, "restart"))
            log("vm_adopted", vm=vm.id, state=vm.state)

    # ---------------------------------------------------------------- status

    def listener_options(self):
        """What the listener adds for the plugin fleet: its /host/* routes and a socket timeout. Without a fleet it
        is nothing, so the webhook, /place and /status listener runs exactly as it did, and every /host/* is 404."""
        if self.remote is None:
            return {}
        timeout = getattr(self.remote, "request_timeout_s", None)
        return {"routes": providers.routes_of(self.remote),
                "timeout": timeout if timeout is not None else self.cfg.host_request_timeout_s}

    def place_from_http(self, payload, authorization):
        call = _PlacementCall()
        future = asyncio.run_coroutine_threadsafe(self.place(payload, authorization, call), self.loop)
        try:
            return future.result(10)
        except concurrent.futures.TimeoutError:
            with call.lock:
                # Once a save has won the boundary, deliver its answer even if
                # the wait expired while that synchronous save was finishing.
                if call.response is not None:
                    return call.response
                call.aborted = True
            future.cancel()
            raise

    async def place(self, payload, authorization, call=None):
        """Authenticate off-loop, then decide/save on the scheduler's owning loop.

        The router lock covers the decision and durable answer together; no await
        occurs inside it. HTTP threads never iterate the live job/VM tables.
        """
        if not self.oidc_slots.acquire(blocking=False):
            return 503, {"error": "authentication_busy"}
        try:
            verification = self.oidc_executor.submit(self.oidc.verify, authorization)
        except BaseException:
            self.oidc_slots.release()
            raise
        verification.add_done_callback(lambda _future: self.oidc_slots.release())
        try:
            claims = await asyncio.wrap_future(verification)
        except router_oidc.InvalidOIDC:
            return 401, {"error": "unauthorized"}
        try:
            request = placement.validate_request(payload, self.classes.placement_classes)
        except ValueError:
            return 400, {"error": "invalid_request"}
        try:
            identity = placement.validate_request({**request, **{key: claims.get(key) for key in ("run_id", "run_attempt")}},
                                                  self.classes.placement_classes)
        except ValueError:
            return 401, {"error": "unauthorized"}
        if any(identity[key] != request[key] for key in ("run_id", "run_attempt")):
            return 403, {"error": "run_mismatch"}
        trusted = False
        key = placement.decision_key(request)
        # Remote hosts and spill serve the primary repository only: another served repository's run is
        # placed on the local classes or hosted. Claims without a repository are the primary's (tests, old callers).
        primary = claims.get("repository") is None or self.repository_of(claims["repository"]) == self.cfg.repo
        if (primary and request["run_attempt"] == "1"
                and (any(request.get("spill_counts", {}).values()) or any(request.get("spill_tool_counts", {}).values()))
                and key not in self.router.decisions):
            run_id = int(request["run_id"])
            if run_id not in self.runs:
                await self.verify_run(run_id)
            trusted = self.runs.get(run_id) is True
        call = call or _PlacementCall()
        with call.lock:
            if call.aborted:
                return 503, {"error": "request_expired"}
            repository = self.cfg.repo if primary else (self.repository_of(claims["repository"]) or claims["repository"])
            call.response, event = self._place_authenticated(request, trusted=trusted, primary=primary,
                                                             repository=repository)
        # The durable answer owns the response before diagnostic I/O begins.
        # A broken journal stream cannot turn a committed promise into a 500.
        if event is not None:
            try:
                log("router_decision", **event)
            except OSError:
                pass
        return call.response

    def pool_speed(self, now=None):
        """Hysteresis-guarded live pool-speed telemetry for /place and /status.json."""
        return self.pool_speed_tracker.evaluate(self.clock() if now is None else now)

    def _place_authenticated(self, request, trusted=False, primary=True, repository=None):
        key = placement.decision_key(request)
        if self.adoption_pending and self.router.config["enabled"] and key not in self.router.decisions:
            return (503, {"error": "scheduler_starting"}), None
        try:
            guard = json.loads((self.cfg.root / "guard" / "state.json").read_text())
        except (OSError, ValueError):
            guard = {}
        health_off = isinstance(guard, dict) and guard.get("desired") == "off"
        now = self.clock()
        views = self.queue_views(now)
        queue = views[self.cfg.repo]
        unserved = {kind: view["unserved"] for kind, view in queue.items()}
        if repository not in (None, self.cfg.repo):
            # Ready VMs go to the unserved jobs across repositories by priority, then age (claim_local), one shared
            # pool: another repository's run waits behind every repository's backlog (all of it at the lowest
            # priority). The primary repository's own run counts its own jobs only, so another repository's backlog
            # never raises the primary repository's estimate.
            unserved = {kind: sum(view[kind]["unserved"] for view in views.values()) for kind in queue}
        observed = [job.id for job in self.jobs.values() if str(job.run_id) == request["run_id"]]
        headroom = (self.router_headroom(repository) if self.router.config["enabled"] and key not in self.router.decisions
                    else {})
        remote = {kind: primary and self.remote is not None and self.remote_starts_allowed() and self.remote.live(kind)
                  for kind in self.classes.placement_classes if kind not in self.local_classes}
        fresh = self.router.config["enabled"] and key not in self.router.decisions
        capacity = self.router_capacity(unserved, repository) if fresh else {}
        spill = self.spill_classes() if fresh and primary else {}
        spill_headroom = {}
        spill_tools_headroom = {}
        spill_local_headroom = {}
        spill_room_after = None
        if fresh and self.remote is not None and self.remote_starts_allowed():
            reserved = {kind: unserved.get(kind, 0) + self.router.promised(kind) + request["counts"].get(kind, 0)
                        for kind in self.remote_classes}
            oldest = self.oldest_unserved(reserved)
            spill_work = self.spill_reservations(queue)
            for kind in reserved:
                # Native-only placement keeps its existing estimator. Only new
                # spill work may consume a native class's competing shared slots;
                # this survives removing the runtime switch after a promise.
                competing = {other: count for other, count in spill_work.items() if other != kind and count}
                if competing:
                    headroom[kind] = min(headroom.get(kind, 0), self.remote.remaining_headroom(
                        kind, competing, oldest))
            for kind in set(spill.values()):
                if (not self.untrusted_hold(kind) and not self.blocked(kind)
                        and self.clock() >= max(self.no_create_until[kind], self.never_online_until[kind])):
                    spill_headroom[kind] = self.remote.remaining_headroom(
                        kind, reserved, oldest)
                    # Reserve every earlier cohort against qualified room as well:
                    # generic jobs can consume a tools runner's shared label.
                    spill_tools_headroom[kind] = max(0, self.remote.headroom(kind, tools=True) - sum(reserved.values()))
            if getattr(self.remote, "shared_room", False):
                def spill_room_after(target, spilled):
                    taken = {kind: count + spilled.get(kind, 0) for kind, count in reserved.items()}
                    return self.remote.remaining_headroom(target, taken, oldest)
        if trusted and request["run_attempt"] == "1":
            for kind in spill:
                if (request.get("spill_counts", {}).get(kind, 0)
                        or request.get("spill_tool_counts", {}).get(kind, 0)):
                    # These runners can take a job without a new VM admission;
                    # resource pressure must not spill a job away from one.
                    unused = max(0, queue[kind]["idle_runners"] - queue[kind]["queued"])
                    spill_local_headroom[kind] = headroom.get(kind, 0) + unused
        answer = self.router.place(request, unserved, health_off=health_off, persist=self.save,
                                   hosted_off=(repository or self.cfg.repo) in self.hosted_off,
                                   observed_job_ids=observed, headroom=headroom, remote=remote,
                                   spill=spill, trusted=trusted, spill_headroom=spill_headroom,
                                   spill_local_headroom=spill_local_headroom,
                                   spill_tools_headroom=spill_tools_headroom, spill_room_after=spill_room_after,
                                   capacity=capacity,
                                   running={kind: sum(vm.kind == kind and vm.job_id in self.jobs
                                                     and self.jobs[vm.job_id].status == "in_progress"
                                                     for vm in self.vms if vm.state in PIPELINE)
                                            for kind in self.classes.placement_classes})
        if self.router.config["enabled"]:
            answer = {**answer, "pool_speed": self.pool_speed(now)}
        inputs = self.router.decisions.get(key, {}).get("inputs", {})
        event = {**request, "unserved": unserved, "health_off": health_off, "inputs": inputs, "answer": answer}
        return (200, answer), event

    def spill_reservations(self, queue):
        """Unarrived and queued spill work, independent of today's runtime switch.

        A shared label cannot distinguish native from spilled jobs in a mixed
        run. Conservatively charge up to its spilled cohort, counting an arrival
        once as it moves from the promise ledger into the unserved queue.
        """
        queued = collections.Counter()
        for kind in self.remote_classes:
            waiting = sorted((job for job in self.jobs.values()
                              if job.kind == kind and job.status == "queued" and job.trusted
                              and job.queued_at is not None), key=lambda job: job.queued_at)
            unserved = waiting[queue[kind]["idle_runners"]:]
            if self.classes.tools_label_of(kind):
                online = [vm for vm in self.vms if vm.kind == kind and vm.state == "assigned"
                          and vm.job_id is None and not vm.releasing and not self.unverified(vm, self.clock())]
                unserved = self.remote_unserved_jobs(waiting, online)
            for job in unserved:
                # observe already chose an attempt for attempt-less webhooks;
                # its durable association survives rounded GitHub timestamps.
                key = self.router.observed_decision(job.id)
                entry = self.router.decisions.get(key)
                if entry is not None and str(job.id) not in entry.get("preexisting_job_ids", ()):
                    queued[key, kind] += 1
        reserved = collections.Counter()
        configured = self.classes.spills()
        for key, entry in self.router.decisions.items():
            cohorts = collections.Counter()
            for source, count in placement.PlacementRouter.spilled_counts(entry["request"], entry["answer"]).items():
                # The class the cohort spilled to, as the decision recorded it; a decision from before the target was
                # recorded spilled to its source class's configured target.
                target = entry.get("inputs", {}).get(source, {}).get("spill_class", configured.get(source))
                if count and target is not None:
                    cohorts[target] += count
            for target, count in cohorts.items():
                pending = entry["remaining"].get(target, 0) if entry["expires_at"] > self.clock() else 0
                reserved[target] += min(count, pending + queued[key, target])
        return reserved

    def spill_classes(self):
        """The live operator switch, never inherited from a last-good registry."""
        if self.cfg.config_path is None:
            return self.classes.spills()
        try:
            configured = ci_classes.from_config(json.loads(self.cfg.config_path.read_text()))
        except (OSError, ValueError, TypeError, AttributeError):
            return {}
        return {kind: target for kind, target in configured.spills().items()
                if kind in self.local_classes and target in self.remote_classes}

    def router_headroom(self, repository=None):
        """Additional resource-admissible VM slots, without changing live Policy.

        Reuse the admission planner, pending forecasts, hard limits and Policy pacing.
        Count resource room beyond the per-round batch size: a batch limit is
        not a capacity limit, and would strand an idle class with larger requests.
        A separate hypothetical round per class measures that class's current room.
        `repository` is the run's: a class blocked only by the primary's failed mint holds the primary's runs alone
        (held()), as the planner mints for the others meanwhile. None is the primary's, as before multi-repository serving.
        """
        now = self.clock()
        snap, fleet = self.snapshot(), self.fleet_now()
        booting = self.booting()
        pending = self.shadow_pending(now, update=False) if self.cfg.dynamic_classes else None
        wanted = {}
        for kind in self.local_classes:
            if self.held(kind, repository or self.cfg.repo) or now < max(self.no_create_until[kind], self.never_online_until[kind]):
                continue
            if len(self.repositories) == 1 and not self.max_vms:
                missing = self.demand(kind) + self.cfg.warm.get(kind, 0) - self.count(kind, PIPELINE, job_id=None)
            else:
                # The VMs the planner would create (plan's missing_local): a repository its own mint or never-online
                # backoff holds gets none, so its stuck jobs never take room from the runs that are served.
                missing = self.missing_local(kind)
            if self.never_online_streak[kind] >= self.cfg.never_online_threshold:
                missing = min(missing, 1)
            if missing > 0:
                wanted[kind] = missing
        room = {}
        for kind in self.classes.placement_classes:
            if self.held(kind, repository or self.cfg.repo) or now < max(self.no_create_until[kind], self.never_online_until[kind]):
                room[kind] = 0
                continue
            if kind not in self.local_classes:
                # A remote class's room is its live hosts' reported free slots less the starts they have
                # not listed as running yet: the same "more VMs it could start now" the planner gives fcd's.
                room[kind] = self.remote.headroom(kind) if self.remote is not None else 0
                continue
            candidate = None
            if self.cfg.dynamic_classes:
                candidate = self.dynamic_candidate(
                    deepcopy(self.dynamic_policy), now, {}, self.cfg.dynamic_classes,
                    max_creates=self.cfg.max_creating, pending=pending,
                )
            bound = 1 if self.never_online_streak[kind] >= self.cfg.never_online_threshold else self.cfg.max_creating
            trial = {**wanted, kind: bound}
            oldest = self.oldest_unserved(trial)
            # The run's own job queues now, at its repository's priority (with one repository: now).
            own = now + self.rank(repository or self.cfg.repo) * PRIORITY_SPAN_S
            oldest[kind] = min(oldest.get(kind, own), own)
            room[kind] = self.local.headroom(
                kind, self.cfg, snap, trial, oldest, fleet, booting, self.peaks, candidate=candidate)
        return room

    def _unserved_local_entries(self, kind):
        """Sorted (rank_time, repository) of queued trusted jobs of a local class still needing a VM created.

        Matches oldest_unserved's priority+age ordering and claimed/cap_room/pipeline accounting, skipping
        repositories currently held from minting so stuck work cannot crowd out served classes.
        """
        if len(self.repositories) > 1 or self.max_vms:
            entries = []
            for repository in self.repositories:
                if self.held(kind, repository):
                    continue
                queued = sorted(
                    job.queued_at if job.queued_at is not None else job.seen_at
                    for job in self.jobs.values()
                    if job.kind == kind and job.status == "queued" and job.trusted
                    and self.job_repository(job) == repository
                )
                start, room = self.claimed(kind, repository), self.cap_room(kind, repository)
                rank = self.rank(repository)
                entries += [
                    (rank * PRIORITY_SPAN_S + at, repository)
                    for at in queued[start:None if room is None else start + room]
                ]
            return sorted(entries)[self.count(kind, ("creating", "ready"), job_id=None):]
        if self.held(kind, self.cfg.repo):
            return []
        queued = sorted(
            job.queued_at if job.queued_at is not None else job.seen_at
            for job in self.jobs.values()
            if job.kind == kind and job.status == "queued" and job.trusted
        )
        rank = self.rank(self.cfg.repo)
        return [(rank * PRIORITY_SPAN_S + at, self.cfg.repo)
                for at in queued[self.count(kind, PIPELINE, job_id=None):]]

    def router_capacity(self, unserved, repository=None):
        """Per dynamic local class: VMs admission's memory/CPU view has room for, without its pacing.

        router_headroom answers what admission would start this round, so settle pacing, the
        memory-start budget or a transient raw-slice reading can make it 0 on an idle host. This asks
        a copied Policy the same question of the same host sample and pending forecasts, plus only the
        other-class unserved jobs that rank ahead of this run's class in FIFO priority+age order
        (bounded to at most max_creating concurrent starts across other classes and charged at each
        competing class's p50 forecast, keeping this class's own candidate at p90), and counts the
        candidate-sized shares its memory, slice and CPU rooms hold (placement.capacity_slots). Hard
        holds still answer 0. Nothing here changes live Policy, reservations or admission."""
        if not self.cfg.dynamic_classes:
            return {}
        now = self.clock()
        repo = repository or self.cfg.repo
        pending = self.shadow_pending(now, update=False)
        base_active = self.active_vcpus()
        policy = deepcopy(self.dynamic_policy)
        try:
            forecasts = {kind: self.candidate_forecast(kind) for kind in self.local_classes}
        except Exception:
            return {}
        local_unserved = {kind: self._unserved_local_entries(kind) for kind in self.local_classes}
        has_queued = {
            kind: any(job.kind == kind and job.status == "queued" and job.trusted
                      for job in self.jobs.values())
            for kind in self.local_classes
        }
        own_now = self.rank(repo) * PRIORITY_SPAN_S + now
        max_competing = max(0, self.cfg.max_creating)
        room = {}
        for kind in self.local_classes:
            if kind not in self.cfg.dynamic_classes:
                continue
            if self.held(kind, repo) or now < max(self.no_create_until[kind], self.never_online_until[kind]):
                room[kind] = 0
                continue
            own_existing = [rank_time for rank_time, job_repo in local_unserved[kind] if job_repo == repo]
            own_rank_time = min(own_existing[0], own_now) if own_existing else own_now
            competing = []
            for order, other in enumerate(self.local_classes):
                if other == kind:
                    continue
                count = unserved.get(other, 0) or 0
                if count <= 0:
                    continue
                if now < max(self.no_create_until[other], self.never_online_until[other]):
                    continue
                if has_queued[other]:
                    ahead = [rank_time for rank_time, _ in local_unserved[other] if rank_time < own_rank_time][:count]
                    competing.extend((rank_time, order, other) for rank_time in ahead)
                else:
                    competing.extend((own_rank_time - 1.0, order, other) for _ in range(count))
            competing.sort()
            others = [
                forecasts[other].get("p50") or forecasts[other].get("p90")
                for _rank_time, _order, other in competing[:max_competing]
            ]
            active = base_active
            if active is not None:
                for _rank_time, _order, other in competing[:max_competing]:
                    other_vcpus = self.candidate_vcpus(other)
                    if other_vcpus is None:
                        active = None
                        break
                    active += other_vcpus
            try:
                decision = policy.decide(kind, forecasts[kind], self.host_sample, [*pending, *others], now,
                                         active_vcpus=active, candidate_vcpus=self.candidate_vcpus(kind))
            except Exception:
                continue  # no view: the class keeps its paced headroom alone
            slots = placement.capacity_slots(decision)
            if slots is not None:
                room[kind] = slots
        return room

    def queue_view(self, now):
        """Per class: the queued jobs and how long the oldest has waited, counting
        only those no runner is there for after its online grace. Jobs and runners are fungible,
        so the oldest jobs are the ones the idle runners take; a job beyond them
        is waiting for a VM that is not yet a runner. A job's unserved wait counts from when it was
        queued or, if an idle online runner was there for it since, from the last time one was: GitHub
        may hold a queued job back from idle runners (a matrix's `max-parallel`), and a newer job taking
        such a runner does not make the held job's whole hold a wait for the server. A job proven held
        (`held_proof_s` beside a verified idle runner) is not unserved at all while a job of its matrix is
        still running and none has finished since a runner was last there for it: GitHub cannot have let
        it go. Once one finishes, its wait counts from that finish. `unserved` still counts it.

        With several repositories this is the primary's own view (queue_views): status.json's `queue`, which the route
        guard reads, and the primary repository's placement. Another repository's jobs never count in it."""
        return self.queue_views(now)[self.cfg.repo]

    def queue_views(self, now):
        """{repository: its queue view}: each served repository's jobs against its own runners, since a runner takes
        only its own repository's jobs. With one repository, the one view over every job and runner, as before."""
        queued_ids = set()
        waiting = {repository: {} for repository in self.repositories}
        if len(self.repositories) == 1:
            views = {self.cfg.repo: self.class_queues(now, list(self.jobs.values()), self.vms, queued_ids,
                                                      waiting[self.cfg.repo])}
        else:
            views = {repository: self.class_queues(
                now, [job for job in self.jobs.values() if self.job_repository(job) == repository],
                [vm for vm in self.vms if self.vm_repository(vm) == repository], queued_ids, waiting[repository])
                for repository in self.repositories}
        self.covered_at = {job_id: at for job_id, at in self.covered_at.items() if job_id in queued_ids}
        self.waiting, self.queue_viewed_at = waiting[self.cfg.repo], now
        return views

    def class_queues(self, now, jobs, vms, queued_ids, without_runner):
        """queue_view's per-class view of `jobs` against `vms`; adds the queued job ids to `queued_ids`, and to
        `without_runner` each class's (since when, id) of the jobs that wait for a runner, oldest first. A held matrix
        job's siblings (unserved_since) are read from the same `jobs`, so one repository's matrix never frees another's."""
        view = {}
        running, finished = self.matrix_progress(jobs)
        for kind in self.classes.names:
            waiting = sorted(
                (job for job in jobs
                 if job.kind == kind
                 and job.status == "queued"
                 and job.trusted
                 and job.queued_at is not None),
                key=lambda job: job.queued_at,
            )
            assigned = [vm for vm in vms if vm.kind == kind and vm.state == "assigned"
                        and vm.job_id is None and not vm.releasing]
            never_online = [vm for vm in assigned if self.unverified(vm, now)]
            online = len(assigned) - len(never_online)
            unserved_jobs = waiting[online:]
            if self.classes.tools_label_of(kind):
                online_vms = [vm for vm in assigned if vm not in never_online]
                unserved_jobs = self.remote_unserved_jobs(waiting, online_vms)
            # Only a runner GitHub has seen online covers a job: one still in its boot grace may never come.
            verified = [vm for vm in assigned if vm.online_t is not None]
            uncovered = waiting[len(verified):]
            if self.classes.tools_label_of(kind):
                uncovered = self.remote_unserved_jobs(waiting, verified)
            uncovered_ids = {job.id for job in uncovered}
            # GitHub's hold, for the router's wait: a tools job is held only beside an idle runner that has the tools.
            unheld_ids = {job.id for job in self.remote_unserved_jobs(waiting, verified)}
            for job in waiting:
                queued_ids.add(job.id)
                if job.id not in uncovered_ids:
                    self.covered_at[job.id] = now
                if job.id in unheld_ids:
                    job.covered_t = None
                    continue
                if job.covered_t is not None:
                    job.held_s += max(0.0, now - max(job.covered_t, job.queued_at))
                job.covered_t = now
            unserved = without_runner[kind] = sorted(
                (at, job.id) for job in unserved_jobs
                if (at := self.unserved_since(job, running, finished)) is not None)
            view[kind] = {
                "queued": len(waiting),
                "oldest_s": round(max(0.0, now - waiting[0].queued_at), 1) if waiting else None,
                "idle_runners": online,
                "unserved": len(unserved_jobs),
                "oldest_unserved_s": round(max(0.0, now - unserved[0][0]), 1)
                if unserved
                else None,
                "oldest_never_online_s": round(max(0.0, now - unserved[0][0]), 1)
                if never_online and unserved else None,
            }
        return view

    @staticmethod
    def matrix_of(job):
        """The run attempt and matrix job a job belongs to: GitHub names a matrix's jobs `<name> (<values>)`,
        and `max-parallel` holds each one back until another of the same matrix finishes. None without a name."""
        if job.run_id is None or not job.name:
            return None
        return job.run_id, job.run_attempt, re.sub(r" \(.*\)$", "", job.name)

    def matrix_progress(self, jobs=None):
        """Per matrix (`matrix_of`): how many of its jobs are running, and when each of its jobs finished. Over `jobs`
        (one repository's, from class_queues), or every job."""
        running, finished = collections.Counter(), collections.defaultdict(list)
        for job in (self.jobs.values() if jobs is None else jobs):
            matrix = self.matrix_of(job)
            if matrix is None:
                continue
            if job.status == "in_progress":
                running[matrix] += 1
            elif job.status == "completed" and job.completed_at is not None:
                finished[matrix].append(job.completed_at)
        return running, finished

    def unserved_since(self, job, running, finished):
        """When a job beyond the idle runners started waiting for the server, or None while GitHub holds it.
        From its queueing or the last time a verified idle runner was there for it. A job proven held there
        (2026-11-24 06:34Z: terminal-full-nightly's shards 8-14, `max-parallel: 7`, after a burst took the
        runners they sat beside, read as `queued_unserved:medium:172s` and sent every route to Blacksmith)
        waits from the first finish in its matrix since then; while none has, and one is running, it is held."""
        since = max(job.queued_at, self.covered_at.get(job.id, job.queued_at))
        matrix = self.matrix_of(job)
        if job.held_s < self.cfg.held_proof_s or matrix is None:
            return since
        later = [at for at in finished.get(matrix, ()) if at > since]
        if later:
            return min(later)
        return None if running[matrix] else since

    def runner_health_windows(self, now, signals=None):
        """Per-class failure and useful-work counts, bounded by the longest horizon: the primary's, or `signals`'."""
        signals = signals or self
        for events in signals.runner_events.values():
            for times in events.values():
                while times and times[0] < now - max(RUNNER_HEALTH_WINDOWS_S):
                    times.popleft()
        return {
            str(horizon): {
                kind: {event: sum(at >= now - horizon for at in times)
                       for event, times in events.items()}
                for kind, events in signals.runner_events.items()
            }
            for horizon in RUNNER_HEALTH_WINDOWS_S
        }

    def latency_windows(self, now, signals=None):
        """queued -> first step over the jobs that started in each horizon, less GitHub's hold (start_wait): the
        primary's jobs, or `signals`' repository's."""
        signals = signals or self
        oldest = now - max(LATENCY_WINDOWS_S)
        for job_id in [i for i, (at, _, _) in signals.starts.items() if at < oldest]:
            del signals.starts[job_id]
        windows = {}
        remote = set(self.remote_classes)  # the route guard reads these for the server's own routes
        for horizon in LATENCY_WINDOWS_S:
            values = sorted(
                wait for at, wait, kind in signals.starts.values() if at >= now - horizon and kind not in remote
            )
            windows[str(horizon)] = {
                "count": len(values),
                "p50": percentile(values, 50),
                "p95": percentile(values, 95),
                "max": values[-1] if values else None,
                "longest": values[-LONGEST_WAITS:],
            }
        return windows

    def latency_windows_by_class(self, now, signals=None):
        """The same waits per class, with p90: what a class's jobs sit through while it is full."""
        signals = signals or self
        windows = {}
        for horizon in LATENCY_WINDOWS_S:
            waits = {kind: [] for kind in self.classes.names}
            for at, wait, kind in signals.starts.values():
                if at >= now - horizon and kind in waits:
                    waits[kind].append(wait)
            windows[str(horizon)] = {
                kind: {
                    "count": len(values),
                    "p50": percentile(values, 50),
                    "p90": percentile(values, 90),
                    "max": values[-1] if values else None,
                }
                for kind, values in ((kind, sorted(values)) for kind, values in waits.items())
            }
        return windows

    def seed_starts(self, records):
        """Waits of jobs that started before this process did, from the timelines."""
        for row in records:
            t = row.get("t") or {}
            # A row names its repository since multi-repository serving; an older row is the primary's.
            repository = self.repository_of(row["repository"]) if row.get("repository") else self.cfg.repo
            if repository is None:
                continue  # a repository config.json no longer lists
            if type(row.get("job_id")) is int and t.get("queued") and t.get("first_step"):
                self.signals(repository).starts.setdefault(
                    row["job_id"],
                    (
                        t["first_step"],
                        max(0.0, t["first_step"] - t["queued"]),
                        row.get("class"),
                    ),
                )

    def growth_view(self):
        """What admission reserves for growth now, for /status.json: the expected peaks, how many
        VMs owe, what they owe and the slice size admission keeps them under."""
        fleet = self.fleet_now()
        snap = self.last_snapshot
        limit = snap.get("slice_high") or (
            snap["slice_max"] * 0.9 if snap.get("slice_max") else None
        )
        view = {
            # dynamic_admission.GROWTH_ESTIMATES: what the peaks below (and dynamic admission's pending memory) are
            "estimate": self.cfg.growth_estimate,
            "peaks_gib": {kind: round(peak, 2) for kind, peak in self.peaks["class"].items()},
            "job_peaks": len(self.peaks["job"]),
            "job_history": len(self.job_peaks),
            "samples": {kind: len(values) for kind, values in self.peak_samples.items() if kind in self.local_classes},
            "vms": len(fleet),
            "owed_gib": round(growth_owed(fleet, self.peaks), 1),
            "ceiling_gib": round(limit / GIB - self.cfg.growth_margin_gib, 1) if limit else None,
            # fast VMs in the fleet, of the cap below which they skip the growth check (0 cap: always off)
            "fast_reserve": {
                "vms": sum(1 for entry in fleet if entry[0] == "fast"),
                "cap": self.cfg.fast_reserve_vms,
            },
        }
        if self.scratch_classes:  # as above, for the RAM scratch the VMs hold; absent without scratch
            expected = (self.peaks.get("scratch") or {}).get("class") or {}
            view["scratch"] = {
                "classes": sorted(self.scratch_classes),
                "expected_gib": {kind: round(gib, 2) for kind, gib in expected.items()},
                "job_expected": len((self.peaks.get("scratch") or {}).get("job") or {}),
                "samples": {kind: len(values) for kind, values in self.scratch_samples.items() if kind in self.local_classes},
                "vms": sum(1 for entry in fleet if len(entry) > 3),
            }
        return view

    def watch_stall(self, now):
        """The plugin fleet's stall check (its optional stalled(now), providers.py), after each plan. A stall is
        logged once, as one `scheduler_stall` line with the fleet's snapshot and the last GitHub error; /health
        answers 503 from then on. Then the scheduler exits with STALL_EXIT_CODE (run() stops, serve_forever exits)
        and systemd starts it again with fresh state, which reads demand again as at boot. Unless the last stall
        exit (stall_path) was under STALL_REPEAT_S ago: then it stays up at 503 ("held") so that something off the
        host acts, rather than looping restarts. A held stall that clears (the fleet acts again) is logged and
        /health answers 200 again."""
        check = getattr(self.remote, "stalled", None) if self.remote is not None else None
        if check is None or self.exit_code is not None:
            return
        snapshot = check(now)
        if snapshot is None:
            if self.stall is not None:
                log("scheduler_stall_cleared", since=self.stall["since"], stalled_s=round(now - self.stall["since"], 1),
                    classes=self.stall["classes"])
                self.stall = None
            return
        if self.stall is not None:
            return
        last_exit = self.last_stall_exit()
        held = last_exit is not None and 0 <= now - last_exit < STALL_REPEAT_S
        action = "held" if held else "restart"
        self.stall = {"since": now, "classes": list(snapshot.get("stalled_classes") or ()), "action": action}
        self.counters["scheduler_stall"] += 1
        github = getattr(self.github, "errors", None)
        log("scheduler_stall", **{
            **{key: value for key, value in snapshot.items() if key != "event"},
            "action": action, "last_stall_exit_at": last_exit, "exit_code": None if held else STALL_EXIT_CODE,
            "github": {"last_error": github.get("last") if isinstance(github, dict) else None,
                       "rate_remaining": getattr(self.github, "rate_remaining", None)},
        })
        if held:
            return
        self.record_stall_exit(now)
        self.exit_code = STALL_EXIT_CODE

    def last_stall_exit(self):
        """When the last stall exit was (stall_path's `exited_at`), or None: never, no path, or unreadable."""
        try:
            at = json.loads(self.stall_path.read_text()).get("exited_at")
        except (AttributeError, OSError, ValueError):
            return None
        return at if isinstance(at, (int, float)) and not isinstance(at, bool) else None

    def record_stall_exit(self, now):
        if self.stall_path is None:
            return
        tmp = self.stall_path.with_name(self.stall_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"exited_at": now, "classes": self.stall["classes"]}))
            os.replace(tmp, self.stall_path)
        except OSError as error:  # a full disk must not keep the restart from happening: it may loop, logged
            log("scheduler_stall_record_failed", error=repr(error)[:200])

    def watch_starts(self, now):
        """Keep what starts_view answers from fresh. A failure is logged and leaves an unknown, never a dead loop."""
        try:
            if not 0 <= now - self.guard_read_at < GUARD_READ_S:
                self.guard_read_at = now
                self.guard_stall = read_guard_stall(self.cfg.root)
            if not 0 <= now - self.queue_viewed_at < QUEUE_VIEW_MAX_AGE_S:
                self.queue_viewed_at, self.waiting = now, None
                self.queue_view(now)
        except Exception as error:  # noqa: BLE001 - see above
            self.starts_failed(error)

    def starts_failed(self, error):
        self.counters["starts_failed"] += 1
        if repr(error) != self.starts_error:
            self.starts_error = repr(error)
            log("starts_failed", error=self.starts_error[:300])

    def starts_view(self, now):
        """Whether jobs still start, for /health and /status.json: numbers and fixed words only, as /health is public.
        Arithmetic over what the main loop keeps; a failure is all nulls, so /health answers whatever happens here."""
        try:
            return self.starts_known(now)
        except Exception as error:  # noqa: BLE001 - see above
            self.starts_failed(error)
            return {"oldest_wait_s": None, "since_last_start_s": None, "no_start_s": None, "stalled": None,
                    "hold": None, "guard": dict(NO_GUARD)}

    def starts_known(self, now):
        """The route guard's stall rule (route_guard.starts_stalled) on exact start times: the regular classes' starts
        in every served repository, and the primary's waits.

        A start is a job bound to a runner. Another repository's are not saved, and nobody saw what happened while the
        scheduler was down: so until this process has watched for `stall_no_start_s`, only a start known to be more
        recent than that gives an answer, and `since_last_start_s` can be the time watched, a lower bound. Under a
        maintenance hold, whose empty windows say nothing, the time without a start counts from the hold's end.

        `no_start_s` is that time for the off-host guard, so never more than is known: null under a hold, and at most
        the time watched, because a restarted scheduler does not know of a hold that ended while it was down."""
        rule, watched = self.stall_rule, max(0.0, now - self.watching_since)
        limit = rule.stall_no_start_s
        starts = [at for signals in (self, *self.other_signals.values()) for kind in self.regular
                  if (at := signals.last_start[kind]) is not None]
        idle = max(0.0, now - max(starts)) if starts else float("inf")
        since = idle
        if idle >= limit and idle > watched and (len(self.repositories) > 1 or not starts):
            since = watched if watched >= limit else None  # no start seen here, and none known for sure before
        waits = {}
        for kind in self.regular:  # a job that left the queue since the last view waits no more
            at = next((at for at, job_id in (self.waiting or {}).get(kind, ())
                       if (job := self.jobs.get(job_id)) is not None and job.status == "queued"), None)
            waits[kind] = None if at is None else max(0.0, now - at)
        grace = rule.queued_unserved_s + rule.capacity_restore_s
        hold = ((self.hold is not None and now < self.hold.expires_at)
                or (self.hold_released is not None and 0 <= now - self.hold_released <= grace))
        ended = self.hold_ended if self.hold is None else self.hold.expires_at  # expired, and plan has yet to notice
        able = idle if ended is None else min(idle, now - ended)
        if self.adoption_pending:
            hold = stalled = None  # the main loop does not run yet: nothing is planned, and no hold was looked for
        elif not self.regular:
            stalled = None
        elif hold:
            stalled = False
        elif able >= limit and (watched < limit or self.waiting is None):
            stalled = None
        else:
            stalled = route_guard.starts_stalled(waits, able, rule.stall_wait_s, limit) is not None
            if (not stalled and able >= limit
                    and (self.reconciled_at is None or now - self.reconciled_at > rule.reconcile_stale_s)):
                stalled = None  # GitHub's list of jobs is unread, or as old as the guard refuses: others may wait
        oldest = max((wait for wait in waits.values() if wait is not None), default=None)
        no_start = None if since is None or hold is not False else max(0.0, min(since, able, watched))
        guard = dict(NO_GUARD)
        if self.guard_stall is not None and self.guard_stall[0] <= now + CLOCK_SKEW_S:
            at, mode, switched = self.guard_stall
            guard = {"age_s": round(max(0.0, now - at), 1), "stall_mode": mode, "stall_since": switched}
        return {"oldest_wait_s": None if oldest is None else round(oldest, 1),
                "since_last_start_s": None if since is None else round(since, 1),
                "no_start_s": None if no_start is None else round(no_start, 1),
                "stalled": stalled, "hold": hold, "guard": guard}

    def health_response(self):
        """(HTTP status, body) for /health: 503 while the plugin fleet is stalled (watch_stall), else 200."""
        return (503 if self.stall is not None else 200), self.health()

    def health(self):
        """What /health tells anyone, tunnel included: how long since the main loop
        last ran, and whether jobs still start (`starts`, which the off-host guard also reads). That guard unsets the
        routes when the first stops advancing."""
        now = self.clock()
        health = {"v": 1, "heartbeat_age_s": round(max(0.0, now - self.heartbeat_at), 1), "starts": self.starts_view(now)}
        if self.stall is not None:
            # Answered 503 (health_response). Class names and times only: /health is public.
            health["stalled"] = True
            health["stall"] = {"since": self.stall["since"], "classes": self.stall["classes"],
                               "action": self.stall["action"]}
        if self.cfg.classes_refused is not None:
            # Running the last good registry: say so where the guard looks. /health is public, so it names
            # no config text; the reason is in /status.json (local callers only) and the journal.
            health["class_registry"] = {"source": "last_good"}
        public_health = getattr(self.remote, "public_health", None) if self.remote is not None else None
        if public_health is not None:
            # The plugin fleet's own public state (a refusal every machine meets, say); it never replaces a key above.
            health = {**public_health(), **health}
        return health

    def provider_health(self, name, provider):
        """A provider's own view; a remote host's adds the jobs its runners hold."""
        health = provider.health()
        if name != "local":
            health["jobs"] = sorted(vm.job_id for vm in self.vms if vm.provider == name and vm.job_id is not None)
        return health

    def remote_view(self):
        """Remote hosts for /status.json: the fleet's counters and, per remote class, the queued jobs that
        are not known trusted (a class with any is held: no runner starts), the live hosts' room and, from a fleet
        that says it, how long ago the class was last full (a limit held a start back) and which classes share that
        limit."""
        full_age_s = getattr(self.remote, "full_age_s", None)
        launch_failures = getattr(self.remote, "launch_failures", None)
        shared_limit = getattr(self.remote, "shared_limit", None)
        view = {**self.remote.health(), "fork_pr_workflows": self.fork_runs,
                "starts_allowed": self.remote_starts_allowed(), "classes": {}}
        for kind in self.remote_classes:
            queued = [job for job in self.jobs.values() if job.kind == kind and job.status == "queued"]
            view["classes"][kind] = {
                "live": self.remote.live(kind),
                "headroom": self.remote.headroom(kind),
                **({"full_age_s": full_age_s(kind)} if full_age_s is not None else {}),
                **({"launch_failures": launch_failures(kind)} if launch_failures is not None else {}),
                **({"shared_limit": shared} if shared_limit is not None and (shared := shared_limit(kind)) else {}),
                "untrusted_queued": sum(job.trusted is False for job in queued),
                "untrusted_runs": sorted({job.run_id for job in queued if job.trusted is False and job.run_id}),
                "unverified_queued": sum(job.trusted is None for job in queued),
            }
        return view

    def repositories_view(self, now, views):
        """status.json `repositories` (two or more configured): each other served repository's own queue,
        latency and runner health, in the shapes of the top-level keys, which are the primary's. The route guard reads
        only the top level, so these never pull the primary repository's routes; a whole-machine reader (the reporter) adds each
        one's queue to the primary's."""
        view = {}
        for repository in self.repositories[1:]:
            signals = self.signals(repository)
            until, _streak = self.repository_backoff.get(repository, (0.0, 0))
            view[repository] = {
                "queue": views[repository],
                "latency_windows": self.latency_windows(now, signals),
                "latency_windows_by_class": self.latency_windows_by_class(now, signals),
                "runner_health_windows": self.runner_health_windows(now, signals),
                "runner_failure_hold": {kind: signals.never_online_streak[kind] >= self.cfg.never_online_threshold
                                        for kind in self.classes.names},
                "never_online_until": dict(signals.never_online_until),
                "mint_backoff_until": until,
                # Its effective priority and the primary's, its caps, and per local class how many of its
                # queued jobs wait behind a higher-priority repository's or because it holds its cap.
                "priority": self.priority[repository],
                "primary_priority": self.priority[self.cfg.repo],
                "max_vms": dict(self.max_vms.get(repository, {})),
                "min_vms": dict(self.min_vms.get(repository, {})),  # its per-class floor
                "hosted": repository not in self.hosted_off,
                "waiting": self.waiting_view(repository),
            }
        return view

    def waiting_view(self, repository):
        reasons = {kind: self.waiting_reasons(kind, repository) for kind in self.local_classes}
        return {"priority": {kind: behind for kind, (behind, _capped) in reasons.items()},
                "max_vms": {kind: capped for kind, (_behind, capped) in reasons.items()}}

    def create_size(self, kind):
        """The fcd size this class's VMs are created as: its configured size, unless that is not its built-in size and fcd
        does not serve it, ready to restore (an fcd that predates the size, or has no snapshot of it). Then the built-in
        size (`fast`: small), so a class pointed at a new size before fcd has it keeps running, and no other class is held."""
        return (self.size_fallbacks.get(kind) or {}).get("serving") or self.classes.size_of(kind)

    def note_served_sizes(self, reply):
        """From an fcd metrics reply: which local classes fall back to their built-in size (status.json `size_fallbacks`),
        logging each change once. A class whose configured size is its built-in one never falls back."""
        shapes = reply.get("shapes") or {}
        restore = (reply.get("restore") or {}).get("classes") or {}
        fallbacks = {}
        for kind in self.classes.of_provider("local"):
            size, built_in = self.classes.size_of(kind), self.classes.built_in_size_of(kind)
            if size == built_in:
                continue
            if size not in shapes:
                reason = "fcd_does_not_know_size"
            elif (restore.get(size) or {}).get("state") != "ready":
                reason = "size_snapshot_not_ready"
            else:
                continue
            fallbacks[kind] = {"configured": size, "serving": built_in, "reason": reason}
        for kind in sorted(set(fallbacks) | set(self.size_fallbacks)):
            if fallbacks.get(kind) != self.size_fallbacks.get(kind):
                if kind in fallbacks:
                    log("size_fallback", kind=kind, **fallbacks[kind])
                else:
                    log("size_served", kind=kind, size=self.classes.size_of(kind))
        changed = fallbacks != self.size_fallbacks
        self.size_fallbacks = fallbacks
        if changed:
            self.apply_size_fallback_figures()
            self.refresh_peaks(self.clock())

    def apply_size_fallback_figures(self):
        """charge_gib and peak_default_gib as configured, except a class in size_fallbacks takes its built-in class's
        (ci_classes.DEFAULT's entry of that name): its VMs are of the built-in size, so admission must charge them so."""
        for kind, charge in self.configured_charge_gib.items():
            base = ci_classes.DEFAULT.by_name.get(kind) if kind in self.size_fallbacks else None
            self.cfg.charge_gib[kind] = base.charge_gib if base else charge
            self.cfg.peak_default_gib[kind] = base.peak_default_gib if base else self.configured_peak_default_gib[kind]

    def served_vcpus(self):
        """class -> the vCPUs fcd says it creates the class's VMs with (health `shapes`, by the class's size), for the
        classes it reported; reports compare these with hosted runners rather than the registry's default figure."""
        return {
            kind: shape["vcpus"]
            for kind, shape in self.shapes.items()
            if isinstance(shape, dict) and type(shape.get("vcpus")) is int and shape["vcpus"] > 0
        }

    def class_registry(self):
        """Where the classes came from: config.json, or the last good registry because config's was refused."""
        refused = self.cfg.classes_refused
        return {"source": "config" if refused is None else "last_good", "refused": refused}

    def status(self, router_jobs=(), router_jobs_at=None):
        now = self.clock()
        self.router_timelines = {
            key: row for key, row in self.router_timelines.items()
            if (row.get("t") or {}).get("queued", 0) is not None
            and (row.get("t") or {}).get("queued", 0) >= now - 3600
        }
        views = self.queue_views(now)
        queue = views[self.cfg.repo]
        by_state = collections.Counter(f"{vm.kind}.{vm.state}" for vm in self.vms)
        queued = collections.Counter(
            job.kind for job in self.jobs.values() if job.status == "queued"
        )
        running = collections.Counter(
            job.kind for job in self.jobs.values() if job.status == "in_progress"
        )
        latency = {}
        for name, values in self.latency.items():
            ordered = sorted(values)
            latency[name] = {
                "count": len(ordered),
                "p50": percentile(ordered, 50),
                "p95": percentile(ordered, 95),
                "max": ordered[-1] if ordered else None,
            }
        return {
            "v": 1,
            "now": now,
            "uptime_s": round(now - self.started, 1),
            "jobs": {"queued": dict(queued), "in_progress": dict(running)},
            "vms": dict(by_state),
            "idle_runners": {
                kind: self.count(kind, ("assigned",), job_id=None) for kind in self.classes.names
            },
            "latency_s": latency,
            "queue": queue,
            "router": {**router_view(self.router.decisions, self.router_timelines.values(), now,
                                     self.router.config["hosted_daily_job_cap"], router_jobs, router_jobs_at,
                                     self.classes),
                       "server_timeline_records": len(self.router_timelines)},
            "pool_speed": self.pool_speed(now),
            "latency_windows": self.latency_windows(now),
            "latency_windows_by_class": self.latency_windows_by_class(now),
            "runner_health_windows": self.runner_health_windows(now),
            "starts": self.starts_view(now),  # the block /health carries
            "maintenance_hold": self.hold.view() if self.hold is not None else None,
            "admission": {
                "last_refusal": self.last_refusal,
                "last_capacity_refusal": self.last_capacity_refusal,
                "refusals": dict(self.refusals),
                "host": self.last_snapshot,
                **({"agent_ceiling": {"cgroup": self.cfg.agent_ceiling_cgroup,
                                      "unclaimed_gib": self.last_snapshot.get("agent_unclaimed_gib"),
                                      "state": self.last_snapshot.get("agent_ceiling_state")}}
                   if self.cfg.agent_ceiling_cgroup else {}),
                "growth": self.growth_view(),
                "shadow": self.shadow_view,
                "dynamic": {**self.dynamic_view, "active_vcpus": self.active_vcpus()},
                "decision": self.last_decision,
                "blocked_until": self.blocked_until,
                "no_create_until": self.no_create_until,
                # The failures behind those holds since the class last handed a runner over, and when the
                # first of them happened. The route guard counts a hold as ill health only once they are sustained.
                "failure_streak": {kind: {"count": count, "since": since}
                                   for kind, (count, since) in self.failure_streak.items()},
                "runner_failure_hold": {
                    kind: self.never_online_streak[kind] >= self.cfg.never_online_threshold
                    for kind in self.classes.names
                },
            },
            "reconcile": {
                "last_at": self.reconciled_at,
                "interval_s": self.cfg.reconcile_s,
            },
            "fcd": self.fcd_view,
            "classes": self.classes.dump(self.served_vcpus()),
            "class_registry": self.class_registry(),
            # classes created at their built-in size because fcd does not serve their configured one (create_size)
            "size_fallbacks": self.size_fallbacks,
            "providers": {name: self.provider_health(name, provider) for name, provider in self.providers.items()},
            **({"remote": self.remote_view()} if self.remote is not None else {}),
            **({"retry": self.retry.view()} if self.retry is not None else {}),
            **({"repositories": self.repositories_view(now, views)} if len(self.repositories) > 1 else {}),
            "counters": dict(self.counters),
            "resources": summarize(self.window),
            "recent": list(self.window)[-10:],
        }

    # ------------------------------------------------------------------ main

    async def run(self, stop):
        await self.adopt(stop)
        while not stop.is_set():
            self.heartbeat_at = self.clock()
            self.step()
            if self.exit_code is not None:
                return self.exit_code  # a stall exit (watch_stall): stop as on SIGTERM, then exit with it
            if self.clock() - self.sampled_at >= self.cfg.sample_s:
                self.spawn(self.sample())
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), self.cfg.tick_s)
            except asyncio.TimeoutError:
                pass


def serve_forever(cfg):
    log_dynamic_admission(cfg)
    if cfg.router_audience is None:
        log("router_oidc_audience_unset", effect="every /place request is refused",
            fix="set router_oidc.audience in config.json")

    async def main():
        loop = asyncio.get_running_loop()
        sched_dir = cfg.root / "sched"
        sched_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        timelines = open(sched_dir / "timelines.jsonl", "a", buffering=1)

        def sink(line):
            timelines.write(line + "\n")

        sched = Scheduler(
            cfg, FcdClient(cfg.socket), GitHub(cfg), Host(cfg), sink=sink,
            host_sink=host_samples.HostSamples(cfg.root, cfg.dynamic_admission["sample_s"], cfg.dynamic_admission["retention_s"]),
        )
        sched.state_path = sched_dir / "state.json"
        sched.stall_path = sched_dir / STALL_RECORD
        sched.callers_path = sched_dir / "callers.json"
        ci_classes.write_last_good(sched_dir / ci_classes.LAST_GOOD, cfg.classes)
        history = tail_records(sched_dir / "timelines.jsonl", None, SEED_BYTES)
        sched.router_timelines = {str(row["job_id"]): row for row in history if row.get("job_id") is not None}
        sched.seed_starts(history)
        sched.seed_peaks(history)
        sched.restore_refusal()
        sched.router.seed(history)

        class Intake:
            def apply(self, event, payload):
                loop.call_soon_threadsafe(sched.on_webhook, event, payload)
                return True

        # The host-local services' units and the git mirror's config copy, read off the event loop and at most once per
        # page refresh: /status.json carries them, so the page and any reader of /status.json show the same.
        hostcache = status_page.Cached(lambda: status_page.read_hostcache(cfg.hostcache_libexec))

        def status():
            card = scorecard_card(cfg)

            async def view():
                return sched.status(card.get("router_jobs") or (), card.get("generated_at"))

            return listener_status(asyncio.run_coroutine_threadsafe(view(), loop).result(5), hostcache)

        def health():
            async def view():
                return sched.health_response()

            return asyncio.run_coroutine_threadsafe(view(), loop).result(5)

        def render(public):
            return status_page.render(
                status(),
                tail_records(sched_dir / "timelines.jsonl", PAGE_TIMELINES),
                status_page.read_guard(cfg.root),
                public=public,
                refresh=status_page.read_image_refresh(),
                scorecard=None if public else status_page.read_scorecard(cfg.scorecard_path),
                scorecard_configured=cfg.scorecard_path is not None,
            )

        # The tunnel's view is open to the internet: one rendering per refresh, shared.
        public_page = status_page.Cached(lambda: render(True))

        def page(public):
            return public_page() if public else render(False)

        server = start_listener(cfg, sched, Intake(), status=status, page=page, health=health)
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        log("serving", port=cfg.port, repo=cfg.repo, repositories=list(sched.repositories), warm=cfg.warm,
            **({"mode": "polling", "queued_poll_s": cfg.queued_poll_s, "place": cfg.public_url is not None}
               if cfg.polling else {}))
        code = None
        try:
            code = await sched.run(stop)
        finally:
            if code is not None:
                exit_deadline(code)
            server.shutdown()
            for task in list(sched.tasks):
                task.cancel()  # a cancelled create or assign is destroyed by fcd
            sched.save()
            await asyncio.to_thread(sched.oidc_executor.shutdown, wait=True, cancel_futures=True)
            log("stopped", **({"exit_code": code} if code is not None else {}))
        return code

    return asyncio.run(main()) or 0


def exit_deadline(code, grace_s=STALL_EXIT_GRACE_S):
    """A stall exit's deadline: the shutdown gets `grace_s`, then the process exits with `code` regardless, so that
    a worker thread stuck in a call cannot keep systemd from starting a fresh scheduler. A daemon timer, so it never
    holds the exit itself."""
    deadline = threading.Timer(grace_s, os._exit, (code,))
    deadline.daemon = True
    deadline.start()
    return deadline


def start_listener(cfg, sched, intake, status, page, health, serve=github_app.serve):
    """The scheduler's listener (github_app.serve). Webhook mode: deliveries checked with the webhook secret, and
    /place, as always. Polling mode (no webhook): no delivery is taken (every one answers 404), and /place is served
    only while `public_url` is set, since nothing outside this host can reach it otherwise. /status, /status.json and
    /health are served in both; a provider plugin's /host/* routes are its own config's."""
    if cfg.polling:
        intake, secret, place = None, None, sched.place_from_http if cfg.public_url else None
    else:
        secret, place = Path(cfg.secret_path).read_bytes().strip(), sched.place_from_http
    return serve(intake, secret, cfg.host, cfg.port, status=status, page=page, health=health, place=place,
                 **sched.listener_options())


def scorecard_card(cfg):
    """The hosted-runner comparison config.json's `scorecard.path` names (status_page.read_scorecard), whose
    `router_jobs` are the router view's hosted start marks. {} when no path is configured (no file is read) or the
    file is missing or unreadable."""
    return status_page.read_scorecard(cfg.scorecard_path) or {}


def read_records(path):
    records = []
    for line in Path(path).read_text().splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def tail_records(path, count, max_bytes=1 << 20):
    """The last `count` complete records (all of them when None) from the end of a
    timelines file, reading at most `max_bytes`; a missing file has none."""
    try:
        with open(path, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - max_bytes))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = text.splitlines()
    if size > max_bytes:
        lines = lines[1:]  # the first line may be cut in half
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records if count is None else records[-count:]


def render_summary(groups):
    mib = 1 << 20
    guest = any(g.get("guest_anon_peak_bytes") for g in groups)
    lines = [
        f"{'workflow / job':<56} {'jobs':>5} {'rss MiB max/p95':>17} {'cpu s max/p95':>15} {'disk MiB max/p95':>18}"
        + (f" {'anon MiB max/p95':>18} {'cache MiB max/p95':>19}" if guest else "")
    ]
    for g in groups:
        def pair(key, scale):
            s = g.get(key)
            return "-" if not s else f"{s['max'] / scale:.0f}/{s['p95'] / scale:.0f}"

        lines.append(
            f"{(g['workflow'] + ' / ' + g['job_name'])[:56]:<56} {g['jobs']:>5} "
            f"{pair('peak_rss_bytes', mib):>17} {pair('cpu_seconds', 1):>15} "
            f"{pair('disk_written_bytes', mib):>18}"
            + (f" {pair('guest_anon_peak_bytes', mib):>18} {pair('guest_cache_peak_bytes', mib):>19}" if guest else "")
        )
    return "\n".join(lines)


def listener_status(view, hostcache):
    """/status.json: the scheduler's view plus `hostcache()`, the host-local services' unit states and git mirror config
    drift (status_page.read_hostcache), so the page and every reader of /status.json read one copy."""
    return {**view, "hostcache": hostcache()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "summary"):
        command = sub.add_parser(name)
        command.add_argument("--root", default=str(DEFAULT_ROOT))
    sub.choices["run"].add_argument("--config", help="default: <root>/config.json")
    sub.choices["summary"].add_argument("--timelines")
    sub.choices["summary"].add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root)
    if args.command == "run":
        return serve_forever(load_config(args.config or root / "config.json", root=root))
    groups = summarize(read_records(args.timelines or root / "sched" / "timelines.jsonl"))
    print(json.dumps(groups, indent=2) if args.json else render_summary(groups))
    return 0


if __name__ == "__main__":
    sys.exit(main())
