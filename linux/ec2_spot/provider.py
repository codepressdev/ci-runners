"""The EC2 spot capacity provider: each GitHub Actions job of its classes runs on its own single-use EC2 instance.

A capacity provider plugin (providers.py). config.json names it, and nothing else in the package uses it:

    "providers": {"plugins": [{"module": "ec2_spot", "provider": "ec2", "settings": {...}}]}

with the classes it serves marked `"provider": "ec2"` in `classes`. settings.schema.json documents every setting;
docs/ec2-spot.md is the operator's guide (IAM, launch template, networking, security model).

How a job runs:

1. plan() sees a queued, trusted job of one of its classes with no instance on the way, and launches one instance
   for it (launch(): one CreateFleet of type `instant` for one instance, spot `price-capacity-optimized`, on-demand
   when no spot pool has capacity; a class with type_order "strict" sends one spot CreateFleet per instance type,
   in list order, before its on-demand one, see type_groups). Each instance gets a random token in its user data;
   only the token's SHA-256 is kept, as an instance tag. The instance becomes one capacity provider,
   "<provider>:<instance id>", with one VM slot, and the next plan() hands that slot to the scheduler, which
   mints its JIT runner config (assign()).
2. The instance's agent (agent/agent.py) posts /host/hello with its token and gets the config, once.
3. It runs the job, posts /host/exit and powers off (InstanceInitiatedShutdownBehavior=terminate). A spot notice is
   posted to /host/interrupt first, recorded (`interrupts`) and handed to the scheduler (`ctx.interrupted`), whose
   reclaim retry (reclaim_retry.py) re-runs the job on-demand if it failed; then `on_interrupt`. A notice that
   came while no job was bound is handed over again, once, for the job GitHub gives the runner later
   (late_bound(), from tick()): that job dies with the instance just the same. An instance with a notice gets no
   runner config (/host/hello answers 403), and the reaper takes it while it has none ("interrupted_unconfigured").
4. The scheduler retires the VM (destroy() terminates the instance). The reaper terminates whatever is left: an
   instance with no config hello_timeout_s after launch (a duplicate launch for a job gets none), one
   exit_grace_s after its job ended, and one tagged for this deployment that the provider does not know. It also
   deletes per-launch launch template versions that outlived their launch (sweep_templates).

The warm pool (a class's `min_idle`, 0 by default: off). tick() keeps that many of the class's instances launched
ahead of demand, for no job (`warm`, tagged TAG_WARM), each with the class's own image and instance types. Such an
instance boots and polls /host/hello, answered 202, until plan() hands it to a queued job of its class that GitHub
confirmed (the same check a launch makes), which takes it in place of a launch of its own; the next tick launches
its replacement. An idle warm instance is recycled max_idle_s after its launch ("warm_expired"), and terminated at
once on a spot notice ("warm_interrupted"). It counts towards max_instances, and towards headroom as a start the
class can make now.

A controller that starts with no saved VM rows (a replacement controller, which has no state.json) finds the
previous controller's instances in its sweep. One that had its runner config (TAG_CONFIGURED), or whose runner
GitHub lists as busy, is running a job: it is adopted (counter `adopted`, log ec2_adopted) and left to finish, then
reaped exit_grace_s after its job ends, or once GitHub has listed its runner idle for hello_timeout_s. The rest
(booting, or never configured) are strays and are terminated.

The shared vCPU pool (the `vcpu_pool` setting, null by default: off; vcpu_pool.py keeps its numbers). Every class draws
on the account's own spot and on-demand Standard vCPU quotas instead of a max_instances of its own, which becomes an
optional cap. plan_pool() then gives room to the oldest waiting job first, whatever its class: on spot while that has
room, else on-demand, less the reserve. A job that fits neither waits, and the markets it could use are held for it
(`held`), so that younger, smaller jobs cannot keep it waiting. AWS refusing a launch for its quota is no failure: the
job waits, and the market is not asked again until usage has been read. The sweep lists the whole account, not only this
deployment, because the quotas count it.

The stall check (stalled(), stall_after_s, 300 by default, 0: off). A class that for stall_after_s has had demand
the scheduler asked plan() for, room under max_instances, no launch backoff and no launch attempt is stalled: the
scheduler logs the snapshot (scheduler_stall), answers /health 503 and exits so that systemd restarts it with fresh
state (scheduler.py's watch_stall).

A deployment changes any of this by subclassing Ec2SpotFleet in its own module and naming that module in config
(docs/ec2-spot.md, "Override hooks"). The hooks are the methods under "Override hooks" below; every launch and
every reap goes through them.

Stdlib only. All state lives on the scheduler's event loop; AWS and GitHub calls run on a worker thread, and the
/host/* routes, called on listener threads, hand their work to the loop.
"""

import asyncio
import base64
import collections
import concurrent.futures
import copy
import dataclasses
import hashlib
import hmac
import json
import math
import os
import secrets
import threading

import capacity
from ec2_spot import aws, vcpu_pool
from ec2_spot.vcpu_pool import ON_DEMAND, SPOT

TAG = "ci-runners:"
TAG_DEPLOYMENT = TAG + "deployment"  # every instance this provider launches; the reaper's scope
TAG_CLASS = TAG + "class"
TAG_JOB = TAG + "job"  # the job the instance was launched for (a demand key when the scheduler names no job)
TAG_MARKET = TAG + "market"  # spot | on-demand, as launched
TAG_TOKEN = TAG + "token-sha256"  # SHA-256 of the instance's token, so a restarted scheduler can check it
TAG_CONFIGURED = TAG + "configured"  # set (to the epoch second) once the instance has had its runner config
TAG_INTERRUPTED = TAG + "interrupted"  # set once the instance posted a spot interruption notice
TAG_NOTICE_JOB = TAG + "notice-job"  # the job a spot notice was handed to the scheduler for (late binding included)
TAG_WARM = TAG + "warm"  # "true" on a warm pool instance, launched for no job (a class's min_idle)
# CreateFleet error codes that mean "no capacity in this pool", which falls back to on-demand.
CAPACITY_ERRORS = frozenset({
    "InsufficientInstanceCapacity", "InsufficientCapacity", "InsufficientHostCapacity", "UnfulfillableCapacity",
    "MaxSpotInstanceCountExceeded", "SpotMaxPriceTooLow", "InsufficientFreeAddressesInSubnet",
})
LIVE_STATES = ("pending", "running")
GONE_STATES = ("shutting-down", "terminated", "stopping", "stopped")

# Settings and their defaults. settings.schema.json documents each; ec2_spot_test checks the two agree.
DEFAULTS = {
    "region": None,  # required
    "deployment": None,  # required: the TAG_DEPLOYMENT value
    "controller_url": None,  # required: what instances call for /host/* (the private proxy)
    "endpoint_url": None,
    "credentials": "imds",
    "launch_template_id": None,
    "launch_template_version": "$Default",
    "image_id": None,
    "arch": None,
    "subnets": [],
    "hello_timeout_s": 600,
    "exit_grace_s": 300,
    "sweep_s": 30,
    "describe_grace_s": 120,
    "template_sweep_s": 300,
    "template_version_max_age_s": 900,
    "forget_after_s": 3600,
    "launch_backoff_s": 60,
    "unhealthy_after_s": 300,
    "stall_after_s": 300,
    "failure_threshold": 3,
    "confirm_webhook_jobs": True,
    "on_demand_fallback": True,
    "aws_attempts": 5,
    "aws_retry_s": 0.5,
    "aws_timeout_s": 30,
    "tags": {},
    "agent": {},
    "vcpu_pool": None,
    "classes": {},
}
CLASS_DEFAULTS = {
    "max_instances": 10,
    "instance_types": [],
    "vcpus": None,
    "memory_mib": None,
    "subnets": None,
    "launch_template_id": None,
    "launch_template_version": None,
    "image_id": None,
    "arch": None,
    "tools": False,
    "tags": {},
    "min_idle": 0,
    "max_idle_s": 1800,
    "type_order": "any",
}
# A class's type_order: "any" lets AWS pick among its instance types (one CreateFleet, price-capacity-optimized);
# "strict" tries them on spot one at a time in list order, then on-demand with "prioritized" (type_groups).
TYPE_ORDERS = ("any", "strict")
NUMBERS = ("hello_timeout_s", "exit_grace_s", "sweep_s", "describe_grace_s", "template_sweep_s",
           "template_version_max_age_s", "forget_after_s", "launch_backoff_s", "unhealthy_after_s", "stall_after_s",
           "aws_retry_s", "aws_timeout_s")
VERSION_PREFIX = "ci-runners launch "  # + deployment: the VersionDescription of every per-launch template version
# GitHub's job API can lag the webhook that announced a job by a second or two, answering 404 meanwhile. A job read
# back as not found is read again after each of these delays (seconds, from the previous read) before it is held for
# launch_backoff_s: the plan pass that follows each delay (the scheduler plans every tick) reads it again.
CONFIRM_RECHECK_S = (1, 2, 4, 8)
# The most surplus launches (a second launch for a job that already has an instance) one job may cause while it is
# queued, whatever the reason: past it, no launch is started for that job again until it leaves the queue.
SURPLUS_CAP_PER_JOB = 2
# The agent's own hello_deadline_s when the `agent` settings name none (agent/agent.py's DEFAULTS).
AGENT_HELLO_DEADLINE_S = 900


class SettingsError(ValueError):
    """A refused settings object; `code` names the problem (the scheduler refuses to start: plugin_invalid)."""

    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code


def parse_pool(raw):
    """The `vcpu_pool` setting with its defaults filled in, checked. None: no pool."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SettingsError("ec2_invalid_setting", "vcpu_pool must be an object or null")
    unknown = sorted(set(raw) - set(vcpu_pool.DEFAULTS))
    if unknown:
        raise SettingsError("ec2_unknown_setting", f"vcpu_pool: unknown settings {unknown}")
    parsed = {**vcpu_pool.DEFAULTS, **raw}
    reserve, refresh = parsed["on_demand_reserve_vcpus"], parsed["quota_refresh_s"]
    if isinstance(reserve, bool) or not isinstance(reserve, int) or reserve < 0:
        raise SettingsError("ec2_invalid_setting", "vcpu_pool.on_demand_reserve_vcpus must be an integer >= 0")
    if isinstance(refresh, bool) or not isinstance(refresh, (int, float)) or refresh <= 0:
        raise SettingsError("ec2_invalid_setting", "vcpu_pool.quota_refresh_s must be a number > 0")
    for key in ("spot_quota_code", "on_demand_quota_code"):
        if not isinstance(parsed[key], str) or not parsed[key]:
            raise SettingsError("ec2_invalid_setting", f"vcpu_pool.{key} must be a quota code")
    if parsed["endpoint_url"] is not None and not isinstance(parsed["endpoint_url"], str):
        raise SettingsError("ec2_invalid_setting", "vcpu_pool.endpoint_url must be a URL or null")
    return parsed


def class_vcpus(entry):
    """The vCPUs one instance of a class may take: its largest instance type's, else its `vcpus`. A type whose name
    does not say counts for the class's `vcpus`, or vcpu_pool.UNKNOWN_VCPUS."""
    unknown = entry["vcpus"] or vcpu_pool.UNKNOWN_VCPUS
    return max((aws.instance_vcpus(kind) or unknown for kind in entry["instance_types"]), default=unknown)


def launch_window_s(settings):
    """Twice the longest one CreateFleet can take with its retries: a per-launch template version younger than
    this may still be in use, so the sweep must not delete it (the factor covers clock skew with EC2)."""
    attempts = settings["aws_attempts"]
    backoff = sum(settings["aws_retry_s"] * 2 ** attempt for attempt in range(attempts))
    return 2 * (attempts * settings["aws_timeout_s"] + backoff)


def parse_settings(raw, class_names):
    """The plugin's settings with defaults filled in, checked. `class_names`: the registry classes of this provider."""
    raw = dict(raw or {})
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise SettingsError("ec2_unknown_setting", f"unknown settings {unknown}")
    settings = {**copy.deepcopy(DEFAULTS), **copy.deepcopy(raw)}
    for key in ("region", "deployment", "controller_url"):
        if not isinstance(settings[key], str) or not settings[key]:
            raise SettingsError("ec2_missing_setting", f"{key} is required")
    if settings["credentials"] not in ("imds", "env"):
        raise SettingsError("ec2_invalid_setting", "credentials must be imds or env")
    for key in NUMBERS:
        if isinstance(settings[key], bool) or not isinstance(settings[key], (int, float)) or settings[key] < 0:
            raise SettingsError("ec2_invalid_setting", f"{key} must be a number >= 0")
    for key in ("failure_threshold", "aws_attempts"):
        if isinstance(settings[key], bool) or not isinstance(settings[key], int) or settings[key] < 1:
            raise SettingsError("ec2_invalid_setting", f"{key} must be an integer >= 1")
    floor = launch_window_s(settings)
    if settings["template_version_max_age_s"] < floor:
        raise SettingsError("ec2_invalid_setting", f"template_version_max_age_s must be >= {floor:g}: the longest "
                            "a launch can hold its template version (aws_attempts calls of aws_timeout_s, their "
                            "backoff, and as much again for clock skew)")
    for key in ("confirm_webhook_jobs", "on_demand_fallback"):
        if not isinstance(settings[key], bool):
            raise SettingsError("ec2_invalid_setting", f"{key} must be true or false")
    for key in ("tags", "agent"):
        if not isinstance(settings[key], dict):
            raise SettingsError("ec2_invalid_setting", f"{key} must be an object")
    if settings["arch"] is not None and settings["arch"] not in aws.ARCHES:
        raise SettingsError("ec2_invalid_setting", f"arch must be one of {list(aws.ARCHES)} or null")
    settings["vcpu_pool"] = parse_pool(settings["vcpu_pool"])
    classes = settings["classes"]
    if not isinstance(classes, dict):
        raise SettingsError("ec2_invalid_setting", "classes must be an object")
    missing = [name for name in class_names if name not in classes]
    extra = [name for name in classes if name not in class_names]
    if missing or extra:
        raise SettingsError("ec2_class_mismatch", f"settings.classes must name exactly this provider's classes "
                                                  f"(missing {missing}, not this provider's {extra})")
    parsed = {}
    for name, entry in classes.items():
        entry = dict(entry or {})
        unknown = sorted(set(entry) - set(CLASS_DEFAULTS))
        if unknown:
            raise SettingsError("ec2_unknown_setting", f"classes.{name}: unknown settings {unknown}")
        uncapped = settings["vcpu_pool"] is not None and "max_instances" not in entry  # None: the pool alone limits it
        entry = {**copy.deepcopy(CLASS_DEFAULTS), **entry, **({"max_instances": None} if uncapped else {})}
        own_image = entry["image_id"] is not None
        for key in ("launch_template_id", "launch_template_version", "image_id"):
            if entry[key] is None:
                entry[key] = settings[key]
        if entry["subnets"] is None:
            entry["subnets"] = list(settings["subnets"])
        if not entry["launch_template_id"]:
            raise SettingsError("ec2_missing_setting", f"classes.{name}: no launch_template_id")
        if not entry["subnets"]:
            raise SettingsError("ec2_missing_setting", f"classes.{name}: no subnets")
        if not uncapped and (not isinstance(entry["max_instances"], int) or isinstance(entry["max_instances"], bool)
                             or entry["max_instances"] < 0):
            raise SettingsError("ec2_invalid_setting", f"classes.{name}.max_instances must be an integer >= 0")
        if not entry["instance_types"] and not entry["vcpus"]:
            raise SettingsError("ec2_missing_setting", f"classes.{name}: name instance_types or vcpus (and memory_mib)")
        if not isinstance(entry["min_idle"], int) or isinstance(entry["min_idle"], bool) or entry["min_idle"] < 0:
            raise SettingsError("ec2_invalid_setting", f"classes.{name}.min_idle must be an integer >= 0")
        if not uncapped and entry["min_idle"] > entry["max_instances"]:
            raise SettingsError("ec2_invalid_setting", f"classes.{name}.min_idle ({entry['min_idle']}) must be at "
                                                       f"most its max_instances ({entry['max_instances']})")
        if (isinstance(entry["max_idle_s"], bool) or not isinstance(entry["max_idle_s"], (int, float))
                or entry["max_idle_s"] <= 0):
            raise SettingsError("ec2_invalid_setting", f"classes.{name}.max_idle_s must be a number > 0")
        if entry["type_order"] not in TYPE_ORDERS:
            raise SettingsError("ec2_invalid_setting", f"classes.{name}.type_order must be one of {list(TYPE_ORDERS)}")
        if entry["type_order"] == "strict" and not entry["instance_types"]:
            raise SettingsError("ec2_invalid_setting", f"classes.{name}: type_order strict needs instance_types (an "
                                                       "order to follow), not vcpus and memory_mib")
        entry["arch"] = class_arch(name, entry, settings, own_image)
        other = [kind for kind in entry["instance_types"] if not aws.standard_family(kind)]
        if settings["vcpu_pool"] is not None and other:
            raise SettingsError("ec2_pool_family", f"classes.{name}: vcpu_pool counts the Standard vCPU quotas, and "
                                                   f"{other} have a quota of their own")
        parsed[name] = entry
    settings["classes"] = parsed
    return settings


def class_arch(name, entry, settings, own_image):
    """The class's architecture, checked against its instance types and its image. An `arch` set on the class or at
    the top level is the image's: every instance type must run it, and a class whose arch differs from the top-level
    one needs an image_id of its own when the top level names one. With neither set, the instance types must agree
    with one another (one image runs on one architecture), and the class takes theirs, else x86_64. An instance type
    whose architecture aws.instance_arch cannot read is refused either way."""
    arch = entry["arch"]
    if arch is not None and arch not in aws.ARCHES:
        raise SettingsError("ec2_invalid_setting", f"classes.{name}.arch must be one of {list(aws.ARCHES)} or null")
    deployment_arch = settings["arch"] or aws.X86_64
    if arch is not None and arch != deployment_arch and not own_image and settings["image_id"]:
        raise SettingsError("ec2_arch_mismatch", f"classes.{name}: arch {arch}, but it has no image_id of its own and "
                                                 f"the top-level image_id is {deployment_arch}")
    wanted = arch or settings["arch"]
    types = {kind: aws.instance_arch(kind) for kind in entry["instance_types"]}
    for kind, found in types.items():
        if found is None:
            raise SettingsError("ec2_arch_unknown", f"classes.{name}: instance type {kind} is not a family the "
                                                    "provider knows the architecture of (aws.instance_arch)")
        if wanted is not None and found != wanted:
            raise SettingsError("ec2_arch_mismatch", f"classes.{name}: instance type {kind} is {found}, not the "
                                                     f"class's arch {wanted}")
    if wanted is not None:
        return wanted
    seen = {}
    for kind, found in types.items():
        seen.setdefault(found, kind)
    if len(seen) > 1:
        raise SettingsError("ec2_arch_mismatch", f"classes.{name}: instance_types mix architectures ("
                                                 + ", ".join(f"{kind} is {found}" for found, kind in sorted(seen.items()))
                                                 + "); one image runs on one architecture, so split them into classes")
    return next(iter(seen), aws.X86_64)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


@dataclasses.dataclass(eq=False)
class Instance:
    """One EC2 instance of this deployment, as the provider knows it. Hooks read these fields; only the provider
    writes them."""

    id: str
    class_: str | None
    job_id: int | str | None  # the job it was launched for (TAG_JOB)
    launched_at: float
    market: str | None = None
    token_hash: str | None = dataclasses.field(default=None, repr=False)
    known: bool = True  # False: tagged for this deployment, but neither launched nor restored by this provider
    synced: bool = True  # a restored instance's tags have been read back (reap_policy waits for it)
    restored: bool = False
    # Found by the sweep running a job for a previous controller (no saved VM row): kept until its job ends. The
    # scheduler never sees it (no Machine), so the fleet alone reaps it.
    adopted: bool = False
    runner_idle_since: float | None = None  # an adopted instance's runner listed by GitHub as not busy, since
    handed: bool = False  # its slot went to the scheduler (plan)
    created: bool = False  # the scheduler created its VM (create)
    surplus: bool = False  # a second launch for a job that already has one: never handed, never configured
    warm: bool = False  # launched for no job, to wait for one (the class's min_idle)
    handed_at: float | None = None  # when plan() handed its slot to the scheduler
    hello_at: float | None = None  # the first /host/hello
    configured_at: float | None = None  # its runner config was handed out
    exited_at: float | None = None
    exit: dict | None = None
    job_done_at: float | None = None  # its runner's job ended (an exit, or the scheduler saw the job complete)
    interrupted_at: float | None = None
    notice_job: int | None = None  # the job its spot notice was handed to the scheduler for (TAG_NOTICE_JOB)
    state: str = "pending"  # EC2's state as last seen; "gone" once terminated
    gone_at: float | None = None
    reason: str | None = None  # why it was terminated
    terminating: bool = False
    instance_type: str | None = None
    private_ip: str | None = None
    jit: str | None = dataclasses.field(default=None, repr=False)

    @property
    def gone(self):
        return self.state == "gone"


class Machine(capacity.CapacityProvider):
    """One instance as a capacity provider, "<provider>:<instance id>", with one VM slot: the VM is the instance."""

    def __init__(self, fleet, instance):
        self.fleet, self.instance = fleet, instance
        self.name = fleet.name_of(instance)

    def classes(self):
        return (self.instance.class_,)

    def supports_tools(self, kind):
        return bool(self.fleet.settings["classes"].get(kind, {}).get("tools"))

    async def create(self, kind, scratch=None, tools=False):
        instance = self.instance
        if instance.gone or instance.terminating or instance.created or kind != instance.class_:
            raise capacity.ProviderError("capacity", self.name)
        instance.created = True
        return {"vm": instance.id, "runner_name": self.fleet.ctx.runner_prefix + instance.id,
                "tools_ready": bool(tools and self.supports_tools(kind))}

    async def assign(self, vm, jit_config):
        if self.instance.gone or self.instance.terminating:
            raise capacity.ProviderError("host_lost", self.name)
        self.instance.jit = jit_config
        return {}

    async def destroy(self, vm):
        await self.fleet.terminate(self.instance, "destroyed")
        return {"vm": vm.id, "gone": True}

    async def list(self):
        return set() if self.instance.gone else {self.instance.id}

    async def metrics(self):
        return {"vms": [], "recent": []}

    def usage(self, vm):
        return {"rss_peak": None, "disk_written": None}

    def health(self):
        instance = self.instance
        return {"class": instance.class_, "state": instance.state, "market": instance.market,
                "configured": instance.configured_at is not None, "interrupted": instance.interrupted_at is not None}


class Ec2SpotFleet:
    """The fleet providers.py's contract asks for, over single-use EC2 instances. Subclass it to override a hook."""

    request_timeout_s = 30.0
    confirm_recheck_s = CONFIRM_RECHECK_S  # a subclass may set its own schedule
    surplus_cap_per_job = SURPLUS_CAP_PER_JOB

    def __init__(self, ctx, ec2=None, env=None, quotas=None):
        self.ctx = ctx
        self.clock = ctx.clock
        self.settings = parse_settings(ctx.settings, ctx.classes.of_provider(ctx.provider))
        self.ec2 = ec2 if ec2 is not None else self.make_client(os.environ if env is None else env)
        # The shared vCPU pool, or None. held: what plan() last kept room for, {"key", "class", "job_id", "vcpus",
        # "markets"}, or None. spot_dry: class -> no spot request before (spot had no capacity, on-demand no room).
        self.pool = vcpu_pool.VcpuPool(self.settings["vcpu_pool"]) if self.settings["vcpu_pool"] is not None else None
        self.quotas = quotas
        if self.pool is not None and quotas is None:
            self.quotas = self.make_quotas_client(os.environ if env is None else env)
        self.vcpus = {name: class_vcpus(entry) for name, entry in self.settings["classes"].items()}
        self.held = None
        self.lost = {}  # token hash -> {"market", "vcpus", "at"}: launches that failed and may have run all the same
        self.spot_dry = collections.defaultdict(float)
        self.too_large = set()  # classes whose instances the limits can never fit, as last logged
        self.executor = concurrent.futures.ThreadPoolExecutor(8, thread_name_prefix="ec2")
        self.instances = {}  # instance id -> Instance this provider launched or restored
        self.strays = {}  # instance id -> Instance tagged for this deployment and unknown to it
        self.pending = {}  # token hash -> {"class_", "job_id", "at"}: launches not answered yet (with the pool on,
        # also the "market" and "vcpus" each one claims)
        self.by_job = {}  # job id -> instance id of the one instance that serves it
        self.confirmed = set()  # job ids the GitHub API confirmed
        self.refused = {}  # job id -> when it may be confirmed again
        self.not_found = collections.Counter()  # job id -> GitHub reads in a row that found no such job
        self.surplus_by_job = collections.Counter()  # job id -> surplus launches while it is queued
        self.confirming_held = set()  # job ids read back because the pool holds room for them (confirm_held)
        self.confirming = set()  # job ids read back from GitHub for a warm instance (start_confirm), not answered yet
        self.backoff_until = collections.defaultdict(float)  # class -> no launch before
        self.missed_until = collections.defaultdict(float)  # class -> until when a capacity miss holds its launches
        # class -> (launches in a row that failed (not for capacity), when the first did, when the last did)
        self.class_failures = {}
        self.interrupts = collections.deque(maxlen=1000)  # the spot notices, newest last (each also to ctx.interrupted)
        self.full_at = {}  # class -> when plan() last held a launch back only because a limit was reached (full_age_s)
        self.full_by_pool = {}  # class -> whether that limit was the shared pool's, not its own max_instances
        self.counters = collections.Counter()
        self.tasks = set()
        self.next_sweep = 0.0
        self.sweeping = False
        self.next_template_sweep = 0.0
        self.template_sweeping = False
        self.used_templates = set()  # launch template ids a launch made a version of (a hook may name its own)
        self.last_sweep_ok = None
        self.runner_list_failed = False  # the last sweep's read of GitHub's runner listing failed
        self.last_sweep_error = None  # (code, at)
        self.last_error = None  # {"code", "detail", "at", "where"}
        self.failure_streak = 0  # launches in a row that failed (not for capacity)
        self.capacity_streak = 0  # launches in a row that found no capacity in any market
        self.last_github_error = None  # {"code", "detail", "at", "where"}: the last failed read of GitHub
        # The stall check (stalled()). wanted: {class: count} the scheduler asked for in this pass's plan(), cleared
        # by tick(). last_attempt: class -> {"at", "outcome"}, the last launch attempt (started, or a confirm, a
        # launch or a refusal answered) or hand-over. quiet_since: class -> since when it has had demand, room, no
        # backoff and no attempt.
        self.wanted = {}
        self.oldest = {}  # class -> since when it waits, as the last plan() was told
        self.last_attempt = {}
        self.quiet_since = {}
        self.class_errors = {}  # class -> {"code", "detail", "at"}: its last failed launch, capacity miss or confirm
        self.started_at = self.clock()

    def make_client(self, env):
        return self.aws_client(aws.Ec2, env, self.settings["endpoint_url"])

    def make_quotas_client(self, env):
        return self.aws_client(aws.ServiceQuotas, env, self.settings["vcpu_pool"]["endpoint_url"])

    def aws_client(self, client, env, endpoint):
        s = self.settings
        credentials = aws.EnvCredentials(env) if s["credentials"] == "env" else aws.ImdsCredentials()
        return client(s["region"], credentials, endpoint=endpoint, attempts=s["aws_attempts"],
                      retry_s=s["aws_retry_s"], timeout=s["aws_timeout_s"])

    # ------------------------------------------------------------ override hooks

    def market_for(self, job):
        """"spot" or "on-demand" for a launch for `job` (a scheduler.Job, or None). Default: on-demand for a job the
        scheduler marks as a retry (`job.retry`, set by the reclaim retry), spot otherwise."""
        return ON_DEMAND if job is not None and getattr(job, "retry", False) else SPOT

    def instance_tags(self, job, class_):
        """{key: value} tags for an instance launched for `job` of `class_`. Default: the settings' `tags`, the
        class's `tags`, a Name, and the deployment, class and job tags. The provider always sets TAG_DEPLOYMENT,
        TAG_CLASS, TAG_MARKET and TAG_TOKEN itself after this hook: the reaper and a restart depend on them."""
        s = self.settings
        return {**s["tags"], **s["classes"][class_]["tags"],
                "Name": f"{s['deployment']}-{class_}",
                TAG_DEPLOYMENT: s["deployment"], TAG_CLASS: class_, TAG_JOB: self.job_key(job)}

    def user_data(self, instance_token, class_):
        """The instance's user data (text; the provider base64-encodes it). Default: the JSON the agent reads
        (agent/agent.py): controller URL, token, class and the `agent` settings. A class with a warm pool
        (min_idle) also gets a hello_deadline_s long enough for an idle wait of max_idle_s, then hello_timeout_s."""
        agent = dict(self.settings["agent"])
        cls = self.settings["classes"].get(class_) or {}
        if cls.get("min_idle"):
            agent["hello_deadline_s"] = max(agent.get("hello_deadline_s", AGENT_HELLO_DEADLINE_S),
                                            cls["max_idle_s"] + self.settings["hello_timeout_s"])
        return json.dumps({"v": 1, "controller_url": self.settings["controller_url"], "token": instance_token,
                           "class": class_, **agent}, sort_keys=True)

    def type_groups(self, class_, market):
        """The CreateFleet requests one launch of `class_` sends in `market`, in the order they are tried: a list
        with one item per request, each a list of instance types for launch_request's `instance_types`, or None
        for one request over the class's own types (or vcpus and memory_mib). The next request is sent only when
        every error of the one before is a capacity error (CAPACITY_ERRORS); any other error fails the launch at
        once. Default: [None], one request, except for a class with type_order "strict" on spot: one request per
        instance type, in the class's list order ([[first], [second], ...]). A strict class's on-demand launch
        stays one request: launch_request makes it "prioritized" in list order."""
        cls = self.settings["classes"][class_]
        if market == SPOT and cls["type_order"] == "strict":
            return [[kind] for kind in cls["instance_types"]]
        return [None]

    def launch_request(self, job, class_, market, instance_types=None):
        """The launch for `job` of `class_` in `market`: {"template": {LaunchTemplateId, SourceVersion},
        "template_data": LaunchTemplateData names for the per-launch template version, "fleet": CreateFleet
        parameters as nested EC2 names}. The provider adds the user data to template_data, and to "fleet" the
        version's LaunchTemplateSpecification and its own tags (instance_tags' doc). `instance_types`, one group
        from type_groups, limits the request to those types, over every subnet of the class; the provider passes
        it only for a group that is not None, so an override that takes no `instance_types` keeps working for a
        class whose type_order is "any". A class with type_order "strict" asks on-demand with "prioritized", each
        type's Priority its place in the list (0 first), so EC2 launches the first type it can."""
        cls = self.settings["classes"][class_]
        base = {"SubnetId": None, **({"ImageId": cls["image_id"]} if cls["image_id"] else {})}
        types = cls["instance_types"] if instance_types is None else list(instance_types)
        strict_on_demand = cls["type_order"] == "strict" and market == ON_DEMAND
        if types:
            overrides = [{**base, "SubnetId": subnet, "InstanceType": kind,
                          **({"Priority": priority} if strict_on_demand else {})}
                         for priority, kind in enumerate(types) for subnet in cls["subnets"]]
        else:
            requirements = {"VCpuCount": {"Min": cls["vcpus"], "Max": cls["vcpus"]},
                            "MemoryMiB": {"Min": cls["memory_mib"] or cls["vcpus"] * 2048}}
            overrides = [{**base, "SubnetId": subnet, "InstanceRequirements": requirements}
                         for subnet in cls["subnets"]]
        capacity_type = ON_DEMAND if market == ON_DEMAND else SPOT
        tags = [{"Key": key, "Value": str(value)} for key, value in self.instance_tags(job, class_).items()]
        return {
            "template": {"LaunchTemplateId": cls["launch_template_id"],
                         "SourceVersion": cls["launch_template_version"]},
            "template_data": {"InstanceInitiatedShutdownBehavior": "terminate"},
            "fleet": {
                "Type": "instant",
                "TargetCapacitySpecification": {
                    "TotalTargetCapacity": 1, "DefaultTargetCapacityType": capacity_type,
                    ("SpotTargetCapacity" if capacity_type == SPOT else "OnDemandTargetCapacity"): 1},
                "SpotOptions": {"AllocationStrategy": "price-capacity-optimized"},
                "OnDemandOptions": {"AllocationStrategy": "prioritized" if strict_on_demand else "lowest-price"},
                "LaunchTemplateConfigs": [{"Overrides": overrides}],
                "TagSpecification": [{"ResourceType": "instance", "Tag": tags},
                                     {"ResourceType": "volume", "Tag": tags}],
            },
        }

    def on_interrupt(self, instance, job):
        """A spot interruption notice from `instance`, running `job` (a scheduler.Job, or None when the scheduler
        has bound none). Already recorded in `interrupts` when this is called. Default: nothing more."""

    def reap_policy(self, instance, now):
        """Why to terminate `instance` now (a short reason code), or None to keep it. Called every tick for every
        instance the provider holds, and for every stray. Default: a stray at once ("unknown"); one with no
        runner config hello_timeout_s after launch ("hello_timeout"); one exit_grace_s after its job ended
        ("exit_grace"); an adopted one whose runner GitHub has listed as not busy for hello_timeout_s
        ("adopted_idle"). A restored instance waits until its tags have been read back, and is never reaped for
        hello_timeout: its configured tag may have been lost, so a missing one does not prove it never had its
        config (the scheduler retires a restored VM whose runner never comes online). An idle warm instance (not
        handed yet): at once after a spot notice ("warm_interrupted"); hello_timeout_s after launch with no hello
        ("hello_timeout"); its class's max_idle_s after launch ("warm_expired"). A handed warm instance's
        hello_timeout_s counts from when it was handed. Any other instance with a spot notice and no runner config
        yet, at once ("interrupted_unconfigured"): /host/hello refuses it, and the job it was launched for gets a
        launch of its own. A restored one is left for the same reason as for hello_timeout."""
        if not instance.known:
            return "unknown"
        if not instance.synced:
            return None
        s = self.settings
        if instance.warm and not instance.handed:
            if instance.interrupted_at is not None:
                return "warm_interrupted"
            if instance.hello_at is None and now - instance.launched_at >= s["hello_timeout_s"]:
                return "hello_timeout"
            cls = s["classes"].get(instance.class_)
            if cls is not None and now - instance.launched_at >= cls["max_idle_s"]:
                return "warm_expired"
            return None
        if instance.interrupted_at is not None and instance.configured_at is None and not instance.restored:
            return "interrupted_unconfigured"
        if (instance.adopted and instance.runner_idle_since is not None
                and now - instance.runner_idle_since >= s["hello_timeout_s"]):
            return "adopted_idle"
        since = instance.handed_at if instance.warm and instance.handed_at is not None else instance.launched_at
        if (instance.configured_at is None and not instance.restored
                and now - since >= s["hello_timeout_s"]):
            return "hello_timeout"
        if instance.job_done_at is not None and now - instance.job_done_at >= s["exit_grace_s"]:
            return "exit_grace"
        return None

    # ------------------------------------------------------------- helpers

    def name_of(self, instance):
        return f"{self.ctx.provider}:{instance.id}"

    @staticmethod
    def job_key(job):
        return "demand" if job is None else str(job.id)

    def log(self, event, **fields):
        self.ctx.log("ec2_" + event, **fields)

    def spawn(self, coro):
        task = self.ctx.loop.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def settle(self):
        """Wait for every task the fleet started (tests and shutdown)."""
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
            # A gather of tasks that are all done completes without yielding, so let their discard callbacks run.
            await asyncio.sleep(0)

    async def blocking(self, fn, *args):
        return await self.ctx.loop.run_in_executor(self.executor, fn, *args)

    def note_error(self, where, error):
        code = getattr(error, "code", None) or type(error).__name__
        self.last_error = {"code": code, "detail": str(error)[:300], "at": self.clock(), "where": where}
        self.counters[f"aws_error_{where}"] += 1
        self.log("aws_error", where=where, code=code, detail=str(error)[:300])

    def note_github_error(self, where, error):
        code = getattr(error, "status", None) or getattr(error, "code", None) or type(error).__name__
        self.last_github_error = {"code": code, "detail": str(error)[:300], "at": self.clock(), "where": where}

    def note_attempt(self, class_, outcome):
        """A launch attempt for `class_` (one started, or a confirm or a launch answered, a refusal included) or a
        hand-over: the class is not stalled (stalled())."""
        now = self.clock()
        self.last_attempt[class_] = {"at": now, "outcome": outcome}
        self.quiet_since[class_] = now

    def jobs(self):
        return list(self.ctx.jobs()) if self.ctx.jobs is not None else None

    def bound(self, jobs):
        """instance id -> the scheduler job its runner took."""
        return {job.vm.id: job for job in jobs or () if getattr(job, "vm", None) is not None}

    def runner_name(self, instance_id):
        return self.ctx.runner_prefix + instance_id

    @staticmethod
    def named(jobs):
        """runner name -> the scheduler job that runner took."""
        return {job.runner_name: job for job in jobs or () if getattr(job, "runner_name", None)}

    def job_of(self, instance, jobs, bound=None, named=None):
        """The scheduler job `instance`'s runner took: by its VM, else by its runner's name (an adopted instance
        has no VM). None when the scheduler has seen none."""
        job = (self.bound(jobs) if bound is None else bound).get(instance.id)
        if job is None:
            job = (self.named(jobs) if named is None else named).get(self.runner_name(instance.id))
        return job

    def active(self, class_):
        return [i for i in self.instances.values() if i.class_ == class_ and not i.gone]

    def inflight(self, class_, warm=None):
        """Launches of `class_` not answered yet (only the warm ones, or only the others, when `warm` says)."""
        return sum(1 for launch in self.pending.values()
                   if launch["class_"] == class_ and (warm is None or launch["warm"] == warm))

    def cap_room(self, class_, inflight=True):
        """Instances the class's own max_instances still allows, launches on the way counted (`inflight`); math.inf for
        a class without one, which only the shared pool allows."""
        most = self.settings["classes"][class_]["max_instances"]
        if most is None:
            return math.inf
        return most - len(self.active(class_)) - (self.inflight(class_) if inflight else 0)

    def note_full(self, class_, now, by_pool):
        """Demand for the class that would launch now if there were room waits only because a limit was reached: the
        shared pool's, or its max_instances."""
        if self.live(class_):
            self.full_at[class_], self.full_by_pool[class_] = now, by_pool

    def idle(self, class_):
        """The class's warm instances that wait for a job: not handed, and no spot notice."""
        return [i for i in self.active(class_)
                if i.warm and not i.handed and not i.terminating and i.interrupted_at is None]

    def needs_confirm(self, job):
        """Whether `job` must be read back from GitHub (confirm) before an instance is launched or handed for it."""
        return not (job is None or not self.settings["confirm_webhook_jobs"]
                    or getattr(self.ctx.cfg, "polling", False) or job.id in self.confirmed or self.ctx.github is None)

    # ---------------------------------------------------------------- the contract

    def tick(self, now):
        self.wanted = {}  # this pass's plan() says it again, if the scheduler still wants runners
        waited, self.held = self.held is not None, None  # and this
        jobs = self.jobs()
        bound, named = self.bound(jobs), self.named(jobs)
        for instance in self.instances.values():
            job = self.job_of(instance, jobs, bound, named)
            if instance.job_done_at is None and job is not None and job.status == "completed":
                instance.job_done_at = now
            if job is not None:
                self.late_bound(instance, job)
        for instance in [*self.instances.values(), *self.strays.values()]:
            if instance.gone or instance.terminating:
                continue
            reason = self.reap_policy(instance, now)
            if reason:
                self.counters[f"reaped_{reason}"] += 1
                self.log("reap", instance=instance.id, reason=reason, job=instance.job_id)
                instance.terminating = True  # now, so that this pass's plan() never hands it over
                self.spawn(self.terminate_quietly(instance, reason))
        for table in (self.instances, self.strays):
            for instance_id, instance in list(table.items()):
                if instance.gone and now - instance.gone_at >= self.settings["forget_after_s"]:
                    del table[instance_id]
                    self.ctx.providers.pop(self.name_of(instance), None)
        if jobs is not None:
            queued = {job.id for job in jobs if job.status == "queued"}
            self.confirmed &= queued
            for table in (self.not_found, self.surplus_by_job):
                for job_id in [job_id for job_id in table if job_id not in queued]:
                    del table[job_id]
        for job_id, until in list(self.refused.items()):
            if now >= until:
                del self.refused[job_id]
        if self.pool is not None and self.pool.quota_due(now):
            self.pool.reading_quota, self.pool.quota_tried_at = True, now
            self.spawn(self.read_quotas())
        for token_hash, claim in list(self.lost.items()):
            if now >= claim["at"] + vcpu_pool.LOST_CLAIM_S:
                del self.lost[token_hash]
        if not self.sweeping and (now >= self.next_sweep or (self.pool is not None and self.pool.reread_due(
                now, self.lost or (waited and any(
                    i.gone for i in map(self.instances.get, self.pool.counted) if i is not None))))):
            self.sweeping = True
            self.spawn(self.sweep())
        if not self.template_sweeping and now >= self.next_template_sweep:
            self.template_sweeping = True
            self.spawn(self.sweep_templates())
        self.top_up(now)

    def top_up(self, now):
        """Launch warm instances (for no job) until each class with a min_idle has that many idle or on the way,
        within max_instances and outside the class's launch backoff. With the shared pool on, only with the vCPUs no
        waiting job needs."""
        rooms = None
        if self.pool is not None and any(cls["min_idle"] for cls in self.settings["classes"].values()):
            if not self.pool.ready:
                return
            waiting = [(self.job_order(job), job.kind, job) for job in self.unserved(
                       [job for job in self.jobs() or () if job.status == "queued" and job.trusted
                        and job.kind in self.settings["classes"]])]
            rooms = self.pool_rooms(now)
            _, held, _, _ = self.allot(waiting, rooms, now)
            if held is not None:
                return  # a job waits for room
        for class_, cls in self.settings["classes"].items():
            if cls["min_idle"] <= 0 or now < self.backoff_until[class_]:
                continue
            short = cls["min_idle"] - len(self.idle(class_)) - self.inflight(class_, warm=True)
            for _ in range(min(short, self.cap_room(class_))):
                market = None
                if rooms is not None:
                    market = self.take_room(None, class_, rooms, now)
                    if market is None:
                        break
                self.start_launch(None, class_, warm=True, market=market)

    def late_bound(self, instance, job):
        """`instance`'s runner took `job` (its VM, or its runner's name, says so in the scheduler's view). When the
        instance already had a spot notice that was not handed over for this job (it came while no job was bound,
        or the runner took another job since), hand it over now, once per (instance, job): the job runs on an
        instance EC2 is about to reclaim, so the reclaim retry must treat it as interrupted. The record has
        interrupt()'s shape, with `at` the notice's own time and `late_bound` true. It waits for the job's run id,
        without which the reclaim retry can do nothing with it. TAG_NOTICE_JOB keeps a restart from handing it
        over again."""
        if (instance.interrupted_at is None or not instance.synced or job.id == instance.notice_job
                or job.run_id is None or (instance.warm and not instance.handed)):
            return
        instance.notice_job = job.id
        notice = next((r for r in reversed(self.interrupts)
                       if r["instance"] == instance.id and not r.get("late_bound")), {})
        record = {"instance": instance.id, "class": instance.class_, "market": instance.market, "job_id": job.id,
                  "run_id": job.run_id, "run_attempt": getattr(job, "run_attempt", None),
                  "job_name": getattr(job, "name", None), "action": notice.get("action"),
                  "action_time": notice.get("action_time"), "at": instance.interrupted_at, "late_bound": True}
        self.interrupts.append(record)
        self.counters["interrupts_late_bound"] += 1
        self.log("interrupt_late_bound", instance=instance.id, job=job.id, run=job.run_id,
                 attempt=record["run_attempt"], notice_at=instance.interrupted_at)
        if not instance.gone:
            self.tag(instance, {TAG_NOTICE_JOB: str(job.id)})
        if self.ctx.interrupted is not None:
            try:
                self.ctx.interrupted(dict(record))  # the scheduler's reclaim retry, as for a notice on a bound job
            except Exception as error:  # noqa: BLE001 - recorded here whatever the scheduler does
                self.note_error("interrupted", error)

    def release_moved(self, bound):
        """Forget an instance as the one serving the job it was launched for once its runner took another job:
        GitHub gives a runner any queued job whose labels match, so the job it was launched for is unserved again
        and gets a launch of its own (not a surplus one). `bound`: instance id -> the job its runner took."""
        for job_id, instance_id in list(self.by_job.items()):
            serving = bound.get(instance_id)
            if serving is not None and serving.id != job_id:
                del self.by_job[job_id]
                self.counters["job_instance_moved"] += 1
                self.log("job_instance_moved", job=job_id, instance=instance_id, bound_job=serving.id)

    def serving(self, job_id):
        """The live instance launched for `job_id` that still serves it (after release_moved), or None."""
        instance = self.instances.get(self.by_job.get(job_id))
        return instance if instance is not None and not instance.gone else None

    def plan(self, wanted, oldest, tools_wanted=None):
        now = self.clock()
        creates = []
        self.wanted = {class_: count for class_, count in wanted.items()
                       if class_ in self.settings["classes"] and count > 0}
        self.oldest = oldest or {}
        jobs = self.jobs()
        self.release_moved(self.bound(jobs))
        queued = collections.defaultdict(list)
        for job in jobs or ():
            if job.status == "queued" and job.trusted and job.kind in self.settings["classes"]:
                queued[job.kind].append(job)
        needs = {}  # with the shared pool on: class -> launches it needs, for plan_pool
        for class_, count in wanted.items():
            if class_ not in self.settings["classes"] or count <= 0:
                continue
            ready = sorted((i for i in self.active(class_)
                            if not i.handed and not i.surplus and not i.terminating and i.known and not i.warm),
                           key=lambda i: i.launched_at)
            for instance in ready[:count]:
                self.hand(instance, creates)
            remaining = count - min(count, len(ready))
            remaining -= self.hand_warm(class_, remaining, jobs, queued[class_], now, creates)
            need = remaining - self.inflight(class_)
            room = self.cap_room(class_)
            if need <= 0 or room <= 0 or now < self.backoff_until[class_]:
                if need > 0 and room <= 0:
                    self.counters["at_max_instances"] += 1
                    # A job GitHub has not confirmed waits for that, not for room: only one that would launch counts.
                    if jobs is None or self.launchable(queued[class_]):
                        self.note_full(class_, now, by_pool=False)
                continue
            if self.pool is not None:
                needs[class_] = need
                continue
            if jobs is None:
                for _ in range(min(need, room)):
                    self.start_launch(None, class_)
                continue
            for job in self.launchable(queued[class_])[:min(need, room)]:
                self.start_launch(job, class_)
        if needs:
            self.plan_pool(needs, queued, jobs, now)
        return creates

    def launchable(self, queued):
        """The unserved ones of `queued` that may have a launch now, oldest first."""
        return [job for job in self.unserved(queued)
                if job.id not in self.confirming and self.surplus_by_job[job.id] < self.surplus_cap_per_job]

    # ------------------------------------------------------- the shared vCPU pool

    @staticmethod
    def job_order(job):
        """The order jobs go in, across classes: oldest first. No job (a warm launch) is behind them all."""
        return (math.inf, 0) if job is None else (job.queued_at or job.seen_at, job.id)

    def instance_vcpus(self, instance):
        return aws.instance_vcpus(instance.instance_type) or self.vcpus.get(instance.class_, vcpu_pool.UNKNOWN_VCPUS)

    def pool_used(self, stuck_before=-math.inf):
        """{market: vCPUs used or claimed}: what the last usage read counts in the whole account, this deployment's
        instances that read says nothing about (launched since, or not read yet), and the launches not answered yet
        (those started before `stuck_before` left out) or lost. An instance terminated since that read counts until the
        next."""
        used = {SPOT: 0, ON_DEMAND: 0}
        for market, vcpus, _ in self.pool.counted.values():
            used[market] += vcpus
        read_at = math.inf if self.pool.read_at is None else self.pool.read_at
        for instance in self.instances.values():
            if (instance.id in self.pool.listed or (instance.gone and instance.gone_at < read_at)
                    or not aws.standard_family(instance.instance_type)):
                continue
            # A restored instance whose tags are not read back yet may be in either market: it counts in both.
            for market in [instance.market] if instance.market in used else list(used):
                used[market] += self.instance_vcpus(instance)
        for launch in self.pending.values():
            if launch.get("vcpus") and launch["at"] >= stuck_before:
                used[launch["market"]] += launch["vcpus"]
        for claim in self.lost.values():
            used[claim["market"]] += claim["vcpus"]
        return used

    def pool_rooms(self, now, stuck_before=-math.inf):
        """{market: vCPUs free for launches now} (math.inf: no limit known)."""
        used = self.pool_used(stuck_before)
        return {market: state.room(used[market], now) for market, state in self.pool.markets.items()}

    def pool_markets(self, market, class_, now):
        """The markets a launch of `class_` that starts in `market` may use, in order."""
        if market != SPOT or not self.settings["on_demand_fallback"]:
            return [market]
        return [ON_DEMAND] if now < self.spot_dry[class_] else [SPOT, ON_DEMAND]

    def take_room(self, job, class_, rooms, now, held=()):
        """The first market with room in `rooms` for a launch of `class_` for `job`, its vCPUs taken from `rooms`; None
        when it fits none. `held`: markets kept for an older job."""
        for market in self.pool_markets(self.market_for(job), class_, now):
            if market not in held and rooms[market] >= self.vcpus[class_]:
                rooms[market] -= self.vcpus[class_]
                return market
        return None

    def allot(self, waiting, rooms, now, needs=None):
        """Give `rooms` to the `waiting` launches [(order, class, job or None)] in order: ([(class, job, market)] that
        fit, the hold or None, {classes that wait for room}, {classes too large for the limits}). The first that does
        not fit holds the markets it could use against every later one. One that would not fit even with none of this
        deployment's instances running holds nothing, and one larger than the limits themselves is not waiting for room
        either.
        `needs`: the most launches of each class (None: no such limit, nor max_instances)."""
        left = None if needs is None else {class_: min(need, self.cap_room(class_)) for class_, need in needs.items()}
        others = {market: self.pool.others(market) for market in self.pool.markets}
        starts, held, full, too_large = [], None, set(), set()
        for order, class_, job in sorted(waiting, key=lambda entry: entry[0]):
            if left is not None:
                if left[class_] <= 0:
                    continue
                left[class_] -= 1
            size = self.vcpus[class_]
            market = self.take_room(job, class_, rooms, now, held["markets"] if held else ())
            if market is not None:
                starts.append((class_, job, market))
                continue
            markets = self.pool_markets(self.market_for(job), class_, now)
            if not any(self.pool.markets[market].attainable(0, now) >= size for market in markets):
                too_large.add(class_)
                continue
            full.add(class_)
            markets = {market for market in markets
                       if self.pool.markets[market].attainable(others[market], now) >= size}
            if not markets:
                continue
            if held is None:
                held = {"key": order, "class": class_, "job": job, "vcpus": size, "markets": set()}
            held["markets"] |= markets
        return starts, held, full, too_large

    def plan_pool(self, needs, queued, jobs, now):
        """plan()'s launches with the shared pool on: `needs` {class: launches it needs}, oldest job first."""
        if not self.pool.ready:
            return  # a launcher that has just started: the first usage read is seconds away
        waiting = []
        for class_, need in needs.items():
            if jobs is None:
                at = self.oldest.get(class_, now)
                waiting += [((at, index), class_, None) for index in range(need)]
            else:
                waiting += [(self.job_order(job), class_, job) for job in self.launchable(queued[class_])]
        starts, self.held, full, too_large = self.allot(waiting, self.pool_rooms(now), now, needs)
        for class_, job, market in starts:
            self.start_launch(job, class_, market=market)
        for class_ in full:
            self.counters["pool_full"] += 1
            self.note_full(class_, now, by_pool=True)
        for class_ in too_large - self.too_large:
            self.log("pool_too_small", kind=class_, vcpus=self.vcpus[class_], **self.pool_view(now))
        self.too_large = too_large
        if self.held is not None and self.held["job"] is not None and self.needs_confirm(self.held["job"]):
            self.confirm_held(self.held["job"], self.held["class"])

    def confirm_held(self, job, class_):
        """Read the job room is held for back from GitHub, once, so that one that is not queued any more does not keep
        the others waiting (confirm() holds a refused job back, and so ends its hold)."""
        if job.id in self.confirming_held:
            return
        self.confirming_held.add(job.id)

        async def run():
            try:
                await self.confirm(job, class_)
            finally:
                self.confirming_held.discard(job.id)

        self.spawn(run())

    def claim_fallback(self, claim, market, job):
        """Move a launch's claim to `market` if its vCPUs fit there now and no older job's room is held there."""
        if self.held is not None and market in self.held["markets"] and self.held["key"] < self.job_order(job):
            return False
        if self.pool_rooms(self.clock())[market] < claim["vcpus"]:
            return False
        claim["market"] = market
        return True

    def pool_headroom(self, kind, reserved=None):
        """Starts of `kind` the pool has room for after the {class: count} `reserved` work, its warm instances
        included. Vcpus held for a waiting job are no room, and reserved work that does not fit leaves none."""
        now = self.clock()
        rooms = {market: vcpu_pool.UNREAD_ROOM_VCPUS if room == math.inf else room
                 for market, room in self.pool_rooms(now).items()}
        for market in self.held["markets"] if self.held else ():
            rooms[market] = 0
        cap = self.cap_room(kind)

        def warm(class_):
            return len(self.idle(class_)) + self.inflight(class_, warm=True)

        for class_, count in (reserved or {}).items():
            if class_ not in self.vcpus:
                continue
            launches = min(max(0, count - warm(class_)), max(0, self.cap_room(class_)))
            if class_ == kind:
                cap -= launches
            for _ in range(launches):
                if self.take_room(None, class_, rooms, now) is None:
                    rooms = dict.fromkeys(rooms, 0)
                    break
        starts = sum(rooms[market] // self.vcpus[kind]
                     for market in self.pool_markets(self.market_for(None), kind, now))
        return max(0, min(cap, starts)) + max(0, warm(kind) - (reserved or {}).get(kind, 0))

    def pool_view(self, now):
        """The pool in /status.json (`remote.vcpu_pool`): per market its limit, use, room and the quota read's age."""
        used, view = self.pool_used(), {}
        claimed = collections.Counter()
        for launch in self.pending.values():
            claimed[launch.get("market")] += launch.get("vcpus") or 0
        for market, state in self.pool.markets.items():
            room = state.room(used[market], now)
            view[market] = {
                "limit_vcpus": state.limit, "used_vcpus": used[market], "launching_vcpus": claimed[market],
                "reserve_vcpus": state.reserve, "room_vcpus": None if room == math.inf else room,
                "quota_read_age_s": None if state.read_at is None else round(now - state.read_at, 1),
                "refused_age_s": None if state.refused_at is None else round(now - state.refused_at, 1)}
        return {"markets": view,
                "usage_read_age_s": None if self.pool.read_at is None else round(now - self.pool.read_at, 1),
                "held_for": None if self.held is None else {
                    "class": self.held["class"], "vcpus": self.held["vcpus"], "markets": sorted(self.held["markets"]),
                    "job_id": None if self.held["job"] is None else self.held["job"].id}}

    async def read_quotas(self):
        """Read both markets' applied quotas. A failed read keeps the market's last good value."""
        ok = True
        try:
            for market, code in self.pool.codes.items():
                state = self.pool.markets[market]
                try:
                    limit = await self.blocking(self.quotas.get_service_quota, "ec2", code)
                except Exception as error:  # noqa: BLE001 - any failure: the last value stands, or AWS's refusals
                    ok = False
                    self.note_error("quota", error)
                    continue
                if limit != state.limit:
                    self.log("quota", market=market, limit_vcpus=limit, was=state.limit)
                state.set_limit(limit, self.clock())
        finally:
            refresh = self.pool.settings["quota_refresh_s"]
            self.pool.reading_quota = False
            self.pool.next_quota = self.clock() + (refresh if ok else min(refresh, vcpu_pool.QUOTA_RETRY_S))

    def quota_refused(self, class_, market, error, job):
        """AWS refused a launch for the market's vCPU quota: full, not failed. The market is closed until usage is read
        again, and the quota is read again soon in case it was lowered."""
        now = self.clock()
        self.pool.markets[market].refuse(now)
        self.pool.quota_soon(now)
        self.counters[f"quota_refused_{market}"] += 1
        self.note_attempt(class_, "quota_refused")
        self.log("quota_refused", kind=class_, market=market, code=error.code, job=self.job_key(job))

    async def send_in_pool(self, requests, user_data, class_, token_hash, warm, misses, job):
        """send_launch() with the shared pool on: one market's requests at a time, on-demand only once its vCPUs are
        claimed. Raises vcpu_pool.QuotaRefused when the launch waits because the last market it could use is full."""
        claim, tokens = self.pending[token_hash], self.client_tokens(requests, token_hash)
        spot_missed = False
        markets = list(dict.fromkeys(market for market, _ in requests))
        for market in markets:
            refused = None
            if market != claim["market"] and not self.claim_fallback(claim, market, job):
                refused = vcpu_pool.QuotaRefused("no_room")
            else:
                part = [index for index, (each, _) in enumerate(requests) if each == market]
                missed = []
                try:
                    result = await self.blocking(self.send_launch, [requests[i] for i in part], user_data, class_,
                                                 token_hash, warm, missed, [tokens[i] for i in part])
                    if result is not None:
                        return result
                    spot_missed = spot_missed or market == SPOT
                except vcpu_pool.QuotaRefused as error:
                    refused = error
                    self.quota_refused(class_, market, error, job)
                finally:
                    misses.extend(part[index] for index in missed)
            if refused is not None and market == markets[-1]:
                if spot_missed:  # do not ask every spot type again on each pass while on-demand is full
                    self.spot_dry[class_] = self.clock() + self.settings["launch_backoff_s"]
                raise refused
        return None

    def hand(self, instance, creates, job=None):
        instance.handed, instance.handed_at = True, self.clock()
        self.note_attempt(instance.class_, "handed")
        if job is not None:
            instance.job_id = job.id
            self.by_job[job.id] = instance.id
        creates.append((instance.class_, self.name_of(instance)))

    def unserved(self, queued):
        """`queued` jobs with no launch on the way, no instance serving them and no hold, oldest first."""
        covered = {launch["job_id"] for launch in self.pending.values()}
        covered.update(job_id for job_id in self.by_job if self.serving(job_id) is not None)
        return sorted((job for job in queued if job.id not in covered and job.id not in self.refused),
                      key=lambda job: (job.queued_at or job.seen_at, job.id))

    def hand_warm(self, class_, wanted, jobs, queued, now, creates):
        """Give up to `wanted` of the class's idle warm instances to its queued jobs, oldest job first, those that
        have said hello first. Each goes to one job GitHub has confirmed, and then serves it as a launch for it
        would; a job not confirmed yet is read back first (start_confirm), and keeps a warm instance meanwhile. With
        no job view (jobs is None) they go to the demand as it is. A job only takes a warm instance launched in the
        market market_for(job) picks: a reclaim retry (on-demand by default) is skipped, stays unserved and gets
        plan()'s launch in its own market. With the shared pool on, warm instances launch on-demand while spot is full,
        so a job that may fall back to on-demand takes one there too, after the spot ones. How many slots that
        covers."""
        warm = sorted(self.idle(class_), key=lambda i: (i.hello_at is None, i.launched_at))
        if not warm or wanted <= 0:
            return 0
        if jobs is None:  # no job to ask market_for about: the demand takes them as it is
            for instance in warm[:wanted]:
                self.hand(instance, creates)
                self.counters["warm_handed"] += 1
            return min(wanted, len(warm))
        covered = 0
        for job in self.unserved(queued):
            if covered >= wanted or not warm:
                break
            market = self.market_for(job)
            matching = [i for i in warm if i.market == market]
            if self.pool is not None and market == SPOT and self.settings["on_demand_fallback"]:
                matching += [i for i in warm if i.market == ON_DEMAND]
            if not matching:
                continue
            if self.needs_confirm(job):
                self.start_confirm(job, class_)
                warm.remove(matching[-1])  # kept for the job until GitHub answers
            else:
                instance = matching[0]
                warm.remove(instance)
                self.hand(instance, creates, job)
                self.counters["warm_handed"] += 1
                self.log("warm_handed", instance=instance.id, kind=class_, job=job.id,
                         idle_s=round(now - instance.launched_at, 1))
            covered += 1
        return covered

    def start_confirm(self, job, class_):
        """Read `job` back from GitHub (confirm) once, so that a warm instance can be handed to it."""
        if job.id in self.confirming:
            return
        self.confirming.add(job.id)
        self.note_attempt(class_, "confirm_started")

        async def run():
            try:
                await self.confirm(job, class_)
            finally:
                self.confirming.discard(job.id)

        self.spawn(run())

    def live(self, kind):
        return (kind in self.settings["classes"] and self.healthy(self.clock())[0]
                and self.clock() >= self.backoff_until[kind] and self.settings["classes"][kind]["max_instances"] != 0)

    def headroom(self, kind, tools=False):
        """Starts the class can make now: room for launches, plus its warm instances, idle or on the way, which
        wait for a job rather than serve one."""
        if not self.live(kind) or (tools and not self.settings["classes"][kind]["tools"]):
            return 0
        if self.pool is not None:
            return self.pool_headroom(kind)
        return max(0, self.cap_room(kind) + len(self.idle(kind)) + self.inflight(kind, warm=True))

    def full_age_s(self, kind):
        """Seconds since demand for the class last had to wait only because a limit was reached (max_instances, or the
        shared pool's vCPUs); None: never. Unlike a headroom of 0, a launch backoff, an unhealthy fleet or a class with
        no demand is not full."""
        at = self.full_at.get(kind)
        return None if at is None else round(max(0.0, self.clock() - at), 1)

    def launch_failures(self, kind):
        """The class's own launches that failed in a row (not for capacity) since its last successful one, when the
        first of them did (None: none has), and whether they alone are why it is in a launch backoff now. A failure more
        than capacity.FAILURE_RUN_GAP_S after the class's previous one starts a new run: with the shared pool full a
        class may launch nothing for a long time, and two lone failures are not a sustained one."""
        count, since, _ = self.class_failures.get(kind, (0, None, None))
        return {"count": count, "since": since,
                "backing_off": self.missed_until[kind] <= self.clock() < self.backoff_until[kind]}

    def shared_limit(self, kind):
        """The classes that share the limit the class was last full by: every one of them with the pool on, so that a
        job any of them bound shows the fleet works. None: the limit was its own max_instances, or it never was full."""
        return sorted(self.settings["classes"]) if self.full_by_pool.get(kind) else None

    def remaining_headroom(self, kind, reserved, oldest):
        if self.pool is not None:
            return self.pool_headroom(kind, reserved) if self.live(kind) else 0
        return max(0, self.headroom(kind) - sum(reserved.values()))

    @property
    def shared_room(self):
        """Whether the classes draw on one room (providers.py): they do with the shared pool on."""
        return self.pool is not None

    def restore(self, vm):
        """A VM row the scheduler saved before it restarted: the instance is re-adopted, its tags read back by
        the next sweep (until then it is not reaped, and its routes answer 503)."""
        if vm.id in self.instances:
            return
        instance = Instance(id=vm.id, class_=vm.kind, job_id=vm.job_id, launched_at=vm.created_t, restored=True,
                            synced=False, handed=True, created=True, state="pending")
        self.instances[vm.id] = instance
        self.ctx.providers[self.name_of(instance)] = Machine(self, instance)
        self.next_sweep = 0.0
        self.counters["restored"] += 1

    def healthy(self, now):
        """(healthy, reason): what the route guard reads in /status.json's `remote`."""
        s = self.settings
        if self.last_sweep_error is not None:
            code, at = self.last_sweep_error
            since = self.last_sweep_ok if self.last_sweep_ok is not None else self.started_at
            if at >= since and now - since >= s["unhealthy_after_s"]:
                return False, "aws_credentials" if code == "credentials" else "aws_api_error"
        if self.failure_streak >= s["failure_threshold"]:
            return False, "launch_failures"
        if self.capacity_streak >= s["failure_threshold"]:
            return False, "capacity_miss"
        return True, None

    def health(self):
        now = self.clock()
        healthy, reason = self.healthy(now)
        classes = {}
        for class_ in self.settings["classes"]:
            min_idle = self.settings["classes"][class_]["min_idle"]
            classes[class_] = {"instances": len(self.active(class_)), "launching": self.inflight(class_),
                               "max_instances": self.settings["classes"][class_]["max_instances"],
                               **({"min_idle": min_idle, "idle": len(self.idle(class_))} if min_idle else {}),
                               **({"backoff_s": round(self.backoff_until[class_] - now, 1)}
                                  if self.backoff_until[class_] > now else {})}
        return {
            "healthy": healthy, **({"reason": reason} if reason else {}),
            "provider": "ec2_spot", "deployment": self.settings["deployment"], "region": self.settings["region"],
            "classes": classes, "strays": sum(1 for i in self.strays.values() if not i.gone),
            "adopted": sum(1 for i in self.instances.values() if i.adopted and not i.gone),
            "interrupts": len(self.interrupts), "launch_failure_streak": self.failure_streak,
            "capacity_miss_streak": self.capacity_streak,
            "jobs_rechecking": len(self.not_found), "jobs_with_surplus": len(self.surplus_by_job),
            "last_sweep_age_s": None if self.last_sweep_ok is None else round(now - self.last_sweep_ok, 1),
            "last_error": self.last_error, "counters": dict(self.counters),
            **({"vcpu_pool": self.pool_view(now)} if self.pool is not None else {}),
        }

    def stalled(self, now):
        """The stall check (providers.py's optional `stalled`), called by the scheduler after each pass's plan():
        None, or the state snapshot it logs as `scheduler_stall` before it restarts. A class is stalled once, for
        stall_after_s, it has had demand (the scheduler asked plan() for runners of it), room (max_instances above
        its live instances; launches on the way are not subtracted, so a launch that never answers cannot hide a
        stall), no launch backoff, and no launch attempt (note_attempt). stall_after_s 0 turns the check off. With the
        shared pool on, room is what the pool would give the class's own waiting jobs (stall_rooms)."""
        after = self.settings["stall_after_s"]
        stalled, rooms = [], self.stall_rooms(now)
        for class_ in self.settings["classes"]:
            if after <= 0 or self.wanted.get(class_, 0) <= 0 or rooms[class_] <= 0 or now < self.backoff_until[class_]:
                self.quiet_since.pop(class_, None)
                continue
            if now - self.quiet_since.setdefault(class_, now) >= after:
                stalled.append(class_)
        if not stalled:
            return None
        return {"stalled_classes": stalled, "stall_after_s": after, **self.stall_snapshot(now)}

    def stall_rooms(self, now):
        """{class: launches it has room for}, for the stall check. Without the pool, max_instances less its live
        instances. With it, the launches allot() would start for its waiting jobs now, so a job that rightly waits,
        whoever holds the room it needs, is no stall. A launch on the way takes its vCPUs, and its job is not waiting,
        until it is stall_after_s old: then it is stuck, and its job waits as if it had none. A job being read back from
        GitHub for a warm instance needs no vCPUs, so it counts however full the pool is: the read was an attempt, so
        only one that never answers can become a stall."""
        rooms = {class_: self.cap_room(class_, inflight=False) for class_ in self.settings["classes"]}
        if self.pool is None:
            return rooms
        recent = now - self.settings["stall_after_s"] + 1
        launching = {launch["job_id"] for launch in self.pending.values() if launch["at"] >= recent}
        jobs, waiting = self.jobs(), []
        reading = collections.Counter(job.kind for job in jobs or () if job.id in self.confirming)
        needs = {class_: min(count - reading[class_], rooms[class_]) for class_, count in self.wanted.items()
                 if count > reading[class_] and rooms[class_] > 0 and now >= self.backoff_until[class_]}
        for class_, need in needs.items():
            if jobs is None:
                waiting += [((self.oldest.get(class_, now), index), class_, None) for index in range(need)]
                continue
            waiting += sorted((self.job_order(job), class_, job) for job in jobs
                              if job.kind == class_ and job.status == "queued" and job.trusted
                              and job.id not in launching and job.id not in self.refused
                              and job.id not in self.confirming
                              and self.serving(job.id) is None)[:need]
        starts, _, _, _ = self.allot(waiting, self.pool_rooms(now, stuck_before=recent), now)
        return {class_: reading[class_] + sum(1 for started, _, _ in starts if started == class_) for class_ in rooms}

    def stall_snapshot(self, now, limit=50):
        """What the scheduler_stall line carries, so a stall can be diagnosed from the journal alone: per class
        its demand, live instances, room, backoff, last attempt and last error; the pending-launch bookkeeping (the
        `limit` oldest launches not answered yet); the fleet's tasks and worker queue; the last AWS and GitHub
        errors. No token or token hash."""
        classes, rooms = {}, self.stall_rooms(now)
        for class_, cls in self.settings["classes"].items():
            live = len(self.active(class_))
            classes[class_] = {
                "demand": self.wanted.get(class_, 0), "live": live, "room": rooms[class_],
                "max_instances": cls["max_instances"], "launching": self.inflight(class_),
                "idle_warm": len(self.idle(class_)),
                "backoff_until": self.backoff_until[class_] or None,
                "quiet_since": self.quiet_since.get(class_), "last_attempt": self.last_attempt.get(class_),
                "last_error": self.class_errors.get(class_),
            }
        pending = sorted(self.pending.values(), key=lambda launch: launch["at"])
        queue = getattr(self.executor, "_work_queue", None)
        return {
            "classes": classes,
            "pending": {"count": len(pending),
                        "oldest": [{"class": launch["class_"], "job_id": launch["job_id"], "warm": launch["warm"],
                                    "age_s": round(now - launch["at"], 1)} for launch in pending[:limit]]},
            "by_job": len(self.by_job), "confirming": len(self.confirming), "refused": len(self.refused),
            "jobs_rechecking": len(self.not_found), "jobs_with_surplus": dict(self.surplus_by_job),
            "tasks": len(self.tasks),
            "executor": {"threads": len(getattr(self.executor, "_threads", ()) or ()),
                         "queued": queue.qsize() if queue is not None else None},
            "sweeping": self.sweeping,
            "last_sweep_age_s": None if self.last_sweep_ok is None else round(now - self.last_sweep_ok, 1),
            "healthy": self.healthy(now)[0],
            "last_aws_error": self.last_error, "last_github_error": self.last_github_error,
            "counters": dict(self.counters),
            **({"vcpu_pool": self.pool_view(now)} if self.pool is not None else {}),
        }

    def routes(self):
        return {"/host/hello": self.route(self.hello), "/host/interrupt": self.route(self.interrupt),
                "/host/exit": self.route(self.exit)}

    # ------------------------------------------------------------------ launch

    def start_launch(self, job, class_, warm=False, market=None):
        """Launch one instance for `job` (None: for the demand), or a warm one for no job (`warm`). With the shared pool
        on, `market` is where plan_pool or top_up found room: the launch claims its vCPUs there from now on."""
        token = secrets.token_urlsafe(32)
        token_hash = digest(token)
        self.pending[token_hash] = {"class_": class_, "job_id": None if job is None else job.id, "at": self.clock(),
                                    "warm": warm,
                                    **({"market": market, "vcpus": self.vcpus[class_]} if market else {})}
        self.note_attempt(class_, "launch_started")
        self.spawn(self.launch(job, class_, token, token_hash, warm=warm))

    async def confirm(self, job, class_):
        """Whether `job` may have an instance: in webhook mode with confirm_webhook_jobs (the default), GitHub's
        API must say it exists, is queued and asks for the class's labels. A refusal holds the job for
        launch_backoff_s; an API error holds it too, without counting it refused. A job GitHub does not know yet
        (its API lags the webhook) is held only for the next delay of confirm_recheck_s and read again; it is
        refused once every one of those reads found nothing."""
        if not self.needs_confirm(job):
            return True
        github = self.ctx.github
        hold = self.clock() + self.settings["launch_backoff_s"]
        try:
            record = await self.blocking(github.job, job.id)
        except Exception as error:  # noqa: BLE001 - any failure to read the job back: no launch now
            self.refused[job.id] = hold
            self.counters["confirm_failed"] += 1
            self.note_github_error("confirm", error)
            self.note_attempt(class_, "confirm_failed")
            self.class_errors[class_] = {**self.last_github_error, "code": "confirm_failed"}
            self.log("confirm_failed", job=job.id, error=f"{type(error).__name__}: {str(error)[:200]}")
            return False
        why = None
        if record is None:
            attempt = self.not_found[job.id]
            self.not_found[job.id] += 1
            if attempt < len(self.confirm_recheck_s):
                delay = self.confirm_recheck_s[attempt]
                self.refused[job.id] = self.clock() + delay
                self.counters["confirm_rechecks"] += 1
                self.note_attempt(class_, "confirm_recheck")
                self.log("confirm_recheck", job=job.id, kind=class_, attempt=attempt + 1, retry_s=delay)
                return False
            why = "not_found"
        elif record.get("status") != "queued":
            why = "not_queued"
        elif self.ctx.classes.class_of(record.get("labels") or []) != class_:
            why = "labels"
        if why is not None:
            self.refused[job.id] = hold
            self.counters["confirm_refused"] += 1
            self.note_attempt(class_, "confirm_refused")
            self.log("confirm_refused", job=job.id, reason=why, kind=class_)
            return False
        self.not_found.pop(job.id, None)
        self.confirmed.add(job.id)
        self.note_attempt(class_, "confirmed")
        return True

    async def launch(self, job, class_, token, token_hash, warm=False):
        """One instance for `job` of `class_` (a warm one: `job` is None). Every request is built by the hooks on
        the loop, then sent."""
        try:
            if not await self.confirm(job, class_):
                return
            market = self.market_for(job) if self.pool is None else self.pending[token_hash]["market"]
            markets = [market] + ([ON_DEMAND] if market == SPOT and self.settings["on_demand_fallback"] else [])
            groups, requests = [], []
            for each in markets:
                for group in self.type_groups(class_, each):
                    extra = {} if group is None else {"instance_types": list(group)}
                    groups.append(group)
                    requests.append((each, self.launch_request(job, class_, each, **extra)))
            user_data = base64.b64encode(self.user_data(token, class_).encode()).decode()
            misses = []  # indexes into requests that answered only capacity errors, filled on the worker thread
            try:
                if self.pool is None:
                    result = await self.blocking(self.send_launch, requests, user_data, class_, token_hash, warm,
                                                 misses)
                else:
                    result = await self.send_in_pool(requests, user_data, class_, token_hash, warm, misses, job)
            except vcpu_pool.QuotaRefused:
                return  # the job waits for room: no backoff, no failure
            except aws.AwsError as error:
                claim = self.pending[token_hash]
                if claim.get("vcpus") and error.may_have_run:
                    # EC2 may have launched it all the same: its vCPUs stay claimed until a listing would show it.
                    self.lost[token_hash] = {"market": claim["market"], "vcpus": claim["vcpus"], "at": self.clock()}
                self.launch_failed(class_, error)
                return
            finally:
                self.type_misses(job, class_, requests, groups, misses, warm)
            if result is None:
                self.capacity_streak += 1
                self.counters["capacity_misses"] += 1
                self.note_attempt(class_, "capacity_miss")
                self.backoff_until[class_] = self.clock() + self.settings["launch_backoff_s"]
                self.missed_until[class_] = self.backoff_until[class_]
                self.last_error = {"code": "capacity", "detail": f"no capacity for {class_} in any market",
                                   "at": self.clock(), "where": "launch"}
                self.class_errors[class_] = self.last_error
                self.log("capacity_miss", kind=class_, job=self.job_key(job), warm=warm)
                return
            self.launched(job, class_, token_hash, *result, warm=warm)
        finally:
            self.pending.pop(token_hash, None)

    def type_misses(self, job, class_, requests, groups, misses, warm):
        """One ec2_type_capacity_miss line per spot request of named instance types (a type_groups group) that
        answered only capacity errors, so a deployment sees how often a strict class falls back."""
        for index in misses:
            market, group = requests[index][0], groups[index]
            if market != SPOT or group is None:
                continue
            self.counters["type_capacity_misses"] += 1
            self.log("type_capacity_miss", kind=class_, type=",".join(group), job=self.job_key(job),
                     **({"warm": True} if warm else {}))

    @staticmethod
    def client_tokens(requests, token_hash):
        """The ClientToken of each request of one launch: deterministic for the launch, distinct per request and at
        most 64 characters. The first 48 hex digits of the token hash, then "-sp" or "-od", and the request's place
        among its market's requests when that market has more than one ("-sp0", "-sp1", ...). A lost answer retried
        with the same token gets the same fleet back, never a second instance."""
        counts = collections.Counter(market for market, _ in requests)
        seen = collections.Counter()
        tokens = []
        for market, _ in requests:
            suffix = "od" if market == ON_DEMAND else "sp"
            if counts[market] > 1:
                suffix += str(seen[market])
            seen[market] += 1
            tokens.append(f"{token_hash[:48]}-{suffix}")
        return tokens

    def send_launch(self, requests, user_data, class_, token_hash, warm=False, misses=None, tokens=None):
        """On the worker thread: each (market, request) in turn until one gives an instance. (instance id,
        market, instance type), or None when every request answered only capacity errors. Any other error raises
        at once, and no later request is sent. `misses`, a list, gets the index of each request that answered only
        capacity errors. With the shared pool on, a refusal for the vCPU quota raises vcpu_pool.QuotaRefused at once:
        every type draws on the same quota, so no other one is asked for."""
        tokens = tokens or self.client_tokens(requests, token_hash)
        for index, ((market, request), client_token) in enumerate(zip(requests, tokens, strict=True)):
            try:
                result = self.create_fleet(request, user_data, class_, market, token_hash, warm,
                                           client_token=client_token)
            except aws.AwsError as error:
                if self.pool is not None and error.code in vcpu_pool.QUOTA_ERRORS:
                    raise vcpu_pool.QuotaRefused(error.code) from None
                raise
            if result["instances"]:
                first, *extra = result["instances"]
                if extra:  # one instance was asked for; never keep more
                    self.ec2.terminate_instances([item["id"] for item in extra])
                return first["id"], market, first.get("type")
            codes = {error["code"] for error in result["errors"]}
            if self.pool is not None and codes & vcpu_pool.QUOTA_ERRORS:
                if codes <= CAPACITY_ERRORS | vcpu_pool.QUOTA_ERRORS:
                    raise vcpu_pool.QuotaRefused(sorted(codes & vcpu_pool.QUOTA_ERRORS)[0])
                codes -= CAPACITY_ERRORS | vcpu_pool.QUOTA_ERRORS  # name what failed
            if not codes or not codes <= CAPACITY_ERRORS:
                raise aws.AwsError(sorted(codes)[0] if codes else "no_instance",
                                   "; ".join(error["message"] for error in result["errors"])[:300], 200)
            if misses is not None:
                misses.append(index)
        return None

    def create_fleet(self, request, user_data, class_, market, token_hash, warm=False, client_token=None):
        template = request["template"]
        data = {**request.get("template_data", {}), "UserData": user_data}
        self.used_templates.add(template["LaunchTemplateId"])
        try:
            version = self.ec2.create_launch_template_version(
                template["LaunchTemplateId"], template.get("SourceVersion"), data, self.version_description())
        except aws.AwsError as error:
            error.may_have_run = False  # no launch was asked for yet
            raise
        try:
            fleet = copy.deepcopy(request["fleet"])
            # A retried CreateFleet (a lost answer) must not launch a second instance.
            fleet["ClientToken"] = client_token or f"{token_hash[:48]}-{'od' if market == ON_DEMAND else 'sp'}"
            spec = {"LaunchTemplateId": template["LaunchTemplateId"], "Version": str(version)}
            for config in fleet.get("LaunchTemplateConfigs") or []:
                config["LaunchTemplateSpecification"] = spec
            required = {TAG_DEPLOYMENT: self.settings["deployment"], TAG_CLASS: class_, TAG_MARKET: market,
                        TAG_TOKEN: token_hash, **({TAG_WARM: "true"} if warm else {})}
            specs = fleet.setdefault("TagSpecification", [])
            if not any(item.get("ResourceType") == "instance" for item in specs):
                specs.append({"ResourceType": "instance", "Tag": []})
            for item in specs:
                if item.get("ResourceType") == "instance":
                    tags = {tag["Key"]: tag["Value"] for tag in item.get("Tag") or []}
                    tags.update(required)
                    item["Tag"] = [{"Key": key, "Value": value} for key, value in tags.items()]
            return self.ec2.create_fleet(fleet)
        finally:
            # The version holds this instance's token in its user data. A delete that fails here, or a controller
            # that stops before it, leaves the version for sweep_templates.
            try:
                failed = self.ec2.delete_launch_template_versions(template["LaunchTemplateId"], [version])
                code = failed[0][1] if failed else None
            except aws.AwsError as error:
                code = error.code
            if code is not None:
                self.counters["template_version_delete_failed"] += 1
                self.log("template_version_delete_failed", template=template["LaunchTemplateId"], version=version,
                         code=code)

    def launch_failed(self, class_, error):
        self.failure_streak += 1
        now = self.clock()
        count, since, last = self.class_failures.get(class_, (0, now, now))
        if now - last > capacity.FAILURE_RUN_GAP_S:
            count, since = 0, now
        self.class_failures[class_] = (count + 1, since, now)
        self.counters["launch_failures"] += 1
        self.backoff_until[class_] = self.clock() + self.settings["launch_backoff_s"]
        self.note_attempt(class_, "launch_failed")
        self.note_error("launch", error)
        self.class_errors[class_] = self.last_error

    def launched(self, job, class_, token_hash, instance_id, market, instance_type, warm=False):
        self.failure_streak = self.capacity_streak = 0
        self.class_failures.pop(class_, None)
        self.counters[f"launched_{market}"] += 1
        self.note_attempt(class_, "launched")
        if warm:
            self.counters["launched_warm"] += 1
        job_id = None if job is None else job.id
        instance = Instance(id=instance_id, class_=class_, job_id=job_id, launched_at=self.clock(), market=market,
                            token_hash=token_hash, instance_type=instance_type, warm=warm)
        if job_id is not None:
            self.release_moved(self.bound(self.jobs()))  # the same view of "serves the job" as plan()
        if job_id is not None and self.serving(job_id) is not None:
            # Two launches for one job: the first keeps the job; this one gets no config and the reaper takes it.
            instance.surplus = True
            self.counters["surplus_launches"] += 1
            self.surplus_by_job[job_id] += 1
            if self.surplus_by_job[job_id] == self.surplus_cap_per_job:
                self.counters["surplus_capped"] += 1
                self.log("surplus_capped", job=job_id, kind=class_, surplus=self.surplus_by_job[job_id])
        elif job_id is not None:
            self.by_job[job_id] = instance_id
        self.instances[instance_id] = instance
        self.ctx.providers[self.name_of(instance)] = Machine(self, instance)
        self.log("launched", instance=instance_id, kind=class_, job=self.job_key(job), market=market,
                 type=instance_type, surplus=instance.surplus, **({"warm": True} if warm else {}))

    # -------------------------------------------------------------- terminate

    async def terminate(self, instance, reason):
        """Terminate `instance` (again, if asked again: TerminateInstances is idempotent). The scheduler is told
        when the instance leaves without it asking."""
        if instance.gone:
            return
        instance.terminating = True
        try:
            await self.blocking(self.ec2.terminate_instances, [instance.id])
        except aws.AwsError as error:
            instance.terminating = False  # the next tick's reaper, or the scheduler's destroy retry, tries again
            self.note_error("terminate", error)
            raise capacity.ProviderError("aws_error", f"{error.code}: {error.message}") from None
        self.gone(instance, reason)

    async def terminate_quietly(self, instance, reason):
        try:
            await self.terminate(instance, reason)
        except capacity.ProviderError:
            pass  # noted; the next sweep tries again

    def gone(self, instance, reason):
        if instance.gone:
            return
        instance.state, instance.gone_at, instance.terminating = "gone", self.clock(), False
        instance.reason = instance.reason or reason
        instance.jit = None
        if self.by_job.get(instance.job_id) == instance.id:
            del self.by_job[instance.job_id]
        self.counters["terminated"] += 1
        if instance.known and not instance.adopted and reason != "destroyed":
            self.ctx.vm_gone(self.name_of(instance), instance.id, reason, instance.exit)

    # ------------------------------------------------------------------ sweep

    async def sweep(self):
        """Read every instance tagged for this deployment: fill in restored instances, notice instances that are
        gone, and take strays in for the reaper. One at a time, every sweep_s. With the shared pool on, the same call
        lists the whole account, for its usage; everything but that count sees only this deployment's instances."""
        started = self.clock()
        if self.pool is not None:
            self.pool.tried_at = started
        try:
            described = await self.blocking(self.ec2.describe_instances, {
                **({f"tag:{TAG_DEPLOYMENT}": [self.settings["deployment"]]} if self.pool is None else {}),
                "instance-state-name": [*LIVE_STATES, "shutting-down", "stopping", "stopped"],
            })
        except Exception as error:  # noqa: BLE001 - any failure: health says so; the next sweep tries again
            self.last_sweep_error = (getattr(error, "code", type(error).__name__), self.clock())
            self.note_error("sweep", error)
            if self.pool is not None:
                self.pool.read_failed = True
            return
        finally:
            self.sweeping = False
            self.next_sweep = self.clock() + self.settings["sweep_s"]
        self.last_sweep_ok = started
        pending = set(self.pending)
        if self.pool is not None:
            described = self.note_usage(described, started, pending)
        # GitHub's runner listing is read only when it can change a decision: an unknown live instance with no
        # configured tag (adopted if its runner is busy), or an adopted instance (reaped once its runner is idle).
        runners, self.runner_list_failed = None, False
        if (any(item["id"] not in self.instances and item["id"] not in self.strays
                and item["tags"].get(TAG_TOKEN) not in pending and item["state"] in LIVE_STATES
                and not item["tags"].get(TAG_CONFIGURED) for item in described)
                or any(i.adopted and not i.gone for i in self.instances.values())):
            runners = await self.runner_states()
        self.note_runners(runners)
        seen = set()
        for item in described:
            seen.add(item["id"])
            tags = item["tags"]
            instance = self.instances.get(item["id"])
            if instance is None:
                if tags.get(TAG_TOKEN) in pending:
                    continue  # a launch whose answer has not arrived yet
                instance = self.strays.get(item["id"])
                if instance is None and self.adoptable(item, runners):
                    instance = self.adopt(item, runners)
                elif (instance is None and self.runner_list_failed and item["state"] in LIVE_STATES
                      and started - (item["launch_time"] or started) < self.settings["hello_timeout_s"]):
                    # GitHub could not say whether its runner is busy: decided by a later sweep, and taken for a
                    # stray once hello_timeout_s after its launch passes with GitHub still failing.
                    self.counters["adoption_deferred"] += 1
                    continue
                elif instance is None:
                    instance = self.strays[item["id"]] = Instance(
                        id=item["id"], class_=tags.get(TAG_CLASS), job_id=tags.get(TAG_JOB),
                        launched_at=item["launch_time"] or started, market=tags.get(TAG_MARKET), known=False)
                    self.counters["strays"] += 1
            if not instance.gone:
                instance.state = item["state"]
            instance.instance_type = item["type"] or instance.instance_type
            instance.private_ip = item["private_ip"] or instance.private_ip
            if not instance.synced:
                self.sync(instance, item)
            if instance.known and item["state"] in GONE_STATES and not instance.terminating and not instance.gone:
                if item["state"] in ("stopping", "stopped"):
                    self.spawn(self.terminate_quietly(instance, "instance_stopped"))  # a stopped one still costs
                else:
                    self.gone(instance, "instance_" + item["state"])
        for instance in list(self.instances.values()):
            if (instance.id not in seen and not instance.gone and not instance.terminating
                    and instance.launched_at < started - self.settings["describe_grace_s"]):
                self.gone(instance, "instance_missing")

    def note_usage(self, described, started, pending):
        """Count a listing of the whole account for the shared pool. This deployment's instances in it. One whose
        launch is not answered yet is left out: the launch's own claim counts it. The claim of a launch whose answer was
        lost ends once the listing shows its instance, or is late enough that it would (describe_grace_s: EC2's
        listings lag)."""
        ours = [item for item in described if item["tags"].get(TAG_DEPLOYMENT) == self.settings["deployment"]]
        ids = {item["id"] for item in ours}
        self.pool.note_usage([(item, item["id"] in ids) for item in described
                              if item["id"] not in ids or item["tags"].get(TAG_TOKEN) not in pending], started)
        shown = {item["tags"].get(TAG_TOKEN) for item in ours}
        self.lost = {token: claim for token, claim in self.lost.items()
                     if token not in shown and started < claim["at"] + self.settings["describe_grace_s"]}
        used, now = self.pool_used(), self.clock()
        for market, state in self.pool.markets.items():
            state.usage_read(started, used[market], now)
        return ours

    def sync(self, instance, item):
        """A restored instance's state, read back from its tags."""
        self.read_tags(instance, item)
        if instance.job_id is not None and not isinstance(instance.job_id, str):
            self.by_job.setdefault(instance.job_id, instance.id)
        instance.synced = True

    @staticmethod
    def read_tags(instance, item):
        tags = item["tags"]
        instance.token_hash = tags.get(TAG_TOKEN)
        instance.market = tags.get(TAG_MARKET)
        instance.launched_at = item["launch_time"] or instance.launched_at
        if tags.get(TAG_JOB, "").isdigit():
            instance.job_id = int(tags[TAG_JOB])
        if tags.get(TAG_NOTICE_JOB, "").isdigit():
            instance.notice_job = int(tags[TAG_NOTICE_JOB])
        for tag, field in ((TAG_CONFIGURED, "configured_at"), (TAG_INTERRUPTED, "interrupted_at")):
            if tags.get(tag):
                try:
                    setattr(instance, field, float(tags[tag]))
                except ValueError:
                    setattr(instance, field, instance.launched_at)

    # --------------------------------------------------------------- adoption

    async def runner_states(self):
        """runner name -> GitHub's record of it ({status, busy, ...}) in the primary repository, or None when it
        cannot be read: no client, or an error (runner_list_failed; the next sweep reads it again)."""
        github = self.ctx.github
        if github is None or not callable(getattr(github, "runners", None)):
            return None
        try:
            listed = await self.blocking(github.runners)
        except Exception as error:  # noqa: BLE001 - any failure (an outage, a rate limit): adopt by the tags alone
            self.runner_list_failed = True
            self.counters["runner_list_failed"] += 1
            self.note_github_error("runner_list", error)
            self.log("runner_list_failed", status=getattr(error, "status", None),
                     error=f"{type(error).__name__}: {str(error)[:200]}")
            return None
        return {runner.get("name"): runner for runner in listed or () if isinstance(runner, dict)}

    def adoptable(self, item, runners):
        """Whether an unknown live instance of this deployment is running a job for a previous controller: it had
        its runner config (TAG_CONFIGURED), or GitHub lists its runner as busy (the configured tag was lost with
        the controller that was writing it). It needs its token tag, so that its /host/* calls can be checked."""
        tags = item["tags"]
        if item["state"] not in LIVE_STATES or not tags.get(TAG_TOKEN):
            return False
        if tags.get(TAG_CONFIGURED):
            return True
        runner = (runners or {}).get(self.runner_name(item["id"]))
        return bool(runner and runner.get("busy"))

    def adopt(self, item, runners):
        """Take in a previous controller's instance that is running a job, and leave it to finish. It is never
        handed to the scheduler, which has no VM for it: the reaper takes it once its job ends (reap_policy)."""
        now = self.clock()
        instance = Instance(id=item["id"], class_=item["tags"].get(TAG_CLASS), job_id=item["tags"].get(TAG_JOB),
                            launched_at=item["launch_time"] or now, adopted=True, handed=True, created=True)
        self.read_tags(instance, item)
        if instance.configured_at is None:
            instance.configured_at = now  # GitHub lists its runner busy: it had its config
        self.instances[instance.id] = instance
        self.counters["adopted"] += 1
        runner = (runners or {}).get(self.runner_name(instance.id))
        if runner is not None and not runner.get("busy"):
            instance.runner_idle_since = now
        self.log("adopted", instance=instance.id, kind=instance.class_, job=instance.job_id, market=instance.market,
                 configured_at=instance.configured_at, runner_busy=None if runner is None else bool(runner.get("busy")))
        return instance

    def note_runners(self, runners):
        """When each adopted instance's runner has been listed idle (by GitHub, not busy) since. A runner GitHub
        does not list proves nothing (it may be registered in another repository), nor does a failed listing."""
        if runners is None:
            return
        now = self.clock()
        for instance in self.instances.values():
            if not instance.adopted or instance.gone:
                continue
            runner = runners.get(self.runner_name(instance.id))
            if runner is None or runner.get("busy"):
                instance.runner_idle_since = None
            elif instance.runner_idle_since is None:
                instance.runner_idle_since = now

    def version_description(self):
        return VERSION_PREFIX + self.settings["deployment"]

    def templates(self):
        return {cls["launch_template_id"] for cls in self.settings["classes"].values()} | self.used_templates

    async def sweep_templates(self):
        """Delete this deployment's per-launch template versions older than template_version_max_age_s: those a
        failed delete or a stopped controller left behind, each holding an instance token in its user data, and
        each counting towards EC2's limit of versions per template. Only versions whose VersionDescription names
        this deployment are touched, never the template's default version. Every template_sweep_s."""
        try:
            cutoff = self.clock() - self.settings["template_version_max_age_s"]
            mark = self.version_description()
            for template in sorted(self.templates()):
                try:
                    await self.sweep_template(template, mark, cutoff)
                except Exception as error:  # noqa: BLE001 - one template's failure leaves the others swept
                    self.note_error("template_sweep", error)
                    self.log("template_sweep_failed", template=template, error=str(error))
        finally:
            self.template_sweeping = False
            self.next_template_sweep = self.clock() + self.settings["template_sweep_s"]

    async def sweep_template(self, template, mark, cutoff):
        versions = await self.blocking(self.ec2.describe_launch_template_versions, template)
        stale = sorted(v["version"] for v in versions
                       if v["description"] == mark and not v["default"]
                       and v["create_time"] is not None and v["create_time"] <= cutoff)
        for start in range(0, len(stale), 200):
            chunk = stale[start:start + 200]
            failed = await self.blocking(self.ec2.delete_launch_template_versions, template, chunk)
            self.counters["template_versions_swept"] += len(chunk) - len(failed)
            if failed:
                self.counters["template_version_delete_failed"] += len(failed)
            self.log("template_versions_swept", template=template, versions=chunk, failed=failed)

    def tag(self, instance, tags):
        async def send():
            try:
                await self.blocking(self.ec2.create_tags, [instance.id], tags)
            except aws.AwsError as error:
                self.note_error("tag", error)

        self.spawn(send())

    # ------------------------------------------------------------------ routes

    def route(self, handler):
        """A /host/* route: fn(payload, authorization) on a listener thread, running `handler` on the loop."""

        def call(payload, authorization):
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self.ctx.loop:
                return handler(payload, authorization)

            # A caller that gives up must never leave a handler to run unseen (a hello that hands out the config
            # with nobody to read it). So the handler starts only if the caller has not given up, and a caller
            # that times out after it started waits for its answer: the handler does not await, so that is short.
            lock = threading.Lock()
            state = {"started": False, "abandoned": False}

            async def on_loop():
                with lock:
                    if state["abandoned"]:
                        return None
                    state["started"] = True
                return handler(payload, authorization)

            future = asyncio.run_coroutine_threadsafe(on_loop(), self.ctx.loop)
            try:
                return future.result(self.request_timeout_s)
            except concurrent.futures.TimeoutError:
                with lock:
                    if not state["started"]:
                        state["abandoned"] = True
                        future.cancel()
                        return 503, {"error": "busy", "retry_after_s": 5}
                return future.result()

        return call

    def authenticate(self, payload, authorization):
        """(instance, None) for a request carrying the instance's own token, else (None, (status, body)). An
        unknown instance and a wrong token get the same 403."""
        instance_id = payload.get("instance") if isinstance(payload, dict) else None
        scheme, _, token = (authorization or "").partition(" ")
        instance = self.instances.get(instance_id) if isinstance(instance_id, str) else None
        if instance is None or scheme != "Bearer" or not token or instance.gone:
            self.counters["host_forbidden"] += 1
            return None, (403, {"error": "forbidden"})
        if instance.token_hash is None:
            return None, (503, {"error": "not_ready", "retry_after_s": 5})  # restored, tags not read back yet
        if not hmac.compare_digest(digest(token), instance.token_hash):
            self.counters["host_forbidden"] += 1
            return None, (403, {"error": "forbidden"})
        return instance, None

    def hello(self, payload, authorization):
        """The instance asks for its runner config: 200 {jitconfig, runner_name} once, 202 while the scheduler
        has not minted it yet, 403 for a wrong token, a second hello, an instance that had a spot notice (its
        runner would only take a job EC2 is about to kill; the reaper takes it), or one that will never have one."""
        instance, refusal = self.authenticate(payload, authorization)
        if refusal:
            return refusal
        now = self.clock()
        instance.hello_at = instance.hello_at or now
        if instance.configured_at is not None:
            self.counters["hello_repeated"] += 1
            self.log("hello_refused", instance=instance.id, reason="already_configured")
            return 403, {"error": "already_configured"}
        if instance.interrupted_at is not None:
            self.counters["hello_interrupted"] += 1
            self.log("hello_refused", instance=instance.id, reason="interrupted")
            return 403, {"error": "interrupted"}
        if instance.surplus or instance.terminating or (instance.jit is None and instance.restored):
            self.counters["hello_no_runner"] += 1
            return 403, {"error": "no_runner"}
        if instance.jit is None:
            return 202, {"retry_after_s": 3}
        jit, instance.jit, instance.configured_at = instance.jit, None, now
        self.tag(instance, {TAG_CONFIGURED: str(int(now))})
        self.log("configured", instance=instance.id, wait_s=round(now - instance.launched_at, 1))
        return 200, {"jitconfig": jit, "runner_name": self.ctx.runner_prefix + instance.id}

    def interrupt(self, payload, authorization):
        """A spot interruption notice: recorded once per instance, with its job, then on_interrupt. With no job
        bound yet, late_bound() hands it over for the job the runner takes later."""
        instance, refusal = self.authenticate(payload, authorization)
        if refusal:
            return refusal
        if instance.interrupted_at is not None:
            return 200, {"recorded": False}
        now = self.clock()
        instance.interrupted_at = now
        job = self.job_of(instance, self.jobs())
        record = {"instance": instance.id, "class": instance.class_, "market": instance.market,
                  "job_id": job.id if job is not None else instance.job_id,
                  "run_id": getattr(job, "run_id", None), "run_attempt": getattr(job, "run_attempt", None),
                  "job_name": getattr(job, "name", None), "action": payload.get("action"),
                  "action_time": payload.get("time"), "at": now}
        self.interrupts.append(record)
        self.counters["interrupts"] += 1
        self.log("interrupt", **record)
        tags = {TAG_INTERRUPTED: str(int(now))}
        if job is not None:
            instance.notice_job = job.id
            tags[TAG_NOTICE_JOB] = str(job.id)
        self.tag(instance, tags)
        idle_warm = instance.warm and not instance.handed  # no job on it: the reaper takes it, nothing to re-run
        if self.ctx.interrupted is not None and not idle_warm:
            try:
                self.ctx.interrupted(dict(record))  # the scheduler's reclaim retry (reclaim_retry.py)
            except Exception as error:  # noqa: BLE001 - the notice is recorded here whatever the scheduler does
                self.note_error("interrupted", error)
        try:
            self.on_interrupt(instance, job)
        except Exception as error:  # noqa: BLE001 - a hook's failure never loses the record
            self.note_error("on_interrupt", error)
        return 200, {"recorded": True}

    def exit(self, payload, authorization):
        """The runner exited: the scheduler retires the VM, which terminates the instance."""
        instance, refusal = self.authenticate(payload, authorization)
        if refusal:
            return refusal
        if instance.exited_at is not None:
            return 200, {"recorded": False}
        now = self.clock()
        exit_info = payload.get("exit") if isinstance(payload.get("exit"), dict) else {}
        instance.exited_at = instance.job_done_at = now
        instance.exit = {key: exit_info[key] for key in ("code", "signal") if key in exit_info}
        self.log("exit", instance=instance.id, **instance.exit)
        if not instance.adopted:  # an adopted instance has no VM: the reaper takes it exit_grace_s from now
            self.ctx.vm_gone(self.name_of(instance), instance.id, "runner_exited", instance.exit)
        return 200, {"recorded": True}


def create(ctx):
    return Ec2SpotFleet(ctx)
