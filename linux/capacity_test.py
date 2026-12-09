"""The capacity-provider seam: the scheduler drives its VMs through the provider each class names."""

import json
from pathlib import Path

import capacity
import ci_classes
import scheduler
from scheduler_test import LINUX, FAST, REPO, SMALL, SchedulerCase

# Three VM rows shaped like a server's state.json, written before VMs had a provider.
OLD_STATE = json.loads(Path(__file__).with_name("capacity.old-state.json").read_text())
XLARGE = ["self-hosted", "Linux", "X64", "ci-runners-xlarge"]


class RecordingProvider(capacity.LocalFcdProvider):
    def __init__(self, inner, log):
        super().__init__(inner.cfg, inner.fcd, inner.host, inner.planner)
        self.log = log

    async def create(self, kind, scratch=None):
        self.log.append(("create", kind))
        return await super().create(kind, scratch)

    async def assign(self, vm, jit_config):
        self.log.append(("assign", vm.kind))
        return await super().assign(vm, jit_config)

    async def destroy(self, vm):
        self.log.append(("destroy", vm.kind))
        return await super().destroy(vm)

    async def metrics(self):
        self.log.append(("metrics", None))
        return await super().metrics()

    def plan(self, *args, **kwargs):
        self.log.append(("plan", dict(args[2])))
        return super().plan(*args, **kwargs)


class ProviderSeamTests(SchedulerCase):
    def record(self):
        calls = []
        provider = RecordingProvider(self.sched.local, calls)
        self.sched.providers["local"] = self.sched.local = provider
        return calls

    async def test_a_jobs_vm_is_planned_created_assigned_sampled_and_destroyed_by_its_provider(self):
        calls = self.record()
        self.deliver(1, "queued")
        self.deliver(2, "queued", labels=FAST)
        await self.settle()
        vms = {vm.kind: vm for vm in self.sched.vms}
        self.assertEqual({vm.provider for vm in vms.values()}, {"local"})
        self.assertEqual(calls[0], ("plan", {"small": 1, "fast": 1}))
        self.assertEqual(sorted(op for op in calls if op[0] in ("create", "assign")),
                         [("assign", "fast"), ("assign", "small"), ("create", "fast"), ("create", "small")])
        # The provider sends fcd the class's size: a fast VM is a small one.
        self.assertEqual(sorted(f["class"] for f in self.fcd.ops("create")), ["small", "small"])
        await self.sched.sample()
        self.assertIn(("metrics", None), calls)
        self.deliver(1, "completed", runner=vms["small"].runner_name, conclusion="success")
        await self.settle()
        self.assertIn(("destroy", "small"), calls)
        self.assertEqual(self.fcd.ops("destroy"), [{"vm": vms["small"].id}])

    async def test_a_failed_provider_create_backs_off_the_class_as_an_fcd_failure_did(self):
        self.fcd.fail["create"] = [scheduler.FcdError("capacity")]
        self.assertIsInstance(scheduler.FcdError("capacity"), capacity.ProviderError)
        self.deliver(1, "queued")
        await self.settle(passes=1)
        self.assertEqual(self.sched.refusals["fcd_capacity"], 1)
        self.assertEqual(self.sched.local.health(), {"classes": list(LINUX), "last_error": "capacity"})

    async def test_status_lists_the_registry_and_each_providers_health(self):
        status = self.sched.status()
        self.assertEqual([row["name"] for row in status["classes"]], list(LINUX))
        self.assertEqual(status["classes"][3]["labels"], FAST)
        self.assertEqual(status["providers"], {"local": {"classes": list(LINUX), "last_error": None}})
        json.dumps(status)

    async def test_a_registry_class_gets_its_labels_size_and_provider(self):
        registry = ci_classes.parse([{"name": kind} for kind in LINUX] + [{
            "name": "xlarge", "labels": XLARGE, "size": "large", "placement_class": "xlarge",
            "charge_gib": 8, "peak_default_gib": 1.0, "scratch_default_gib": 8.0}])
        self.sched = self.make(classes=registry, **{setting: registry.defaults(setting) for setting in
                                                    ("charge_gib", "peak_default_gib", "scratch_default_gib")})
        self.deliver(1, "queued", labels=XLARGE)
        await self.settle()
        [vm] = self.sched.vms
        self.assertEqual((vm.kind, vm.provider, vm.state), ("xlarge", "local", "assigned"))
        self.assertEqual(self.fcd.ops("create"), [{"class": "large"}])
        self.assertEqual(self.gh.minted, [(vm.runner_name, "xlarge")])
        self.assertEqual(self.sched.router.classes, ("small", "medium", "large", "xlarge"))
        self.assertEqual(self.sched.queue_view(self.clock())["xlarge"]["idle_runners"], 1)
        # The App mints the runner with the registry's labels for the class.
        sent = []
        github = scheduler.GitHub.__new__(scheduler.GitHub)
        github.repo, github.classes = REPO, registry
        github.request = lambda method, path, body=None, memo=False: sent.append(body) or {
            "encoded_jit_config": "jit", "runner": {"id": 7}}
        self.assertEqual(github.mint("fc-ci-x", "xlarge"), ("jit", 7))
        self.assertEqual(sent[0]["labels"], XLARGE)


class OldStateAdoptionTests(SchedulerCase):
    async def test_a_state_file_from_before_providers_is_adopted_with_every_vm_local(self):
        self.assertTrue(all("provider" not in row for row in OLD_STATE["vms"]))
        self.sched.state_path = self.tmp / "state.json"
        self.sched.state_path.write_text(json.dumps(OLD_STATE))
        for row in OLD_STATE["vms"]:
            self.fcd.vms[row["id"]] = {"class": scheduler.size_of(row["kind"]), "state": "assigned"}
        await self.sched.adopt()
        self.assertFalse(self.sched.adoption_pending)
        self.assertEqual([(vm.id, vm.kind, vm.state, vm.provider) for vm in self.sched.vms],
                         [(row["id"], row["kind"], "assigned", "local") for row in OLD_STATE["vms"]])
        self.assertEqual(self.sched.never_online_streak, {kind: OLD_STATE["runner_health"][kind]["streak"]
                                                          for kind in LINUX})
        self.sched.save()
        saved = json.loads(self.sched.state_path.read_text())
        self.assertEqual([row["provider"] for row in saved["vms"]], ["local"] * len(OLD_STATE["vms"]))

    async def test_an_old_row_whose_vm_is_gone_is_dropped_as_before(self):
        self.sched.state_path = self.tmp / "state.json"
        self.sched.state_path.write_text(json.dumps(OLD_STATE))
        first, *rest = OLD_STATE["vms"]
        for row in rest:
            self.fcd.vms[row["id"]] = {"class": scheduler.size_of(row["kind"]), "state": "assigned"}
        await self.sched.adopt()
        await self.sched.idle()
        self.assertEqual([vm.id for vm in self.sched.vms], [row["id"] for row in rest])
        self.assertIn(first["runner_id"], self.gh.deleted)
        self.assertEqual(SMALL, scheduler.labels(first["kind"]))
