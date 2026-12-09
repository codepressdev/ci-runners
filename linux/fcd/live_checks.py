"""The judgments live_restore.py makes about what fcd returned, kept free of I/O and
time so fcd_test.py can run them against fixtures."""

TEMPLATE_HOSTNAME = (
    "ci-firecracker"  # the hostname baked into every snapshot (guest-setup.sh)
)
IDENTITY_KEYS = ("address", "mac", "hostname", "machine_id", "urandom_first_8")


def percentile(values, q):
    """Nearest rank, as fcd's own metrics compute it."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, -(-len(ordered) * q // 100) - 1))]


def spread(values):
    return {
        "count": len(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "max": max(values) if values else None,
    }


def create_report(
    replies, expected, boot, p95_limit_s, baseline=None, ratio=1.5, slack_s=0.5
):
    """Verdict on a batch of parallel creates. Each reply carries `_client_s`, the time the
    caller waited between sending `create` and reading the reply. `baseline`, when given,
    is the create_report of the same burst against the generation fcd serves (see
    latency_verdict); without one only the absolute `p95_limit_s` applies."""
    ok = [r for r in replies if r.get("ok")]
    errors = {}
    for r in replies:
        if not r.get("ok"):
            key = f"{r.get('error')}: {str(r.get('detail', ''))[:160]}"
            errors[key] = errors.get(key, 0) + 1
    wrong_boot = sorted({r.get("boot") for r in ok if r.get("boot") != boot})
    client = spread([r["_client_s"] for r in ok])
    phases = {}
    for name in ("clone", "spawn", "load", "ready", "total"):
        phases[name] = spread(
            [r["phases_ms"][name] for r in ok if name in r.get("phases_ms", {})]
        )
    problems = []
    if len(ok) != expected:
        problems.append(f"{len(ok)}/{expected} creates succeeded")
    if wrong_boot:
        problems.append(f"booted as {wrong_boot}, expected {boot}")
    latency = latency_verdict(client["p95"], p95_limit_s, baseline, ratio, slack_s)
    if not latency["ok"]:
        problems.append(latency["problem"])
    fallbacks = sorted({r["restore_error"] for r in ok if r.get("restore_error")})
    return {
        "ok": not problems,
        "problems": problems,
        "created": len(ok),
        "errors": errors,
        # What each create returned: a warm VM and a new restore both say boot "restore".
        "vms": [{k: r.get(k) for k in ("vm", "boot", "warm")} for r in ok],
        "client_s": client,
        "latency": {k: v for k, v in latency.items() if k not in ("ok", "problem")},
        "phases_ms": phases,
        "restore_errors": fallbacks,
    }


def baseline_unavailable(why):
    """How the report says the relative rule is off for this class, and why."""
    return f"baseline unavailable: {why}; absolute limit applies"


def latency_verdict(p95_s, limit_s, baseline=None, ratio=1.5, slack_s=0.5):
    """Judge a staged generation's create-to-ready p95 by the image, not by the host's load.

    It passes by the absolute rule when `p95_s <= limit_s`, or by the relative rule when
    `p95_s <= ratio * serving p95 + slack_s`, where the serving p95 comes from `baseline`:
    the create_report of the same burst (class, count) against the generation fcd serves,
    measured beside it. A baseline that is missing or unsound (a failed or wrong-boot
    create, or the serving generation could not be probed) gives no relative rule, so the
    absolute limit alone decides: a broken baseline never passes anything."""
    verdict = {"p95_s": p95_s, "limit_s": limit_s, "rule": None}
    serving = None
    if baseline is not None:
        sound = baseline.get("ok") and not baseline.get("problems")
        serving = (baseline.get("client_s") or {}).get("p95") if sound else None
        verdict["serving_p95_s"] = serving
        if serving is None:
            why = "; ".join(baseline.get("problems") or []) or "no create-to-ready p95"
            verdict["baseline"] = baseline_unavailable(why)
        else:
            verdict["baseline"] = "ok"
            verdict["relative_limit_s"] = round(ratio * serving + slack_s, 3)
            verdict.update(ratio=ratio, slack_s=slack_s)
    if p95_s is not None and p95_s <= limit_s:
        verdict["rule"] = "absolute"
    elif (
        p95_s is not None
        and serving is not None
        and p95_s <= verdict["relative_limit_s"]
    ):
        verdict["rule"] = "relative"
    verdict["ok"] = verdict["rule"] is not None
    if not verdict["ok"]:
        problem = f"create-to-ready p95 {p95_s} s exceeds {limit_s} s"
        if serving is not None:
            problem += (
                f" and {ratio} x serving p95 {serving} s + {slack_s} s"
                f" = {verdict['relative_limit_s']} s"
            )
        elif baseline is not None:
            problem += "; " + verdict["baseline"]
        verdict["problem"] = problem
    return verdict


def identity_report(vms, expected):
    """Verdict on the identities restored guests reported when they were re-identified
    (`vms` is the `vms` list of fcd's `metrics`). No two may share an address, MAC,
    hostname, machine-id or the first bytes of /dev/urandom, and none may still carry
    the template's hostname."""
    identities = [v.get("identity") for v in vms]
    problems = []
    if len(vms) != expected or any(not i for i in identities):
        problems.append(
            f"{sum(1 for i in identities if i)}/{expected} VMs reported an identity"
        )
    duplicates = {}
    for key in IDENTITY_KEYS:
        seen, repeated = {}, set()
        for i in identities:
            value = (i or {}).get(key)
            if value is None:
                problems.append(f"an identity has no {key}")
                continue
            if value in seen:
                repeated.add(value)
            seen[value] = True
        if repeated:
            duplicates[key] = sorted(repeated)
            problems.append(
                f"{len(repeated)} {key} value(s) shared by more than one VM"
            )
    if any((i or {}).get("hostname") == TEMPLATE_HOSTNAME for i in identities):
        problems.append("a VM still has the template hostname")
    steps = [
        i["clock_step_ms"]
        for i in identities
        if i and isinstance(i.get("clock_step_ms"), (int, float))
    ]
    return {
        "ok": not problems,
        "problems": problems,
        "checked": len(identities),
        "unique": {
            k: len({(i or {}).get(k) for i in identities}) for k in IDENTITY_KEYS
        },
        "duplicates": duplicates,
        "vmgenid": sorted({str((i or {}).get("vmgenid")) for i in identities}),
        "clock_step_ms": spread(steps),
    }


def slot_mac(guest_ip):
    """The MAC fcd gives the slot of this guest address (and pins the TAP's firewall to)."""
    return "02:fc:" + ":".join(f"{int(part):02x}" for part in guest_ip.split("."))


def network_report(replies, neighbours, flush_failed=()):
    """Verdict on whether restored guests are really on their slot's network: after the host
    cleared its neighbour table for the slot TAPs and pinged every guest once, each guest's
    address must have been answered (ARP) from the TAP of its slot with the slot's MAC, which
    only happens if `reidentify` re-addressed and re-MACed the guest and the TAP override took.
    `neighbours` is `ip -j neigh show`; `flush_failed` names the TAPs whose entries could not be
    cleared, where an answer from an earlier VM on the same slot (same MAC) could pass."""
    found = {(n.get("dst"), n.get("dev")): n for n in neighbours}
    ok = [r for r in replies if r.get("ok")]
    problems, answered = [], 0
    if flush_failed:
        problems.append(
            "could not clear the neighbour table of " + ", ".join(sorted(flush_failed))
        )
    for r in ok:
        entry = found.get((r["guest_ip"], "fcdt%03d" % r["slot"]))
        if (
            entry is None
            or "FAILED" in entry.get("state", [])
            or "INCOMPLETE" in entry.get("state", [])
        ):
            problems.append(
                f"{r['guest_ip']} on fcdt{r['slot']:03d} did not answer ARP"
            )
        elif entry.get("lladdr") != slot_mac(r["guest_ip"]):
            problems.append(
                f"{r['guest_ip']} answered as {entry.get('lladdr')}, not {slot_mac(r['guest_ip'])}"
            )
        else:
            answered += 1
    if not ok:
        problems.append("no VM to check")
    return {
        "ok": not problems,
        "problems": problems[:10],
        "checked": len(ok),
        "answered_with_slot_mac": answered,
    }


def burst_report(
    replies, assign_s, refill_s, warm_expected, assign_limit_s, refill_limit_s
):
    """Verdict on a burst against a stocked warm pool: the first `warm_expected` replies
    are warm VMs, each is assigned within `assign_limit_s`, and the pool is back at
    `warm_expected` ready within `refill_limit_s` of the burst."""
    ok = sorted((r for r in replies if r.get("ok")), key=lambda r: r["_client_s"])
    warm = [r for r in ok if r.get("warm")]
    first = ok[:warm_expected]
    problems = []
    if len(ok) != len(replies):
        problems.append(f"{len(replies) - len(ok)} creates failed")
    if len(warm) != warm_expected or any(not r.get("warm") for r in first):
        problems.append(
            f"{len(warm)} warm VMs, and the first {warm_expected} replies were not exactly the warm ones"
        )
    if len(assign_s) != len(warm) or any(s > assign_limit_s for s in assign_s):
        problems.append(
            f"assign took {assign_s} s for {len(warm)} warm VMs; limit {assign_limit_s} s"
        )
    if refill_s is None or refill_s > refill_limit_s:
        problems.append(
            f"the pool was not back to {warm_expected} ready within {refill_limit_s} s ({refill_s})"
        )
    return {
        "ok": not problems,
        "problems": problems,
        "warm_replies_s": [r["_client_s"] for r in warm],
        "cold_replies_s": [r["_client_s"] for r in ok if not r.get("warm")],
        "assign_s": assign_s,
        "refill_s": refill_s,
    }
