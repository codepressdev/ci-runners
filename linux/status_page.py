#!/usr/bin/env python3
"""The /status page: pool health at a glance. Stdlib only.

`render` turns the scheduler's `/status.json` view, the last timelines, the
route guard's state files and the nightly image refresh's result into one self-contained HTML document. Job and workflow
names come from pull requests, so every dynamic string is escaped, and the page
carries no script. A request that came through the tunnel (`public`) leaves the
names, run and VM ids out, and the guard's error text (a local exception can carry
paths, a GitHub error part of its body): only the error's class. Anyone on the
internet can ask for it, so `Cached` renders it at most once per refresh.
"""

import html
import json
import os
from pathlib import Path
import subprocess
import threading
import time

import ci_classes
import ci_names

CLASSES = ci_classes.DEFAULT.names
PHASES = ("creating", "ready", "minting", "assigning", "assigned", "destroying")
REFRESH_S = 10
GUARD_STALE_S = 120  # a guard that has not ticked for this long is not running
FLIPS_SHOWN = 10
REFUSAL_RECENT_S = 120  # a refusal for lack of resources older than this no longer explains a stall
IMAGE_REFRESH_DIR = "/var/lib/ci-image-refresh"  # image-rebuild/image_refresh.py (ci-image-refresh.service) writes status.json and history.jsonl here
REFRESH_TIERS = {
    "toolchain": "toolchain or builder inputs (rebuilds the next night)",
    "lockfile": "lockfile or workspace file only (rebuilds once the last bake is old enough)",
}
REFRESH_STALE_S = 36 * 3600  # a nightly timer that has not reported for this long is not running
REFRESH_SHOWN = 6
# What the tunnel's view may say about a run: a class, never the text, which can carry paths and commit ids.
REFRESH_CLASSES = {
    "no_change": "no baked input changed",
    "lockfile_young": "only the lockfile or workspace file differs and the last bake is young; waiting",
    "built": "rebuilt and installed",
    "window_closed": "outside the night window; built nothing",
    "io_busy": "disk stayed busy until the window closed; built nothing",
    "load_busy": "load stayed high until the window closed; built nothing",
    "memory_busy": "memory stayed short until the window closed; built nothing",
    "fcd_busy": "fcd still held VMs; built nothing",
    "attempts_exhausted": "this commit failed repeatedly; waiting for a newer one",
    "free_disk_headroom": "the image builder's drive is short of free space after reclaiming builder copies; built nothing",
    "preflight_failed": "preflight failed; nothing built",
    "build_failed": "image or snapshot build failed; serving snapshots unchanged",
    "verify_image_failed": "verify-image failed; nothing installed",
    "install_failed": "install failed; rolled back",
    "postcheck_failed": "postcheck failed; rolled back",
    "postcondition_failed": "installed snapshots are not the new build's",
    "rollback_failed": "rollback failed; needs a person",
    "rollback_refused": "rollback refused before any change (not eligible); fcd serves what it served; needs a person",
    "serving_mixed": "installed snapshots are of different builds; needs a person",
    "launch_refused": "the launcher refused the commit (fetch, export or ownership check); nothing ran",
}
# The host-local services (hostcache/install-hostcache.sh): ci-hostcache@<name>, root's system units. When one is down
# guests quietly use GitHub instead, so the page says so (a git mirror once stayed failed for 36 hours unseen).
HOSTCACHE_UNITS = ("gitmirror", "actions_cache", "cacheproxy", "turbo")
# Where install-hostcache.sh puts its code: config.json's names (ci_names.py `hostcache_libexec`); the scheduler
# passes its own, and this default is the default prefix's.
HOSTCACHE_LIBEXEC = ci_names.DEFAULT.hostcache_libexec
HOSTCACHE_TIMEOUT_S = 2.0
# How each unit state reads: (level, words). `not_installed`: systemd has no ci-hostcache@ unit; `unknown`: systemctl
# could not be asked, or answered a state not in HOSTCACHE_KNOWN. The other states listed there (activating,
# deactivating, reloading) are shown as `warn`.
HOSTCACHE_STATES = {
    "active": ("ok", "active"),
    "failed": ("bad", "failed: guests fetch from GitHub instead"),
    "inactive": ("warn", "inactive: stopped, guests fetch from GitHub instead"),
    "not_installed": ("muted", "not installed"),
    "unknown": ("warn", "unknown: systemctl did not answer, or answered a state this page does not know"),
}
# The only states /status.json carries for a unit (schemas/status.v1.schema.json `hostcache`): anything else is `unknown`.
HOSTCACHE_KNOWN = ("active", "failed", "inactive", "activating", "deactivating", "reloading", "not_installed", "unknown")
SCORECARD_STALE_S = 3 * 3600  # scorecard.py runs hourly
SCORECARD_MAX_BYTES = 8 << 20
SCORECARD_STEP_MIN_S = 2  # steps whose medians are both under this are left off the page (they stay in the file)
SCORECARD_STEPS_SHOWN = 15
SCORECARD_RUNS_SHOWN = 12
SCORECARD_TOP_JOBS_SHOWN = 10  # of each ranking; scorecard.json and top_jobs.json hold 20
SCORECARD_TOP_FILES_SHOWN = 20
CSS = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1b1f24;--muted:#656d76;--line:#d0d7de;--ok:#1a7f37;--bad:#cf222e;--warn:#9a6700;--head:#f6f8fa}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#8b949e;--line:#30363d;--ok:#3fb950;--bad:#f85149;--warn:#d29922;--head:#161b22}}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,sans-serif}
main{max-width:1180px;margin:0 auto}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:24px 0 8px}
.muted{color:var(--muted)}.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}
.banner{border:1px solid var(--line);border-left-width:4px;border-radius:4px;padding:8px 12px;margin:12px 0;overflow-wrap:anywhere}
.banner.ok{border-left-color:var(--ok)}.banner.bad{border-left-color:var(--bad)}.banner.warn{border-left-color:var(--warn)}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid var(--line);padding:4px 8px;text-align:right;white-space:nowrap}
th{background:var(--head);font-weight:600}.left{text-align:left}
code{font:12px ui-monospace,monospace}
.router th,.router td{white-space:normal;padding:5px 4px}
.router .percentiles{display:block;white-space:nowrap}
.router p{overflow-wrap:anywhere}
@media(max-width:480px){.router table{font-size:12px}.router th{font-size:11px}}
"""


class Cached:
    """`render()` at most once per `ttl` seconds, whoever asks: concurrent callers wait
    for the one rendering and share it. A failed rendering is not kept."""

    def __init__(self, render, ttl=REFRESH_S, clock=time.monotonic):
        self.render, self.ttl, self.clock = render, ttl, clock
        self.lock = threading.Lock()
        self.html, self.at = None, 0.0

    def __call__(self):
        with self.lock:
            now = self.clock()
            if self.html is None or now - self.at >= self.ttl:
                self.html, self.at = self.render(), now
            return self.html


def read_guard(root):
    """What the route guard left under <root>/guard: its state and its last flips.
    Both are None/empty when it never ran."""
    base = Path(root) / "guard"
    try:
        state = json.loads((base / "state.json").read_text())
    except (OSError, ValueError):
        state = None
    flips = []
    try:
        with open(base / "flips.jsonl", "rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - (256 << 10)))
            lines = handle.read().decode("utf-8", "replace").splitlines()
        for line in lines[-FLIPS_SHOWN - 1 :]:
            try:
                flips.append(json.loads(line))
            except ValueError:
                continue  # a torn first or last line
    except OSError:
        pass
    return {"state": state, "flips": flips[-FLIPS_SHOWN:]}


def read_image_refresh(directory=None):
    """The nightly image refresh's last result and its recent history; both empty when the timer never ran."""
    base = Path(directory or os.environ.get("CI_IMAGE_REFRESH_DIR") or IMAGE_REFRESH_DIR)
    try:
        status = json.loads((base / "status.json").read_text())
    except (OSError, ValueError):
        status = None
    history = []
    try:
        for line in (base / "history.jsonl").read_text().splitlines()[-REFRESH_SHOWN - 1 :]:
            try:
                history.append(json.loads(line))
            except ValueError:
                continue  # a torn last line
    except OSError:
        pass
    return {"status": status, "history": history[-REFRESH_SHOWN:]}


def _unit_states(names, run):
    """{name: state} of ci-hostcache@<name>: systemd's ActiveState, `not_installed` when systemd has no such unit, every
    one `unknown` when systemctl cannot be asked; a state outside HOSTCACHE_KNOWN is `unknown` too. Read-only
    (`systemctl show`), as the unprivileged scheduler."""
    units = [f"ci-hostcache@{name}.service" for name in names]
    try:
        done = run(["systemctl", "show", "--property=Id,LoadState,ActiveState", "--", *units],
                   capture_output=True, text=True, timeout=HOSTCACHE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return {name: "unknown" for name in names}
    if done.returncode != 0:
        return {name: "unknown" for name in names}
    found = {}
    for block in done.stdout.split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("Id") in units:
            name = names[units.index(fields["Id"])]
            if fields.get("LoadState") == "not-found":
                found[name] = "not_installed"
            elif fields.get("ActiveState"):
                found[name] = fields["ActiveState"] if fields["ActiveState"] in HOSTCACHE_KNOWN else "unknown"
    return {name: found.get(name, "unknown") for name in names}


def _config_drift(libexec, own):
    """`same` or `differs`: the git mirror's copy of ci_runtime_config.py against the scheduler's own. None when either
    is not there (hostcache not installed, or a source checkout without it)."""
    try:
        return "same" if (Path(libexec) / "ci_runtime_config.py").read_bytes() == Path(own).read_bytes() else "differs"
    except OSError:
        return None


def read_hostcache(libexec=None, own_config=None, run=subprocess.run, units=HOSTCACHE_UNITS):
    """The host-local services as the page and the reporter show them: {"units": {name: state}, "config": same |
    differs | None}. `libexec`: the deployment's `hostcache_libexec` (ci_names.py). Never raises: a host without
    hostcache reads as every unit `not_installed` and config None."""
    libexec = libexec or HOSTCACHE_LIBEXEC
    own_config = own_config or Path(__file__).resolve().with_name("ci_runtime_config.py")
    return {"units": _unit_states(tuple(units), run), "config": _config_drift(libexec, own_config)}


def read_scorecard(path):
    """The hosted-runner comparison at `path` (config.json `scorecard.path`, ci_runtime_config.scorecard_path): None
    when no path is configured (nothing is read), the file is not there yet, or it is unreadable."""
    if path is None:
        return None
    try:
        path = Path(path)
        if path.stat().st_size > SCORECARD_MAX_BYTES:
            return None
        card = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return card if isinstance(card, dict) else None


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def seconds(value):
    if value is None:
        return "-"
    if value < 100:
        return f"{value:.1f}s"
    minutes, rest = divmod(int(value), 60)
    if minutes < 100:
        return f"{minutes}m{rest:02d}s"
    return f"{minutes // 60}h{minutes % 60:02d}m"


def clock(epoch):
    if not epoch:
        return "-"
    return time.strftime("%H:%M:%S", time.gmtime(epoch)) + "Z"


def stamp(epoch):
    if not epoch:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(epoch)) + "Z"


def table(head, rows, left=1):
    """`head` and each row are lists of strings that are already safe HTML; the
    first `left` columns are left-aligned."""

    def cell(tag, i, text):
        return f'<{tag} class="left">{text}</{tag}>' if i < left else f"<{tag}>{text}</{tag}>"

    top = "".join(cell("th", i, h) for i, h in enumerate(head))
    body = "".join(
        "<tr>" + "".join(cell("td", i, c) for i, c in enumerate(row)) + "</tr>"
        for row in rows
    )
    return f'<div class="scroll"><table><tr>{top}</tr>{body}</table></div>'


def registry(status):
    """The scheduler's class registry from /status.json; the default one for an older scheduler."""
    try:
        return ci_classes.parse(status.get("classes"))
    except ValueError:
        return ci_classes.DEFAULT


def registry_notice(status, public=False):
    """A refused config.json `classes`: the scheduler runs its last good registry. The tunnel's view says only that."""
    refused = (status.get("class_registry") or {}).get("refused")
    if refused is None:
        return ""
    why = "" if public else f": {esc(refused)}"
    return f'<p class="bad">config.json classes refused; running the last good class registry{why}</p>'


def created_size(status, kind, known):
    """The fcd size the scheduler creates a class's VMs at now: its built-in size while fcd does not serve the
    configured one (status.json `size_fallbacks`), else the configured size."""
    fallback = (status.get("size_fallbacks") or {}).get(kind)
    return fallback.get("serving") if isinstance(fallback, dict) and fallback.get("serving") else known.size_of(kind)


def size_fallback_notice(status):
    """Classes created at their built-in size because fcd does not serve the size config.json gives them."""
    fallbacks = status.get("size_fallbacks") or {}
    items = [
        f"{esc(kind)} at {esc(row.get('serving'))}, not {esc(row.get('configured'))} ({esc(row.get('reason'))})"
        for kind, row in sorted(fallbacks.items()) if isinstance(row, dict)
    ]
    return f'<p class="bad">created at a fallback size: {"; ".join(items)}</p>' if items else ""


def machine_queue(status):
    """class -> the whole machine's queue: `queue` is the primary repository's, and with several repositories each other
    one's is under `repositories`. Counts add up; the oldest wait is the oldest of any."""
    merged = {kind: dict(q) for kind, q in (status.get("queue") or {}).items() if isinstance(q, dict)}
    for other in (status.get("repositories") or {}).values():
        for kind, q in ((other or {}).get("queue") or {}).items():
            if not isinstance(q, dict):
                continue
            total = merged.setdefault(kind, {})
            for key in ("queued", "idle_runners", "unserved"):
                total[key] = total.get(key, 0) + (q.get(key) or 0)
            for key in ("oldest_s", "oldest_unserved_s"):
                ages = [age for age in (total.get(key), q.get(key)) if isinstance(age, (int, float))]
                total[key] = max(ages) if ages else None
    return merged


def queue_section(status):
    queue = machine_queue(status)
    running = (status.get("jobs") or {}).get("in_progress") or {}
    rows = []
    for kind in registry(status).names:
        q = queue.get(kind) or {}
        rows.append(
            [
                kind,
                esc(q.get("queued", 0)),
                seconds(q.get("oldest_s")),
                esc(q.get("unserved", 0)),
                seconds(q.get("oldest_unserved_s")),
                esc(running.get(kind, 0)),
                esc(q.get("idle_runners", (status.get("idle_runners") or {}).get(kind, 0))),
            ]
        )
    head = ["class", "queued", "oldest", "no runner yet", "oldest, no runner", "running", "idle runners"]
    return "<h2>Queue by class</h2>" + table(head, rows)


def router_section(status, now):
    view = status.get("router")
    if not view:
        return ""
    decisions, waits = [], []
    for kind, row in view["classes"].items():
        decisions.append([esc(kind), esc(row["decisions"]["server"]), esc(row["decisions"]["hosted"])])
        for route, values in row["waits"].items():
            def quantiles(sample):
                return (f'<span class="percentiles">{seconds(sample["p50"])}</span>'
                        f'<span class="percentiles muted">{seconds(sample["p90"])}</span>')

            waits.append([f'{esc(kind)}<br><span class="muted">{esc(route)}</span>',
                          esc(values["actual"]["n"]), quantiles(values["predicted"]), quantiles(values["actual"])])
    today = view["hosted_today"]
    cap = "no cap" if today["cap"] is None else f'cap {esc(today["cap"])}'
    at = view.get("hosted_observed_at")
    observed = (f'Hosted timings: scorecard read {esc(stamp(at))} ({seconds(max(0, now - at))} ago).'
                if at else "Hosted timings: no scorecard sample yet.")
    return (
        '<section class="router"><h2>Router · last hour</h2>'
        f'<p>Today ({esc(today["utc_date"])} UTC): <strong>{esc(today["jobs"])} hosted jobs</strong> / {cap}.'
        ' Counts are placement commitments, including health failover.</p>'
        + table(["class", "server decisions", "hosted decisions"], decisions)
        + '<p class="muted">Start wait p50 / p90 (top / bottom). Joined jobs only. '
        'Expected is the request’s server wait estimate, weighted by joined jobs, including when hosted was chosen. '
        'An unavailable estimate appears as “-”.</p>'
        + table(["class / route", "jobs", "expected p50 / p90", "actual p50 / p90"], waits)
        + f'<p class="muted">Server timings: completed timelines. {observed}</p></section>'
    )


def vms_section(status):
    vms = status.get("vms") or {}
    rows = [
        [kind] + [esc(vms.get(f"{kind}.{phase}", 0)) for phase in PHASES]
        for kind in registry(status).names
    ]
    slots = ((status.get("fcd") or {}).get("slots")) or {}
    note = ""
    if slots:
        note = (
            f'<p class="muted">fcd slots: {esc(slots.get("in_use"))} in use, '
            f'{esc(slots.get("free"))} free of {esc(slots.get("total"))}</p>'
        )
    return "<h2>VMs by phase</h2>" + table(["class", *PHASES], rows) + note


def remote_section(status, public=False):
    """Remote hosts that dial in: each one's state, last poll, slots, free slots and jobs, and per
    remote class whether a host serves it and how many untrusted jobs hold its starts. The tunnel's page
    numbers the hosts instead of naming them. Empty while the registry has no remote class."""
    remote = status.get("remote")
    if not remote:
        return ""
    hosts = sorted((name, view) for name, view in (status.get("providers") or {}).items() if name.startswith("remote:"))
    rows = []
    for index, (name, view) in enumerate(hosts, 1):
        slots = view.get("slots") or {}
        free = view.get("free") or {}
        rows.append([
            f"host {index}" if public else esc(name.split(":", 1)[1]),
            esc(view.get("state")),
            seconds(view.get("last_poll_age_s")),
            esc(", ".join(f"{kind} {slots[kind]}" for kind in sorted(slots)) or "-"),
            esc(", ".join(f"{kind} {free.get(kind, 0)}" for kind in sorted(slots)) or "-"),
            esc(len(view.get("jobs") or [])),
        ])
    classes = [
        [esc(kind), "yes" if row.get("live") else "no", esc(row.get("headroom", 0)),
         esc(row.get("untrusted_queued", 0)) if not row.get("untrusted_queued") else
         f'<span class="bad">{esc(row["untrusted_queued"])}</span>']
        for kind, row in sorted((remote.get("classes") or {}).items())
    ]
    body = "<h2>Remote hosts</h2>"
    body += table(["host", "state", "last poll", "slots", "free", "jobs"], rows) if rows else \
        '<p class="muted">No host has said hello.</p>'
    return body + table(["class", "host live", "headroom", "untrusted queued"], classes)


def gib(value):
    return "-" if value is None else f"{value / (1 << 30):.1f} GiB"


def scratch_section(status, public=False):
    """RAM scratch, when fcd runs with it: how much host memory the VMs' scratch drives hold, in total and
    per VM (the VM ids stay off the tunnel's page), and what admission expects them to fill. Empty without."""
    scratch = (status.get("fcd") or {}).get("scratch")
    if not scratch:
        return ""
    growth = ((status.get("admission") or {}).get("growth") or {}).get("scratch") or {}
    counters = scratch.get("counters") or {}
    denied = ", ".join(f"{esc(k)} {esc(v)}" for k, v in sorted((counters.get("off") or {}).items())) or "none"
    state = "ready" if scratch.get("ready") else f'<span class="bad">unavailable ({esc(scratch.get("error"))})</span>'
    total = scratch.get("total_bytes")
    head = (
        f'<p class="muted">tmpfs {state} · {gib(scratch.get("used_bytes"))} in use'
        f' of {gib(total)} (free {gib(scratch.get("free_bytes"))}, {gib(scratch.get("committed_bytes"))} charged to the VMs that have it)'
        f' · {esc(scratch.get("vms", 0))} VMs with scratch · started on: {esc(counters.get("on", 0))}'
        f" · started without, by reason: {denied}</p>"
    )
    caps = scratch.get("caps_bytes") or {}
    expected = growth.get("expected_gib") or {}
    known = registry(status)  # a class's drive is its fcd size's: the fast lane has small's
    classes = table(
        ["class", "drive", "expected use"],
        [
            [
                kind,
                gib(caps.get(created_size(status, kind, known))) if caps.get(created_size(status, kind, known)) else "off",
                f"{expected[kind]:.1f} GiB" if kind in expected else "-",
            ]
            for kind in known.of_provider("local")  # remote hosts have no fcd drive
        ],
    )
    per_vm = sorted(scratch.get("per_vm") or [], key=lambda v: -(v.get("used_bytes") or 0))
    rows = [
        ([] if public else [esc(str(v.get("vm"))[:8])])
        + [esc(v.get("class")), esc(v.get("state")), gib(v.get("used_bytes")), gib(v.get("cap_bytes"))]
        for v in per_vm[:30]
    ]
    vms = (
        table(["class", "state", "in use", "drive"] if public else ["vm", "class", "state", "in use", "drive"], rows,
              left=1 if public else 2)
        if rows
        else ""
    )
    return "<h2>RAM scratch</h2>" + head + classes + vms


def latency_section(status):
    windows = status.get("latency_windows") or {}
    rows = []
    for key, label in (("600", "10 min"), ("900", "15 min"), ("86400", "24 h")):
        w = windows.get(key) or {}
        rows.append(
            [
                label,
                esc(w.get("count", 0)),
                seconds(w.get("p50")),
                seconds(w.get("p95")),
                seconds(w.get("max")),
            ]
        )
    by_class = status.get("latency_windows_by_class") or {}
    class_rows = [
        [esc(kind), *(cell for key in ("600", "86400")
                      for w in [((by_class.get(key) or {}).get(kind) or {})]
                      for cell in (esc(w.get("count", 0)), seconds(w.get("p50")), seconds(w.get("p90"))))]
        for kind in registry(status).names
    ]
    per_class = (
        "<h2>Queued to first step by class</h2>"
        + table(["class", "jobs 10 min", "p50", "p90", "jobs 24 h", "p50", "p90"], class_rows)
        if by_class
        else ""
    )
    return "<h2>Queued to first step</h2>" + table(
        ["jobs that started in the last", "jobs", "p50", "p95", "max"], rows
    ) + per_class


def host_section(status):
    admission = status.get("admission") or {}
    host = admission.get("host") or {}
    refusals = admission.get("refusals") or {}
    refused = ", ".join(f"{esc(k)} {esc(v)}" for k, v in sorted(refusals.items())) or "none"
    reserve = (admission.get("growth") or {}).get("fast_reserve")
    fast = f" · fast reserve {esc(reserve.get('vms'))} of {esc(reserve.get('cap'))} VMs" if reserve else ""
    # Pending VMs with no forecast anywhere, charged their shape's ceiling: the enforced
    # decisions when admission is enforced, else the shadow's. Every class sees the same pending VMs.
    views = [admission.get("dynamic") or {}, admission.get("shadow") or {}]
    view = next((view for view in views if view.get("per_class")), {})
    ceiling = max((decision.get("pending_shape_ceiling") or 0 for decision in view["per_class"].values()
                   if isinstance(decision, dict)), default=0) if view else 0
    ceiling = f" · {esc(ceiling)} pending VMs with no forecast charged their shape ceiling" if ceiling else ""

    def number(value, unit=""):
        return "-" if value is None else f"{value:.1f}{unit}"

    return (
        "<h2>Host</h2>"
        f'<p class="muted">MemAvailable {number(host.get("mem_available_gib"), " GiB")}'
        f' · memory pressure {number(host.get("mem_psi"))}'
        f' · cpu pressure {number(host.get("cpu_psi"))}'
        f" · admission refusals since start: {refused}{fast}{ceiling}"
        f" · last reconcile {clock((status.get('reconcile') or {}).get('last_at'))}</p>"
    )


def hostcache_section(hostcache):
    """The host-local services' unit states and whether the git mirror's config module drifted from the scheduler's.
    Nothing when the scheduler did not read them; one quiet line on a host without them."""
    if not isinstance(hostcache, dict) or not isinstance(hostcache.get("units"), dict):
        return ""
    units = {name: state for name, state in hostcache["units"].items() if isinstance(name, str) and isinstance(state, str)}
    config = hostcache.get("config")
    if config is None and units and all(state == "not_installed" for state in units.values()):
        return '<p class="muted"><strong>Host cache</strong>: not installed on this host; guests fetch from GitHub directly.</p>'

    def level(state):
        return HOSTCACHE_STATES.get(state, ("warn", state))[0]

    failed = [name for name, state in units.items() if state == "failed"]
    others = [name for name, state in units.items() if level(state) == "warn"]
    if failed:
        banner, text = "bad", ("failed: " + ", ".join(f"<code>ci-hostcache@{esc(n)}</code>" for n in failed)
                               + f"; guests fetch from GitHub instead (journalctl -u ci-hostcache@{esc(failed[0])})")
    elif others:
        banner, text = "warn", "not running: " + ", ".join(f"<code>ci-hostcache@{esc(n)}</code>" for n in others)
    else:
        banner, text = "ok", "all services active"
    if config == "differs":
        text += (". The git mirror's ci_runtime_config.py differs from the scheduler's: re-run"
                 " <code>hostcache/install-hostcache.sh</code> as root so they match")
        banner = "warn" if banner == "ok" else banner
    rows = []
    for name, state in units.items():
        css, words = HOSTCACHE_STATES.get(state, ("warn", state))
        rows.append([f"<code>ci-hostcache@{esc(name)}</code>", f'<span class="{css}">{esc(words)}</span>'])
    return (f'<div class="banner {banner}"><strong>Host cache</strong>: {text}.</div>'
            + table(["unit", "state"], rows, left=2))


def error_class(state):
    """What of the guard's last error may be shown to the public: not its text."""
    permission = state.get("permission")
    return permission if permission not in ("ok", None) else "write_incomplete"


def refusal_text(status, now):
    """Whether admission refused a new VM for lack of resources just now, and why. Empty when the status cannot say."""
    try:
        refusal = status["admission"]["last_capacity_refusal"]
        if refusal is not None:
            reason, at = refusal
            age = now - at
            if not isinstance(reason, str) or isinstance(at, bool) or not 0 <= age < float("inf"):
                return ""
            if age <= REFUSAL_RECENT_S:
                return f" · the server last refused a new machine {age:.0f} s ago (<code>{esc(reason)}</code>)"
    except (KeyError, TypeError, ValueError, OverflowError):
        return ""
    return " · the server has not refused a new machine for lack of resources in the last 2 minutes"


def stall_line(state, status=None, now=None):
    """What the guard makes of whether the server still starts jobs, or None when it does not watch for that."""
    stall = state.get("stall")
    if not isinstance(stall, dict) or not state.get("enabled"):
        return None
    act, reason = stall.get("mode") == "act", f"<code>{esc(stall.get('reason'))}</code>"
    label = "Stuck-server check" + ("" if act else " (report only)")
    if stall.get("active"):
        since = stamp(stall.get("since"))
        text = (f"routes OFF since {since} because the server stopped starting jobs ({reason})" if act else
                f"new runs would go to Blacksmith since {since} ({reason}); no route changed")
        text += f"; it needs {seconds(stall.get('window_s'))} of good health to return"
    elif stall.get("verdict") == "unknown":
        text = f"no verdict (<code>{esc(stall.get('why'))}</code>)"
    else:
        text = "no stall"
    ended, begun = stall.get("last_return"), stall.get("last_switch")
    if not stall.get("active") and isinstance(ended, dict) and isinstance(begun, dict):
        text += f" · last stall {stamp(begun.get('t'))} to {stamp(ended.get('t'))}"
    for kind, since in sorted((stall.get("stuck") or {}).items()):
        text += f" · only {esc(kind)} starts no jobs, seen {stamp(since)}"
    if stall.get("active") or stall.get("verdict") == "stalled":
        text += refusal_text(status, now)
    return f"{label}: {text}"


def guard_section(guard, now, public=False, status=None):
    state = (guard or {}).get("state")
    flips = (guard or {}).get("flips") or []
    if state is None:
        banner = '<div class="banner warn"><strong>Route guard</strong>: no state yet (not installed, or never ran).</div>'
        body = ""
    else:
        age = now - (state.get("at") or 0)
        reasons = state.get("reasons") or []
        spilled = state.get("spilled") or {}
        if not state.get("enabled"):
            level, text = "warn", "disabled: it changes nothing"
        elif age > GUARD_STALE_S:
            level, text = "bad", f"not running: last tick {seconds(age)} ago"
        elif state.get("permission") not in ("ok", None):
            level, text = "bad", f"cannot write variables ({esc(state.get('permission'))})"
        elif (state.get("maintenance_hold") or {}).get("status") == "active":
            hold = state["maintenance_hold"]
            named = f"maintenance hold ({esc(hold.get('reason'))}) until {clock(hold.get('expires_at'))}"
            stall = state.get("stall") or {}
            if state.get("desired") == "off" and stall.get("mode") == "act" and stall.get("active"):
                # A stall switch outlasts a hold (route_guard.py): the server gets no new run, held or not.
                level, text = "bad", f"routes OFF, new runs go to Blacksmith · {named}"
            else:
                level, text = "warn", f"{named}: CI waits on the server"
        elif state.get("desired") == "off":
            level, text = "bad", "routes OFF (Blacksmith)"
        elif state.get("desired") == "on" and spilled:
            kept = [c for c in state.get("classes") or [] if c not in spilled]
            level, text = "warn", (
                "routes ON: " + esc(", ".join(kept) or "none")
                + f" · {esc(', '.join(sorted(spilled)))} on Blacksmith while the server is full"
            )
        elif state.get("desired") == "on":
            level = "warn" if state.get("warnings") else "ok"
            text = "routes ON: " + esc(", ".join(state.get("classes") or []))
        else:
            level, text = "warn", "waiting for the first healthy window"
        detail = []
        if reasons:
            detail.append("unhealthy: " + ", ".join(f"<code>{esc(r)}</code>" for r in reasons))
        elif state.get("enabled"):
            detail.append("healthy")
        if state.get("warnings"):
            detail.append("warning, no route change: " + ", ".join(f"<code>{esc(w)}</code>" for w in state["warnings"]))
        if spilled:
            detail.append(
                "full, not unhealthy: "
                + ", ".join(f"{esc(k)} (<code>{esc(v)}</code>)" for k, v in sorted(spilled.items()))
                + (
                    f" · back after {seconds(state['capacity_restore_s'])} with no job waiting and no refusal for room"
                    if state.get("capacity_restore_s")
                    else ""
                )
            )
        waiting = {k: v for k, v in (state.get("full") or {}).items() if k not in spilled}
        if waiting:
            detail.append(
                "full, jobs wait on the server: "
                + ", ".join(f"{esc(k)} (<code>{esc(v)}</code>)" for k, v in sorted(waiting.items()))
            )
        if state.get("restore_at") and state.get("desired") != "on":
            detail.append(f"routes return in {seconds(max(0, state['restore_at'] - now))} if it stays healthy")
        if state.get("error"):
            shown = error_class(state) if public else state["error"]
            detail.append("last error: " + esc(shown))
        banner = (
            f'<div class="banner {level}"><strong>Route guard</strong>: {text}'
            + ("<br>" + " · ".join(detail) if detail else "")
            + (f"<br>{stalled}" if (stalled := stall_line(state, status, now)) else "")
            + "</div>"
        )
        routes = state.get("routes") or {}
        body = (
            table(
                ["variable", "value"],
                [
                    [esc(name), "<code>" + esc(value) + "</code>" if value else '<span class="muted">unset</span>']
                    for name, value in sorted(routes.items())
                ],
            )
            if routes
            else ""
        )
    rows = [
        [
            clock(f.get("t")),
            esc(f.get("direction")) + (f" ({esc(', '.join(f['classes']))})" if f.get("classes") else ""),
            "ok" if f.get("ok") else '<span class="bad">failed</span>',
            ", ".join(f"<code>{esc(r)}</code>" for r in f.get("reasons") or []) or "-",
            esc(", ".join(sorted((f.get("changed") or {}).keys())) or "-"),
        ]
        for f in reversed(flips)
    ]
    flipped = (
        "<h2>Last flips</h2>"
        + table(["at", "to", "result", "why", "changed"], rows, left=1)
        if rows
        else '<p class="muted">No flips recorded.</p>'
    )
    return "<h2>Routes</h2>" + banner + body + flipped


def short_hash(value):
    return esc(str(value)[:12]) if value else "-"


def refresh_section(refresh, now, public=False):
    """The nightly image refresh: what it did last, which build serves, which baked input differed, and the last few nights."""
    status = (refresh or {}).get("status")
    history = (refresh or {}).get("history") or []
    if not status:
        return ('<h2>Image refresh</h2><div class="banner warn"><strong>Image refresh</strong>: no result yet '
                "(the timer is not installed, or never ran).</div>")
    state, result, klass = status.get("state"), status.get("result"), status.get("reason_class")
    said = REFRESH_CLASSES.get(klass, klass or "")
    age = now - (status.get("updated_at") or 0)
    if state != "done":
        level = "warn"
        text = f"running: {esc(status.get('phase') or state)}"
        if age > REFRESH_STALE_S:
            level, text = "bad", f"stuck: no progress for {seconds(age)} (last step {esc(status.get('phase') or state)})"
    elif result in ("failed", "rolled_back", "rollback_failed"):
        level, text = "bad", esc(said or result)
    elif result == "built":
        level, text = "ok", "rebuilt and installed " + esc((status.get("serving") or {}).get("build"))
    elif result == "deferred":
        level, text = "warn", esc(said or "deferred")
    else:
        level, text = "ok", esc(said or result)
    if state == "done" and age > REFRESH_STALE_S:
        level, text = "warn", f"last run {seconds(age)} ago: {text}; the nightly timer may be off"
    detail = [f"updated {stamp(status.get('updated_at'))}", f"window {esc(status.get('window'))} UTC"]
    if status.get("tier") in REFRESH_TIERS:
        age = status.get("bake_age_days")
        detail.append("triggered by " + esc(REFRESH_TIERS[status["tier"]]) + ("" if age is None else f"; serving build baked {age:.1f} days ago"))
    if not public and status.get("reason"):
        detail.append(esc(status["reason"]))
    banner = f'<div class="banner {level}"><strong>Image refresh</strong>: {text}<br>{" · ".join(detail)}</div>'
    serving = status.get("serving") or {}
    head, row = ["serving build", "installed"], [esc(serving.get("build") or "-"), stamp(serving.get("installed_at"))]
    if not public:
        head += ["commit", "image manifest"]
        row += ["<code>" + short_hash(serving.get("commit")) + "</code>", "<code>" + short_hash(serving.get("manifest_sha256")) + "</code>"]
    body = table(head, [row])
    drift = status.get("drift") or []
    if drift and not public:
        body += "<h2>Baked inputs that differ</h2>" + table(
            ["input", "tier", "serving build", "commit"],
            [[esc(d.get("label") or d.get("input")) + ("" if d.get("label") in (None, d.get("input")) else ' <span class="muted">' + esc(d.get("input")) + "</span>"),
              esc(d.get("tier") or "-"), "<code>" + esc(_short_input(d.get("serving"))) + "</code>", "<code>" + esc(_short_input(d.get("current"))) + "</code>"] for d in drift],
            left=4,
        )
    elif drift:
        body += f'<p class="muted">{len(drift)} baked input(s) differed from the serving build.</p>'
    past = [
        [
            stamp(((h.get("run") or {}).get("started_at"))),
            esc(h.get("result")),
            esc(REFRESH_CLASSES.get(h.get("reason_class"), h.get("reason_class")) if public else h.get("reason") or h.get("reason_class")),
        ]
        for h in reversed(history)
    ]
    if past:
        body += "<h2>Last nights</h2>" + table(["started", "result", "why"], past, left=3)
    return "<h2>Image refresh</h2>" + banner + body


def _short_input(value):
    if value is None:
        return "absent"
    if isinstance(value, list):
        return ", ".join(value) or "none"
    value = str(value)
    return value[:12] if len(value) == 64 and all(c in "0123456789abcdef" for c in value) else value


VERDICTS = {
    "parity": ('<span class="ok">parity</span>', "ok"),
    "slower": ('<span class="bad">slower</span>', "bad"),
    "thin": ('<span class="warn">too few runs</span>', "warn"),
    "no_comparison": ('<span class="muted">no comparison</span>', "muted"),
}


def scorecard_section(card, now):
    """The server against Blacksmith, job by job (scorecard.py). It names jobs, so the public page leaves it out."""
    head = "<h2>Server against Blacksmith</h2>"
    if not card:
        return head + '<div class="banner warn">no scorecard yet (scorecard.py has not run).</div>'
    try:
        return head + _scorecard_body(card, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        return head + '<div class="banner bad">the scorecard file is not in a format this page reads.</div>'


def _median(side):
    return seconds(side.get("median_s")) + f' <span class="muted">n={esc(side.get("n"))}</span>' if side.get("n") else "-"


def _endings(failures, of=True):
    names = (("step_failed", "step failed"), ("runner_exited", "runner exited"), ("vm_lost", "VM lost"), ("cancelled", "cancelled"), ("other", "other"))
    parts = [f"{failures.get(key)} {label}" for key, label in names if failures.get(key)]
    return esc(", ".join(parts) + (f" of {failures.get('finished')}" if of else "")) if parts else "-"


def _scorecard_body(card, now):
    coverage, criteria = card["coverage"], card["criteria"]
    age = now - card["generated_at"]
    notes, level = [f"last {esc(card['window']['hours'])} h, written {clock(card['generated_at'])}, {seconds(max(age, 0))} ago"], "ok"
    notes.append(f"{esc(coverage['runs_read'])} runs read, {esc(coverage['api_calls'])} of {esc(coverage['api_budget'])} requests")
    if age > SCORECARD_STALE_S:
        level = "warn"
        notes.append("not updated for a while: is the timer running?")
    if coverage["runs_pending"]:
        level = "warn"
        notes.append(f"{esc(coverage['runs_pending'])} runs not read yet ({esc(coverage['stopped'] or 'error')}); the next run continues")
    if coverage.get("profile_runs_pending"):
        level = "warn"
        notes.append(f"{esc(coverage['profile_runs_pending'])} server runs' per-file profiles not read yet ({esc(coverage.get('profile_stopped') or 'error')}); the next run continues")
    if coverage.get("profile_error"):
        level = "warn"
        notes.append(f"per-file profiles could not be read: {esc(coverage['profile_error'])}")
    if coverage.get("profile_errors"):
        level = "warn"
        notes.append("profile artifacts not in the format: " + esc(", ".join(f"{count} {reason}" for reason, count in coverage["profile_errors"].items())))
    if not coverage["listing_complete"]:
        level = "warn"
        notes.append("the run listing is incomplete")
    if coverage.get("listing_heavy"):
        level = "warn"
        notes.append(f"listing the runs took {esc(coverage.get('listing_calls'))} of the {esc(coverage['api_budget'])} requests: raise the budget or shorten the window")
    banner = f'<div class="banner {level}">{" · ".join(notes)}</div>'
    banner += (
        f'<p class="muted">Parity: server median at most {esc(criteria["parity_ratio"])}x Blacksmith\'s over at least '
        f'{esc(criteria["min_samples"])} runs each, same vCPU size, successful runs only. Shards of a job are pooled.</p>'
    )
    rows = []
    for r in card["jobs"]:
        verdict = VERDICTS.get(r["verdict"], VERDICTS["no_comparison"])[0]
        if r.get("reason"):
            verdict += f' <span class="muted">({esc(r["reason"])})</span>'
        rows.append([
            f'<span class="muted">{esc(r["workflow"])}</span> {esc(r["job"])}',
            esc(r["vcpus"] or "-"),
            _median(r["server"]),
            _median(r["blacksmith"]),
            "-" if r["ratio"] is None else f'{r["ratio"]:.2f}x',
            verdict,
            "-" if r["disk_written"]["median_bytes"] is None else f'{r["disk_written"]["median_bytes"] / 1e9:.2f} GB',
            _endings(r["failures"]),
        ])
    head = ["job", "vCPU", "server median", "Blacksmith median", "ratio", "verdict", "server disk written", "server other endings"]
    out = [banner, table(head, rows, left=1)]
    totals = card["failures"]
    out.append(f'<p class="muted">Server jobs finished: {esc(totals["finished"])}, succeeded {esc(totals["success"])}; the rest: {_endings(totals, of=False)}.'
               + (" Failed steps: " + ", ".join(f"<code>{esc(k)}</code> {esc(v)}" for k, v in totals["steps"].items()) if totals.get("steps") else "")
               + "</p>")
    for r in card["jobs"]:
        steps = [s for s in r["steps"] if max((s["server"] or {}).get("median_s") or 0, (s["blacksmith"] or {}).get("median_s") or 0) >= SCORECARD_STEP_MIN_S]
        steps.sort(key=lambda s: -max((s["server"] or {}).get("median_s") or 0, (s["blacksmith"] or {}).get("median_s") or 0))
        if not steps:
            continue
        cells = [[esc(s["name"]), _median(s["server"] or {}), _median(s["blacksmith"] or {}), "-" if s["ratio"] is None else f'{s["ratio"]:.2f}x'] for s in steps[:SCORECARD_STEPS_SHOWN]]
        out.append(f'<details><summary>{esc(r["workflow"])} {esc(r["job"])}: steps</summary>'
                   + table(["step", "server median", "Blacksmith median", "ratio"], cells) + "</details>")
    groups = [
        [esc(g["workflow"]), esc(g["event"] or "-"), esc(g["backend"]), esc(g["n"]), seconds(g["p50_s"]), seconds(g["p90_s"]),
         "-" if g.get("ratio") is None else f'{g["ratio"]:.2f}x ' + VERDICTS.get(g["verdict"], VERDICTS["no_comparison"])[0]]
        for g in card["runs"]["groups"]
    ]
    out.append("<h2>Runs: queued to ci-gate</h2>")
    out.append(table(["workflow", "event", "backend", "runs", "p50", "p90", "server p50 vs Blacksmith's"], groups, left=3) if groups
               else '<p class="muted">No finished runs yet.</p>')
    recent = [
        [clock(r["done"]), esc(r["workflow"]), esc(r["event"] or "-"), esc(r["backend"]), esc(", ".join(r["classes"]) or "-"), esc(r["conclusion"]),
         esc(r["attempt"]), seconds(r["seconds"])]
        for r in card["runs"]["recent"][:SCORECARD_RUNS_SHOWN]
    ]
    if recent:
        out.append(table(["done", "workflow", "event", "backend", "server classes", "result", "attempt", "queued to done"], recent, left=4))
    out.append(_top_jobs_html(card.get("top_jobs")))
    out.append(_top_files_html(card.get("top_test_files")))
    return "".join(out)


TOP_JOB_LISTS = (
    ("by_guest_anon_p90", "guest anon memory", "No job has reported guest memory yet: fcd records it once the new build is deployed."),
    ("by_cpu_seconds_p90", "CPU seconds", "No job has a CPU time yet."),
    ("by_wall_s_p90", "wall time", "No job has a run time yet."),
)


def _gib(value):
    return "-" if value is None else f"{value / 2**30:.2f} GiB"


def _p90(entry, key, fmt):
    return fmt(entry[key]["p90"]) if entry.get(key) else "-"


def _top_jobs_html(top):
    """Every server job the scheduler recorded, ranked three ways (a job with no per-file report, lint for one,
    belongs here and not in the files table)."""
    if not top:
        return ""
    head = ["job", "class", "n", "anon p90", "cache p90", "available min", "RSS p90", "CPU s p90", "wall p90", "disk p90"]
    out = []
    for key, title, empty in TOP_JOB_LISTS:
        rows = []
        for e in top[key][:SCORECARD_TOP_JOBS_SHOWN]:
            available = e.get("guest_available_min_bytes")
            rows.append([
                f'<span class="muted">{esc(e["workflow"])}</span> {esc(e["job"])}', esc(e.get("class") or "-"), esc(e["n"]),
                esc(_p90(e, "guest_anon_peak_bytes", _gib)), esc(_p90(e, "guest_cache_peak_bytes", _gib)), esc(_gib(available["min"]) if available else "-"),
                esc(_p90(e, "peak_rss_bytes", _gib)), esc(_p90(e, "cpu_seconds", lambda v: f"{v:.0f}")), seconds(e["wall_s"]["p90"]) if e.get("wall_s") else "-",
                "-" if not e.get("disk_written_bytes") else f'{e["disk_written_bytes"]["p90"] / 1e9:.2f} GB',
            ])
        out.append(f'<h2>Top jobs by p90 {esc(title)}</h2><p class="muted">last {esc(top["hours"])} h, {esc(top["jobs"])} jobs, all conclusions, one row per vCPU class</p>'
                   + (table(head, rows, left=2) if rows else f'<p class="muted">{esc(empty)}</p>'))
    return "".join(out)


def _top_files_html(top):
    if not top:
        return ""
    rows = []
    for f in top["files"][:SCORECARD_TOP_FILES_SHOWN]:
        also = ", ".join(f'{a["suite"]} {a["job"] or "-"}' for a in f["also"]) or "-"
        rows.append([
            esc(f["file"]), esc(f["suite"]), f'<span class="muted">{esc(f["workflow"])}</span> {esc(f["job"])}' if f["job"] else "-",
            seconds(f["total_ms"] / 1000), esc(f["runs"]), "-" if f["tests"] is None else esc(f["tests"]), esc(_gib(f["heap_peak_bytes"])), esc(also),
        ])
    head = ["file", "suite", "job", "summed", "runs", "tests", "max heap", "also ran in"]
    return (f'<h2>Top test files by summed duration</h2><p class="muted">last {esc(top["hours"])} h, from the per-file reports server runs upload</p>'
            + (table(head, rows, left=3) if rows else '<p class="muted">No per-file reports read yet.</p>'))


def timelines_section(timelines, public):
    rows = []
    for row in reversed(timelines):
        spans = row.get("span_s") or {}
        t = row.get("t") or {}
        job = [] if public else [f'{esc(row.get("workflow"))} / {esc(row.get("job_name"))}']
        rows.append(
            [clock(t.get("done")), esc(row.get("class")), *job]
            + [
                esc(row.get("origin")),
                esc(row.get("conclusion")),
                seconds(spans.get("queued_to_vm_ready")),
                seconds(spans.get("vm_ready_to_runner_online")),
                seconds(spans.get("runner_online_to_first_step")),
                seconds(spans.get("queued_to_first_step")),
                seconds(spans.get("first_step_to_done")),
            ]
        )
    head = ["done", "class"] + ([] if public else ["job"])
    head += ["origin", "result", "vm ready", "runner online", "first step",
             "queued → first step", "ran"]  # fmt: skip
    return f"<h2>Last {len(rows)} timelines</h2>" + table(head, rows, left=2 if public else 3)


def render(status, timelines, guard, public=False, now=None, scorecard=None, refresh=None, scorecard_configured=False):
    """The /status page. The scorecard section is on the private page only, and only when a scorecard is configured
    (`scorecard_configured`, config.json `scorecard.path`) or one was passed in."""
    now = status.get("now") if now is None else now
    now = time.time() if now is None else now
    body = [
        "<h1>CI server</h1>",
        f'<p class="muted">{clock(now)} · scheduler up {seconds(status.get("uptime_s"))}'
        f" · refreshes every {REFRESH_S}s</p>",
        registry_notice(status, public),
        size_fallback_notice(status),
        guard_section(guard, now, public, status),
        hostcache_section(status.get("hostcache")),
        router_section(status, now),
        queue_section(status),
        vms_section(status),
        remote_section(status, public),
        latency_section(status),
        host_section(status),
        scratch_section(status, public),
        refresh_section(refresh, now, public),
        *([] if public or (scorecard is None and not scorecard_configured) else [scorecard_section(scorecard, now)]),
        timelines_section(timelines or [], public),
    ]
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta http-equiv="refresh" content="{REFRESH_S}">'
        f"<title>CI server status</title><style>{CSS}</style></head>"
        f"<body><main>{''.join(body)}</main></body></html>"
    )
