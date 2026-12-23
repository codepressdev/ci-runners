"""Shape-specific demand forecasts and stateful host admission.

There are no controller calls here. A caller explicitly commits real or hypothetical
starts after selecting allowed candidates for a round. Shadow and enforcement use separate instances.
All clocks come from the caller; all operational limits live in DEFAULTS.
"""

from collections import OrderedDict, deque
from copy import deepcopy
import math
import re

GIB = 1024 ** 3
RESOURCES = ("memory_gib", "cpu_cores", "disk_write_bps", "scratch_gib")
# Forecast sources backed by history (anything else has no p50/p90).
FORECAST_SOURCES = ("job", "class", "job_other_shape", "class_other_shape", "job_other_class")
# A VM, pending or candidate, whose forecast has no history (none for its job or class in any class
# or shape) is charged its shape's ceiling instead (shape_ceiling_demand), marked with this source.
# It is not in FORECAST_SOURCES: it is not history, so it never becomes a VM's accepted reservation demand.
SHAPE_CEILING = "shape_ceiling"
# How `pending` demand was charged: written into every decision so analysis can tell rows
# made under this rule from older ones. Rows without the key are the ramp window (full p90
# until ramp); "remaining_growth" charged p90 less RSS; "expected_growth" charges the
# cohort's expected remaining growth given current RSS; "fleet_growth" charges the
# fleet's expected growth over the next growth_horizon_s, net of VMs expected to finish.
PENDING_BASIS = "fleet_growth"
# Smallest memory charge for a pending VM already above every peak in its cohort.
UNCHARTED_ALLOWANCE_GIB = 0.5
# What a cohort's memory peaks are measured as for the pending-growth estimate (config.json
# `scheduler.growth_estimate`, SCHED_GROWTH_ESTIMATE). "rss": the host-side peak RSS of each run, which
# counts every guest page the run ever touched, page cache included (the rule since growth reservation). "guest_in_use": the
# guest's own peak in-use memory, its VM size less the least MemAvailable the guest reported
# (`guest_available_min_bytes`), wherever the cohort has min_samples such runs; anywhere else the RSS figure.
GROWTH_ESTIMATES = ("rss", "guest_in_use")
DEFAULTS = {
    "reserve_gib": 48.0,
    "memory_psi_max": 20.0,
    "memory_psi_recover": 15.0,
    "memory_recover_gib": 4.0,
    "slice_recover_gib": 4.0,
    "slice_high_basis": "raw",
    "cpu_psi_max": 50.0,
    "cpu_psi_recover": 40.0,
    "cpu_recover_cores": 0.5,
    # Host threads kept idle: the cpu_cores room is idle threads less demand less this reserve,
    # as reserve_gib is for memory. 0 (the default) admits down to the last idle thread, as before.
    "cpu_reserve_cores": 0.0,
    # Instantaneous ceiling on allocated local pipeline VM vCPUs. 0 (the default) disables the cap.
    "max_active_vcpus": 0,
    "vcpu_recover_margin": 0.0,
    "io_full_max": 10.0,
    "io_full_recover": 5.0,
    "disk_margin": 0.8,
    "disk_recover_margin": 0.7,
    "sample_s": 15.0,
    "retention_s": 1209600.0,  # 14 days of host samples
    "stale_s": 45.0,
    "ramp_s": 30.0,
    "settle_s": 15.0,
    "max_creates_per_round": 4,
    "memory_start_limit_gib": 0.0,
    "memory_start_window_s": 60.0,
    "disk_window_s": 300.0,
    "disk_window_samples": 64,
    "disk_min_samples": 3,
    "disk_capacity_quantile": 95.0,
    "disk_capacity_rating_bps_by_device": {},
    "disk_downshift_factor": 0.8,
    "disk_recovery_alpha": 0.2,
    "window": 2000,
    "history_jobs": 2000,
    "job_runs": 50,
    "min_samples": 20,
    # fleet_growth_gib: how far ahead the fleet's growth is charged, the share of a
    # cohort's median run by which a VM is assumed to reach its peak, the quantile of a VM's
    # remaining run after which its memory counts as released, and the time grid.
    "growth_horizon_s": 600.0,
    "growth_fraction": 0.25,
    "release_quantile": 90.0,
    "growth_step_s": 15.0,
    # The fleet charge never falls below this share of the expected-growth sum: jobs that run
    # longer than their history never finish when expected, and their release must not be banked.
    "growth_floor": 0.8,
}


# `;diskseq=<n>` is the kernel's per-boot attach counter (it went 10 -> 11 for the
# same SATA drive across a reboot), so it never names a drive. Device
# identities leave it out; rating keys written before that still carry it.
_DISKSEQ = re.compile(r";diskseq=[^;]*?(?=;| -> |$)")


def device_identity(identity):
    """A device identity without per-boot `;diskseq=` segments (live_resources no longer emits them)."""
    return _DISKSEQ.sub("", identity)


# The physical drive's own identifiers, as live_resources appends them to each block
# element. NVMe partition minors are allocated at probe time (the fcd partition came
# up as 259:4 instead of 259:5 on one boot), and a different
# PCIe slot changes the sysfs path, so only these name the same drive across boots.
DRIVE_IDS = ("wwid", "device/wwid", "device/serial")


def stable_device(identity):
    """The drive an identity names: `drive;<id>=<value>...` from the wwid and serial on the
    backing chain's last element (the whole drive, not the partition or mount). Major:minor
    numbers, sysfs paths, mount device numbers and `diskseq` are left out. An identity whose
    drive has none of these identifiers is returned exactly (less `diskseq`), so it only ever
    equals itself. Idempotent: the stable form maps to itself."""
    ids = {}
    for segment in identity.rsplit(" -> ", 1)[-1].split(";")[1:]:
        name, sep, value = segment.partition("=")
        if sep and name in DRIVE_IDS and value:
            if ids.setdefault(name, value) != value:
                ids = {}  # contradictory identifiers name no drive
                break
    if not ids:
        return device_identity(identity)
    return ";".join(["drive", *(f"{name}={ids[name]}" for name in DRIVE_IDS if name in ids)])


def device_rating(ratings, device):
    """The configured rating for `device`: its exact key, else every key naming the same
    physical drive by wwid/serial (`stable_device`), the lower rating if two do. A swapped
    drive has a different wwid or serial and stays unrated. An identity or key without
    wwid/serial matches only exactly (a legacy `;diskseq=` segment aside)."""
    if device is None:
        return None
    if device in ratings:
        return ratings[device]
    drive = stable_device(device)
    same = [value for key, value in ratings.items() if stable_device(key) == drive]
    return min(same) if same else None


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _number(value):
    return _finite(value) and value >= 0


def validate_settings(settings):
    """Merge documented defaults and validate the scheduler's operational knobs."""
    cfg = {**DEFAULTS, **settings}
    for key in DEFAULTS:
        if key not in ("disk_capacity_rating_bps_by_device", "slice_high_basis") and not _number(cfg[key]):
            raise ValueError(f"dynamic_admission.{key} must be finite and nonnegative")
    if cfg["slice_high_basis"] not in ("raw", "working_set"):
        raise ValueError("dynamic_admission.slice_high_basis must be raw or working_set")
    if cfg["memory_start_window_s"] <= 0:
        raise ValueError("dynamic_admission.memory_start_window_s must be positive")
    ratings = cfg["disk_capacity_rating_bps_by_device"]
    if (not isinstance(ratings, dict) or any(not isinstance(key, str) or not key or not _number(value)
                                            for key, value in ratings.items())):
        raise ValueError("dynamic_admission.disk_capacity_rating_bps_by_device must map exact device identities to finite nonnegative B/s")
    cfg["disk_capacity_rating_bps_by_device"] = dict(ratings)
    for key in ("window", "history_jobs", "job_runs", "min_samples", "disk_window_samples", "disk_min_samples",
                "max_creates_per_round"):
        if type(cfg[key]) is not int or cfg[key] < 1:
            raise ValueError(f"dynamic_admission.{key} must be a positive integer")
    for high, low in (("memory_psi_max", "memory_psi_recover"),
                      ("cpu_psi_max", "cpu_psi_recover"),
                      ("io_full_max", "io_full_recover"),
                      ("disk_margin", "disk_recover_margin")):
        if cfg[low] >= cfg[high]:
            raise ValueError(f"dynamic_admission.{low} must be below {high}")
    for key in ("disk_margin", "disk_downshift_factor", "disk_recover_margin"):
        if not 0 < cfg[key] < 1:
            raise ValueError(f"dynamic_admission.{key} must be in (0, 1)")
    for key in ("disk_recovery_alpha",):
        if not 0 < cfg[key] <= 1:
            raise ValueError(f"dynamic_admission.{key} must be in (0, 1]")
    if cfg["growth_step_s"] <= 0:
        raise ValueError("dynamic_admission.growth_step_s must be positive")
    if cfg["growth_floor"] > 1:
        raise ValueError("dynamic_admission.growth_floor must be at most 1")
    if cfg["release_quantile"] > 100:
        raise ValueError("dynamic_admission.release_quantile must be at most 100")
    if cfg["disk_capacity_quantile"] > 100:
        raise ValueError("dynamic_admission.disk_capacity_quantile must be at most 100")
    return cfg


def _shape(shape):
    if not isinstance(shape, dict):
        return None
    key = tuple(shape.get(name) for name in ("vcpus", "memory_gib"))
    return key if all(_number(value) and value > 0 for value in key) else None


def _job(job):
    if isinstance(job, (tuple, list)) and len(job) == 2:
        return tuple(job) if all(isinstance(value, str) for value in job) else None
    return None


def _percentile(values, percentile):
    values = sorted(values)
    position = (len(values) - 1) * percentile / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def guest_in_use_gib(row):
    """GiB the guest of a finished run held at its peak: its VM size less the least MemAvailable it reported
    (`resources.guest_available_min_bytes`), within [0, size]. None for a run without that report (a guest that
    never sent statistics, or a timeline row from before statistics were recorded) or without a usable shape. Pure."""
    size = _shape((row or {}).get("shape"))
    available = ((row or {}).get("resources") or {}).get("guest_available_min_bytes")
    if size is None or not _number(available):
        return None
    return min(float(size[1]), max(0.0, size[1] - available / GIB))


def expected_remaining_gib(memories, rss_gib=None):
    """Expected remaining memory growth of one VM, given its cohort's peaks and its current RSS.

    The mean of ``peak - rss`` over the cohort's peaks at or above ``rss``: what the VM can still
    be expected to grow, given it has already reached ``rss``. Summed over many VMs this is close
    to the growth they will really add, which a sum of per-VM p90s overstates; the admission
    reserve covers the variance of the sum. A VM above every observed peak is charged the
    cohort's p50 - p10 spread, at least UNCHARTED_ALLOWANCE_GIB, so it is never free. ``rss_gib``
    None (or unusable) counts as 0, which charges the cohort mean. Returns None without peaks.
    """
    if not memories:
        return None
    rss = rss_gib if _number(rss_gib) and rss_gib > 0 else 0.0
    above = [peak - rss for peak in memories if peak >= rss]
    if not any(growth > 0 for growth in above):
        spread = _percentile(memories, 50) - _percentile(memories, 10)
        return max(UNCHARTED_ALLOWANCE_GIB, spread)
    return sum(above) / len(above)


def shape_ceiling_demand(shape, scratch_gib, disk_write_bps):
    """The most a pending VM of ``shape`` can demand, for one whose forecast is unknown. Pure.

    Its vCPUs and memory, the scratch its class is configured to fill (0 without a scratch
    drive), and ``disk_write_bps`` (Forecasts.disk_write_ceiling: the highest p90 any cohort
    has). Charged through pending_demand like a forecast, so memory is still what the VM can
    grow beyond its RSS. Marked ``source`` SHAPE_CEILING. None for an unusable shape.

    An unknown pending demand used to refuse every class's create as unknown_forecast: once,
    one new medium-lite class without history turned every route off six times.
    """
    size = _shape(shape)
    if size is None:
        return None
    return {"memory_gib": float(size[1]), "cpu_cores": float(size[0]),
            "disk_write_bps": float(disk_write_bps) if _number(disk_write_bps) else None,
            "scratch_gib": float(scratch_gib) if _number(scratch_gib) and scratch_gib > 0 else 0.0,
            "source": SHAPE_CEILING}


def pending_demand(demand, rss_bytes=None, ramped=False, expected_gib=None):
    """One pipeline VM's pending demand, or None once it owes nothing.

    ``demand`` is the VM's accepted reservation or fresh p90 forecast. Memory is charged from
    creation until the VM leaves the pipeline: host MemAvailable already holds what the VM uses,
    so only what it can still grow is reserved, for the whole job rather than only until
    ``ramp_s``. ``expected_gib`` is that growth as Forecasts.expected_remaining computes it from
    the VM's cohort and current RSS (the expected_growth rule). Without it, memory falls back to
    ``max(0, p90 memory - current RSS)`` (the remaining_growth rule), where ``rss_bytes`` None
    (a scheduler restart, or fcd not read yet) charges the full p90. CPU, disk writes and scratch
    are rates or a one-off allocation that the live samples show once the job runs, so they are
    charged only while the VM is not ramped. Demand without a known memory forecast is returned
    unchanged, so the caller's unknown-forecast refusal still applies.
    """
    if not isinstance(demand, dict) or not _number(demand.get("memory_gib")):
        return demand
    if _number(expected_gib) and expected_gib >= 0:
        remaining = float(expected_gib)
    else:
        rss = rss_bytes / GIB if _number(rss_bytes) and rss_bytes > 0 else 0.0
        remaining = max(0.0, demand["memory_gib"] - rss)
    if not ramped:
        return {**demand, "memory_gib": remaining}
    if remaining <= 0:
        return None
    marked = {"source": demand["source"]} if "source" in demand else {}
    return {**dict.fromkeys(RESOURCES, 0.0), "memory_gib": remaining, **marked}


def fleet_growth_gib(vms, settings=None):
    """The memory the pipeline fleet is expected to add over the next ``growth_horizon_s``. Pure.

    The sum of every VM's expected remaining growth (expected_remaining_gib) assumes all of them
    reach their peak at once and none finishes first. Once that sum was ~100 GiB with
    ~35 VMs while the slice grew a median ~5 GiB over the next 10 minutes: VMs grow over their
    run and finishing VMs hand their memory back. Each entry of ``vms`` is a dict:

    - ``expected_gib``: its expected remaining growth (required);
    - ``elapsed_s``: seconds since its job's first step, None before it started;
    - ``durations``: its cohort's sorted run lengths (s), or None;
    - ``rss_gib``: its current RSS, None if unknown.

    A VM that has not started, or has no run lengths, adds its whole growth at once and is never
    released, as today. A started VM is assumed to grow linearly to its expected growth by
    ``growth_fraction`` of its cohort's median run, and to release its RSS (never its growth)
    once ``release_quantile`` of the cohort's runs longer than its elapsed time would have ended;
    a VM past every observed run, or with unknown RSS, is never released. The result is the
    largest fleet total over the grid of ``growth_step_s`` up to the horizon, never below 0, so
    a fleet of VMs all early in their jobs is charged its whole expected growth. The caller
    never charges less than ``growth_floor`` of the expected-growth sum (shadow_pending).
    """
    cfg = {**DEFAULTS, **(settings or {})}
    horizon, step = cfg["growth_horizon_s"], cfg["growth_step_s"]
    profiles = []
    for vm in vms:
        growth = vm["expected_gib"]
        elapsed, durations = vm.get("elapsed_s"), vm.get("durations")
        if not _number(elapsed) or not durations:
            profiles.append((growth, 0.0, None, 0.0))
            continue
        ramp = max(0.0, cfg["growth_fraction"] * _percentile(durations, 50) - elapsed)
        remaining = [duration - elapsed for duration in durations if duration > elapsed]
        rss = vm.get("rss_gib")
        release = (_percentile(remaining, cfg["release_quantile"])
                   if remaining and _number(rss) else None)
        profiles.append((growth, ramp, release, rss if release is not None else 0.0))
    best = 0.0
    steps = max(1, math.ceil(horizon / step))
    for index in range(1, steps + 1):
        at = min(horizon, index * step)
        total = 0.0
        for growth, ramp, release, rss in profiles:
            if release is not None and at >= release:
                total -= rss
            else:
                total += growth if ramp <= 0 else growth * min(1.0, at / ramp)
        best = max(best, total)
    return best


class Forecasts:
    """Bounded distributions of completed jobs, separated by actual class/shape.

    The class fallback uses the last ``window`` complete observations overall.
    Job histories additionally retain at most ``job_runs`` observations for each
    of the ``history_jobs`` most recently observed class/shape/job cohorts.
    Peak RSS is the memory observation available in timelines: p90 here is a
    percentile across those observations, never the maximum of the cohort.
    """

    def __init__(self, settings, growth_estimate="rss"):
        if growth_estimate not in GROWTH_ESTIMATES:
            raise ValueError(f"growth_estimate must be one of {', '.join(GROWTH_ESTIMATES)}")
        self.cfg = validate_settings(settings)
        self.growth_estimate = growth_estimate
        self.rows = deque(maxlen=self.cfg["window"])
        self.jobs = OrderedDict()
        self.skipped = 0

    def note(self, row):
        shape = _shape(row.get("shape"))
        kind = row.get("class")
        resources = row.get("resources") or {}
        times = row.get("t") or {}
        first, done = times.get("first_step"), times.get("done")
        duration = done - first if _number(first) and _number(done) else None
        if duration is None:
            duration = (row.get("span_s") or {}).get("first_step_to_done")
        values = [resources.get(key) for key in ("peak_rss_bytes", "cpu_seconds", "disk_written_bytes")]
        # Absence of scratch means the completed VM had no RAM scratch drive.
        scratch = resources.get("scratch_bytes", 0)
        if (not isinstance(kind, str) or not kind or shape is None
                or not _number(duration) or duration <= 0
                or not all(_number(value) for value in (*values, scratch))
                or values[0] <= 0):
            self.skipped += 1
            return False
        demand = dict(zip(RESOURCES, (values[0] / GIB, values[1] / duration,
                                      values[2] / duration, scratch / GIB)))
        if not all(_number(value) for value in demand.values()):
            self.skipped += 1
            return False
        demand["duration_s"] = float(duration)  # not a RESOURCE: fleet_growth_gib's run lengths
        guest = guest_in_use_gib(row)
        if guest is not None:
            demand["guest_gib"] = guest  # not a RESOURCE: the guest_in_use growth estimate's peak
        cohort = (kind, shape)
        self.rows.append((cohort, demand))
        job = _job((row.get("workflow"), row.get("job_name")))
        if job is not None:
            key = (*cohort, job)
            history = self.jobs.pop(key, deque(maxlen=self.cfg["job_runs"]))
            history.append(demand)
            self.jobs[key] = history
            while len(self.jobs) > self.cfg["history_jobs"]:
                self.jobs.popitem(last=False)
        return True

    def _cohort(self, kind, job, size):
        """The samples forecast() uses, as (source, samples, other shape or None).

        Without min_samples at every fallback, source is None and samples are the class's own.
        """
        samples = self.jobs.get((kind, size, _job(job)), ())
        if len(samples) >= self.cfg["min_samples"]:
            return "job", samples, None
        samples = [demand for cohort, demand in self.rows if cohort == (kind, size)]
        if len(samples) >= self.cfg["min_samples"]:
            return "class", samples, None
        fallback = self._other_shape(kind, size, _job(job)) or self._other_class(kind, size, _job(job))
        if fallback is None:
            return None, samples, None
        source, other, history = fallback
        return source, history, other

    def forecast(self, kind, job=None, shape=None, scratch_gib=None):
        """p50/p90 demand of one VM of ``kind`` at ``shape`` running ``job``, from history.

        Without min_samples at any fallback (a rare class whose rows the busy classes pushed
        out of the window), a known shape is forecast at its ceiling (shape_ceiling_demand:
        its vCPUs and memory, ``scratch_gib`` as its class is configured to fill, and
        disk_write_ceiling), source SHAPE_CEILING. Unknown demand refused every create of the
        class as unknown_forecast, and only a completed job of the class could end that:
        large was refused until a large job completed, which it never could. Without a
        disk-write ceiling (no cohort anywhere has min_samples) the source stays
        insufficient_history; without a shape, unknown_shape.
        """
        size = _shape(shape)
        result = {
            "p50": dict.fromkeys(RESOURCES), "p90": dict.fromkeys(RESOURCES),
            "samples": 0, "source": "unknown_shape" if size is None else "insufficient_history",
        }
        if size is None:
            return result
        source, samples, other = self._cohort(kind, job, size)
        result["samples"] = len(samples)
        if source is None:
            ceiling = shape_ceiling_demand(shape, scratch_gib, self.disk_write_ceiling())
            if ceiling is not None and all(_number(ceiling[resource]) for resource in RESOURCES):
                demand = {resource: ceiling[resource] for resource in RESOURCES}
                result.update({"p50": demand, "p90": dict(demand), "source": SHAPE_CEILING})
            return result
        if other is not None:
            result["from_shape"] = {"vcpus": other[0], "memory_gib": other[1]}
        result["source"] = source
        for percentile in (50, 90):
            result[f"p{percentile}"] = {
                resource: _percentile([sample[resource] for sample in samples], percentile)
                for resource in RESOURCES
            }
        return result

    def memory_cohort(self, kind, job=None, shape=None, guest=True):
        """Peak memory (GiB) of the cohort forecast() would use, or None when it is unknown.

        Peak RSS, unless growth_estimate is "guest_in_use", ``guest`` is true (the caller has no reason to
        distrust this VM's guest reports) and min_samples of that same cohort's runs carry a guest in-use peak:
        then those. A job cohort with too few is never swapped for its class's guest figure, so a job is
        charged either its own guest history or exactly what "rss" charges it."""
        size = _shape(shape)
        source, samples, _ = self._cohort(kind, job, size) if size is not None else (None, (), None)
        if source is None:
            return None
        if self.growth_estimate == "guest_in_use" and guest:
            guests = [sample["guest_gib"] for sample in samples if _number(sample.get("guest_gib"))]
            if len(guests) >= self.cfg["min_samples"]:
                return guests
        return [sample["memory_gib"] for sample in samples]

    def cohort_durations(self, kind, job=None, shape=None):
        """Run lengths (s, first step to done) of the cohort forecast() would use, sorted, or None."""
        size = _shape(shape)
        source, samples, _ = self._cohort(kind, job, size) if size is not None else (None, (), None)
        if source is None:
            return None
        return sorted(sample["duration_s"] for sample in samples if _number(sample.get("duration_s"))) or None

    def disk_write_ceiling(self):
        """The highest p90 disk_write_bps of any cohort with min_samples (class or job), or None.

        The disk bound shape_ceiling_demand charges a VM (pending or candidate) without history: a
        shape caps CPU and memory but not disk writes. Whenever any forecast comes from history, some
        cohort has min_samples, so this is known too.
        """
        cohorts = {}
        for cohort, demand in self.rows:
            cohorts.setdefault(cohort, []).append(demand)
        histories = [*cohorts.values(), *self.jobs.values()]
        values = [_percentile([sample["disk_write_bps"] for sample in history], 90)
                  for history in histories if len(history) >= self.cfg["min_samples"]]
        return max(values) if values else None

    def expected_remaining(self, kind, job=None, shape=None, rss_gib=None, guest=True):
        """Expected remaining memory growth (GiB) of a VM at ``rss_gib``; see expected_remaining_gib.
        ``guest`` False charges the VM the peak-RSS figure whatever growth_estimate says (memory_cohort)."""
        return expected_remaining_gib(self.memory_cohort(kind, job, shape, guest), rss_gib)

    def _other_shape(self, kind, size, job):
        """The class's history at another shape, for a shape too new to have its own.

        A class whose shape just changed (medium 4x16 -> 6x16) has no
        samples at the new shape, which used to refuse every create as unknown_forecast.
        Shapes are tried most recently observed first; at each, the same job's history
        is preferred, then the class's. CPU is scaled by new/old vCPUs; memory is capped at
        the new shape's memory; disk writes and scratch are unscaled. Returns
        (source, shape, samples), or None when no other shape has min_samples (a truly
        unknown class stays insufficient_history).
        """
        shapes = []
        for (row_kind, row_shape), _ in reversed(self.rows):
            if row_kind == kind and row_shape != size and row_shape not in shapes:
                shapes.append(row_shape)
        if job is not None:
            for job_kind, job_shape, job_key in reversed(self.jobs):
                if job_kind == kind and job_key == job and job_shape != size and job_shape not in shapes:
                    shapes.append(job_shape)
        for other in shapes:
            for source, history in (
                ("job_other_shape", self.jobs.get((kind, other, job), ()) if job is not None else ()),
                ("class_other_shape", [demand for cohort, demand in self.rows if cohort == (kind, other)]),
            ):
                if len(history) >= self.cfg["min_samples"]:
                    cpu = size[0] / other[0]
                    return source, other, [
                        {**sample, "cpu_cores": sample["cpu_cores"] * cpu,
                         "memory_gib": min(sample["memory_gib"], size[1]),
                         **({"guest_gib": min(sample["guest_gib"], size[1])} if "guest_gib" in sample else {})}
                        for sample in history
                    ]
        return None

    def _other_class(self, kind, size, job):
        """The same job's history in another class, for a class with no history at any shape.

        A new class has no history of its own. medium-lite started with
        five Web E2E jobs that had weeks of medium history, and until it had min_samples every
        pipeline medium-lite VM was charged unknown demand, which refused every small, medium
        and large create as unknown_forecast and turned the routes off (ci-server 11:16Z).
        Only the same job's history counts, most recently observed class first, at
        min_samples, scaled to this shape as _other_shape does. A job new to every class, and
        a class asked about without a job, stay insufficient_history. Returns
        (source, shape, samples) or None.
        """
        if job is None:
            return None
        for job_kind, job_shape, job_key in reversed(self.jobs):
            history = self.jobs[(job_kind, job_shape, job_key)]
            if job_kind != kind and job_key == job and len(history) >= self.cfg["min_samples"]:
                cpu = size[0] / job_shape[0]
                return "job_other_class", job_shape, [
                    {**sample, "cpu_cores": sample["cpu_cores"] * cpu,
                     "memory_gib": min(sample["memory_gib"], size[1]),
                     **({"guest_gib": min(sample["guest_gib"], size[1])} if "guest_gib" in sample else {})}
                    for sample in history
                ]
        return None

    def status(self):
        return {"rows": len(self.rows), "job_histories": len(self.jobs), "skipped": self.skipped}


class Policy:
    """Per-controller policy state; VM reservations belong to the caller."""

    def __init__(self, settings):
        self.cfg = validate_settings(settings)
        self.device = None  # stable_device form: one drive across reboots
        self.device_chain = None  # the reading's full mount/backing chain, for debugging
        self.capacity = None
        self._capacity_at = None
        self._capacity_source = None
        self._floor_suspended = True
        self._floor_reason = "awaiting_fresh_low_io_sample"
        self._writes = deque(maxlen=self.cfg["disk_window_samples"])
        self._last_observation = None
        self._last_start = None
        self._memory_starts = deque()
        self._latches = OrderedDict()
        self._last_decision = None

    def _device(self, snapshot):
        chain = snapshot.get("disk_device")
        chain = device_identity(chain) if isinstance(chain, str) and chain else None
        # Samples from either side of a reboot (renumbered minors, diskseq) are one drive.
        device = stable_device(chain) if chain else None
        self.device_chain = chain
        if device != self.device:
            self.device, self.capacity = device, None
            self._capacity_at = None
            self._capacity_source = None
            self._floor_suspended = True
            self._floor_reason = "awaiting_fresh_low_io_sample"
            self._writes.clear()
            self._last_observation = None
            for latches in self._latches.values():
                latches.pop("io_pressure", None)
                latches.pop("disk_write", None)

    def _expire_capacity(self, now):
        while self._writes and self._writes[0][0] < now - self.cfg["disk_window_s"]:
            self._writes.popleft()
        if self._capacity_at is not None and now - self._capacity_at > self.cfg["disk_window_s"]:
            self.capacity, self._capacity_at = None, None
            self._capacity_source = None

    def _effective_capacity(self):
        rating = device_rating(self.cfg["disk_capacity_rating_bps_by_device"], self.device_chain)
        if rating is not None and not self._floor_suspended:
            return max(self.capacity, rating) if self.capacity is not None else rating
        return self.capacity

    def _capacity_view(self):
        view = {"capacity_source": self._capacity_source, "capacity_at": self._capacity_at,
                "capacity_expires_at": self._capacity_at + self.cfg["disk_window_s"] if self._capacity_at is not None else None,
                # Retain the unrated output shape; ratings no longer use seeds.
                "capacity_seed_at": None, "capacity_seed_used": False}
        rating = device_rating(self.cfg["disk_capacity_rating_bps_by_device"], self.device_chain)
        if rating is not None:
            view.update(capacity_rating_bps=rating, capacity_estimate_bps=self.capacity,
                        capacity_floor_state="suspended" if self._floor_suspended else "active",
                        capacity_floor_reason=self._floor_reason)
            if not self._floor_suspended:
                view["capacity_expires_at"] = None
                if self.capacity is None or self.capacity <= rating:
                    view["capacity_source"] = "rating_floor"
        return view

    def observe(self, snapshot, now):
        """Learn a low-pressure throughput ceiling; follow a cache cliff down.

        High-pressure observations cannot establish capacity. They can lower an
        already learned estimate and discard obsolete pre-cliff burst samples.
        Subsequent low-pressure observations recover upward gradually. The
        rolling estimate can also decrease on low-pressure samples immediately.
        An exact-device rating floors effective capacity indefinitely. High IO
        pressure suspends the floor until a fresh valid sample is below the
        recovery threshold. Learning continues independently below the floor.
        Device changes never transfer the estimate or floor state.
        """
        self._device(snapshot)
        self._expire_capacity(now)
        rate, pressure = snapshot.get("disk_write_bps"), snapshot.get("io_full_psi")
        at = snapshot.get("sample_at")
        if (self.device is None or not _number(rate) or not _number(pressure) or not _number(at)
                or at > now or now - at > self.cfg["stale_s"]
                or (self._last_observation is not None
                    and at - self._last_observation < self.cfg["sample_s"])):
            return
        fresh = self._last_observation is None or at > self._last_observation
        self._last_observation = at
        if pressure >= self.cfg["io_full_max"]:
            capacity = self.capacity if self.capacity is not None else self._effective_capacity()
            self._floor_suspended = True
            self._floor_reason = "io_full_psi_at_or_above_max"
            if capacity is not None:
                self.capacity = min(capacity, rate) * self.cfg["disk_downshift_factor"]
                if self._capacity_at is None:
                    self._capacity_at = at
                self._capacity_source = "pressure_downshift"
            self._writes.clear()
            return
        # A CPU-only failure cannot erase independently valid disk pressure.
        # Floor restoration and low-pressure learning require the whole sample.
        if snapshot.get("resource_error") or pressure >= self.cfg["io_full_recover"]:
            return
        if fresh:
            self._floor_suspended = False
            self._floor_reason = "io_full_psi_below_recover"
        if rate == 0:
            return
        self._writes.append((at, rate))
        if len(self._writes) < self.cfg["disk_min_samples"]:
            return
        estimate = _percentile([value for _, value in self._writes], self.cfg["disk_capacity_quantile"])
        if self.capacity is None or estimate < self.capacity:
            self.capacity = estimate
        else:
            self.capacity += self.cfg["disk_recovery_alpha"] * (estimate - self.capacity)
        self._capacity_at = at
        self._capacity_source = "learned"

    def _blocked(self, latches, signal, value, enter, recover, pressure=False, allow_zero=False):
        if value is None:
            return False
        blocked = latches.get(signal, False)
        if pressure:
            blocked = value >= enter or (blocked and value >= recover)
        elif allow_zero:
            blocked = value < enter or (blocked and value < recover)
        else:
            blocked = value <= enter or (blocked and value <= recover)
        latches[signal] = blocked
        return blocked

    def decide(self, kind, forecast, snap, pending, now, hard_reason=None, planned_start_gib=0,
               active_vcpus=None, candidate_vcpus=None):
        """Evaluate one candidate using current signals and pending demand.

        The caller supplies each pipeline VM's ``pending_demand`` (remaining memory growth for
        the whole job; CPU, disk and scratch only until ramp) in ``pending`` and commits
        selected starts after planning the round. A failed candidate's room latch
        belongs to its class, so a large job cannot poison a small job's room.
        ``planned_start_gib`` counts only this round's earlier creates; pending
        VMs have already been charged to the separate rolling start ledger.
        """
        self._device(snap)
        self._expire_capacity(now)
        latches = self._latches.pop(kind, {})
        self._latches[kind] = latches
        while len(self._latches) > self.cfg["history_jobs"]:
            self._latches.popitem(last=False)
        required = ("mem_available_gib", "mem_psi", "cpu_psi", "cpu_idle_cores",
                    "io_full_psi", "disk_write_bps", "slice_current", "slice_raw_current",
                    "slice_high", "slice_max", "sample_at")
        missing = [key for key in required if not _number(snap.get(key))]
        demands = [forecast.get("p90", {}), *pending]
        known = all(isinstance(demand, dict) and all(_number(demand.get(key)) for key in RESOURCES)
                    for demand in demands)
        total = {key: sum(demand[key] for demand in demands) for key in RESOURCES} if known else None
        memory = total["memory_gib"] + total["scratch_gib"] if total else None
        if total and not all(_number(value) for value in (*total.values(), memory)):
            known, total, memory = False, None, None

        def room(key, demand=0, scale=1, reserve=0):
            value = snap.get(key)
            return value / scale - demand - reserve if _number(value) and demand is not None else None

        capacity = self._effective_capacity()
        ratio = None
        if total and _number(snap.get("disk_write_bps")) and capacity is not None:
            ratio = ((snap["disk_write_bps"] + total["disk_write_bps"]) / capacity
                     if capacity > 0 else self.cfg["disk_margin"])
        if ratio is not None and not _finite(ratio):
            missing.append("disk_write_ratio")
            ratio = None
        headroom = {
            "memory_gib": room("mem_available_gib", memory, reserve=self.cfg["reserve_gib"]),
            "cpu_cores": room("cpu_idle_cores", total["cpu_cores"] if total else None,
                              reserve=self.cfg["cpu_reserve_cores"]),
            "disk_write_bps": (capacity * self.cfg["disk_margin"] - snap["disk_write_bps"]
                               - total["disk_write_bps"] if ratio is not None else None),
            "slice_high_gib": (room("slice_high", memory, GIB) - snap["slice_current"] / GIB
                               if memory is not None and _number(snap.get("slice_high"))
                               and _number(snap.get("slice_current")) else None),
            "slice_raw_high_gib": (room("slice_high", memory, GIB) - snap["slice_raw_current"] / GIB
                                   if memory is not None and _number(snap.get("slice_high"))
                                   and _number(snap.get("slice_raw_current")) else None),
            "slice_max_gib": None,  # set from slice_raw_max_gib and the basis below
            "slice_raw_max_gib": (room("slice_max", memory, GIB) - snap["slice_raw_current"] / GIB
                                  if memory is not None and _number(snap.get("slice_max"))
                                  and _number(snap.get("slice_raw_current")) else None),
            "pending": {key: sum(demand[key] for demand in pending) for key in RESOURCES} if known else None,
            "candidate": deepcopy(forecast.get("p90")),
        }
        # The agents' unclaimed allowance under their ceiling: only in a snapshot whose scheduler has
        # agent_ceiling_cgroup set, so without it the headroom and every test below are unchanged.
        if "agent_unclaimed_gib" in snap:
            agent = snap.get("agent_unclaimed_gib")
            headroom["agent_ceiling_gib"] = (headroom["memory_gib"] - (agent if _number(agent) else 0)
                                             if headroom["memory_gib"] is not None else None)
        if self.cfg["memory_start_limit_gib"]:
            self.memory_starts(now)
            candidate = forecast.get("p90", {})
            charge = (candidate["memory_gib"] + candidate["scratch_gib"]
                      if all(_number(candidate.get(key)) for key in ("memory_gib", "scratch_gib")) else None)
            headroom["memory_start_gib"] = (self.cfg["memory_start_limit_gib"]
                                           - sum(previous for _, previous in self._memory_starts)
                                           - planned_start_gib - charge if charge is not None else None)
        vcpu_known = True
        if self.cfg["max_active_vcpus"]:
            active_ok = _number(active_vcpus)
            if not active_ok:
                missing.append("active_vcpus")
            cand_ok = _number(candidate_vcpus) and candidate_vcpus > 0
            if not cand_ok:
                vcpu_known = False
            headroom["candidate_vcpus"] = candidate_vcpus if cand_ok else None
            if active_ok and cand_ok:
                vcpu_room = self.cfg["max_active_vcpus"] - active_vcpus - candidate_vcpus
                if _finite(vcpu_room):
                    headroom["active_vcpus"] = vcpu_room
                else:
                    missing.append("active_vcpus")
                    headroom["active_vcpus"] = None
            else:
                headroom["active_vcpus"] = None
        slice_high_room = headroom["slice_high_gib"]
        if self.cfg["slice_high_basis"] == "raw":
            slice_high_room = (min(slice_high_room, headroom["slice_raw_high_gib"])
                               if slice_high_room is not None and headroom["slice_raw_high_gib"] is not None else None)
        # memory.max counts raw usage, page cache included, but the kernel reclaims clean
        # inactive file pages before it OOMs. On the working_set basis raw usage may pass
        # slice_max by at most that reclaimable cache: the gap raw - working set, which is
        # inactive_file less dirty and writeback pages (Sampler.working_set). That makes the
        # room equal to slice_max less the working set. A missing working set gives no
        # reclaimable credit, so the room falls back to raw. The raw basis is unchanged.
        headroom["slice_max_gib"] = headroom["slice_raw_max_gib"]
        if self.cfg["slice_high_basis"] == "working_set" and headroom["slice_raw_max_gib"] is not None:
            reclaimable = (max(0, snap["slice_raw_current"] - snap["slice_current"]) / GIB
                           if _number(snap.get("slice_current")) else 0)
            headroom["slice_max_gib"] = headroom["slice_raw_max_gib"] + reclaimable
        tests = (
            ("slice_high", slice_high_room, 0, self.cfg["slice_recover_gib"], False, False),
            ("slice_max", headroom["slice_max_gib"], 0, self.cfg["slice_recover_gib"], False, False),
            ("available_memory", headroom["memory_gib"], 0, self.cfg["memory_recover_gib"], False, False),
            ("agent_ceiling", headroom.get("agent_ceiling_gib"), 0, self.cfg["memory_recover_gib"], False, False),
            ("memory_pressure", snap.get("mem_psi"), self.cfg["memory_psi_max"], self.cfg["memory_psi_recover"], True, False),
            ("cpu_pressure", snap.get("cpu_psi"), self.cfg["cpu_psi_max"], self.cfg["cpu_psi_recover"], True, False),
            ("cpu_idle", headroom["cpu_cores"], 0, self.cfg["cpu_recover_cores"], False, False),
            ("cpu_vcpu_cap", headroom.get("active_vcpus"), 0, self.cfg["vcpu_recover_margin"], False, True),
            ("io_pressure", snap.get("io_full_psi"), self.cfg["io_full_max"], self.cfg["io_full_recover"], True, False),
            ("disk_write", ratio, self.cfg["disk_margin"], self.cfg["disk_recover_margin"], True, False),
        )
        blocked = [signal for signal, value, enter, recover, pressure, allow_zero in tests
                   if _finite(value) and self._blocked(latches, signal, value, enter, recover, pressure, allow_zero)]
        if headroom.get("memory_start_gib") is not None and headroom["memory_start_gib"] < 0:
            blocked.append("memory_start_budget")
        signal = hard_reason
        if signal is None:
            if missing or not self.device or snap.get("resource_error"):
                signal = "unknown_metrics"
            elif now < snap["sample_at"] or now - snap["sample_at"] > self.cfg["stale_s"]:
                signal = "stale_metrics"
            elif not known or not vcpu_known:
                signal = "unknown_forecast"
            elif blocked:
                # A measured resource refusal outranks an unknown disk ceiling. High IO
                # pressure suspends the rating floor and lets the learned estimate expire,
                # so naming the missing ceiling would hide the pressure that removed it;
                # the route guard reads disk_capacity_unknown as ill health and sends CI
                # to Blacksmith, io_pressure as a full server whose jobs wait.
                signal = blocked[0]
            elif capacity is None:
                # The floor is suspended host-wide, but the io_pressure latch above is per
                # class. A class first asked for in the recovery band (its warm runners
                # covered the spike) has no latch, so its refusal was named after the missing
                # ceiling. That is still this pressure episode; name it as such (the refusal
                # itself is unchanged), as seen on the server.
                pressure = snap.get("io_full_psi")
                signal = ("io_pressure" if self._floor_suspended
                          and self._floor_reason == "io_full_psi_at_or_above_max"
                          and _finite(pressure) and pressure >= self.cfg["io_full_recover"]
                          else "disk_capacity_unknown")
            elif self._last_start is not None and (now == self._last_start or now - self._last_start < self.cfg["settle_s"]):
                signal = "settle"
            else:
                signal = "headroom"
        result = {
            "allowed": signal == "headroom", "signal": signal, "headroom": headroom,
            "pending_basis": PENDING_BASIS,
            # Pending VMs charged their shape's ceiling because their own forecast is unknown.
            "pending_shape_ceiling": sum(isinstance(demand, dict) and demand.get("source") == SHAPE_CEILING
                                         for demand in pending),
            "forecast": deepcopy(forecast), "device": self.device, "device_chain": self.device_chain,
            "capacity_bps": capacity,
            **self._capacity_view(),
            "missing": missing, "blocked": blocked,
        }
        self._last_decision = result
        return deepcopy(result)

    def commit_start(self, now, memory_gib=0, pace=True):
        if pace:
            self._last_start = now
        if self.cfg["memory_start_limit_gib"]:
            self.memory_starts(now)
            self._memory_starts.append((now, memory_gib))

    def memory_starts(self, now):
        """Recent accepted requests, independent of whether their VMs still exist."""
        cutoff = now - self.cfg["memory_start_window_s"]
        while self._memory_starts and self._memory_starts[0][0] <= cutoff:
            self._memory_starts.popleft()
        return list(self._memory_starts)

    def restore_memory_starts(self, rows, now):
        if not self.cfg["memory_start_limit_gib"] or not isinstance(rows, list):
            return
        cutoff = now - self.cfg["memory_start_window_s"]
        self._memory_starts = deque(sorted((row[0], row[1]) for row in rows
                                          if isinstance(row, (list, tuple)) and len(row) == 2
                                          and all(_number(value) for value in row)
                                          and cutoff < row[0] <= now))

    def status(self, now=None):
        if now is not None:
            self._expire_capacity(now)
        view = {
            "device": self.device, "device_chain": self.device_chain,
            "capacity_bps": self._effective_capacity(),
            **self._capacity_view(),
            "capacity_samples": len(self._writes), "last_observation": self._last_observation,
            "last_start": self._last_start,
            "last_shadow_start": self._last_start,
            "blocked": {kind: [key for key, value in latches.items() if value]
                        for kind, latches in self._latches.items()},
            "decision": deepcopy(self._last_decision),
        }
        if self.cfg["memory_start_limit_gib"]:
            if now is not None:
                self.memory_starts(now)
            used = sum(charge for _, charge in self._memory_starts)
            view["memory_start_budget"] = {"limit_gib": self.cfg["memory_start_limit_gib"],
                                           "window_s": self.cfg["memory_start_window_s"],
                                           "used_gib": used, "headroom_gib": self.cfg["memory_start_limit_gib"] - used,
                                           "starts": len(self._memory_starts)}
        return view


# The pressure rules PressureRules compares, in order (see its docstring). Recorded, never enforced.
PRESSURE_RULES = ("today", "ci", "ci_host_check", "ci_floor")
# What the last two rules call a healthy host, and how many regular machines the floor allows. Only the recorded
# comparison reads these, so they are constants here and not settings:
# - available memory at least this far above reserve_gib (64 GiB with a 32 GiB reserve);
# - mean write latency of the VM disk below this. It is about 2 ms under normal load, and was 12-54 ms in a real stall;
# - fewer regular machines than this running.
RULE_MEMORY_MARGIN_GIB = 32.0
RULE_DISK_LATENCY_MS = 10.0
RULE_FLOOR_MACHINES = 3


class PressureRules:
    """What four memory and I/O pressure rules would decide on the same inputs. Measurement only.

    Host-wide pressure rises when any group on the host stalls, so another group at its own memory limit can stop CI
    machines. The rules differ only in the pressure they read; every other check (memory, CPU, slice limits, disk
    write rate, forecasts) is the live one:

    - ``today``: host-wide pressure;
    - ``ci``: the pressure of CI's own slice in its place;
    - ``ci_host_check``: ``ci``, and also refuse while the host is short of memory (``low_memory``) or the disk that
      holds the VMs is slow (``slow_vm_disk``);
    - ``ci_floor``: ``ci_host_check``, but below RULE_FLOOR_MACHINES regular machines pressure refuses nothing while
      memory and that disk are known to be healthy.

    Each pressure has its own Policy, because pressure also moves the learned disk capacity and the recovery latches.
    None of them is the live or the shadow policy, and nothing here returns to a live decision. Starts are never
    committed, so pacing (``settle``, ``memory_start_budget``) is in no rule's answer.
    """

    def __init__(self, settings):
        self.host, self.ci, self.calm = Policy(settings), Policy(settings), Policy(settings)

    def host_check(self, snap):
        """Why the host itself is short, ``unknown_metrics`` when that cannot be told, or None when it is healthy."""
        memory, latency = snap.get("mem_available_gib"), snap.get("disk_write_latency_ms")
        if _number(memory) and memory < self.host.cfg["reserve_gib"] + RULE_MEMORY_MARGIN_GIB:
            return "low_memory"
        if _number(latency) and latency >= RULE_DISK_LATENCY_MS:
            return "slow_vm_disk"
        return None if _number(memory) and _number(latency) else "unknown_metrics"

    def compare(self, candidates, snap, ci_mem_psi, ci_io_full_psi, regular_machines, pending, now, hard,
                active_vcpus=None):
        """rule -> {signal: [classes it would refuse]}; a class in none of a rule's lists would be admitted.

        ``candidates``: class -> (forecast, vCPUs) of its next VM. ``hard(kind, snap)`` is the scheduler's own
        admission check on a snapshot. Call it once per host sample.
        """
        snaps = {self.host: snap, self.ci: {**snap, "mem_psi": ci_mem_psi, "io_full_psi": ci_io_full_psi},
                 self.calm: {**snap, "mem_psi": 0.0, "io_full_psi": 0.0}}
        for policy, view in snaps.items():
            policy.observe(view, now)
        host = self.host_check(snap)
        out = {rule: {} for rule in PRESSURE_RULES}
        for kind, (forecast, vcpus) in candidates.items():
            today, ci, calm = (
                policy.decide(kind, forecast, view, pending, now, hard_reason=hard(kind, view),
                              active_vcpus=active_vcpus, candidate_vcpus=vcpus)["signal"]
                for policy, view in snaps.items())
            # A measured shortage outranks CI's own reading; an unknown one only an admission.
            checked = host if host in ("low_memory", "slow_vm_disk") or (host and ci == "headroom") else ci
            floor = calm if host is None and regular_machines < RULE_FLOOR_MACHINES else checked
            for rule, signal in zip(PRESSURE_RULES, (today, ci, checked, floor)):
                if signal != "headroom":
                    out[rule].setdefault(signal, []).append(kind)
        return out
