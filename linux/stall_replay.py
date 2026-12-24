#!/usr/bin/env python3
"""Replay the route guard's stall rule (route_guard.StallWatch, the guard's own code) and check it against live. Stdlib only.

  stall_replay.py pool HISTORY                    a numbers-only pool history: when the routes switch and return
  stall_replay.py jobs TIMELINES [--flips F] [--config C]   the same per class, from the scheduler's
                                                  sched/timelines.jsonl
  stall_replay.py compare REPORT TIMELINES [--flips F] [--config C]   the guard's stall-report.jsonl against that
                                                  job history
  stall_replay.py drill                           the real guard process against a simulated server and GitHub

`pool` reads {"t0", "tick", "end", "holds": [[start, end]], "rows"} (JSON, or gzip in base85), or the test fixture's
{"tick", "windows": [the same, named]}. Seconds count from t0; rows are flat triples of ticks since the previous row,
the oldest regular job's wait, and the seconds since a regular job last started. A tick with no row had no job waiting.

What a replay cannot know: the host's pressure and the guard's other health reasons were never saved, so it takes both
as good, and a return it prints is the earliest possible one. The guard is replayed as it sees the server: not the exact
time of the last start, only whether one happened in the last 300 s.

`jobs` and `compare` read finished jobs only, and take a job's first step as its start. A job of another repository, or
one cancelled before it started, is not in the primary repository's history. `--flips` (guard/flips.jsonl) supplies the
maintenance holds; without it none is known.

`--config` is the server's config.json, whose `route_guard` settings and pressure levels the replay then uses, with the
GUARD_* overrides in the guard/guard.env beside it. `jobs` without it uses the defaults. `compare` finds it by itself
when the report is in its place (<root>/guard/), stops when there is none, and takes the classes from the report. If the
report's classes changed, it compares the lines since then. A config that is missing or cannot be used is one line and
exit status 2. The `settings:` line names the files used.

`compare` prints one line per disagreement and exits 1 when there is any. It checks each report line twice: its verdict
against the rule on that line's own numbers, and its numbers and verdict against the job history, give or take
`--tolerance` seconds. It also lists each switch only one side has. It ends at the last job the history finished.

`drill` changes no real server: it needs no config, takes about a minute, and runs `route_guard.py run` with its clock
sped up."""

import argparse
import base64
import bisect
import collections
import contextlib
import dataclasses
from datetime import datetime
import gzip
import heapq
import http.server
import json
import os
from pathlib import Path
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

import route_guard

HERE = Path(__file__).resolve().parent
TICK_S = 15.0
POOL = "pool"  # the one class of a pool history
QUIET = {f"{resource}_{kind}": 0.0 for resource, kind in route_guard.PRESSURE_RECOVER}
UP_S = 1e6  # a scheduler that has long been up
CYCLE = ("switch", "return")


def config(classes, root="/nonexistent", **overrides):
    """The guard's defaults for `classes`."""
    return route_guard.Config(repo="o/r", app={}, root=Path(root), status_url="", stall_mode="report",
                              stall_classes=tuple(classes), **overrides)


def server_config(path):
    """(settings, whether there is a guard.env) of the guard whose config.json this is, guard/guard.env beside it
    included."""
    root = Path(path).parent
    env = route_guard.guard_env(root)
    cfg = route_guard.load_config(path, env=env or {}, root=root)
    return dataclasses.replace(cfg, stall_mode="report"), env is not None


def same_classes(records):
    """(classes, the records since the guard last changed to them) of a stall-report.jsonl."""
    classes, start = (), 0
    for index, record in enumerate(records):
        listed = tuple(record.get("waits") or ())
        if listed and set(listed) != set(classes):
            classes, start = listed, index if classes else 0
    return classes, records[start:]


def local(at):
    return datetime.fromtimestamp(at).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


# ----------------------------------------------------------------------- holds


@dataclasses.dataclass(frozen=True)
class Hold:
    start: float
    end: float
    released: bool = True  # an expired hold gets no grace


def held(holds, at, grace_s):
    for hold in holds:
        if hold.start <= at <= hold.end:
            return "maintenance_hold"
        if hold.released and hold.end < at <= hold.end + grace_s:
            return "hold_grace"
    return None


def read_holds(path):
    """The maintenance holds of a guard/flips.jsonl."""
    holds, start = [], None
    for row in read_jsonl(path):
        event = row.get("direction")
        if event == "maintenance_hold":
            start = row["t"] if start is None else start  # a guard restarted under a hold logs it again
        elif event in ("maintenance_hold_released", "maintenance_hold_expired") and start is not None:
            holds.append(Hold(start, row["t"], event.endswith("released")))
            start = None
    return holds + ([Hold(start, float("inf"))] if start is not None else [])


def read_jsonl(path):
    """The objects of a JSON Lines file, gzip or not; a torn line is skipped."""
    raw = Path(path).read_bytes()
    rows = []
    for line in (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw).splitlines():
        with contextlib.suppress(ValueError):
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
    return rows


# ---------------------------------------------------------------------- replay


def replay(cfg, views, holds=(), pressure=lambda at: QUIET):
    """The records of the guard's own watch over `views`, an iterable of (time, Starts)."""
    watch, records = route_guard.StallWatch(cfg.stall_mode), []
    grace = cfg.queued_unserved_s + cfg.capacity_restore_s
    for at, view in views:
        records += watch.step(cfg, at, view, held=held(holds, at, grace), pressure=pressure(at))
    return records


def cycles(records):
    """[(switched, returned or None, reason)]"""
    found = []
    for record in records:
        if record["event"].endswith("switch"):
            found.append((record["t"], None, record["reason"]))
        elif record["event"].endswith("return") and found:
            found[-1] = (found[-1][0], record["t"], found[-1][2])
    return found


class PoolHistory:
    """Per tick: (time, oldest wait or None, seconds since the last start or None when a later start hides it)."""

    def __init__(self, raw, tick):
        self.name, self.t0 = raw.get("name", "history"), raw["t0"]
        self.holds = [Hold(self.t0 + a, self.t0 + b) for a, b in raw["holds"]]
        rows, at = {}, 0
        for ticks, wait, idle in zip(*[iter(raw["rows"])] * 3):
            at += ticks
            rows[at] = (wait, idle)
        self.ticks, started = [], None
        for index in range(int(raw["end"] // tick) - 1, -1, -1):  # backwards: a row dates the last start before it
            offset = index * tick
            wait, idle = rows.get(index, (None, None))
            if idle is not None:
                started = offset - idle
            elif started is not None and started <= offset:
                idle = offset - started
            self.ticks.append((self.t0 + offset, wait, idle))
        self.ticks.reverse()

    def views(self):
        for at, wait, idle in self.ticks:
            recent = idle is None or idle <= route_guard.STALL_WINDOW_S
            yield at, route_guard.Starts(UP_S, {POOL: wait}, {POOL: int(recent)})

    def never_recovers(self, cut, seconds, tick, drained):
        """This history up to `cut`, and then a server that starts nothing for `seconds`: the queue kept, or emptied."""
        self.ticks = [row for row in self.ticks if row[0] < cut]
        last, wait, idle = self.ticks[-1]
        self.ticks += [(last + tick * n, None if drained else wait + tick * n, idle + tick * n)
                       for n in range(1, int(seconds // tick) + 1)]
        return self


def pool_histories(path):
    """The PoolHistory of each window in a file."""
    raw = Path(path).read_bytes()
    document = json.loads(raw if raw.lstrip()[:1] == b"{" else gzip.decompress(base64.b85decode(raw.strip())))
    return [PoolHistory(window, document["tick"]) for window in document.get("windows", [document])]


# ----------------------------------------------------------------- job history


class JobHistory:
    """The finished jobs of the regular classes: the waits of the primary repository's, the starts of every one's."""

    def __init__(self, rows, classes):
        self.classes, self.waiting = tuple(classes), {kind: [] for kind in classes}
        self.starts = {kind: [] for kind in classes}
        self.first, self.last = float("inf"), float("-inf")
        seen = set()
        for row in rows:
            marks, kind = row.get("t") or {}, row.get("class")
            queued, started, done = marks.get("queued"), marks.get("first_step"), marks.get("done")
            if kind not in self.waiting or row.get("job_id") in seen:
                continue
            if row.get("job_id") is not None:
                seen.add(row["job_id"])  # a restart can write a job twice
            if done is not None:
                self.last = max(self.last, done)
            until = started if started is not None else done
            # Only another repository's row names its repository; its waits are not about these routes.
            if queued is not None and until is not None and not row.get("repository"):
                self.first = min(self.first, queued)
                # The time GitHub held the job back beside an idle runner is not a wait for the server.
                self.waiting[kind].append((queued + (marks.get("held_s") or 0.0), until))
            if started is not None:
                self.starts[kind].append(started)
        for times in (*self.waiting.values(), *self.starts.values()):
            times.sort()

    def view(self, at):
        """The Starts at `at`, by looking at every job: `views` is the fast way through a whole history."""
        waits = {kind: max((at - since for since, until in jobs if since <= at < until), default=None)
                 for kind, jobs in self.waiting.items()}
        return route_guard.Starts(UP_S, waits, {kind: self.bound(kind, at) for kind in self.classes})

    def bound(self, kind, at, since=None):
        times = self.starts[kind]
        return bisect.bisect_right(times, at) - bisect.bisect_left(
            times, at - route_guard.STALL_WINDOW_S if since is None else since)

    def idle_s(self, at):
        """Seconds since a regular job last started, exactly; None before the first."""
        last = [times[index - 1] for times in self.starts.values() if (index := bisect.bisect_right(times, at))]
        return at - max(last) if last else None

    def views(self, start=None, end=None, tick=TICK_S):
        start, end = self.first if start is None else start, self.last if end is None else end
        queues = {kind: (collections.deque(jobs), []) for kind, jobs in self.waiting.items()}
        at = start
        while at <= end:
            waits = {}
            for kind, (coming, heap) in queues.items():
                while coming and coming[0][0] <= at:
                    heapq.heappush(heap, coming.popleft())
                while heap and heap[0][1] <= at:
                    heapq.heappop(heap)
                waits[kind] = at - heap[0][0] if heap else None
            yield at, route_guard.Starts(UP_S, waits, {kind: self.bound(kind, at) for kind in self.classes})
            at += tick


# --------------------------------------------------------------------- compare


def rule_verdict(cfg, waits, idle):
    return "stalled" if route_guard.starts_stalled(waits, idle, cfg.stall_wait_s, cfg.stall_no_start_s) else "ok"


def disagreements(cfg, records, history, holds=(), tolerance=30.0):
    """(problems, checked): each {"t", "what", "live", "replay"}, and how many report lines were compared."""
    problems, checked = [], 0

    def differ(at, what, live, replayed):
        problems.append({"t": at, "what": what, "live": live, "replay": replayed})

    records = [record for record in records if record.get("t", float("inf")) <= history.last - tolerance]
    for record in records:
        at, live = record["t"], record.get("waits")
        if live is None or record["event"] == "dropped":
            continue  # nothing was read on that tick
        checked += 1
        if record["why"] is None:
            expected = rule_verdict(cfg, live, record["no_start_s"])
            if expected != record["verdict"]:
                differ(at, "verdict on its own numbers", record["verdict"], expected)
        around = [history.view(at + shift) for shift in (-tolerance, 0.0, tolerance)]
        for kind, wait in live.items():
            waits = [view.waits.get(kind) or 0.0 for view in around]
            if not min(waits) - tolerance <= (wait or 0.0) <= max(waits) + tolerance:
                differ(at, f"oldest wait, {kind}", wait, around[1].waits.get(kind))
        window = route_guard.STALL_WINDOW_S
        most = sum(history.bound(kind, at + tolerance, at - window - tolerance) for kind in live)
        least = sum(history.bound(kind, at - tolerance, at - window + tolerance) for kind in live)
        if not least <= record["bound_300"] <= most:
            differ(at, "jobs started in 300 s", record["bound_300"], around[1].total)
        idle = [history.idle_s(at + shift) for shift in (-tolerance, 0.0, tolerance)]
        # Live only knows a lower bound, so a longer idle time in the history is no disagreement.
        if record["no_start_s"] is not None and idle[1] is not None and record["no_start_s"] > max(
                seconds for seconds in idle if seconds is not None) + tolerance:
            differ(at, "seconds without a start", record["no_start_s"], round(idle[1], 1))
        if record["why"] is None:
            verdicts = [rule_verdict(cfg, view.waits, seconds) for view, seconds in zip(around, idle)]
            if record["verdict"] not in verdicts:
                differ(at, "verdict", record["verdict"], verdicts[1])
    if records:
        start, end = records[0]["t"], records[-1]["t"]
        ours = [at for at, *_ in cycles(replay(cfg, history.views(start, end), holds))]
        live = [record["t"] for record in records if record["event"].endswith("switch")]
        near = 2 * (tolerance + TICK_S)
        for at in live:
            if not any(abs(at - other) <= near for other in ours):
                differ(at, "switch", "yes", "no")
        for at in ours:
            if not any(abs(at - other) <= near for other in live):
                differ(at, "switch", "no", "yes")
    return sorted(problems, key=lambda problem: problem["t"]), checked


# ----------------------------------------------------------------------- drill

DRILL_ROUTES = {"RUNNER_LINUX_SMALL": "small", "RUNNER_LINUX_MEDIUM": "medium", "RUNNER_LINUX_FAST": "fast"}
# The guard's real entry point, with two things swapped before it loads: time (its clock and the wait between ticks)
# runs `speed` times faster, and GitHub's API is the fake one. Every setting keeps its default.
DRILL_GUARD = """
import sys, threading, time
real, start, speed = time.time, float(sys.argv[1]), float(sys.argv[2])
time.time = lambda: start + (real() - start) * speed
wait = threading.Event.wait
threading.Event.wait = lambda event, timeout=None: wait(event, timeout and timeout / speed)
import github_app
github_app.API = sys.argv[3]
import route_guard
sys.exit(route_guard.main(["run", "--root", sys.argv[4]]))
"""


class DrillServer:
    """A scheduler, an fcd and a GitHub variables API that only this machine can reach."""

    def __init__(self, clock):
        self.clock, self.variables, self.writes, self.stuck_at = clock, {}, [], None

    def status(self):
        """/status.json. Stuck, it is up and refuses every VM for want of room; `fast` jobs still start."""
        now = self.clock()
        waited = None if self.stuck_at is None else now - self.stuck_at
        last = now if waited is None else self.stuck_at

        def bound(kind, horizon):
            return 5 if kind == "fast" or now - last <= horizon else 0

        return {
            "now": now, "uptime_s": UP_S, "reconcile": {"last_at": now - 10, "interval_s": 300.0},
            "queue": {kind: {"unserved": int(kind != "fast" and waited is not None),
                             "oldest_unserved_s": None if kind == "fast" else waited} for kind in DRILL_ROUTES.values()},
            "latency_windows": {"600": {"count": 0, "p50": None, "p95": None, "max": None}},
            "runner_health_windows": {str(horizon): {kind: {"runner_never_online": 0, "job_bound": bound(kind, horizon)}
                                                     for kind in DRILL_ROUTES.values()} for horizon in (300, 600)},
            "admission": {
                "last_refusal": None if waited is None else ["io_pressure", now - 1],
                "last_capacity_refusal": None if waited is None else ["io_pressure", now - 1],
                "blocked_until": dict.fromkeys(DRILL_ROUTES.values(), 0.0),
                "no_create_until": dict.fromkeys(DRILL_ROUTES.values(), 0.0),
            },
        }

    def handler(self):
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, code, body=None):
                raw = b"" if body is None else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def answer(self):
                path, _, _query = self.path.partition("?")
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
                name = path.partition("/actions/variables/")[2] or (body or {}).get("name")
                if path == "/status.json":
                    return self.reply(200, server.status())
                if self.command == "GET" and name is None:
                    listed = [{"name": key, "value": value} for key, value in sorted(server.variables.items())]
                    return self.reply(200, {"total_count": len(listed), "variables": listed})
                if self.command != "POST" and name not in server.variables:
                    return self.reply(404, {"message": "Not Found"})
                if self.command == "GET":
                    return self.reply(200, {"name": name, "value": server.variables[name]})
                server.writes.append((server.clock(), self.command, name))
                if self.command == "DELETE":
                    del server.variables[name]
                    return self.reply(204)
                server.variables[name] = body["value"]
                return self.reply(201 if self.command == "POST" else 204)

            do_GET = do_POST = do_PATCH = do_DELETE = answer

        return Handler


class Fcd(socketserver.StreamRequestHandler):
    def handle(self):
        self.rfile.readline()
        self.wfile.write(b'{"ok": true, "status": "ok"}\n')


def drill(speed, say=print):
    """Stall, recovery, a second stall and `stall_mode: "off"` in the middle of it, through the real guard process.
    True when every step went as documented."""
    began = time.time()

    def clock():
        return began + (time.time() - began) * speed

    server, ok = DrillServer(clock), True
    with tempfile.TemporaryDirectory(prefix="sd-") as tmp, contextlib.ExitStack() as stack:
        root = Path(tmp)
        web = stack.enter_context(http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.handler()))
        fcd = stack.enter_context(socketserver.ThreadingUnixStreamServer(str(root / "fcd"), Fcd))
        for listener in (web, fcd):
            threading.Thread(target=listener.serve_forever, daemon=True).start()
            stack.callback(listener.shutdown)
        api = f"http://127.0.0.1:{web.server_address[1]}"
        (root / "token").write_text("drill")
        (root / "pressure").mkdir()
        for resource in ("memory", "cpu", "io"):
            (root / "pressure" / resource).write_text("some avg10=1.00 avg60=1.00 avg300=1.00 total=1\n"
                                                      "full avg10=1.00 avg60=1.00 avg300=1.00 total=1\n")

        def write_config(mode):
            document = {"repositories": ["o/r"], "github_app": {}, "route_guard": {
                "enabled": True, "classes": ["small", "medium", "fast"], "known_classes": ["small", "medium", "fast"],
                "route_variables": DRILL_ROUTES,
                "status_url": f"{api}/status.json", "socket": str(root / "fcd"), "token_path": str(root / "token"),
                "root_path": tmp, "root_free_warn_gb": 0, "root_free_critical_gb": 0,
                "pressure_path": str(root / "pressure"), "stall_mode": mode}}
            (root / "config.tmp").write_text(json.dumps(document))
            os.replace(root / "config.tmp", root / "config.json")

        def state():
            try:
                return json.loads((root / "guard" / "state.json").read_text())
            except (OSError, ValueError):
                return {}

        def until(what, done, least, most):
            """Wait for `done()`; it must take between `least` and `most` seconds of the guard's time."""
            nonlocal ok
            start = clock()
            while not done() and clock() - start < most and guard.poll() is None:
                time.sleep(0.02)
            took = clock() - start
            fine = done() and least <= took
            ok = ok and fine
            say(f"{'ok  ' if fine else 'FAIL'} {what}: after {took / 60:.1f} min; routes set: "
                f"{', '.join(sorted(server.variables)) or 'none'}; reasons: {', '.join(state().get('reasons') or []) or 'none'}")

        def all_on():
            return set(server.variables) == set(DRILL_ROUTES) and state().get("desired") == "on"

        def all_off():
            return not server.variables and state().get("desired") == "off"

        write_config("act")
        log = stack.enter_context(open(root / "guard.log", "w"))
        guard = subprocess.Popen(
            [sys.executable, "-B", "-c", DRILL_GUARD, str(began), str(speed), api, tmp], stderr=log,
            env={**os.environ, "PYTHONPATH": str(HERE)})
        stack.callback(guard.wait)
        stack.callback(guard.terminate)
        say(f"route_guard.py run, pid {guard.pid}, clock x{speed:g}, stall_mode act")
        until("healthy server, routes come on", all_on, 570, 900)
        server.stuck_at = clock()
        until("server stops starting small and medium jobs, every route goes off", all_off, 400, 600)
        server.stuck_at = None
        until("server starts jobs again, routes return", all_on, 570, 900)
        server.stuck_at = clock()
        until("it stops again, every route goes off", all_off, 400, 600)
        write_config("off")
        say("stall_mode set to off; the server is still stuck")
        until("the ordinary health rule brings the routes back", all_on, 570, 900)
        guard.send_signal(signal.SIGTERM)
        code = guard.wait(timeout=30)
        ok = ok and code == 0
        say(f"guard stopped with exit status {code}; {len(server.writes)} variable writes")
        for line in read_jsonl(root / "guard" / "stall-report.jsonl"):
            if line["event"] != "inputs":
                say(f"  stall-report: {line['event']} {line['reason']}"
                    + (f" (healthy window {line['window_s']:.0f} s)" if "window_s" in line else ""))
        for line in read_jsonl(root / "guard" / "flips.jsonl"):
            say(f"  flip: {line['direction']} ok={line['ok']} {', '.join(line['reasons']) or '-'}")
    say("drill passed" if ok else "drill FAILED")
    return ok


# ------------------------------------------------------------------------- CLI


def print_cycles(name, records):
    for switched, returned, reason in cycles(records):
        print(f"{name}: switch {local(switched)}, return {local(returned) if returned else 'never'}  {reason}")
    if not cycles(records):
        print(f"{name}: no switch")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    pool = commands.add_parser("pool")
    pool.add_argument("history")
    jobs, compare = commands.add_parser("jobs"), commands.add_parser("compare")
    compare.add_argument("report", help="guard/stall-report.jsonl")
    compare.add_argument("--tolerance", type=float, default=30.0)
    for command in (jobs, compare):
        command.add_argument("timelines", help="sched/timelines.jsonl, gzip or not")
        command.add_argument("--flips", help="guard/flips.jsonl, for the maintenance holds")
        command.add_argument("--config", help="the server's config.json")
    jobs.add_argument("--classes", help="comma-separated; the settings' stall_classes without it")
    commands.add_parser("drill").add_argument("--speed", type=float, default=60.0)
    args = parser.parse_args(argv)
    if args.command == "drill":
        return 0 if drill(args.speed) else 1
    if args.command == "pool":
        for history in pool_histories(args.history):
            print_cycles(history.name, replay(config([POOL]), history.views(), history.holds))
        return 0
    path, report = args.config, []
    if args.command == "compare":
        beside = Path(args.report).resolve().parent.parent / "config.json"
        path = path or (beside if beside.is_file() else None)
        if path is None:
            print(f"no {beside}: name the server's config.json with --config")
            return 2
    cfg, source = config(route_guard.STALL_CLASSES), "the defaults"
    if path:
        try:
            cfg, overridden = server_config(path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            why = f"no {error.args[0]!r} in it" if isinstance(error, KeyError) else " ".join(str(error).split())
            print(f"cannot use {path}: {why}")
            return 2
        beside = Path(path).parent / "guard" / "guard.env"
        source = f"{path} and {beside}" if overridden else f"{path} ({beside} not found)"
    if args.command == "compare":
        lines = read_jsonl(args.report)
        classes, report = same_classes(lines)
        if not classes:
            print("no numbers in the report")
            return 2
        cfg = dataclasses.replace(cfg, stall_classes=classes)
        if len(report) < len(lines):
            print(f"the classes changed: {len(lines) - len(report)} earlier report lines are left out")
    elif args.classes:
        cfg = dataclasses.replace(cfg, stall_classes=tuple(args.classes.split(",")))
    print(f"settings: {source}; classes {', '.join(cfg.stall_classes)}")
    history = JobHistory(read_jsonl(args.timelines), cfg.stall_classes)
    holds = read_holds(args.flips) if args.flips else []
    if history.first > history.last:
        print("no finished job of these classes in the history")
        return 2
    if args.command == "jobs":
        records = replay(cfg, history.views(), holds)
        print(f"{sum(map(len, history.starts.values()))} starts, {local(history.first)} to {local(history.last)}, "
              f"{len(holds)} holds")
        print_cycles("pool", records)
        stuck = [record for record in records if record["event"] == "class_stuck_end"]
        for record in stuck:
            print(f"one class: {record['class']} from {local(record['start'])} to {local(record['end'])} "
                  f"({record['why_ended']})")
        print(f"one class stuck while others start: {len(stuck)} ended, "
              f"{sum(record['event'] == 'class_stuck' for record in records) - len(stuck)} open at the end")
        return 0
    problems, checked = disagreements(cfg, report, history, holds, args.tolerance)
    for problem in problems:
        print(f"{local(problem['t'])}  {problem['what']}: live {problem['live']}, replay {problem['replay']}")
    print(f"{checked} report lines compared, {len(problems)} disagreements")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
