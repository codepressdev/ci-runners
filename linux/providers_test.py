"""The capacity provider plugin seam (providers.py) through the scheduler and its real listener.

The plugin here is FakeFleet, a fleet of machines that dial in, written in this file and handed to the scheduler
through providers.load's `importer` (one test imports a module file from a configured `path` instead). Its class
names are deliberately not the ones any deployment uses: nothing in the package may depend on a class name.
fcd, GitHub, the host and the clock are scheduler_test's fakes.
"""

import asyncio
import collections
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock
import urllib.error
import urllib.request

import capacity
import github_app
import providers
import scheduler
import status_page
from scheduler_test import REPO, SMALL, SchedulerCase, inline, no_sleep

PROVIDER = "edge"
EDGE = "edge-x"  # the plugin's class; `medium` may spill to it
EDGE_LABELS = ["self-hosted", "Linux", "ARM64", "edge-pool-x"]
EDGE_TOOLS = "edge-pool-x-tools"
TOKEN = "fixture-token"
BASE = {"repositories": [REPO], "github_app": {"app_id": 1, "private_key_path": "/unused"},
        "webhook": {"secret_path": "unused"}}
PLUGIN = {
    **BASE,
    "providers": {"plugins": [{"module": "fake_fleet", "provider": PROVIDER, "settings": {"token": TOKEN}}]},
    "classes": [{"name": "small"}, {"name": "medium", "spill": EDGE}, {"name": "large"}, {"name": "fast"},
                {"name": EDGE, "provider": PROVIDER, "placement_class": EDGE, "labels": EDGE_LABELS,
                 "tools_label": EDGE_TOOLS}],
}


class FakeMachine(capacity.CapacityProvider):
    """One machine of the fleet, registered in the scheduler's providers as "<provider>:<machine id>"."""

    def __init__(self, fleet, machine_id, free, tools=()):
        self.fleet, self.machine_id = fleet, machine_id
        self.name = f"{fleet.ctx.provider}:{machine_id}"
        self.free = collections.Counter(free)
        self.tools = set(tools)
        self.vms = {}
        self.made = 0

    def supports_tools(self, kind):
        return kind in self.tools

    async def create(self, kind, scratch=None, tools=False):
        if self.free[kind] <= 0:
            raise capacity.ProviderError("capacity", self.name)
        self.free[kind] -= 1
        self.made += 1
        vm_id = f"{self.machine_id}-{self.made}"
        self.vms[vm_id] = kind
        return {"vm": vm_id, "runner_name": self.fleet.ctx.runner_prefix + vm_id, "tools_ready": tools}

    async def assign(self, vm, jit_config):
        return {"phases_ms": {"start": 1.0}}

    async def destroy(self, vm):
        kind = self.vms.pop(vm.id, None)
        if kind is not None:
            self.free[kind] += 1
        return {"vm": vm.id, "gone": True}

    async def list(self):
        return set(self.vms)

    async def metrics(self):
        return {"vms": [], "recent": []}

    def usage(self, vm):
        return {"rss_peak": None, "disk_written": None}

    def health(self):
        return {"free": dict(self.free)}


class FakeFleet:
    """The fleet contract providers.py documents, over FakeMachines. Its one route, /host/hello, checks the token
    its settings name and registers the machine on the scheduler's loop, as a real plugin's listener thread must."""

    request_timeout_s = 7.0

    def __init__(self, ctx):
        self.ctx = ctx
        self.machines = {}
        self.calls = []
        self.restored = []

    def machine(self, machine_id, free=None, tools=()):
        machine = self.machines.get(machine_id)
        if machine is None:
            machine = self.machines[machine_id] = self.ctx.providers[f"{self.ctx.provider}:{machine_id}"] = (
                FakeMachine(self, machine_id, {}, tools))
        if free is not None:
            machine.free = collections.Counter(free)
        return machine

    def hello(self, payload, authorization):
        if authorization != f"Bearer {self.ctx.settings['token']}":
            return 401, {"error": "unauthorized"}

        async def register():
            self.machine(payload["machine"], payload["free"], payload.get("tools", ()))

        asyncio.run_coroutine_threadsafe(register(), self.ctx.loop).result(5)
        return 200, {"ok": True}

    # The contract the scheduler calls.

    def tick(self, now):
        self.calls.append(("tick", now))

    def plan(self, wanted, oldest, tools_wanted=None):
        self.calls.append(("plan", dict(wanted)))
        creates = []
        for kind, count in wanted.items():
            for _ in range(count):
                machine = max(self.machines.values(), key=lambda m: m.free[kind] - creates.count((kind, m.name)),
                              default=None)
                if machine is not None and machine.free[kind] - creates.count((kind, machine.name)) > 0:
                    creates.append((kind, machine.name))
        return creates

    def live(self, kind):
        return any(kind in machine.free for machine in self.machines.values())

    def headroom(self, kind, tools=False):
        return sum(machine.free[kind] for machine in self.machines.values() if not tools or kind in machine.tools)

    def remaining_headroom(self, kind, reserved, oldest):
        return max(0, self.headroom(kind) - sum(reserved.values()))

    def restore(self, vm):
        self.restored.append(vm.id)
        self.machine(vm.provider.split(":", 1)[1]).vms[vm.id] = vm.kind

    def health(self):
        return {"machines": len(self.machines)}

    def routes(self):
        return {"/host/hello": self.hello}

    def public_health(self):
        return {"fake_fleet": {"machines": len(self.machines)}}


FAKE_MODULE = types.ModuleType("fake_fleet")
FAKE_MODULE.create = FakeFleet


def importer(name, modules=None):
    modules = {"fake_fleet": FAKE_MODULE} if modules is None else modules
    if name not in modules:
        raise ModuleNotFoundError(f"No module named {name!r}")
    return modules[name]


def post(server, path, body=b"{}", authorization=None):
    request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{path}", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": authorization} if authorization else {})})
    try:
        response = urllib.request.urlopen(request, timeout=10)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read()
        return response.status, json.loads(raw) if raw else None


class PluginCase(SchedulerCase):
    """A scheduler built from a config.json through load_config, so its plugin comes from `providers.plugins`."""

    raw = BASE

    def write(self, raw):
        path = self.tmp / "config.json"
        path.write_text(json.dumps(raw))
        return path

    def load(self, raw=None, **kwargs):
        return scheduler.load_config(self.write(self.raw if raw is None else raw), env={}, root=self.tmp,
                                     importer=kwargs.pop("importer", importer))

    def make(self, **overrides):
        cfg = self.load()
        for name, value in {"warm": {}, "poll_workflows": [], **overrides}.items():
            setattr(cfg, name, value)
        sched = scheduler.Scheduler(cfg, self.fcd, self.gh, self.host, clock=self.clock, sleep=no_sleep,
                                    blocking=inline, sink=self.rows.append)
        sched.reconcile_at = float("inf")
        sched.resource_reader = types.SimpleNamespace(read=lambda now: {})
        sched.fork_runs = False  # the fork PR setting read as off: plugin starts need it
        sched.fork_check_at = self.clock() + cfg.host_fork_check_s
        return sched

    def listen(self, **kwargs):
        server = github_app.serve(github_app.WebhookJobs(REPO), b"secret", port=0, **kwargs)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def queue(self, job_id, labels, repository=REPO, run_id=7):
        self.sched.observe({"id": job_id, "run_id": run_id, "run_attempt": 1, "labels": labels, "status": "queued",
                            "queued_at": self.clock(), "head_repo": repository, "repository": repository})


class NoPluginTests(PluginCase):
    async def test_without_a_plugin_every_host_path_is_404_and_the_local_pool_runs_as_before(self):
        self.assertEqual(self.sched.cfg.plugins, ())
        self.assertIsNone(self.sched.remote)
        self.assertEqual(self.sched.listener_options(), {})
        server = self.listen(place=self.sched.place_from_http, **self.sched.listener_options())
        for path in ("/host/hello", "/host/poll", "/host/anything"):
            with self.subTest(path=path):
                code, value = await asyncio.to_thread(post, server, path, b'{"machine": "m1"}', f"Bearer {TOKEN}")
                self.assertEqual((code, value), (404, {"error": "not_found"}))
        self.assertEqual(set(self.sched.health()), {"v", "heartbeat_age_s"})
        self.assertNotIn("remote", self.sched.status())
        self.deliver(1, "queued", labels=SMALL)
        await self.settle()
        self.assertEqual([op["class"] for op in self.fcd.ops("create")], ["small"])
        self.assertEqual(self.only_vm().provider, "local")

    async def test_a_class_of_a_provider_no_plugin_names_is_refused_at_load(self):
        raw = {**PLUGIN, "providers": {"plugins": []}}
        with self.assertRaisesRegex(ValueError, "unknown provider 'edge'"):
            self.load(raw)
        # A last good registry saved with the plugin does not bring its classes back without it.
        (self.tmp / "sched").mkdir()
        scheduler.ci_classes.write_last_good(self.tmp / "sched" / scheduler.ci_classes.LAST_GOOD,
                                             self.load(PLUGIN).classes)
        with self.assertRaisesRegex(ValueError, "invalid classes"):
            self.load(raw)


class PluginTests(PluginCase):
    raw = PLUGIN

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fleet = self.sched.remote

    async def hello(self, machine="m1", free=None, tools=()):
        server = self.listen(**self.sched.listener_options())
        body = json.dumps({"machine": machine, "free": {EDGE: 2} if free is None else free, "tools": list(tools)})
        return await asyncio.to_thread(post, server, "/host/hello", body.encode(), f"Bearer {TOKEN}")

    async def test_the_plugin_is_created_with_its_context_and_routes_through_the_real_listener(self):
        self.assertIsInstance(self.fleet, FakeFleet)
        ctx = self.fleet.ctx
        self.assertEqual((ctx.provider, ctx.settings, ctx.runner_prefix), (PROVIDER, {"token": TOKEN},
                                                                           scheduler.RUNNER_PREFIX))
        self.assertIs(ctx.classes, self.sched.classes)
        self.assertIs(ctx.providers, self.sched.providers)
        self.assertIs(ctx.loop, asyncio.get_running_loop())
        self.assertIs(ctx.cfg, self.sched.cfg)
        self.assertEqual(ctx.vm_gone, self.sched.remote_vm_gone)
        options = self.sched.listener_options()
        self.assertEqual((sorted(options["routes"]), options["timeout"]), (["/host/hello"], 7.0))
        server = self.listen(**options)
        self.assertEqual(await asyncio.to_thread(post, server, "/host/hello", b'{"machine": "m1", "free": {}}'),
                         (401, {"error": "unauthorized"}))
        self.assertEqual(await self.hello(), (200, {"ok": True}))
        self.assertIn(f"{PROVIDER}:m1", self.sched.providers)
        for path in ("/host/poll", "/host/exit"):  # paths the plugin does not route
            self.assertEqual(await asyncio.to_thread(post, server, path, b"{}"), (404, {"error": "not_found"}))
        # /health carries the fleet's public view beside its own keys, which it never replaces.
        health = self.sched.health()
        self.assertEqual(health["fake_fleet"], {"machines": 1})
        self.assertEqual(health["v"], 1)
        self.assertEqual(self.sched.status()["remote"]["classes"][EDGE]["headroom"], 2)

    async def test_the_scheduler_plans_the_plugin_class_through_the_fleet(self):
        await self.hello(free={EDGE: 2}, tools=[EDGE])
        self.queue(1, EDGE_LABELS)
        self.queue(2, EDGE_LABELS + [EDGE_TOOLS])
        self.assertEqual((self.sched.jobs[1].tools_required, self.sched.jobs[2].tools_required), (False, True))
        await self.settle()
        self.assertIn(("plan", {EDGE: 2}), self.fleet.calls)
        self.assertTrue(any(call[0] == "tick" for call in self.fleet.calls))
        self.assertEqual(sorted((vm.kind, vm.provider) for vm in self.sched.vms), [(EDGE, f"{PROVIDER}:m1")] * 2)
        self.assertEqual(self.fcd.ops("create"), [])  # never the local pool
        # A machine with the class's tools mints every runner with the class's tools label, so it can take either job.
        self.assertEqual(list(self.gh.extra_labels.values()), [[EDGE_TOOLS]] * 2)
        self.assertEqual(self.fleet.headroom(EDGE), 0)

    async def test_place_answers_server_for_the_plugin_class_while_the_fleet_has_room(self):
        body = {"run_id": "100", "run_attempt": "1", "workflow": "CI", "counts": {EDGE: 1}}
        (code, answer), _ = self.sched._place_authenticated(body, trusted=True)
        self.assertEqual((code, answer["routes"][EDGE]["route"]), (200, "hosted"))  # no machine yet
        await self.hello()
        (code, answer), _ = self.sched._place_authenticated({**body, "run_id": "101"}, trusted=True)
        self.assertEqual((code, answer["routes"][EDGE]["route"]), (200, "server"))

    async def test_a_local_class_spills_to_the_plugin_class_from_config(self):
        await self.hello(free={EDGE: 2})
        self.host.snap["mem_psi"] = 99  # the local pool has no room
        self.assertEqual(self.sched.spill_classes(), {"medium": EDGE})
        body = {"run_id": "100", "run_attempt": "1", "workflow": "CI", "counts": {"medium": 1},
                "spill_counts": {"medium": 1}}
        (code, answer), _ = self.sched._place_authenticated(body, trusted=True)
        self.assertEqual((code, answer.get("spills")), (200, {"medium": "remote"}))
        self.assertEqual(self.sched.router.decisions["100:1"]["inputs"]["medium"]["spill_class"], EDGE)
        self.assertEqual(self.sched.router.promised(EDGE), 1)
        self.assertEqual(self.sched.spill_reservations(self.sched.queue_view(self.clock())), {EDGE: 1})
        # A decision saved before the target was recorded spilled to the source class's configured target.
        del self.sched.router.decisions["100:1"]["inputs"]["medium"]["spill_class"]
        self.assertEqual(self.sched.spill_reservations(self.sched.queue_view(self.clock())), {EDGE: 1})
        # A class with no spill configured never spills.
        (code, answer), _ = self.sched._place_authenticated(
            {**body, "run_id": "101", "counts": {"small": 1}, "spill_counts": {"small": 1}}, trusted=True)
        self.assertNotIn("spills", answer)

    async def test_another_repositorys_job_of_the_plugin_class_is_not_demand_here(self):
        other = "acme/gadgets"
        self.sched = self.make(repositories=(REPO, other))
        self.fleet = self.sched.remote
        self.queue(1, EDGE_LABELS, repository=other)
        self.queue(2, EDGE_LABELS)
        self.assertEqual(list(self.sched.jobs), [2])
        self.assertEqual(self.sched.counters["ignored_remote_repository"], 1)

    async def test_saved_rows_of_the_plugin_provider_are_restored_through_the_fleet(self):
        self.sched.state_path = self.tmp / "state.json"
        row = {"kind": EDGE, "created_t": self.clock(), "id": "m1-9", "provider": f"{PROVIDER}:m1",
               "runner_name": scheduler.RUNNER_PREFIX + "m1-9", "state": "assigned", "repository": REPO}
        self.sched.state_path.write_text(json.dumps({"vms": [row]}))
        await self.sched.adopt()
        self.assertEqual(self.fleet.restored, ["m1-9"])
        self.assertEqual([(vm.id, vm.provider) for vm in self.sched.vms], [("m1-9", f"{PROVIDER}:m1")])


class PluginLoadTests(PluginCase):
    def entry(self, module="fake_fleet", **over):
        return {"module": module, "path": None, "provider": PROVIDER, "settings": {}, **over}

    async def test_a_plugin_that_does_not_import_or_has_no_create_is_refused_by_name(self):
        with self.assertRaises(providers.PluginError) as caught:
            providers.load([self.entry("no_such_fleet")], importer=importer)
        self.assertEqual(caught.exception.code, "plugin_import_failed")
        self.assertIn("no_such_fleet", str(caught.exception))
        bare = types.ModuleType("bare_fleet")
        with self.assertRaises(providers.PluginError) as caught:
            providers.load([self.entry("bare_fleet")], importer=lambda name: importer(name, {"bare_fleet": bare}))
        self.assertEqual(caught.exception.code, "plugin_invalid")
        with self.assertRaises(providers.PluginError) as caught:
            providers.load([self.entry(), self.entry(provider="other")], importer=importer)
        self.assertEqual(caught.exception.code, "plugin_limit")
        # load_config refuses the start with the same error.
        raw = {**PLUGIN, "providers": {"plugins": [{"module": "no_such_fleet", "provider": PROVIDER}]}}
        with self.assertRaises(providers.PluginError) as caught:
            self.load(raw)
        self.assertEqual(caught.exception.code, "plugin_import_failed")

    async def test_a_fleet_that_breaks_the_contract_refuses_the_scheduler(self):
        cases = {
            "raises": lambda ctx: 1 / 0,
            "missing": lambda ctx: types.SimpleNamespace(routes=lambda: {}),
        }

        def broken_routes(ctx):
            fleet = FakeFleet(ctx)
            fleet.routes = lambda: {"/place": fleet.hello}
            return fleet

        cases["route"] = broken_routes
        for name, create in cases.items():
            with self.subTest(case=name):
                module = types.ModuleType("broken_fleet")
                module.create = create
                cfg = self.load(PLUGIN, importer=lambda module_name, module=module: module)
                with self.assertRaises(providers.PluginError) as caught:
                    scheduler.Scheduler(cfg, self.fcd, self.gh, self.host, clock=self.clock, sleep=no_sleep,
                                        blocking=inline)
                self.assertEqual(caught.exception.code, "plugin_invalid")

    async def test_a_plugin_module_is_imported_from_its_configured_path(self):
        with tempfile.TemporaryDirectory(prefix="plugin-") as directory:
            name = "providers_test_path_fleet"
            Path(directory, f"{name}.py").write_text(
                "MARK = 'loaded from path'\n\n\ndef create(context):\n    return context\n")
            self.addCleanup(sys.modules.pop, name, None)
            self.addCleanup(lambda: directory in sys.path and sys.path.remove(directory))
            [plugin] = providers.load([self.entry(name, path=directory, settings={"a": 1})])
            self.assertEqual(sys.path[0], directory)
            self.assertEqual((plugin.module.MARK, plugin.provider, plugin.settings), ("loaded from path", PROVIDER,
                                                                                      {"a": 1}))


class ScorecardTests(PluginCase):
    async def test_an_unset_scorecard_reads_no_file_and_a_configured_one_is_read(self):
        card = {"generated_at": 5, "router_jobs": [{"job_id": 1}]}
        (self.tmp / "scorecard").mkdir()
        (self.tmp / "scorecard" / "scorecard.json").write_text(json.dumps(card))  # the old fixed place
        cfg = self.load()
        self.assertIsNone(cfg.scorecard_path)
        reads = []
        original = Path.read_text

        def spy(path, *args, **kwargs):
            reads.append(str(path))
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", spy):
            self.assertEqual(scheduler.scorecard_card(cfg), {})
        self.assertEqual(reads, [])
        page = status_page.render(self.sched.status(), [], {"state": None, "flips": []},
                                  scorecard=status_page.read_scorecard(cfg.scorecard_path),
                                  scorecard_configured=cfg.scorecard_path is not None)
        self.assertNotIn("Server against", page)
        for configured in ("scorecard/scorecard.json", str(self.tmp / "scorecard" / "scorecard.json")):
            with self.subTest(path=configured):
                cfg = self.load({**BASE, "scorecard": {"path": configured}})
                self.assertEqual(cfg.scorecard_path, self.tmp / "scorecard" / "scorecard.json")
                self.assertEqual(scheduler.scorecard_card(cfg), card)


class AgentCeilingKeyTests(PluginCase):
    async def test_an_unset_or_empty_agent_ceiling_puts_no_key_in_the_status(self):
        for value in (None, ""):
            with self.subTest(value=value):
                raw = {**BASE, **({"scheduler": {"agent_ceiling_cgroup": value}} if value is not None else {})}
                cfg = self.load(raw)
                self.assertIsNone(cfg.agent_ceiling_cgroup)
                self.sched = self.make(agent_ceiling_cgroup=cfg.agent_ceiling_cgroup)
                self.sched.sample_host(self.clock())
                status = self.sched.status()
                self.assertNotIn("agent_ceiling", status["admission"])
                self.assertFalse({"agent_unclaimed_gib", "agent_ceiling_state"} & set(status["admission"]["host"]))
        cfg = self.load({**BASE, "scheduler": {"agent_ceiling_cgroup": "agents.slice"}})
        self.sched = self.make(agent_ceiling_cgroup=cfg.agent_ceiling_cgroup)
        self.assertEqual(self.sched.status()["admission"]["agent_ceiling"]["cgroup"], "agents.slice")


if __name__ == "__main__":
    unittest.main()
