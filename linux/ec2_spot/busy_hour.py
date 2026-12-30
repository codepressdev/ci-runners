"""A simulated busy hour: the shared vCPU pool against fixed max_instances, on the fake EC2 with both quotas enforced.

    python3 linux/ec2_spot/busy_hour.py [--seed 1]

One queue of jobs of 4, 8 and 16 vCPUs, whose demand peaks above both quotas together, runs through the real provider
once per setup, on a virtual clock. The spot quota is raised halfway. It prints one JSON object per setup: the vCPUs
used, the waits by size and the AWS calls, refused ones included. The fake is called in this process, not over HTTP.

What it leaves out: AWS's API throttling, spot capacity misses, reclaims and GitHub. A machine takes BOOT_S from its
launch to its job's first step, and a terminated one keeps its vCPUs for SHUTDOWN_S, as AWS counts them.
"""

import argparse
import asyncio
import io
import json
import math
from pathlib import Path
import random
import sys
import types
import urllib.error

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ci_classes
import providers
import scheduler
from ec2_spot import aws, fake_ec2, provider

CLASSES = {"spot-4": (4, "xlarge"), "spot-8": (8, "2xlarge"), "spot-16": (16, "4xlarge")}
FAMILIES = ("m8a", "m7a", "m8i", "m7i")
MINUTE = 60
STEP_S, BOOT_S, SHUTDOWN_S = 5, 45, 40
# Machines of each class running at the peak if nothing limited them: about 1,540 vCPUs, against quotas of 640 + 640.
PEAK = {"spot-4": 213, "spot-8": 60, "spot-16": 13}
MEAN_JOB_S = 12 * MINUTE
SETUPS = {
    "pool": {"vcpu_pool": {"on_demand_reserve_vcpus": 32}},
    "fixed 40/20/12": {"max": (40, 20, 12)},
    "fixed 300/100/40": {"max": (300, 100, 40)},  # caps above the quotas: what refusals alone cost
}


def queue(seed, peak=None, hour_s=60 * MINUTE):
    """[(queued at, class, seconds it runs)]: arrivals ramp up over a quarter of the hour, stay, and ramp down. They
    come in bursts of one workflow run's jobs."""
    rng, jobs = random.Random(seed), []
    for kind, machines in (peak or PEAK).items():
        at, rate = 0.0, machines / MEAN_JOB_S
        while True:
            burst = rng.randint(1, 6)
            at += rng.expovariate(rate / 3.5)
            if at >= hour_s:
                break
            if rng.random() < min(1.0, 4 * at / hour_s, 4 * (1 - at / hour_s)):
                jobs += [(at, kind, min(45 * MINUTE, rng.lognormvariate(math.log(MEAN_JOB_S) - 0.18, 0.6)))
                         for _ in range(burst)]
    return sorted(jobs)


def percentile(values, share):
    return round(sorted(values)[min(len(values) - 1, int(share * len(values)))]) if values else None


async def run(setup, jobs, quotas, raise_at=None, raised=None):
    """One setup over `jobs` until the last one has ended. The figures main() prints."""
    clock = types.SimpleNamespace(t=1_800_000_000.0)
    start = clock.t
    ec2 = fake_ec2.FakeEc2(lambda: clock.t)
    ec2.close()  # no HTTP: `opener` calls it directly
    ec2.quotas = dict(quotas)
    ec2.add_instance({}, lifecycle="on-demand", kind="t3.small")  # the controller
    ec2.add_instance({}, lifecycle="on-demand", kind="c6a.large")  # a server of someone else's

    def opener(request, timeout=None):
        # urllib title-cases header names; the fake reads them as an HTTP server would give them.
        headers = {{"x-amz-date": "X-Amz-Date", "x-amz-target": "X-Amz-Target"}.get(k.lower(), k.title()): v
                   for k, v in request.header_items()}
        status, raw = ec2.handle(headers, request.data, "/")
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(raw.encode()))
        return io.BytesIO(raw.encode())

    most = dict(zip(CLASSES, setup.get("max", ())))
    records = {}
    registry = ci_classes.parse([{"name": kind, "provider": "spot", "labels": ["self-hosted", kind]}
                                 for kind in CLASSES], {"spot"})
    settings = {
        "region": "us-east-1", "deployment": "busy-hour", "controller_url": "http://192.0.2.5:8788",
        "endpoint_url": ec2.url, "credentials": "env", "launch_template_id": "lt-0abc", "subnets": ["subnet-a"],
        **({"vcpu_pool": setup["vcpu_pool"]} if "vcpu_pool" in setup else {}),
        "classes": {kind: {"instance_types": [f"{family}.{size}" for family in FAMILIES], "type_order": "strict",
                           **({"max_instances": most[kind]} if most else {})} for kind, (_, size) in CLASSES.items()}}
    machines = {}
    context = providers.Context(
        cfg=types.SimpleNamespace(polling=True), settings=settings, provider="spot", classes=registry,
        providers=machines, loop=asyncio.get_running_loop(), clock=lambda: clock.t, vm_gone=lambda *args: None,
        runner_prefix="ci-", log=lambda event, **fields: None, jobs=lambda: list(records.values()))
    credentials = aws.EnvCredentials(fake_ec2.ENV)
    client = {"endpoint": ec2.url, "opener": opener, "now": lambda: clock.t}
    fleet = provider.Ec2SpotFleet(context, ec2=aws.Ec2("us-east-1", credentials, **client),
                                  quotas=aws.ServiceQuotas("us-east-1", credentials, **client))
    arrivals, running, waits = list(enumerate(jobs, 1)), [], {kind: [] for kind in CLASSES}
    used, idle_held, launches, healthy, shutting = [], [], {}, True, {}
    while arrivals or records:
        clock.t += STEP_S
        now = clock.t - start
        if raise_at is not None and now >= raise_at:
            ec2.quotas.update(raised)
        while arrivals and arrivals[0][1][0] <= now:
            number, (at, kind, _) = arrivals.pop(0)
            records[number] = scheduler.Job(id=number, kind=kind, seen_at=start + at, status="queued", trusted=True,
                                            queued_at=start + at)
        for end, number, instance in [entry for entry in running if entry[0] <= now]:
            running.remove((end, number, instance))
            del records[number]
            await fleet.terminate(instance, "destroyed")
        for instance_id, item in ec2.instances.items():  # AWS counts a machine until it has shut down
            if item["state"] == "terminated" and instance_id not in shutting:
                item["state"], shutting[instance_id] = "shutting-down", now + SHUTDOWN_S
            elif item["state"] == "shutting-down" and shutting[instance_id] <= now:
                item["state"] = "terminated"
        before = len(fleet.instances)
        fleet.tick(clock.t)
        await fleet.settle()
        wanted = {}
        for job in records.values():
            if job.status == "queued":
                wanted[job.kind] = wanted.get(job.kind, 0) + 1
        for _, name in fleet.plan(wanted, {}, {}) if wanted else ():
            instance = machines[name].instance
            job = records[instance.job_id]
            instance.created, instance.configured_at = True, clock.t
            job.status, job.vm = "in_progress", types.SimpleNamespace(id=instance.id)
            begins = instance.launched_at - start + BOOT_S
            waits[job.kind].append(begins - jobs[job.id - 1][0])
            running.append((begins + jobs[job.id - 1][2], job.id, instance))
        await fleet.settle()
        minute = int(now // MINUTE)
        launches[minute] = launches.get(minute, 0) + max(0, len(fleet.instances) - before)
        live = {"spot": 0, "on-demand": 0}
        for item in ec2.instances.values():
            if item["state"] in ("pending", "running"):
                live[item["lifecycle"]] += aws.instance_vcpus(item["type"])
        used.append((now, live["spot"], live["on-demand"], bool(wanted)))
        if fleet.held:
            idle_held.append(sum(fleet.pool_rooms(clock.t)[market] for market in fleet.held["markets"]))
        healthy = healthy and fleet.health()["healthy"]
    fleet.executor.shutdown()
    hour = [spot + on_demand for now, spot, on_demand, _ in used if now <= 60 * MINUTE]
    busy = [spot + on_demand for _, spot, on_demand, waiting in used if waiting]
    calls = ec2.actions()
    return {
        "jobs": len(jobs), "vcpus_peak": max(hour), "vcpus_mean_first_hour": round(sum(hour) / len(hour)),
        "vcpus_mean_while_jobs_wait": round(sum(busy) / len(busy)),
        "spot_peak": max(entry[1] for entry in used), "on_demand_peak": max(entry[2] for entry in used),
        "last_job_ended_min": round(used[-1][0] / MINUTE),
        "wait_s": {kind: {"p50": percentile(each, 0.5), "p90": percentile(each, 0.9), "max": percentile(each, 1)}
                   for kind, each in waits.items()},
        "create_fleet_calls": calls.count("CreateFleet"), "refused_for_quota": len(ec2.refused),
        "ec2_calls": sum(not action.startswith("servicequotas:") for action in calls),
        "describe_instances_calls": calls.count("DescribeInstances"),
        "launches_best_minute": max(launches.values()), "always_healthy": healthy,
        "held_room": {"share_of_time": round(len(idle_held) / len(used), 2),
                      "mean_vcpus": round(sum(idle_held) / len(idle_held), 1) if idle_held else 0,
                      "max_vcpus": max(idle_held, default=0)}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--setup", choices=SETUPS, help="only this one")
    args = parser.parse_args(argv)
    jobs = queue(args.seed)
    for name, setup in SETUPS.items():
        if args.setup in (None, name):
            figures = asyncio.run(run(setup, jobs, {"spot": 640, "on-demand": 640}, 30 * MINUTE, {"spot": 1024}))
            print(json.dumps({"setup": name, "seed": args.seed, **figures}), flush=True)


if __name__ == "__main__":
    main()
