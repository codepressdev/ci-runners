#!/usr/bin/python3 -I
"""Live acceptance driver for snapshot restore and the warm pool.

Run by `live_test.sh --restore` as root against a daemon that is already running with
FCD_RESTORE=1 (and FCD_WARM_POOL=1 for the `warm` phase). It makes real VMs through the
daemon's socket and judges the answers with live_checks.py:

  load   N parallel create(small) -> all restored, create-to-ready p95 <= 1 s, and no two
         VMs share an address, MAC, hostname, machine-id or the first bytes of /dev/urandom
  warm   a burst of 10 create(small) against a stocked warm pool -> the first 2 are warm
         VMs, each is assigned within 4 s, and the pool is back to 2 ready within 10 s

`load --generation GEN --class C` tests the verified staged class with
snapshot_test_create and defaults to 10 parallel small VMs or one medium/large
VM while CI continues serving. Explicit --vms selects the count for this class.
Before that burst it runs the same burst against the generation fcd serves for the
class, so a host busy with CI does not fail a healthy image: the p95 passes when it is
<= --p95-seconds (absolute, 1.0) or <= --p95-ratio (1.5) x the serving p95 +
--p95-slack-seconds (0.5). A baseline that errs, or a serving generation fcd cannot
test-create (one it did not stage since it started), leaves the absolute limit alone.
Without --generation, `load --class C` probes real creates of that serving class.

Prints one PASS/FAIL line per check, then a JSON report to --out. Exit status 0 only if
every check passed. It destroys every VM it created (not the daemon's own warm VMs).
"""

import argparse
import asyncio
import base64
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checks = load("live_checks")
os.environ["PATH"] += (
    ":/usr/local/sbin:/usr/sbin:/sbin"  # ip, ping: not always on a sudo PATH
)
results, created = [], set()


def say(*a):
    print(*a, flush=True)


def check(name, verdict, **detail):
    passed = bool(verdict)
    results.append({"check": name, "pass": passed, **detail})
    say(f"{'PASS' if passed else 'FAIL'}  {name}  {json.dumps(detail, default=str)}")
    return passed


async def rpc(sock, op, timeout=300, **fields):
    reader, writer = await asyncio.open_unix_connection(sock, limit=1 << 24)
    try:
        writer.write(json.dumps({"op": op, **fields}).encode() + b"\n")
        return json.loads(await asyncio.wait_for(reader.readline(), timeout))
    finally:
        writer.close()


async def create(sock, klass, generation=None):
    start = time.monotonic()
    try:
        fields = {"class": klass}
        if generation:
            fields["gen"] = generation
        reply = await rpc(
            sock, "snapshot_test_create" if generation else "create", **fields
        )
    except Exception as e:  # noqa: BLE001 - a failed call is a failed create, reported as such
        reply = {"ok": False, "error": type(e).__name__}
    reply["_client_s"] = round(time.monotonic() - start, 3)
    if reply.get("vm"):
        created.add(reply["vm"])
    return reply


async def destroy_all(sock, vms):
    replies = await asyncio.gather(
        *(rpc(sock, "destroy", vm=vm, timeout=120) for vm in vms),
        return_exceptions=True,
    )
    for vm, reply in zip(vms, replies):
        if isinstance(reply, dict) and reply.get("ok"):
            created.discard(vm)


async def until(predicate, seconds, interval=0.5):
    """Poll an async predicate; the daemon is the only thing that can say when it is ready."""
    end = time.monotonic() + seconds
    while True:
        value = await predicate()
        if value or time.monotonic() >= end:
            return value
        await asyncio.sleep(interval)


def snapshot_classes(health, generation=None):
    restore = (health or {}).get("restore") or {}
    if generation:
        staged = (restore.get("staged") or {}).get(generation) or {}
        return staged.get("classes") or {}
    return restore.get("classes") or {}


async def settled(sock, seconds, klass=None, generation=None):
    """Wait for the selected serving/staged class to finish snapshot verification."""

    async def done():
        health = await rpc(sock, "health")
        classes = snapshot_classes(health, generation)
        selected = {klass: classes[klass]} if klass in classes else {}
        if klass is None:
            selected = classes
        return (
            health
            if selected and all(c["state"] != "verifying" for c in selected.values())
            else None
        )

    return await until(done, seconds, 2.0)


def jit():
    """A configuration shaped like GitHub's JIT config. It registers nowhere: the runner
    starts, cannot reach a service, and exits, which is all `assign` needs to show."""
    pack = lambda v: base64.b64encode(json.dumps(v).encode()).decode()  # noqa: E731
    return pack(
        {
            ".runner": pack({"agentId": 1, "agentName": "fcd-live", "ephemeral": True}),
            ".credentials": pack({"scheme": "OAuth"}),
            ".credentials_rsaparams": pack({"d": "x"}),
        }
    )


async def arp_check(replies):
    """Clear the host's neighbour entries for the slot TAPs, ping each guest once to make the host
    ask, and read back who answered. Nothing the guest could have said earlier survives the flush."""
    ok = [r for r in replies if r.get("ok")]
    flush_failed = []
    for tap in sorted({"fcdt%03d" % r["slot"] for r in ok}):
        flushed = subprocess.run(
            ["ip", "neigh", "flush", "dev", tap], capture_output=True
        )
        if flushed.returncode:
            flush_failed.append(tap)
    pings = [
        await asyncio.create_subprocess_exec(
            "ping",
            "-c",
            "1",
            "-W",
            "2",
            "-n",
            r["guest_ip"],
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        for r in ok
    ]
    await asyncio.gather(
        *(p.wait() for p in pings)
    )  # the pings fail (the host drops guest input); the ARP exchange is the point
    neighbours = json.loads(
        subprocess.run(
            ["ip", "-j", "neigh", "show"], capture_output=True, text=True
        ).stdout
        or "[]"
    )
    return checks.network_report(replies, neighbours, flush_failed)


async def serving_baseline(args, health):
    """The same burst (class, count, snapshot_test_create) against the generation fcd
    serves for this class, judged for soundness only. fcd test-creates only a generation
    it staged since it started, so a serving set installed by drain-install (`current`
    null or startup-*) has no baseline; that is reported, and the absolute limit alone
    then decides."""
    sock, n, klass = args.socket, args.vms, args.klass
    restore = (health or {}).get("restore") or {}
    serving = ((restore.get("generations") or {}).get(klass) or {}).get("current")
    state = (
        (((restore.get("staged") or {}).get(serving) or {}).get("classes") or {})
        .get(klass, {})
        .get("state")
    )
    if not serving or state != "ready":
        # fcd test-creates only a generation it staged since it started: not a legacy
        # set (current null), a startup-* one, or anything from before an fcd restart.
        why = (
            f"serving class {klass} is not a staged generation"
            f" (current {serving or 'null'}, staged state {state or 'none'})"
        )
        say(f"serving baseline: {checks.baseline_unavailable(why)}")
        return {"ok": False, "problems": [why]}
    t0 = time.monotonic()
    replies = await asyncio.gather(*(create(sock, klass, serving) for _ in range(n)))
    wall = round(time.monotonic() - t0, 2)
    await destroy_all(sock, sorted(r["vm"] for r in replies if r.get("vm")))
    report = checks.create_report(replies, n, "restore", math.inf)
    say(
        f"serving baseline: {n} parallel snapshot_test_create({klass}) of serving {serving} in {wall} s: "
        + json.dumps(
            {k: report[k] for k in ("problems", "created", "errors", "client_s")},
            default=str,
        )
    )
    return report


async def phase_load(args):
    sock, n, klass, generation = args.socket, args.vms, args.klass, args.generation
    health = await settled(sock, args.settle_seconds, klass, generation)
    classes = snapshot_classes(health, generation)
    say("restore state:", json.dumps(classes))
    if not check(
        f"preflight: {'staged ' + generation + ' ' if generation else ''}{klass} snapshot verified",
        health and classes.get(klass, {}).get("state") == "ready",
        restore=(health or {}).get("restore"),
    ):
        return
    if not generation:
        pool = None

        async def stocked():
            nonlocal pool
            pool = ((await rpc(sock, "health")).get("restore") or {}).get("pool") or {}
            return pool.get(klass, 0) >= n

        await until(stocked, args.pool_seconds, 1.0)
        say(f"restore pool before the load: {pool}")

    # The serving burst runs first, so its teardown lands on the staged burst, never
    # the other way round: the comparison can only make the new image look slower.
    baseline = await serving_baseline(args, health) if generation else None
    t0 = time.monotonic()
    replies = await asyncio.gather(*(create(sock, klass, generation) for _ in range(n)))
    wall = round(time.monotonic() - t0, 2)
    report = checks.create_report(
        replies,
        n,
        "restore",
        args.p95_seconds,
        baseline,
        args.p95_ratio,
        args.p95_slack_seconds,
    )
    latency = report["latency"]
    rule = f"create-to-ready p95 <= {args.p95_seconds} s"
    if generation:
        rule += f" or <= {args.p95_ratio} x serving p95 + {args.p95_slack_seconds} s"
        say(
            f"latency: staged {generation} p95 {latency['p95_s']} s, serving p95 "
            f"{latency.get('serving_p95_s')} s ({latency.get('baseline')}); "
            f"passed by: {latency['rule'] or 'neither rule'}"
        )
    check(
        f"load: {n} parallel {'snapshot_test_create' if generation else 'create'}({klass}) -> all restored and agent-ready, {rule}",
        report["ok"],
        wall_s=wall,
        **{k: v for k, v in report.items() if k != "ok"},
    )
    metrics = await rpc(sock, "metrics")
    ids = {r["vm"] for r in replies if r.get("vm")}
    mine = [v for v in metrics["vms"] if v["vm"] in ids]
    disks = {}
    for v in mine:
        disks[v.get("disk")] = disks.get(v.get("disk"), 0) + 1
    rss = [v["rss_bytes"] for v in mine if v.get("rss_bytes")]
    say(
        f"disk source {disks}; rss avg {round(sum(rss) / max(len(rss), 1) / 2**20)} MiB, max {round(max(rss or [0]) / 2**20)} MiB; "
        f"slice memory.current {round(metrics['slice']['memory_current'] / 2**30, 1)} GiB"
    )
    network = await arp_check(replies)
    check(
        "network: every restored guest answers ARP on its own slot's TAP with the slot's MAC",
        network["ok"],
        **{k: v for k, v in network.items() if k != "ok"},
    )
    identity = checks.identity_report(mine, n)
    check(
        "identity: no two restored VMs share an address, MAC, hostname, machine-id or /dev/urandom first bytes",
        identity["ok"],
        **{k: v for k, v in identity.items() if k != "ok"},
    )
    say(
        "sample identities:", json.dumps([v["identity"] for v in mine[:3]], default=str)
    )
    t0 = time.monotonic()
    await destroy_all(sock, sorted(created))
    check(
        "cleanup: every VM this phase created is destroyed",
        not created,
        seconds=round(time.monotonic() - t0, 2),
    )


async def phase_warm(args):
    sock = args.socket
    health = await settled(sock, args.settle_seconds, "small")
    pool = (health or {}).get("warm_pool")
    if not check(
        "preflight: the warm pool is on and restore verified",
        pool and health["restore"]["classes"]["small"]["state"] == "ready",
        warm_pool=pool,
    ):
        return

    async def stocked():
        status = (await rpc(sock, "health")).get("warm_pool") or {}
        return status.get("small", {}).get("ready", 0) >= args.warm_expected

    ok = await until(stocked, args.pool_seconds, 1.0)
    say(
        "warm pool before the burst:",
        json.dumps((await rpc(sock, "health")).get("warm_pool")),
    )
    if not check("the pool is stocked before the burst", ok):
        return
    burst, t0 = args.burst, time.monotonic()
    replies = await asyncio.gather(*(create(sock, "small") for _ in range(burst)))
    warm = sorted(
        (r for r in replies if r.get("ok") and r.get("warm")),
        key=lambda r: r["_client_s"],
    )
    assign_s = []
    for r in warm:
        a0 = time.monotonic()
        reply = await rpc(sock, "assign", vm=r["vm"], jit_config=jit(), timeout=60)
        if reply.get("ok"):
            assign_s.append(round(time.monotonic() - a0, 3))
        else:
            say(
                "assign failed:",
                json.dumps({k: v for k, v in reply.items() if k != "jit_config"}),
            )

    async def refilled():
        status = (await rpc(sock, "health")).get("warm_pool") or {}
        return status.get("small", {}).get("ready", 0) >= args.warm_expected

    refill_s = (
        round(time.monotonic() - t0, 2)
        if await until(refilled, args.refill_seconds, 0.25)
        else None
    )
    report = checks.burst_report(
        replies,
        assign_s,
        refill_s,
        args.warm_expected,
        args.assign_seconds,
        args.refill_seconds,
    )
    check(
        f"warm: a burst of {burst} -> the first {args.warm_expected} get warm VMs, assign <= {args.assign_seconds} s, "
        f"pool back to {args.warm_expected} within {args.refill_seconds} s",
        report["ok"],
        **{k: v for k, v in report.items() if k != "ok"},
    )
    metrics = await rpc(sock, "metrics")
    say(
        "daemon metrics (warm pool):",
        json.dumps(
            {
                "warm_pool": metrics["warm_pool"],
                "counters": {
                    k: metrics["counters"][k]
                    for k in ("warm_hits", "warm_misses", "restored", "cold_booted")
                },
            }
        ),
    )
    await destroy_all(sock, sorted(created))


async def main(args):
    try:
        await (phase_load if args.phase == "load" else phase_warm)(args)
    except Exception:  # noqa: BLE001
        import traceback

        check("driver completed", False, traceback=traceback.format_exc())
    finally:
        await destroy_all(args.socket, sorted(created))
        Path(args.out).mkdir(parents=True, exist_ok=True)
        (Path(args.out) / f"fcd-live-{args.phase}.json").write_text(
            json.dumps(results, indent=1, default=str)
        )
        failed = [r["check"] for r in results if not r["pass"]]
        say(
            f"\n== {len(results) - len(failed)}/{len(results)} checks passed"
            + (f"; FAILED: {failed}" if failed else "")
        )
    return 1 if failed or not results else 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("load", "warm"))
    parser.add_argument(
        "--socket", default=os.environ.get("FCD_SOCKET", "/run/fcd.sock")
    )
    parser.add_argument("--out", required=True)
    parser.add_argument("--vms", type=int)
    parser.add_argument(
        "--class", dest="klass", choices=("small", "medium", "large", "fast"), default="small"
    )
    parser.add_argument("--generation")
    parser.add_argument("--p95-seconds", type=float, default=1.0)
    # --generation only: also pass at <= ratio x the serving generation's p95 + slack.
    parser.add_argument("--p95-ratio", type=float, default=1.5)
    parser.add_argument("--p95-slack-seconds", type=float, default=0.5)
    parser.add_argument("--burst", type=int, default=10)
    parser.add_argument("--warm-expected", type=int, default=2)
    parser.add_argument("--assign-seconds", type=float, default=4.0)
    parser.add_argument("--refill-seconds", type=float, default=10.0)
    parser.add_argument("--settle-seconds", type=float, default=900.0)
    parser.add_argument("--pool-seconds", type=float, default=180.0)
    args = parser.parse_args(argv)
    for name in ("p95_seconds", "p95_ratio", "p95_slack_seconds"):
        value = getattr(args, name)
        if (
            not math.isfinite(value)
            or value < 0
            or (value == 0 and name != "p95_slack_seconds")
        ):
            parser.error(
                f"--{name.replace('_', '-')} must be a finite number above 0 (slack may be 0)"
            )
    if args.generation == "":
        parser.error("--generation cannot be empty")
    if args.generation and args.phase != "load":
        parser.error("--generation requires the load phase")
    if args.phase == "warm" and args.klass != "small":
        parser.error("the warm phase supports only --class small")
    if args.vms is None:
        args.vms = (10 if args.klass in ("small", "fast") else 1) if args.generation else 70
    return args


if __name__ == "__main__":
    sys.exit(asyncio.run(main(parse_args())))
