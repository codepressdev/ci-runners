#!/usr/bin/env python3
"""Maintenance hold: CI waits on the server through a short planned maintenance window. Stdlib only.

An operator runs `ci-maint hold --reason imgswap --max 30m` before an image swap, an fcd or scheduler restart
or a daemon upgrade, and `ci-maint release` after it. The hold is one file, `<root>/maintenance/hold.json`:
`{"reason", "started_at", "max_s"}`. While it is valid:

- the route guard never turns the routes off for the reasons a drain causes, and puts them back on if they
  are off, so new runs queue on the server's labels instead of going to Blacksmith;
- the scheduler starts no VM on this host and keeps no warm runner; runners already up still take their jobs.

A hold lasts `max_s` (default 1800 s, at most 3600 s) from `started_at`. After that it is ignored and normal
failover applies, whatever the file says. A missing file, one that cannot be parsed, or one whose `max_s` is
over the ceiling is no hold. Both services read the file on every pass, so a restart during a hold keeps it.
The clock is `time.time()` on the host, the clock that wrote `started_at`.
"""

import argparse
import dataclasses
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys
import time


def _ci_names():
    """ci_names.py from beside this file (installed with it, and in the source tree). ci-maint runs this file with
    `python3 -I`, which puts no directory on sys.path, so it is loaded by path."""
    spec = importlib.util.spec_from_file_location("ci_names", Path(__file__).resolve().parent / "ci_names.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# CI_SERVER_ROOT, else the default names' root: never another deployment's.
DEFAULT_ROOT = Path(os.environ.get("CI_SERVER_ROOT") or _ci_names().DEFAULT.root)
DEFAULT_MAX_S = 1800
CEILING_S = 3600
# A `started_at` this far ahead of the reader's clock is a bad file, not a hold that has not begun.
FUTURE_SKEW_S = 60
REASON_MAX = 120


def path(root):
    return Path(root) / "maintenance" / "hold.json"


@dataclasses.dataclass(frozen=True)
class Hold:
    reason: str
    started_at: float
    max_s: float

    @property
    def expires_at(self):
        return self.started_at + self.max_s

    def view(self):
        return {"reason": self.reason, "started_at": self.started_at, "max_s": self.max_s,
                "expires_at": self.expires_at}


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def parse(raw):
    """A Hold from the file's text, or (None, why it is no hold)."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "unparseable"
    if not isinstance(data, dict):
        return None, "not_an_object"
    reason, started, max_s = data.get("reason"), data.get("started_at"), data.get("max_s")
    if not isinstance(reason, str) or not reason.strip():
        return None, "no_reason"
    if not number(started) or not number(max_s):
        return None, "bad_times"
    if not 0 < max_s <= CEILING_S:
        return None, f"max_s_out_of_range:{max_s}"
    return Hold(reason.strip()[:REASON_MAX], float(started), float(max_s)), None


def read(root, now):
    """(status, hold, detail): status is "active", "expired", "invalid" or "none".

    Only "active" holds anything; every other status means normal behavior."""
    try:
        raw = path(root).read_text()
    except FileNotFoundError:
        return "none", None, None
    except OSError as error:
        return "invalid", None, f"unreadable:{type(error).__name__}"
    hold, why = parse(raw)
    if hold is None:
        return "invalid", None, why
    if hold.started_at > now + FUTURE_SKEW_S:
        return "invalid", None, "started_in_future"
    if now >= hold.expires_at:
        return "expired", hold, None
    return "active", hold, None


def active(root, now):
    """The active Hold, or None."""
    status, hold, _ = read(root, now)
    return hold if status == "active" else None


# --------------------------------------------------------------------------- CLI


def duration(text):
    """Seconds from `30m`, `1h`, `90s` or `1800`."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", text or "")
    if not match:
        raise argparse.ArgumentTypeError(f"not a duration: {text!r} (use 30m, 1h, 90s or seconds)")
    return float(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[match.group(2)]


def local(t):
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(t))


def write(root, hold):
    """Write the hold atomically: a reader sees the old file or the new one, never half of one."""
    target = path(root)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = target.with_name(f".hold.json.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"reason": hold.reason, "started_at": hold.started_at, "max_s": hold.max_s}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def describe(hold, now):
    left = max(0, hold.expires_at - now)
    return f"reason={hold.reason}, expires {local(hold.expires_at)} (in {left / 60:.0f} min)"


def hold_command(args, now, out):
    if not 0 < args.max <= CEILING_S:
        print(f"refused: --max must be more than 0 and at most {CEILING_S // 60} min ({CEILING_S} s); "
              f"for longer downtime unset the RUNNER_* routes instead (docs/hosted-fallback.md)", file=sys.stderr)
        return 2
    previous = active(args.root, now)
    hold = Hold(args.reason.strip()[:REASON_MAX], now, float(args.max))
    if not hold.reason:
        print("refused: --reason must not be empty", file=sys.stderr)
        return 2
    write(args.root, hold)
    verb = "replaced" if previous else "set"
    print(f"maintenance hold {verb}: {describe(hold, now)}", file=out)
    print(f"file: {path(args.root)}; release with: ci-maint release", file=out)
    return 0


def release_command(args, now, out):
    status, hold, _ = read(args.root, now)
    try:
        path(args.root).unlink()
    except FileNotFoundError:
        print("no maintenance hold: nothing to release", file=out)
        return 0
    print(f"maintenance hold released ({status}{', reason=' + hold.reason if hold else ''})", file=out)
    return 0


def status_command(args, now, out):
    status, hold, detail = read(args.root, now)
    if status == "active":
        print(f"active: {describe(hold, now)}", file=out)
    elif status == "expired":
        print(f"expired at {local(hold.expires_at)} (reason={hold.reason}); normal failover applies", file=out)
    elif status == "invalid":
        print(f"no hold: {path(args.root)} is not a valid hold ({detail}); normal failover applies", file=out)
    else:
        print("no maintenance hold", file=out)
    return 0


def main(argv=None, now=time.time, out=sys.stdout):
    parser = argparse.ArgumentParser(prog="ci-maint", description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="the CI server root (default: %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)
    hold = sub.add_parser("hold", help="hold CI on the server for a planned window")
    hold.add_argument("--reason", required=True, help="what the window is for, e.g. imgswap")
    hold.add_argument("--max", type=duration, default=float(DEFAULT_MAX_S),
                      help=f"how long at most: 30m, 1h, 90s or seconds (default 30m, at most {CEILING_S // 60}m)")
    sub.add_parser("release", help="end the hold (safe to repeat)")
    sub.add_parser("status", help="show the hold")
    args = parser.parse_args(argv)
    command = {"hold": hold_command, "release": release_command, "status": status_command}[args.command]
    return command(args, now(), out)


if __name__ == "__main__":
    sys.exit(main())
