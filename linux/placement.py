"""Advisory per-run CI placement, with durable idempotency and arrival promises.

The scheduler owns disk persistence and supplies its unserved queue counts. This
module has no host, network or controller side effects.
"""

from copy import deepcopy
from collections import OrderedDict, deque
from datetime import datetime, timezone
from fractions import Fraction
import math
import re
import statistics
import threading
import time

import ci_classes


CLASSES = ci_classes.DEFAULT.placement_classes  # the default registry's /place classes
WINDOW_S = 900
POOL_SPEED_DEFAULTS = {
    "window_s": 300.0,
    "stale_s": 45.0,
    "slowdown_window_s": 900.0,
    "quiet_busy_fraction": 0.35,
    "quiet_min_samples": 5,
    "slowdown_min_samples": 5,
    "degrade_busy_fraction": 0.42,
    "recover_busy_fraction": 0.365,
    "degrade_slowdown_ratio": 1.20,
    "recover_slowdown_ratio": 1.12,
    "degrade_cpu_psi": 3.0,
    "recover_cpu_psi": 1.5,
}
DEFAULTS = {
    "enabled": True,
    "max_wait_s": 480,
    "hosted_daily_job_cap": None,
    # 96.7% of medium, 100% of large and all but late downstream small arrivals land within 300 s of
    # the decision (a 24 h journal); a promise still unarrived by then is mostly a job
    # that will never come (Web E2E's fixed shard count), so it stops inflating demand.
    "promise_ttl_s": 300,
    # Which of this run's jobs the expected wait describes: 0.5 is its median job's start.
    "wait_percentile": 0.5,
    # How long an expired decision stays in the ledger, so a rerun or retried /place of the same run
    # and attempt still gets its recorded answer. Today's UTC decisions are kept regardless: they
    # carry the hosted_daily_job_cap tally.
    "decision_retention_s": 172800,
    "pool_speed": dict(POOL_SPEED_DEFAULTS),
}
# Admission refusals that mean the host is contended, not paced: no capacity beyond its paced answer.
PRESSURE_SIGNALS = ("memory_pressure", "cpu_pressure", "io_pressure", "disk_write")


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_pool_speed_config(config=None):
    """Return independent defaults merged with validated pool-speed settings."""
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("router.pool_speed must be an object")
    if config.keys() - POOL_SPEED_DEFAULTS.keys():
        raise ValueError("router.pool_speed contains unknown settings")
    result = {**POOL_SPEED_DEFAULTS, **config}
    for key in ("window_s", "stale_s", "slowdown_window_s", "degrade_slowdown_ratio",
                "recover_slowdown_ratio", "degrade_cpu_psi"):
        if not _finite(result[key]) or result[key] <= 0:
            raise ValueError(f"router.pool_speed.{key} must be finite and positive")
    if not _finite(result["recover_cpu_psi"]) or result["recover_cpu_psi"] < 0:
        raise ValueError("router.pool_speed.recover_cpu_psi must be finite and nonnegative")
    for key in ("quiet_busy_fraction", "degrade_busy_fraction"):
        if not _finite(result[key]) or not 0 < result[key] <= 1:
            raise ValueError(f"router.pool_speed.{key} must be in (0, 1]")
    if not _finite(result["recover_busy_fraction"]) or not 0 <= result["recover_busy_fraction"] <= 1:
        raise ValueError("router.pool_speed.recover_busy_fraction must be in [0, 1]")
    for key in ("quiet_min_samples", "slowdown_min_samples"):
        if type(result[key]) is not int or result[key] < 1:
            raise ValueError(f"router.pool_speed.{key} must be a positive integer")
    for degrade, recover in (
        ("degrade_busy_fraction", "recover_busy_fraction"),
        ("degrade_slowdown_ratio", "recover_slowdown_ratio"),
        ("degrade_cpu_psi", "recover_cpu_psi"),
    ):
        if result[recover] >= result[degrade]:
            raise ValueError(f"router.pool_speed.{recover} must be below {degrade}")
    return result


def validate_config(config=None):
    """Return independent defaults merged with validated operational settings."""
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("router must be an object")
    if config.keys() - DEFAULTS.keys():
        raise ValueError("router contains unknown settings")
    result = {**DEFAULTS, **config}
    if type(result["enabled"]) is not bool:
        raise ValueError("router.enabled must be boolean")
    if not _finite(result["max_wait_s"]) or result["max_wait_s"] < 0:
        raise ValueError("router.max_wait_s must be finite and nonnegative")
    cap = result["hosted_daily_job_cap"]
    if cap is not None and (type(cap) is not int or cap < 0):
        raise ValueError("router.hosted_daily_job_cap must be null or a nonnegative integer")
    if not _finite(result["promise_ttl_s"]) or result["promise_ttl_s"] <= 0:
        raise ValueError("router.promise_ttl_s must be finite and positive")
    if not _finite(result["wait_percentile"]) or not 0 < result["wait_percentile"] <= 1:
        raise ValueError("router.wait_percentile must be in (0, 1]")
    retention = result["decision_retention_s"]
    if not _finite(retention) or retention < result["promise_ttl_s"]:
        raise ValueError("router.decision_retention_s must be finite and at least router.promise_ttl_s")
    if "pool_speed" in config and config["pool_speed"] is None:
        raise ValueError("router.pool_speed must be an object")
    result["pool_speed"] = validate_pool_speed_config(config.get("pool_speed"))
    return result


def _utc_day(now):
    return datetime.fromtimestamp(now, timezone.utc).date().isoformat()


def _positive_id(value, name):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        normalized = value.lstrip("0")
        if normalized:
            return normalized
    raise ValueError(f"{name} must be a positive decimal string or integer")


# The /place request protocol this module reads (the `v` field).
PROTOCOL_VERSION = 1


def validate_request(payload, classes=CLASSES):
    """Normalize the authenticated request body without retaining extra fields."""
    if not isinstance(payload, dict):
        raise ValueError("request must be an object")
    # The client protocol version. A request without `v` is version 1 (clients pinned to an Action from before
    # the field), accepted indefinitely; both normalize to the same request, so they get the same answer.
    if "v" in payload and (type(payload["v"]) is not int or payload["v"] != PROTOCOL_VERSION):
        raise ValueError(f"v must be {PROTOCOL_VERSION} or absent")
    run_id = _positive_id(payload.get("run_id"), "run_id")
    run_attempt = _positive_id(payload.get("run_attempt"), "run_attempt")
    workflow = payload.get("workflow")
    if not isinstance(workflow, str) or not workflow.strip():
        raise ValueError("workflow must be a nonempty string")
    counts = payload.get("counts")
    if not isinstance(counts, dict) or counts.keys() - set(classes):
        raise ValueError(f"counts must contain only {', '.join(classes)}")
    normalized = {kind: counts.get(kind, 0) for kind in classes}
    if any(type(value) is not int or value < 0 for value in normalized.values()):
        raise ValueError("counts must be nonnegative integers")
    request = {"run_id": run_id, "run_attempt": run_attempt,
               "workflow": workflow, "counts": normalized}
    # A run may place twice: its entry job first, then a later job whose count only
    # exists after a plan (Web E2E's functional shards). The later call names itself
    # as its stage, so it gets its own decision instead of replaying the first.
    if "stage" in payload:
        stage = payload["stage"]
        if not isinstance(stage, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", stage):
            raise ValueError("stage must be a lowercase job id")
        request["stage"] = stage
    for field in ("spill_counts", "spill_tool_counts"):
        if field in payload:
            spill = payload[field]
            if (not isinstance(spill, dict) or spill.keys() - set(classes)
                    or any(kind not in normalized or type(value) is not int
                           or not 0 <= value <= normalized[kind] for kind, value in spill.items())):
                raise ValueError(f"{field} must be counts of requested classes within the requested counts")
            request[field] = dict(spill)
    if any(request.get("spill_counts", {}).get(kind, 0) + request.get("spill_tool_counts", {}).get(kind, 0) > count
           for kind, count in normalized.items()):
        raise ValueError("generic and tools spill cohorts must fit within the requested counts")
    if "spill_tools" in payload:
        tools = payload["spill_tools"]
        if (not isinstance(tools, dict) or tools.keys() - request.get("spill_tool_counts", {}).keys()
                or any(not isinstance(values, list) or len(values) > len(ci_classes.LINUX_TOOLS)
                       or any(not isinstance(value, str) or value not in ci_classes.LINUX_TOOLS for value in values)
                       for values in tools.values())):
            raise ValueError("spill_tools must name docker/jq requirements for a spilled cohort")
        request["spill_tools"] = {kind: sorted(set(values)) for kind, values in tools.items()}
    if any(count and not request.get("spill_tools", {}).get(kind)
           for kind, count in request.get("spill_tool_counts", {}).items()):
        raise ValueError("tools spill cohorts must declare their tool requirements")
    return request


def decision_key(request):
    """One decision per run attempt and stage; the entry call (no stage) keeps the original key."""
    key = f"{request['run_id']}:{request['run_attempt']}"
    return f"{key}:{request['stage']}" if request.get("stage") else key


def job_position(count, percentile=DEFAULTS["wait_percentile"]):
    """1-based index of the run job whose start the estimate describes (the median job by default)."""
    # Exact arithmetic: validated counts are unbounded integers.
    return max(1, math.ceil(Fraction(percentile).limit_denominator(10 ** 6) * count)) if count else 0


def start_wait(position, slots, rate):
    """Seconds until queue position `position` starts: `slots` start now, then one per finish.

    Job k of a queue with H free slots and a finish rate of r jobs/minute waits (k - H) / r."""
    excess = max(0, position - slots)
    if not excess:
        return 0
    if not rate:
        return None
    try:
        return 60 * excess / rate
    except OverflowError:
        # Preserve finite JSON for arbitrarily large validated request counts.
        numerator, denominator = rate.as_integer_ratio()
        return 60 * excess * denominator // numerator


def capacity_slots(decision):
    """VMs of a class admission's memory/CPU view has room for, ignoring its pacing.

    `decision` is a dynamic_admission Policy.decide result. Its rooms already charge the candidate,
    the pending (not yet ramped) VMs and anything else passed as pending, so a nonnegative room fits
    one candidate and every further candidate-sized share fits one more. Settle pacing, the memory-start
    budget and the raw (page-cache-inclusive) slice basis are pacing, not capacity, and are not
    consulted; a pressure refusal means the host is contended and has no room. None: no usable view."""
    if not isinstance(decision, dict) or decision.get("signal") in (
            None, "unknown_metrics", "stale_metrics", "unknown_forecast", "dynamic_error"):
        return None
    if set(decision.get("blocked") or ()) & set(PRESSURE_SIGNALS):
        return 0
    room = decision.get("headroom") or {}
    candidate = room.get("candidate") or {}
    memory = sum(candidate.get(key) or 0 for key in ("memory_gib", "scratch_gib"))
    candidate_vcpus = room.get("candidate_vcpus")
    if candidate_vcpus is None:
        candidate_vcpus = candidate.get("vcpus")
    shares = []
    for key, need in (("memory_gib", memory), ("slice_high_gib", memory), ("slice_max_gib", memory),
                      ("cpu_cores", candidate.get("cpu_cores") or 0),
                      ("active_vcpus", candidate_vcpus)):
        value = room.get(key)
        if not _finite(value):
            continue
        if value < 0:
            return 0
        if _finite(need) and need > 0:
            shares.append(value / need)
    if not shares:
        return None
    return 1 + math.floor(min(shares))


def estimate_wait(unserved, promised, count, headroom, completions, running, p50_runtime_s, quiet_admits=True,
                  capacity=None, peak=None, percentile=DEFAULTS["wait_percentile"]):
    """Seconds until this run's `percentile` job starts; rate is jobs/minute.

    The run's jobs queue behind the unserved and promised ones, so its job k sits at position
    unserved + promised + k. Free slots start immediately: admission's paced `headroom`, or
    `capacity`, the room its memory/CPU view has without pacing, when larger. Later positions wait
    for finishes. The finish rate is the larger of recent completions and the class's concurrency over
    its p50 runtime, where concurrency is running plus the free slots and, while the memory/CPU view
    has room, at least the class's observed `peak` concurrency: a restarted or routed-away class can
    climb back to it, so its rate does not feed on its own depressed completions.

    `quiet_admits` False (a remote class): an empty queue is no promise of room, since a host's slots are
    all it has; demand beyond the headroom waits for the finish rate like any backlog."""
    slots = max(headroom, capacity or 0)
    concurrency = running + slots
    if capacity and peak and peak > concurrency:
        concurrency = peak
    rate = max(completions / 15, concurrency * 60 / p50_runtime_s if p50_runtime_s else 0)
    # No existing demand needs to drain: preserve immediate admission of a
    # quiet class, including after routing has depressed its running population.
    if quiet_admits and unserved == 0 and promised == 0:
        return 0, rate
    return start_wait(unserved + promised + job_position(count, percentile), slots, rate), rate


class PlacementRouter:
    def __init__(self, config=None, now=time.time, classes=CLASSES, spills=None):
        self.config = validate_config(config)
        self.classes = tuple(classes)  # the registry's /place classes
        # The registry's spill mapping (ci_classes.Registry.spills: source class -> the class it may spill to). A
        # cohort spills only to its source class's configured target; a class with none never spills.
        self.spills = {source: target for source, target in (spills or {}).items()
                       if source in self.classes and target in self.classes}
        self.now = now
        self.lock = threading.RLock()
        self.decisions = {}
        self._by_run = {}
        self._observed_jobs = {}
        self._hosted_by_day = {}
        self._completions = {}
        self._runtimes = {kind: OrderedDict() for kind in self.classes}
        self._spans = {kind: OrderedDict() for kind in self.classes}

    def _index(self, key, entry):
        request = entry["request"]
        # Every stage's decision for the attempt, in decision order.
        self._by_run.setdefault(request["run_id"], {}).setdefault(request["run_attempt"], []).append(key)
        for job_id in entry["seen_job_ids"]:
            self._observed_jobs.setdefault(job_id, key)
        hosted = self.hosted_count(request, entry["answer"]["routes"], entry["answer"].get("spills"),
                                   entry["answer"].get("tool_spills"))
        day = entry["utc_date"]
        self._hosted_by_day[day] = self._hosted_by_day.get(day, 0) + hosted

    @staticmethod
    def spilled_counts(request, answer):
        """Both disjoint cohorts consume the same remote arrival promises."""
        return {kind: sum(request.get(counts, {}).get(kind, 0)
                          if answer.get(routes, {}).get(kind) == "remote" else 0
                          for counts, routes in (("spill_counts", "spills"), ("spill_tool_counts", "tool_spills")))
                for kind in request["counts"]}

    @staticmethod
    def hosted_count(request, routes, spills=None, tool_spills=None):
        moved = PlacementRouter.spilled_counts(request, {"spills": spills or {}, "tool_spills": tool_spills or {}})
        return sum(request["counts"][kind] - moved[kind]
                   for kind, result in routes.items() if result["route"] == "hosted")

    def dump(self):
        """Snapshot durable decisions; completion history is reseeded from timelines."""
        with self.lock:
            return {"decisions": deepcopy(self.decisions)}

    def dump_view(self):
        """dump()'s shape without copying the entries: they are the live ledger's own objects.

        For a caller that serializes it before the router next changes, holding self.lock while it
        does (the scheduler's state write), so the saved ledger is exactly the current one."""
        with self.lock:
            return {"decisions": dict(self.decisions)}

    def _retained(self, entry, now, today):
        """Whether anything still reads this decision: a live promise, today's hosted tally, or the
        rerun and retry dedup window of decision_retention_s after it was made."""
        return (entry["expires_at"] > now or entry["utc_date"] == today
                or entry["created_at"] > now - self.config["decision_retention_s"])

    def _forget(self, key):
        """Remove one decision and its share of every index; return the job ids it owned."""
        entry = self.decisions.pop(key)
        request = entry["request"]
        attempts = self._by_run.get(request["run_id"], {})
        keys = attempts.get(request["run_attempt"], [])
        if key in keys:
            keys.remove(key)
        if not keys:
            attempts.pop(request["run_attempt"], None)
        if not attempts:
            self._by_run.pop(request["run_id"], None)
        owned = [job_id for job_id in entry["seen_job_ids"] if self._observed_jobs.get(job_id) == key]
        for job_id in owned:
            del self._observed_jobs[job_id]
        day = entry["utc_date"]
        if day in self._hosted_by_day:
            self._hosted_by_day[day] -= self.hosted_count(
                request, entry["answer"]["routes"], entry["answer"].get("spills"), entry["answer"].get("tool_spills"))
            if self._hosted_by_day[day] <= 0:
                del self._hosted_by_day[day]
        return owned

    def prune(self, now=None):
        """Drop expired decisions nothing reads any more; return how many went."""
        with self.lock:
            now = self.now() if now is None else now
            today = _utc_day(now)
            stale = [key for key, entry in self.decisions.items() if not self._retained(entry, now, today)]
            orphans = set()
            for key in stale:
                orphans.update(self._forget(key))
            # A job baselined by several stage decisions of one run belongs to the first that lists it
            # (_index); when that one goes, the next retained one owns it, as a fresh load() would
            # decide, so a replay of the job still cannot drain the later stage's promises.
            if orphans:
                for key, entry in self.decisions.items():
                    for job_id in entry["seen_job_ids"]:
                        if job_id in orphans:
                            self._observed_jobs.setdefault(job_id, key)
            return len(stale)

    def load(self, state):
        """Restore a snapshot produced by dump, including drained-job deduplication. Decisions saved under
        another class registry (a class added since, or removed) keep the classes this router has: a
        removed class's counts, promises and answers are dropped, an added one's are zero."""
        with self.lock:
            state = {} if state is None else state
            decisions = deepcopy(state.get("decisions", {}))
            if not isinstance(decisions, dict):
                raise ValueError("router decisions must be an object")
            for entry in decisions.values():
                if isinstance(entry, dict) and isinstance(entry.get("request"), dict):
                    if isinstance(entry["request"].get("counts"), dict):
                        counts = entry["request"]["counts"]
                        entry["request"]["counts"] = {kind: counts.get(kind, 0) for kind in self.classes}
                    for field in ("spill_counts", "spill_tool_counts"):
                        if isinstance(entry["request"].get(field), dict):
                            entry["request"][field] = {
                                kind: count for kind, count in entry["request"][field].items()
                                if kind in self.classes}
                    if isinstance(entry["request"].get("spill_tools"), dict):
                        entry["request"]["spill_tools"] = {
                            kind: tools for kind, tools in entry["request"]["spill_tools"].items()
                            if kind in self.classes}
                    if isinstance(entry.get("remaining"), dict):
                        entry["remaining"] = {kind: entry["remaining"].get(kind, 0) for kind in self.classes}
                    if isinstance((entry.get("answer") or {}).get("routes"), dict):
                        entry["answer"]["routes"] = {kind: route for kind, route in entry["answer"]["routes"].items()
                                                     if kind in self.classes}
                    for field in ("spills", "tool_spills", "spill_tools"):
                        if isinstance((entry.get("answer") or {}).get(field), dict):
                            entry["answer"][field] = {
                                kind: value for kind, value in entry["answer"][field].items()
                                if kind in self.classes and self._spill_class(entry, kind) in self.classes}
            for key, entry in decisions.items():
                if key != decision_key(validate_request(entry["request"], self.classes)):
                    raise ValueError("router decision key does not match its request")
            # An old state file can hold weeks of expired decisions; start from the retained set.
            now = self.now()
            today = _utc_day(now)
            decisions = {key: entry for key, entry in decisions.items() if self._retained(entry, now, today)}
            self.decisions = decisions
            self._by_run = {}
            self._observed_jobs = {}
            self._hosted_by_day = {}
            self._completions = {}
            self._runtimes = {kind: OrderedDict() for kind in self.classes}
            self._spans = {kind: OrderedDict() for kind in self.classes}
            for key, entry in self.decisions.items():
                self._index(key, entry)

    def promised(self, kind):
        """Current unarrived promises for one class, excluding expired decisions."""
        with self.lock:
            now = self.now()
            return sum(entry["remaining"].get(kind, 0) for entry in self.decisions.values()
                       if entry["expires_at"] > now)

    def _prune_completions(self, now):
        self._completions = {
            job_id: record for job_id, record in self._completions.items()
            if now - WINDOW_S <= record[1] <= now
        }

    def note_completion(self, job_id, kind, done_at):
        """Count one server-job completion in its class's rolling 15-minute window."""
        with self.lock:
            now = self.now()
            self._prune_completions(now)
            if (kind not in self.classes or job_id is None or not str(job_id)
                    or not _finite(done_at) or not now - WINDOW_S <= done_at <= now):
                return False
            job_id = str(job_id)
            if job_id in self._completions:
                return False
            self._completions[job_id] = (kind, done_at)
            return True

    def seed(self, records):
        """Seed the estimator with the scheduler's persisted server timelines."""
        for row in records:
            self.note_timeline(row)

    def note_timeline(self, row):
        """Learn bounded class runtimes even when recent completions have gone quiet."""
        with self.lock:
            job_id, kind, times = row.get("job_id"), row.get("class"), row.get("t") or {}
            done, start = times.get("done"), times.get("first_step")
            self.note_completion(job_id, kind, done)
            if (kind not in self.classes or job_id is None or not _finite(done) or not _finite(start)
                    or not start < done <= self.now()):
                return
            history = self._runtimes[kind]
            history[str(job_id)] = done - start
            while len(history) > 1000:
                history.popitem(last=False)
            spans = self._spans[kind]
            spans[str(job_id)] = (start, done)
            while len(spans) > 1000:
                spans.popitem(last=False)

    def peak(self, kind):
        """Most of the class's jobs that ran at once, over the same 1,000 timelines as its runtime."""
        with self.lock:
            edges = sorted(edge for start, done in self._spans.get(kind, {}).values()
                           for edge in ((start, 1), (done, -1)))
            current = highest = 0
            for _, step in edges:
                current += step
                highest = max(highest, current)
            return highest

    def expire(self, now=None):
        """Clear stale unarrived promises, then prune decisions past retention; return whether the
        ledger changed. The scheduler's periodic step runs this, never the /place path."""
        with self.lock:
            now = self.now() if now is None else now
            changed = self._expire_promises(now)
            return self.prune(now) > 0 or changed

    def _expire_promises(self, now):
        """Clear stale unarrived promises while keeping every saved answer."""
        changed = False
        for entry in self.decisions.values():
            if entry["expires_at"] <= now and any(entry["remaining"].values()):
                entry["remaining"] = dict.fromkeys(self.classes, 0)
                changed = True
        return changed

    def _spill_class(self, entry, source):
        """The class a decision's `source` cohort spilled to: the one it recorded, else (a decision from before the
        target was recorded) the source class's configured spill target."""
        return entry.get("inputs", {}).get(source, {}).get("spill_class", self.spills.get(source))

    def _commits_kind(self, entry, kind):
        request, answer = entry["request"], entry["answer"]
        moved = PlacementRouter.spilled_counts(request, answer)
        native = request["counts"].get(kind, 0) if answer["routes"].get(kind, {}).get("route") == "server" else 0
        native -= moved.get(kind, 0)
        return native > 0 or any(
            count > 0
            and self._spill_class(entry, source) == kind
            for source, count in moved.items())

    def observe(self, run_id, run_attempt, job_id, kind):
        """Own one committed arrival durably; return whether it drained a live promise.

        Ownership outlives promise expiry and exhaustion. It identifies queued
        work even when a webhook omits its attempt or rounds its timestamp.
        """
        if kind not in self.classes or job_id is None or not str(job_id):
            return False
        try:
            run_id = _positive_id(run_id, "run_id")
            attempt = None if run_attempt in (None, "") else _positive_id(run_attempt, "run_attempt")
        except ValueError:
            return False
        with self.lock:
            job_id = str(job_id)
            if job_id in self._observed_jobs:
                return False
            attempts = self._by_run.get(run_id, {})
            now = self.now()

            def live(key):
                entry = self.decisions[key]
                return entry["expires_at"] > now and entry["remaining"].get(kind, 0) > 0

            if attempt is None:
                eligible = [value for value, keys in attempts.items() if any(live(key) for key in keys)]
                if not eligible:
                    eligible = [value for value, keys in attempts.items()
                                if any(self._commits_kind(self.decisions[key], kind) for key in keys)]
                if not eligible:
                    return False
                attempt = max(eligible, key=lambda value: (len(value), value))
            keys = [key for key in attempts.get(attempt, ()) if self._commits_kind(self.decisions[key], kind)]
            if not keys:
                return False
            # A run with several stages (entry lanes, then planned shards) shares one class
            # queue, so an arrival drains one live promise, the newest first: leftover
            # promises then sit in the older decision, which expires first.
            owner = max(keys, key=lambda key: (live(key), self.decisions[key]["created_at"], keys.index(key)))
            entry = self.decisions[owner]
            drained = live(owner)
            if drained:
                entry["remaining"][kind] -= 1
            entry["seen_job_ids"].append(job_id)
            self._observed_jobs[job_id] = owner
            return drained

    def observed_decision(self, job_id):
        """The durable decision that baselined or owns this job, if observed."""
        with self.lock:
            return self._observed_jobs.get(str(job_id))

    def place(self, request, unserved, health_off=False, persist=None, observed_job_ids=(),
              headroom=None, running=None, remote=None, spill=None, trusted=False, spill_headroom=None,
              spill_local_headroom=None, spill_tools_headroom=None, capacity=None, hosted_off=False,
              spill_room_after=None):
        """Make and persist one serialized decision; repeats never change the ledger.

        `capacity`: local class -> VMs admission's memory/CPU view has room for without its pacing
        (capacity_slots). A class without it keeps the paced `headroom` alone and no peak floor.

        `remote`: remote class -> whether a live host serves it. Without one the class answers hosted
        (`no_remote_host`); with one, demand beyond its hosts' headroom waits for their finish rate
        (an empty queue admits nothing by itself), and past max_wait_s it is hosted.

        `hosted_off`: the run's repository never uses hosted runners (config.json `"hosted": false`): every
        local class answers `server` (`repository_hosted_off`), whatever the wait and with health off too. A remote
        class keeps its answer, since no runner here would take that job.

        `spill_room_after`: for targets that share one room, fn(target, {target: jobs this answer spilled already}) ->
        the room left for the target. None: each target's `spill_headroom` is its own.

        persist() runs under lock after inserting the new decision, so a caller can
        include dump() in its atomic scheduler-state write before answering HTTP.
        A failed write removes the decision and its budget charge before propagating.
        """
        request = validate_request(request, self.classes)
        with self.lock:
            if not self.config["enabled"]:
                return {"routes": {}}
            key = decision_key(request)
            if key in self.decisions:
                return deepcopy(self.decisions[key]["answer"])
            now = self.now()
            self._expire_promises(now)
            self._prune_completions(now)
            day = _utc_day(now)
            hosted = self._hosted_by_day.get(day, 0)
            promised = dict.fromkeys(self.classes, 0)
            for entry in self.decisions.values():
                if entry["expires_at"] > now:
                    for kind in self.classes:
                        promised[kind] += entry["remaining"].get(kind, 0)
            routes, inputs = {}, {}
            spill_room = dict(spill_headroom or {})
            tools_room = dict(spill_tools_headroom or {})
            remaining = dict.fromkeys(self.classes, 0)
            for kind in self.classes:
                count = request["counts"][kind]
                if not count:
                    continue
                queued = unserved.get(kind, 0)
                if type(queued) is not int or queued < 0:
                    raise ValueError("unserved counts must be nonnegative integers")
                completions = sum(record[0] == kind for record in self._completions.values())
                room = (headroom or {}).get(kind, 0)
                active = (running or {}).get(kind, 0)
                history = self._runtimes[kind].values()
                runtime = statistics.median(history) if history else None
                remote_class = kind in (remote or {})
                cap = None if remote_class else (capacity or {}).get(kind)
                peak = self.peak(kind) if cap else None
                # A remote host's free slots are all it has and its finish rate is often unknown,
                # so a remote class keeps timing its last job: its whole request must fit.
                percentile = 1 if remote_class else self.config["wait_percentile"]
                wait, rate = estimate_wait(queued, promised[kind], count, room, completions, active, runtime,
                                           quiet_admits=not remote_class, capacity=cap, peak=peak,
                                           percentile=percentile)
                if remote_class and not remote[kind]:
                    route, reason = "hosted", "no_remote_host"
                elif not remote_class and queued == 0 and promised[kind] == 0:
                    route, reason = "server", "empty_queue"
                elif wait == 0:
                    route, reason = "server", "capacity_available"
                elif wait is None:
                    route = "hosted"
                    reason = "no_finish_rate" if not active and runtime is None else "max_wait_exceeded"
                else:
                    route = "server" if wait <= self.config["max_wait_s"] else "hosted"
                    reason = "within_max_wait" if route == "server" else "max_wait_exceeded"
                inputs[kind] = {"unserved": queued, "promised_not_arrived": promised[kind],
                                "counts": count, "completions_15m": completions,
                                "finish_rate_per_min": completions / 15,
                                "headroom": room, "running": active,
                                "p50_runtime_s": runtime, "service_rate": rate,
                                "capacity": cap, "peak_running": peak,
                                "start_position": queued + promised[kind] + job_position(count, percentile)}
                if health_off:
                    route, reason = "hosted", "health_off"
                if hosted_off and not remote_class:
                    route, reason = "server", "repository_hosted_off"
                if (not health_off and route == "hosted" and reason != "no_remote_host"
                        and self.config["hosted_daily_job_cap"] is not None
                        and hosted + count > self.config["hosted_daily_job_cap"]):
                    route, reason = "server", "hosted_daily_job_cap"
                if route == "server":
                    remaining[kind] += count
                else:
                    hosted += count
                routes[kind] = {"route": route, "expected_wait_s": wait, "reason": reason}
            # Freeze the legacy class answers before considering spill. Neither
            # missing remote room nor a mixed cohort can rewrite an unmarked job's
            # route. Only the spilled arrivals move to the remote promise ledger.
            spills = {}
            tool_spills = {}
            spill_tools = {}
            spilled = {}
            local_capacity = spill_local_headroom if spill_local_headroom is not None else headroom or {}
            local_room = {kind: max(0, local_capacity.get(kind, 0) - unserved.get(kind, 0) - promised[kind])
                          for kind in self.classes}
            for field, admitted in (("spill_counts", spills), ("spill_tool_counts", tool_spills)):
                for kind, eligible in request.get(field, {}).items():
                    target = (spill or {}).get(kind)
                    tools = request.get("spill_tools", {}).get(kind, []) if field == "spill_tool_counts" else []
                    if (not eligible or target is None or target != self.spills.get(kind)
                            or not trusted or request["run_attempt"] != "1" or health_off
                            or not (remote or {}).get(target)):
                        continue
                    if routes[kind]["route"] != "hosted" and local_room[kind] >= eligible:
                        local_room[kind] -= eligible
                        continue
                    if spilled and spill_room_after is not None:
                        spill_room[target] = min(spill_room.get(target, 0), spill_room_after(target, spilled))
                    if spill_room.get(target, 0) < eligible or (tools and tools_room.get(target, 0) < eligible):
                        continue
                    admitted[kind] = "remote"
                    if tools:
                        spill_tools[kind] = tools
                    spill_room[target] -= eligible
                    tools_room[target] = max(0, tools_room.get(target, 0) - eligible)
                    spilled[target] = spilled.get(target, 0) + eligible
                    remaining[target] += eligible
                    if routes[kind]["route"] == "server":
                        remaining[kind] -= eligible
                    inputs[kind][field] = eligible
                    inputs[kind]["spill_class"] = target
            answer = {"routes": routes, **({"spills": spills} if spills else {}),
                      **({"tool_spills": tool_spills} if tool_spills else {}),
                      **({"spill_tools": spill_tools} if spill_tools else {})}
            baseline = sorted({str(job_id) for job_id in observed_job_ids
                               if job_id is not None and str(job_id)})
            entry = {"request": request, "answer": answer, "created_at": now, "utc_date": day,
                     "expires_at": now + self.config["promise_ttl_s"], "remaining": remaining,
                     "seen_job_ids": baseline.copy(), "preexisting_job_ids": baseline, "inputs": inputs}
            self.decisions[key] = entry
            self._index(key, entry)
            try:
                if persist is not None:
                    persist()
            except Exception:
                del self.decisions[key]
                attempts = self._by_run[request["run_id"]]
                attempts[request["run_attempt"]].remove(key)
                if not attempts[request["run_attempt"]]:
                    del attempts[request["run_attempt"]]
                if not attempts:
                    del self._by_run[request["run_id"]]
                for job_id in entry["seen_job_ids"]:
                    if self._observed_jobs.get(job_id) == key:
                        del self._observed_jobs[job_id]
                self._hosted_by_day[day] = hosted - sum(
                    request["counts"][kind] for kind, result in routes.items() if result["route"] == "hosted")
                raise
            return deepcopy(answer)


def _whole_or_round(value, digits=1):
    if value is None or not _finite(value):
        return None
    if value == int(value):
        return int(value)
    return round(value, digits)


class PoolSpeedTracker:
    """Hysteresis-guarded live pool-speed evaluator over rolling host samples and medium completions.

    Fails closed (degraded=True) on cold start, missing CPU metrics, stale samples, or clock skew.
    """

    def __init__(self, config=None):
        self.config = validate_pool_speed_config(config)
        self.lock = threading.RLock()
        self._degraded = True
        self._latest = None
        self._samples = deque(maxlen=max(4096, int(self.config["window_s"]) + 64))
        self._quiet_durations = OrderedDict()
        self._completions = OrderedDict()
        self._seen_job_ids = OrderedDict()
        self._anon_seq = 0
        self._max_done = -float("inf")

    def observe_host(self, sample, active_vcpus=None):
        """Record one host sample tuple `(at, busy_cores, cpu_cores, active_vcpus, cpu_psi)`."""
        with self.lock:
            if not isinstance(sample, dict):
                self._latest = {"at": None, "valid": False, "cpu_cores": None,
                                "active_vcpus": None, "cpu_psi": None}
                return False
            at = sample.get("sample_at")
            cpu_cores = sample.get("cpu_cores")
            cpu_idle = sample.get("cpu_idle_cores")
            cpu_psi = sample.get("cpu_psi")
            vcpus = active_vcpus if active_vcpus is not None else sample.get("active_vcpus")
            at_ok = _finite(at)
            cores_ok = _finite(cpu_cores) and cpu_cores > 0
            idle_ok = _finite(cpu_idle) and cpu_idle >= 0
            psi_ok = _finite(cpu_psi) and cpu_psi >= 0
            vcpus_val = float(vcpus) if _finite(vcpus) and vcpus >= 0 else None
            valid = at_ok and cores_ok and idle_ok and psi_ok
            at_val = float(at) if at_ok else None
            if valid:
                busy = max(0.0, min(float(cpu_cores), float(cpu_cores) - float(cpu_idle)))
                self._samples.append((at_val, busy, float(cpu_cores), vcpus_val, float(cpu_psi)))
                cutoff = at_val - self.config["window_s"]
                while self._samples and self._samples[0][0] < cutoff:
                    self._samples.popleft()
            if (self._latest is None or at_val is None or self._latest["at"] is None
                    or at_val >= self._latest["at"]):
                self._latest = {
                    "at": at_val,
                    "valid": valid,
                    "cpu_cores": float(cpu_cores) if cores_ok else None,
                    "active_vcpus": vcpus_val,
                    "cpu_psi": float(cpu_psi) if psi_ok else None,
                }
            return valid

    def _busy_fraction_for_span(self, first_step, done):
        matching = [sample[1] / sample[2] for sample in self._samples
                    if first_step <= sample[0] <= done and sample[2] > 0]
        if matching:
            return sum(matching) / len(matching)
        recent = [sample for sample in self._samples
                  if done - self.config["stale_s"] <= sample[0] <= done and sample[2] > 0]
        if recent:
            latest = max(recent, key=lambda sample: sample[0])
            return latest[1] / latest[2]
        return None

    def note_timeline(self, row, busy_fraction=None):
        """Record one completed medium job timeline row for quiet baselines and slowdown ratios."""
        if not isinstance(row, dict) or row.get("class") != "medium":
            return False
        workflow, job_name = row.get("workflow"), row.get("job_name")
        if not (isinstance(workflow, str) and workflow.strip()
                and isinstance(job_name, str) and job_name.strip()):
            return False
        times = row.get("t") or {}
        first_step, done = times.get("first_step"), times.get("done")
        if not _finite(done):
            return False
        if _finite(first_step) and done > first_step:
            duration_s = float(done - first_step)
            start_at = float(first_step)
        else:
            span = (row.get("span_s") or {}).get("first_step_to_done")
            if not _finite(span) or span <= 0:
                return False
            duration_s = float(span)
            start_at = float(done) - duration_s
        done_at = float(done)
        with self.lock:
            raw_id = row.get("job_id")
            if raw_id is not None and str(raw_id):
                key = f"id:{raw_id}"
                if key in self._seen_job_ids:
                    return False
                self._seen_job_ids[key] = True
                while len(self._seen_job_ids) > 4000:
                    self._seen_job_ids.popitem(last=False)
            else:
                self._anon_seq += 1
                key = f"anon:{self._anon_seq}"
            if busy_fraction is None:
                busy = self._busy_fraction_for_span(start_at, done_at)
            elif _finite(busy_fraction) and 0 <= busy_fraction <= 1:
                busy = float(busy_fraction)
            else:
                busy = None
            job_key = (workflow, job_name)
            if busy is not None and busy < self.config["quiet_busy_fraction"]:
                history = self._quiet_durations.pop(job_key, deque(maxlen=50))
                history.append(duration_s)
                self._quiet_durations[job_key] = history
                while len(self._quiet_durations) > 500:
                    self._quiet_durations.popitem(last=False)
            self._completions[key] = (done_at, job_key, duration_s)
            if done_at > self._max_done:
                self._max_done = done_at
            cutoff = self._max_done - self.config["slowdown_window_s"]
            stale_keys = [comp_key for comp_key, record in self._completions.items() if record[0] < cutoff]
            for comp_key in stale_keys:
                del self._completions[comp_key]
            while len(self._completions) > 2000:
                self._completions.popitem(last=False)
            return True

    def _slowdown_ratio(self, now):
        if not _finite(now):
            return None
        cutoff = now - self.config["slowdown_window_s"]
        ratios = []
        for done_at, job_key, duration_s in self._completions.values():
            if not cutoff <= done_at <= now:
                continue
            quiet = self._quiet_durations.get(job_key)
            if quiet is not None and len(quiet) >= self.config["quiet_min_samples"]:
                baseline = statistics.median(quiet)
                if baseline > 0:
                    ratios.append(duration_s / baseline)
        if len(ratios) < self.config["slowdown_min_samples"]:
            return None
        return statistics.median(ratios)

    def evaluate(self, now):
        """Return the compact, hysteresis-guarded pool_speed telemetry dict at `now`."""
        with self.lock:
            window_out = _whole_or_round(self.config["window_s"], 1)
            slowdown = self._slowdown_ratio(now)
            slowdown_out = round(slowdown, 3) if slowdown is not None and _finite(slowdown) else None
            if self._latest is None:
                self._degraded = True
                return {
                    "degraded": True,
                    "slowdown_ratio": slowdown_out,
                    "busy_cores_5m": None,
                    "cpu_cores": None,
                    "active_vcpus": None,
                    "cpu_psi": None,
                    "basis": "no_samples",
                    "window_s": window_out,
                    "sample_age_s": None,
                }
            latest = self._latest
            cpu_cores_out = _whole_or_round(latest["cpu_cores"], 1)
            active_vcpus_out = _whole_or_round(latest["active_vcpus"], 1)
            cpu_psi_out = (round(latest["cpu_psi"], 2)
                           if latest["cpu_psi"] is not None and _finite(latest["cpu_psi"]) else None)
            if not _finite(now):
                self._degraded = True
                return {
                    "degraded": True,
                    "slowdown_ratio": slowdown_out,
                    "busy_cores_5m": None,
                    "cpu_cores": cpu_cores_out,
                    "active_vcpus": active_vcpus_out,
                    "cpu_psi": cpu_psi_out,
                    "basis": "stale_metrics",
                    "window_s": window_out,
                    "sample_age_s": None,
                }
            latest_at = latest["at"]
            if latest_at is None or latest_at <= now:
                cutoff = now - self.config["window_s"]
                while self._samples and self._samples[0][0] < cutoff:
                    self._samples.popleft()
            window_samples = [sample for sample in self._samples
                              if now - self.config["window_s"] <= sample[0] <= now]
            busy_5m = (sum(sample[1] for sample in window_samples) / len(window_samples)
                       if window_samples else None)
            busy_out = round(busy_5m, 1) if busy_5m is not None and _finite(busy_5m) else None
            if latest_at is None:
                self._degraded = True
                return {
                    "degraded": True,
                    "slowdown_ratio": slowdown_out,
                    "busy_cores_5m": busy_out,
                    "cpu_cores": cpu_cores_out,
                    "active_vcpus": active_vcpus_out,
                    "cpu_psi": cpu_psi_out,
                    "basis": "missing_metrics",
                    "window_s": window_out,
                    "sample_age_s": None,
                }
            age = now - latest_at
            age_out = round(age, 1) if _finite(age) else None
            if age < 0 or age > self.config["stale_s"]:
                self._degraded = True
                return {
                    "degraded": True,
                    "slowdown_ratio": slowdown_out,
                    "busy_cores_5m": busy_out,
                    "cpu_cores": cpu_cores_out,
                    "active_vcpus": active_vcpus_out,
                    "cpu_psi": cpu_psi_out,
                    "basis": "stale_metrics",
                    "window_s": window_out,
                    "sample_age_s": age_out,
                }
            if (not latest["valid"] or busy_5m is None or latest["cpu_cores"] is None
                    or latest["cpu_cores"] <= 0 or latest["cpu_psi"] is None):
                self._degraded = True
                return {
                    "degraded": True,
                    "slowdown_ratio": slowdown_out,
                    "busy_cores_5m": busy_out,
                    "cpu_cores": cpu_cores_out,
                    "active_vcpus": active_vcpus_out,
                    "cpu_psi": cpu_psi_out,
                    "basis": "missing_metrics",
                    "window_s": window_out,
                    "sample_age_s": age_out,
                }
            busy_fraction = busy_5m / latest["cpu_cores"]
            cpu_psi = latest["cpu_psi"]
            busy_degraded = busy_fraction >= self.config["degrade_busy_fraction"]
            slowdown_degraded = slowdown is not None and slowdown >= self.config["degrade_slowdown_ratio"]
            psi_degraded = cpu_psi >= self.config["degrade_cpu_psi"]
            if busy_degraded or slowdown_degraded or psi_degraded:
                self._degraded = True
                basis = ("busy_cores_5m" if busy_degraded
                         else "slowdown_ratio" if slowdown_degraded else "cpu_psi")
            elif (busy_fraction <= self.config["recover_busy_fraction"]
                  and (slowdown is None or slowdown <= self.config["recover_slowdown_ratio"])
                  and cpu_psi < self.config["recover_cpu_psi"]):
                self._degraded = False
                basis = "busy_cores_5m"
            else:
                basis = "hysteresis" if self._degraded else "busy_cores_5m"
            return {
                "degraded": bool(self._degraded),
                "slowdown_ratio": slowdown_out,
                "busy_cores_5m": busy_out,
                "cpu_cores": cpu_cores_out,
                "active_vcpus": active_vcpus_out,
                "cpu_psi": cpu_psi_out,
                "basis": basis,
                "window_s": window_out,
                "sample_age_s": age_out,
            }
