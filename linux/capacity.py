"""Capacity providers: what the CI scheduler asks of whatever runs its VMs.

The scheduler owns jobs, runners, fairness and the /place ledger; a provider owns machines. Each
registry class (ci_classes.py) names its provider. A provider plans creates for its own classes and
runs the VM lifecycle: create -> assign (a JIT runner config) -> destroy. This build has one,
LocalFcdProvider: the server's own fcd over its Unix socket, admitted by the host's measured
memory and pressure (scheduler.plan_creates, with dynamic_admission's candidate when enabled).
The classes of any other provider are served by a capacity provider plugin's fleet, which adds
one provider per machine it drives (providers.py).

Errors: a provider raises ProviderError (fcd's FcdError is one) with a short `code`; `capacity`
means "no room right now", which the scheduler backs off from without counting a failure.
"""

# A failure more than this long after the class's previous one starts a new run of failures: a lone
# failure, a quiet class, then another failure hours later is two transient failures, not a sustained one.
FAILURE_RUN_GAP_S = 600.0


class ProviderError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(code)
        self.code, self.detail = code, str(detail)[:300]


class CapacityProvider:
    """The interface. `vm` is a scheduler.Vm (fields used: id, kind, runner_name)."""

    name = None

    def classes(self):
        """The registry classes this provider serves, in registry order."""
        raise NotImplementedError

    def snapshot(self):
        """The provider's resource reading admission plans from (a host snapshot for fcd)."""
        raise NotImplementedError

    def plan(self, cfg, snap, wanted, oldest, fleet, booting, peaks, scratch=(), scratch_out=None, candidate=None):
        """(classes to create a VM for, in order; refusal reasons) for this provider's classes."""
        raise NotImplementedError

    def headroom(self, kind, cfg, snap, wanted, oldest, fleet, booting, peaks, candidate=None):
        """How many more VMs of `kind` it could start now, given the rest of `wanted`."""
        raise NotImplementedError

    async def create(self, kind, scratch=None):
        """A new VM: {vm, runner_name, shape?, phases_ms?}. `scratch` False: create it without RAM scratch."""
        raise NotImplementedError

    async def assign(self, vm, jit_config):
        """Start the runner on a ready VM: {phases_ms?}."""
        raise NotImplementedError

    async def destroy(self, vm):
        """One attempt to destroy the VM; already gone is success."""
        raise NotImplementedError

    async def list(self):
        """The ids of the VMs it has now."""
        raise NotImplementedError

    async def metrics(self):
        """fcd's metrics reply shape: vms, shapes, recent, slice, slots, clone_ms, counters, scratch?"""
        raise NotImplementedError

    def usage(self, vm):
        """{rss_peak, disk_written} of a VM's process, as far as the provider can read them."""
        raise NotImplementedError

    def health(self):
        """A small view for /status.json."""
        raise NotImplementedError


class LocalFcdProvider(CapacityProvider):
    """The server's own fcd. `fcd` has `call(op, timeout, **fields)` (scheduler.FcdClient), `host`
    reads procfs and the VM slice (scheduler.Host), and `planner` is scheduler.plan_creates (given,
    not imported, so this module stays importable by the scheduler that defines it)."""

    name = "local"

    def __init__(self, cfg, fcd, host, planner):
        self.cfg, self.fcd, self.host, self.planner = cfg, fcd, host, planner
        self.last_error = None  # the code of the last failed fcd call, None after one succeeds

    async def call(self, op, timeout, **fields):
        try:
            reply = await self.fcd.call(op, timeout, **fields)
        except ProviderError as error:
            self.last_error = error.code
            raise
        self.last_error = None
        return reply

    def classes(self):
        return self.cfg.classes.of_provider(self.name)

    def snapshot(self):
        return self.host.snapshot()

    def plan(self, cfg, snap, wanted, oldest, fleet, booting, peaks, scratch=(), scratch_out=None, candidate=None,
             **priority):
        # `priority`: plan_creates' priority=/held_out=, passed only when the scheduler gives them, so a
        # planner without them (a test's stand-in) is called exactly as before.
        return self.planner(cfg, snap, wanted, oldest, fleet, booting, peaks, scratch, scratch_out, candidate, **priority)

    def headroom(self, kind, cfg, snap, wanted, oldest, fleet, booting, peaks, candidate=None):
        creates, _ = self.planner(cfg, snap, wanted, oldest, fleet, booting, peaks, candidate=candidate)
        return creates.count(kind)

    async def create(self, kind, scratch=None, size=None):
        """`size`: the fcd size to create instead of the class's configured one (Scheduler.create_size, while fcd does not
        serve that size); None, the default, is the configured size."""
        return await self.call(
            "create", self.cfg.create_timeout_s, **{"class": size or self.cfg.classes.size_of(kind)},
            **({"scratch": False} if scratch is False else {}),
        )

    async def assign(self, vm, jit_config):
        return await self.call(
            "assign", self.cfg.assign_timeout_s, vm=vm.id, jit_config=jit_config, runner_name=vm.runner_name
        )

    async def destroy(self, vm):
        return await self.call("destroy", 60, vm=vm.id)

    async def memory_nodes(self, vm):
        """{NUMA node: bytes} of the VM's memory, or None. An observation: its failure is not the provider's
        (`last_error`), so it does not go through `call`."""
        return (await self.fcd.call("memory_nodes", 1, vm=vm.id)).get("memory_by_node")

    async def list(self):
        return {v["vm"] for v in (await self.call("list", 15))["vms"]}

    async def metrics(self):
        return await self.call("metrics", 15)

    def usage(self, vm):
        return self.host.usage(vm.pid)

    def health(self):
        return {"classes": list(self.classes()), "last_error": self.last_error}
