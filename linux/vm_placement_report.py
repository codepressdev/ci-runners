#!/usr/bin/env python3
"""Do VMs kept on one NUMA node cost less CPU than VMs the kernel places? Read-only, from timelines.jsonl.

  python3 vm_placement_report.py ~/ci-server/sched/timelines.jsonl [more.jsonl.gz ...] [--since 2026-12-31T18:00Z]

fcd gives each VM a setting at random (`placement.policy`: `none` or `node`; fcd.py, node-placement-share). Jobs are
compared only with jobs of the same workflow, job name, repository, VM shape, kind of start (cold boot or snapshot
restore), switch position and host load, called a group here. Rows without a placement, and rows from while the switch
was at 0 or 1 (no VMs of the other setting ran then), are left out.

CPU and elapsed time are compared for jobs that succeeded: the average difference of the logarithm within each group,
groups weighted by n1*n2/(n1+n2), as a percentage. Failures are compared for all jobs. The 95% interval is a bootstrap
within each group and setting; it draws n-1 of n, without which small groups would make it too narrow.

Only the comparison of the two settings is random. The table by where the memory really was sorts jobs by something
that happened after the draw, so read it as a description, not as a cause.
"""

import argparse
import collections
from datetime import datetime, timezone
import gzip
import json
import math
import random
import statistics
import sys

SETTINGS = ("none", "node")
FAILED = ("failure", "timed_out", "startup_failure")
KEEP_CPU = -5.0  # the rule decided before the test: at least this much less CPU, in percent
# How much of a VM's memory was on the node it was kept on.
MEMORY_BANDS = ((0.9, "90% or more on its node"), (0.5, "50 to 90% on its node"), (0.0, "under 50% on its node"))


def read_rows(paths):
    for path in paths:
        with (gzip.open if str(path).endswith(".gz") else open)(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # a torn last line
                if isinstance(row, dict):
                    yield row


def load_band(busy, edges):
    if busy is None:
        return "load unknown"
    low = max((edge for edge in edges if busy >= edge), default=0)
    high = min((edge for edge in edges if busy < edge), default=None)
    return f"{low:g}+ busy" if high is None else f"{low:g}-{high:g} busy"


def job_of(row):
    """The row as the comparison needs it, or None when it is no part of the test."""
    placement = row.get("placement") or {}
    if placement.get("policy") not in SETTINGS or not 0 < (placement.get("share") or 0) < 1:
        return None
    marks, resources = row.get("t") or {}, row.get("resources") or {}
    shape = row.get("shape") or {}
    start, done = marks.get("first_step"), marks.get("done")
    memory, held = placement.get("memory_by_node") or {}, None
    if placement["policy"] == "node" and sum(memory.values()):
        held = memory.get(str(placement.get("node")), 0) / sum(memory.values())
    return {
        "setting": placement["policy"],
        "name": (row.get("repository"), row.get("workflow"), row.get("job_name"),
                 f"{shape.get('vcpus')}x{shape.get('memory_gib')}"),
        "share": placement["share"],
        "boot": row.get("boot") or "unknown",
        "busy": row.get("host_busy_threads"),
        "conclusion": row.get("conclusion"),
        "max_lifetime": (row.get("vm_end") or {}).get("reason") == "max_lifetime",
        "cpu": resources.get("cpu_seconds") or None,
        "elapsed": done - start if start is not None and done is not None and done > start else None,
        "held": held,
        "at": done or marks.get("seen") or 0,
    }


def mark_time_limits(jobs):
    """GitHub reports a job stopped by its `timeout-minutes` as `cancelled`, like one stopped by a newer push. It is
    taken for a time limit when it ran longer than every success of the same job (five or more of them)."""
    longest = collections.defaultdict(list)
    for job in jobs:
        if job["conclusion"] == "success" and job["elapsed"]:
            longest[job["name"]].append(job["elapsed"])
    for job in jobs:
        passed = longest[job["name"]]
        job["time_limit"] = bool(
            job["conclusion"] == "timed_out" or job["max_lifetime"]
            or (job["conclusion"] == "cancelled" and len(passed) >= 5 and (job["elapsed"] or 0) > max(passed)))
        job["failed"] = job["conclusion"] in FAILED or job["time_limit"]


def compare(jobs, value, edges, resamples, rng):
    """`value` (None: leave the job out) of `node` jobs less that of `none` jobs, within groups:
    {diff, low, high, counts, groups}; diff None when no group has two jobs of each setting."""
    groups = collections.defaultdict(lambda: {name: [] for name in SETTINGS})
    for job in jobs:
        number = value(job)
        if number is not None:
            key = (job["name"], job["boot"], job["share"], load_band(job["busy"], edges))
            groups[key][job["setting"]].append(number)
    matched = [group for group in groups.values() if all(len(group[name]) > 1 for name in SETTINGS)]
    counts = {name: sum(len(group[name]) for group in matched) for name in SETTINGS}
    if not matched:
        return {"diff": None, "low": None, "high": None, "counts": counts, "groups": 0}
    weights = [len(g["none"]) * len(g["node"]) / (len(g["none"]) + len(g["node"])) for g in matched]

    def pooled(mean):
        return sum(w * (mean(g["node"]) - mean(g["none"])) for w, g in zip(weights, matched)) / sum(weights)

    draws = sorted(pooled(lambda v: statistics.fmean(rng.choices(v, k=len(v) - 1))) for _ in range(resamples))
    return {"diff": pooled(statistics.fmean), "low": draws[int(0.025 * resamples)],
            "high": draws[min(resamples - 1, int(0.975 * resamples))], "counts": counts, "groups": len(matched)}


def log_of(field):
    return lambda job: math.log(job[field]) if job["conclusion"] == "success" and job[field] else None


def percent(result, log=True):
    """A comparison's numbers as percent (`log`), or percentage points."""
    change = (lambda x: (math.exp(x) - 1) * 100) if log else (lambda x: x * 100)
    return {**result, **{key: None if result[key] is None else change(result[key]) for key in ("diff", "low", "high")}}


def analyse(jobs, edges, resamples, rng):
    return {
        "cpu": percent(compare(jobs, log_of("cpu"), edges, resamples, rng)),
        "elapsed": percent(compare(jobs, log_of("elapsed"), edges, resamples, rng)),
        "failed": percent(compare(jobs, lambda job: float(job["failed"]), edges, resamples, rng), log=False),
        "time_limit": percent(compare(jobs, lambda job: float(job["time_limit"]), edges, resamples, rng), log=False),
    }


def verdict(result, min_jobs):
    """The rule decided before the test, on all jobs together."""
    cpu = result["cpu"]
    if min(cpu["counts"].values()) < min_jobs:
        return (f"TOO FEW JOBS: {cpu['counts']['none']} none and {cpu['counts']['node']} node jobs can be compared, "
                f"{min_jobs} of each are needed. No conclusion.")
    if not (cpu["diff"] <= KEEP_CPU and cpu["high"] < 0):
        return "NOT MET: CPU did not fall by 5% or more with an interval that excludes zero."
    worse = [name for key, name in (("elapsed", "jobs are slower"), ("failed", "more jobs fail"),
                                    ("time_limit", "more jobs hit a time limit"))
             if result[key]["low"] is not None and result[key]["low"] > 0]
    return "NOT MET: CPU fell, but " + " and ".join(worse) + "." if worse else (
        "MET: CPU fell by 5% or more, and jobs are neither slower nor failing more.")


def show(result, unit="%"):
    if result["diff"] is None:
        return "nothing to compare"
    return (f"{result['diff']:+.1f}{unit}  (95% interval {result['low']:+.1f} to {result['high']:+.1f}; "
            f"{result['counts']['none']} none, {result['counts']['node']} node, {result['groups']} groups)")


def median(jobs, field):
    values = [job[field] for job in jobs if job["conclusion"] == "success" and job[field]]
    return f"{statistics.median(values):.0f}" if values else "-"


def section(title, jobs, edges, resamples, rng, min_jobs, out):
    out(f"\n## {title}\n")
    out(f"{'setting':8} {'jobs':>6} {'median CPU s':>13} {'median elapsed s':>17} {'failed':>7} {'time limit':>11}")
    for name in SETTINGS:
        mine = [job for job in jobs if job["setting"] == name]
        out(f"{name:8} {len(mine):6} {median(mine, 'cpu'):>13} {median(mine, 'elapsed'):>17} "
            f"{sum(job['failed'] for job in mine):7} {sum(job['time_limit'] for job in mine):11}")
    result = analyse(jobs, edges, resamples, rng)
    out("\nnode compared with none, like with like:")
    out(f"  CPU seconds   {show(result['cpu'])}")
    out(f"  elapsed       {show(result['elapsed'])}")
    out(f"  failed        {show(result['failed'], ' points')}")
    out(f"  time limit    {show(result['time_limit'], ' points')}")
    if min(result["cpu"]["counts"].values()) < min_jobs:
        out(f"  Too few jobs: fewer than {min_jobs} of each setting can be compared. Conclude nothing from this part.")
    return result


def report(rows, edges=(96, 144), resamples=1000, min_jobs=100, seed=0, since=None, until=None, top=15, out=print):
    rng = random.Random(seed)
    rows = list(rows)
    jobs = [job for job in map(job_of, rows) if job]
    jobs = [job for job in jobs if (since is None or job["at"] >= since) and (until is None or job["at"] < until)]
    mark_time_limits(jobs)
    out(f"{len(rows)} records, {len(jobs)} of them in the period asked for and from while both settings ran.")
    out("Medians are of all jobs of a setting, whatever they ran; judge by the like-with-like lines.")
    result = section("All jobs", jobs, edges, resamples, rng, min_jobs, out)
    boots = {}
    for boot, title in (("cold", "Cold boots"), ("restore", "Snapshot restores"), ("unknown", "Kind of start unknown")):
        part = [job for job in jobs if job["boot"] == boot]
        if part or boot != "unknown":
            boots[boot] = section(title, part, edges, resamples, rng, min_jobs, out)

    out("\n## CPU seconds by where the memory of the node VMs really was (a description, not a cause)\n")
    for boot in boots:
        part = [job for job in jobs if job["boot"] == boot]
        none = [job for job in part if job["setting"] == "none"]
        kept = collections.defaultdict(list)
        for job in part:
            if job["setting"] == "node":
                kept["not read" if job["held"] is None else
                     next(name for least, name in MEMORY_BANDS if job["held"] >= least)].append(job)
        for name in [*(name for _, name in MEMORY_BANDS), "not read"]:
            if kept[name]:
                out(f"{boot:8} {name:25} "
                    + show(percent(compare([*none, *kept[name]], log_of("cpu"), edges, resamples, rng))))

    out("\n## The jobs seen most (median CPU seconds of successes)\n")
    names = collections.Counter(job["name"] for job in jobs).most_common(top)
    for name, _ in names:
        mine = [job for job in jobs if job["name"] == name]
        cells = [f"{setting} {median(part, 'cpu'):>6} ({len(part)})" for setting in SETTINGS
                 for part in [[job for job in mine if job["setting"] == setting]]]
        out(f"{'   '.join(cells)}   {' / '.join(str(part) for part in name if part)}")

    out(f"\nRule decided before the test: {verdict(result, min_jobs)}")
    return {"all": result, **boots}


def when(text):
    """Epoch seconds, or an ISO time (UTC unless it says otherwise)."""
    try:
        return float(text)
    except ValueError:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("timelines", nargs="+", help="timelines.jsonl files, gzip or not")
    parser.add_argument("--since", type=when, help="leave out jobs that ended before (ISO time or epoch seconds)")
    parser.add_argument("--until", type=when, help="leave out jobs that ended at or after")
    parser.add_argument("--load-edges", default="96,144", help="busy host threads that divide the load bands")
    parser.add_argument("--min-jobs", type=int, default=100, help="comparable jobs of each setting a conclusion needs")
    parser.add_argument("--resamples", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    report(read_rows(args.timelines), sorted(float(edge) for edge in args.load_edges.split(",")), args.resamples,
           args.min_jobs, args.seed, args.since, args.until)
    return 0


if __name__ == "__main__":
    sys.exit(main())
