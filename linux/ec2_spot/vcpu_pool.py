"""The shared vCPU pool of the EC2 spot provider (the `vcpu_pool` setting): what AWS allows, and what is used.

AWS limits the vCPUs of an account's running instances per Region, with one quota for spot and one for on-demand
instances of the Standard families (aws.STANDARD_SERIES). With the pool on, every class of the provider draws on those
two limits instead of a machine count of its own. provider.py decides what to launch; this module keeps the numbers:

- a Market's `limit`: its applied quota, read from Service Quotas every quota_refresh_s. A failed read keeps the last
  good value. With no good read yet there is no limit here, and AWS's refusals are the only one.
- the usage read: the account's instances as the provider's last sweep listed them (`counted`), whoever launched them.
- a refusal: AWS has the last word. A market AWS refused for its quota is closed until usage has been read again. What
  that read counts then is the most the market may use (`ceiling`), whatever the quota says, so that vCPUs AWS counts
  and the listing does not show (a spot request not closed yet, a capacity reservation) do not cost one refused launch
  after another. The ceiling rises again by CEILING_STEP, then twice that, and so on, every CEILING_LIFT_S without a
  refusal.

Stdlib only; no AWS call and no clock of its own.
"""

import math

from ec2_spot import aws

SPOT, ON_DEMAND = "spot", "on-demand"
# EC2's error codes for a vCPU quota that is used up: spot's, and on-demand's.
QUOTA_ERRORS = frozenset({"MaxSpotInstanceCountExceeded", "VcpuLimitExceeded"})
# The states an instance counts in. AWS documents that a stopping or stopped one does not count, and that a terminated
# spot instance does until its request is closed, so one that is shutting down still counts here, in both markets.
COUNTED_STATES = frozenset({"pending", "running", "shutting-down"})
DEFAULTS = {
    "on_demand_reserve_vcpus": 8,
    "quota_refresh_s": 180,
    "spot_quota_code": "L-34B43A08",  # All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests
    "on_demand_quota_code": "L-1216C47A",  # Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances
    "endpoint_url": None,
}
UNKNOWN_VCPUS = 192  # what an instance counts for when neither EC2 nor its type's name says: a large one, never zero
REREAD_S = 10  # the least time between two usage reads the pool asks for ahead of the provider's sweep_s
QUOTA_RETRY_S = 60  # the next try after a failed quota read, or after a refusal, when quota_refresh_s is longer
LOST_CLAIM_S = 300  # the longest a launch that may have run without an answer keeps its vCPUs with no usage read since
CEILING_STEP, CEILING_LIFT_S = 16, 30
CEILING_STEP_MAX = 4096  # past this step the ceiling is dropped (a market whose quota was never read)
UNREAD_ROOM_VCPUS = 256  # the room `headroom` reports for a market with no limit read yet


class QuotaRefused(Exception):
    """AWS refused a launch because the market's vCPU quota is used up."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def item_vcpus(item):
    """The vCPUs of one listed instance (aws.Ec2.describe_instances): the larger of what EC2 says it runs with and what
    its type has, because AWS does not document which one the quota counts when CPU options lower it."""
    return max(item.get("vcpus") or 0, aws.instance_vcpus(item["type"]) or 0) or UNKNOWN_VCPUS


class Market:
    def __init__(self, reserve=0):
        self.reserve = reserve  # vCPUs of the limit never used
        self.limit = None  # the applied quota, None: never read
        self.read_at = None  # when it was last read
        self.closed = False  # AWS refused, and usage has not been read since
        self.refused_at = None
        self.ceiling = None
        self.step, self.lift_at = CEILING_STEP, 0.0

    def set_limit(self, limit, now):
        """A good quota read. A first or a higher one ends what a refusal under the old one left."""
        if self.limit is None or limit > self.limit:
            self.closed, self.ceiling = False, None
        self.limit, self.read_at = limit, now

    def refuse(self, now):
        self.closed, self.refused_at, self.ceiling = True, now, None

    def usage_read(self, started, used, now):
        """Usage was read by a call that `started` then: `used` vCPUs in this market, launches on the way included."""
        if self.closed and started >= self.refused_at:
            self.closed, self.ceiling = False, used
            self.step, self.lift_at = CEILING_STEP, now + CEILING_LIFT_S

    def allowed(self, now):
        """The most vCPUs the market may use now, its reserve left out. math.inf: nothing says yet."""
        if self.closed:
            return 0
        while self.ceiling is not None and now >= self.lift_at:
            self.ceiling += self.step
            self.step, self.lift_at = self.step * 2, self.lift_at + CEILING_LIFT_S
            if self.step > CEILING_STEP_MAX or (self.limit is not None and self.ceiling >= self.limit):
                self.ceiling = None
        return min(math.inf if each is None else each for each in (self.limit, self.ceiling)) - self.reserve

    def room(self, used, now):
        return max(0, self.allowed(now) - used)

    def attainable(self, others, now):
        """The most vCPUs this deployment could have here with nothing of its own running and `others` used outside."""
        if self.limit is None and self.closed:
            return math.inf  # nothing says yet: the usage read that reopens the market will
        return (self.allowed(now) if self.limit is None else self.limit - self.reserve) - others


class VcpuPool:
    def __init__(self, settings):
        self.settings = settings
        self.markets = {SPOT: Market(), ON_DEMAND: Market(settings["on_demand_reserve_vcpus"])}
        self.codes = {SPOT: settings["spot_quota_code"], ON_DEMAND: settings["on_demand_quota_code"]}
        self.counted = {}  # instance id -> (market, vCPUs, whether it is this deployment's), of the last usage read
        self.listed = frozenset()  # every instance id that read decides about, counted or not
        self.read_at = None  # when the last good usage read started
        self.tried_at = None  # when the last one started, good or not
        self.read_failed = False  # a usage read has failed: launch on what is known
        self.next_quota, self.quota_tried_at, self.reading_quota = 0.0, None, False

    @property
    def ready(self):
        """Whether usage was read, or could not be. Until then a restarted launcher does not know what runs."""
        return self.read_at is not None or self.read_failed

    def note_usage(self, items, started):
        """The account's instances (`items`: [(listed instance, whether it is this deployment's)])."""
        self.read_at = started
        self.listed = frozenset(item["id"] for item, _ in items)
        self.counted = {item["id"]: (SPOT if item["lifecycle"] == "spot" else ON_DEMAND, item_vcpus(item), ours)
                        for item, ours in items
                        if item["state"] in COUNTED_STATES and aws.standard_family(item["type"])}

    def others(self, market):
        """vCPUs used in `market` by instances outside this deployment."""
        return sum(vcpus for where, vcpus, ours in self.counted.values() if where == market and not ours)

    def reread_due(self, now, unsure):
        """Whether to read usage ahead of the sweep: a market is closed until it is, or (`unsure`) a job waits for the
        vCPUs of instances that have been terminated since, or a launch may have run without an answer."""
        return ((unsure or any(market.closed for market in self.markets.values()))
                and (self.tried_at is None or now - self.tried_at >= REREAD_S))

    def quota_due(self, now):
        return not self.reading_quota and now >= self.next_quota

    def quota_soon(self, now):
        """After a refusal: read the quotas again, at most every QUOTA_RETRY_S."""
        self.next_quota = min(self.next_quota, max(now, (self.quota_tried_at or 0.0) + QUOTA_RETRY_S))
