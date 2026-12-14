#!/usr/bin/env python3
"""Scheduler recovery: start ci-server-scheduler.service again after its start limit gave up on it. Stdlib only.

The scheduler's unit restarts it 2 s after any exit, up to StartLimitBurst (10) starts in StartLimitIntervalSec
(300 s). A crash loop past that leaves the unit `failed` (start-limit-hit), and nothing starts it again: once a full
root kept the scheduler from writing its state, and it stayed down after the disk had room again.

ci-server-scheduler-recover.timer runs `scheduler_recover.py once` every minute. It acts only when the scheduler's
unit is `failed`, enabled, has been failed for at least `--cooldown-s` (300 s, one start-limit interval), and
`<root>/sched/no-auto-recover` does not exist. Then it runs `systemctl --user reset-failed` and
`systemctl --user start --no-block` on the unit. A unit a person stopped is `inactive`, not `failed`, and is left
alone; to keep a failed scheduler down, disable it or create the no-auto-recover file.

A crash loop is never hidden: every attempt is a `scheduler_recover` line in journald (with the unit's Result, its
NRestarts and how many attempts the last hour has seen) and a line in `<root>/sched/recoveries.jsonl`. A scheduler
that keeps failing is tried again once per cool-down, and each try is logged.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

UNIT = "ci-server-scheduler.service"
DEFAULT_ROOT = os.path.expanduser("~/ci-server")
COOLDOWN_S = 300.0  # the unit's StartLimitIntervalSec: the window that tripped has passed before a new start
WINDOW_S = 3600.0  # attempts counted in the log line: how fast it is looping
OPT_OUT = "no-auto-recover"  # <root>/sched/<this>: never start the scheduler again by itself
LEDGER = "recoveries.jsonl"
LEDGER_TAIL_BYTES = 64 << 10
PROPERTIES = ("ActiveState", "Result", "NRestarts", "UnitFileState", "StateChangeTimestamp")


def log(event, **fields):
    print(json.dumps({"event": event, **fields}, default=str), file=sys.stderr, flush=True)


def systemctl(*args):
    """(exit status, stdout) of `systemctl --user <args>`."""
    done = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)
    return done.returncode, done.stdout


def show(run, unit):
    """{property: value} of the unit, timestamps as epoch seconds (None when systemd has none)."""
    _, out = run("show", unit, "--timestamp=unix", "-p", ",".join(PROPERTIES))
    found = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    stamp = found.get("StateChangeTimestamp", "")
    found["StateChangeTimestamp"] = float(stamp[1:]) if stamp.startswith("@") and stamp[1:].replace(".", "", 1).isdigit() else None
    return found


def recent_attempts(path, now, window_s=WINDOW_S):
    """Attempts recorded in the ledger within `window_s` before `now`."""
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - LEDGER_TAIL_BYTES))
            lines = handle.read().splitlines()
    except OSError:
        return 0
    count = 0
    for line in lines:
        try:
            at = json.loads(line)["t"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(at, (int, float)) and 0 <= now - at <= window_s:
            count += 1
    return count


def once(root, unit=UNIT, cooldown_s=COOLDOWN_S, run=systemctl, clock=time.time):
    """One look; returns what it did: "running", "disabled", "opted_out", "cooling", "recovered" or "start_failed"."""
    sched = Path(root) / "sched"
    now = clock()
    state = show(run, unit)
    if state.get("ActiveState") != "failed":
        return "running"
    base = {"unit": unit, "result": state.get("Result"), "n_restarts": state.get("NRestarts")}
    if state.get("UnitFileState") != "enabled":
        log("scheduler_recover_skipped", why="not enabled", unit_file_state=state.get("UnitFileState"), **base)
        return "disabled"
    if (sched / OPT_OUT).exists():
        log("scheduler_recover_skipped", why=f"{sched / OPT_OUT} exists", **base)
        return "opted_out"
    since = state["StateChangeTimestamp"]
    failed_for = None if since is None else max(0.0, now - since)
    if failed_for is not None and failed_for < cooldown_s:
        log("scheduler_recover_waiting", failed_for_s=round(failed_for), cooldown_s=cooldown_s, **base)
        return "cooling"
    ledger = sched / LEDGER
    attempt = recent_attempts(ledger, now) + 1
    record = {"t": now, **base, "failed_for_s": None if failed_for is None else round(failed_for), "attempt_in_last_hour": attempt}
    rc_reset, _ = run("reset-failed", unit)
    rc_start, _ = run("start", "--no-block", unit)
    record.update(reset_rc=rc_reset, start_rc=rc_start)
    log("scheduler_recover", **record)
    try:
        sched.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(ledger, "a") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError as error:  # a full disk is one reason it failed: recovering matters more than the record
        log("scheduler_recover_record_failed", error=repr(error)[:200])
    return "recovered" if rc_start == 0 else "start_failed"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("once", help="start the scheduler again if its unit is failed and cooled down")
    one.add_argument("--root", default=DEFAULT_ROOT)
    one.add_argument("--unit", default=UNIT)
    one.add_argument("--cooldown-s", type=float, default=COOLDOWN_S)
    args = parser.parse_args(argv)
    outcome = once(args.root, args.unit, args.cooldown_s)
    return 1 if outcome == "start_failed" else 0


if __name__ == "__main__":
    sys.exit(main())
