"""The EC2 spot provider (provider.py) against a fake EC2 HTTP endpoint (fake_ec2.py) and a fake GitHub.

The fleet is driven directly, as the scheduler drives it (tick, plan, then a machine's create/assign/destroy), with
an injected clock: no real waiting, no AWS. One case runs it inside the real scheduler and its listener.
"""

import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
import urllib.error
import urllib.request

import ci_classes
import importlib
import json_schema
import providers
import providers_test
import route_guard
import route_guard_test
import scheduler
import scheduler_test
from ec2_spot import aws, busy_hour, fake_ec2, provider
from scheduler_test import iso, payload
from ec2_spot.provider import TAG_CLASS, TAG_CONFIGURED, TAG_DEPLOYMENT, TAG_JOB, TAG_MARKET, TAG_TOKEN

PROVIDER = "spot"
KIND = "spot-x"
OTHER = "spot-y"
LABELS = ["self-hosted", "Linux", "X64", "spot-x"]
OTHER_LABELS = ["self-hosted", "Linux", "X64", "spot-y"]
DEPLOYMENT = "acme-ci"
T0 = 1_800_000_000.0
REGISTRY = ci_classes.parse([{"name": KIND, "provider": PROVIDER, "labels": LABELS},
                             {"name": OTHER, "provider": PROVIDER, "labels": OTHER_LABELS}], {PROVIDER})


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeGithub:
    """scheduler.GitHub.job: the flat record of a job, or None for a 404; scheduler.GitHub.runners: the repository's
    runners, or each of `runner_errors` raised in turn first."""

    def __init__(self):
        self.records, self.reads = {}, []
        self.job_errors = {}  # job id -> what reading that job raises
        self.listed, self.runner_errors, self.runner_reads = [], [], 0

    def job(self, job_id):
        self.reads.append(job_id)
        if job_id in self.job_errors:
            raise self.job_errors[job_id]
        return self.records.get(job_id)

    def runners(self):
        self.runner_reads += 1
        if self.runner_errors:
            raise self.runner_errors.pop(0)
        return [dict(runner) for runner in self.listed]


def settings(url, **over):
    return {
        "region": "us-east-1", "deployment": DEPLOYMENT, "controller_url": "http://192.0.2.5:8788",
        "endpoint_url": url, "credentials": "env", "aws_retry_s": 0, "launch_template_id": "lt-0abc",
        "subnets": ["subnet-a", "subnet-b"], "image_id": "ami-0123", "tags": {"cost-center": "ci"},
        "classes": {KIND: {"max_instances": 2, "instance_types": ["m7i.large", "m6i.large"]},
                    OTHER: {"max_instances": 1, "vcpus": 4, "memory_mib": 16384}},
        **over,
    }


def job(job_id, kind=KIND, status="queued", trusted=True, **extra):
    return scheduler.Job(id=job_id, kind=kind, seen_at=T0, status=status, trusted=trusted, queued_at=T0 + job_id,
                         run_id=70, run_attempt=1, name=f"build {job_id}", **extra)


class FleetCase(unittest.IsolatedAsyncioTestCase):
    fleet_class = provider.Ec2SpotFleet

    async def asyncSetUp(self):
        self.clock = Clock()
        self.ec2 = fake_ec2.FakeEc2(self.clock)
        self.addCleanup(self.ec2.close)
        self.gh = FakeGithub()
        self.jobs = {}
        self.gone, self.logs = [], []
        self.providers = {}
        self.ctx = self.context()
        self.fleet = self.make()

    def context(self, **over):
        values = dict(cfg=types.SimpleNamespace(polling=False), settings=settings(self.ec2.url), provider=PROVIDER,
                      classes=REGISTRY, providers=self.providers, loop=asyncio.get_running_loop(), clock=self.clock,
                      vm_gone=lambda *args: self.gone.append(args), runner_prefix="ci-",
                      log=lambda event, **fields: self.logs.append((event, fields)),
                      jobs=lambda: list(self.jobs.values()), github=self.gh)
        values.update(over)
        return providers.Context(**values)

    def make(self, cls=None, ctx=None):
        fleet = (cls or self.fleet_class)(ctx or self.ctx, env=fake_ec2.ENV)
        self.addCleanup(fleet.executor.shutdown)
        return fleet

    def queue(self, *job_ids, kind=KIND, labels=LABELS):
        for job_id in job_ids:
            self.jobs[job_id] = job(job_id, kind)
            self.gh.records[job_id] = {"id": job_id, "status": "queued", "labels": labels}

    async def plan(self, wanted, fleet=None):
        fleet = fleet or self.fleet
        creates = fleet.plan(wanted, {}, {})
        await fleet.settle()
        return creates

    async def tick(self, fleet=None):
        fleet = fleet or self.fleet
        fleet.tick(self.clock())
        await fleet.settle()

    def tokens(self):
        """token hash -> token, from the user data of every launch the fake saw."""
        out = {}
        for params in self.ec2.params("CreateLaunchTemplateVersion"):
            data = json.loads(base64.b64decode(params["LaunchTemplateData.UserData"]))
            out[provider.digest(data["token"])] = data["token"]
        return out

    def token(self, instance_id):
        return self.tokens()[self.ec2.instances[instance_id]["tags"][TAG_TOKEN]]

    async def call(self, path, instance_id, token, fleet=None, **payload):
        route = (fleet or self.fleet).routes()[path]
        return await asyncio.to_thread(route, {"instance": instance_id, **payload}, f"Bearer {token}")

    async def hand_over(self, name, jit="jit-config"):
        """What the scheduler does with a slot plan() handed it: create the VM, then assign its runner config."""
        machine = self.providers[name]
        reply = await machine.create(KIND)
        vm = types.SimpleNamespace(id=reply["vm"], runner_name=reply["runner_name"])
        await machine.assign(vm, jit)
        return vm

    def fleet_tags(self, params):
        return {params[key]: params[key[:-3] + "Value"] for key in params
                if key.startswith("TagSpecification.1.Tag.") and key.endswith(".Key")}


class LaunchTests(FleetCase):
    async def test_each_queued_job_gets_one_single_instance_spot_launch_up_to_max_instances(self):
        self.queue(1, 2, 3)
        self.assertEqual(await self.plan({KIND: 3}), [])  # launches start; nothing to hand over yet
        fleets = self.ec2.params("CreateFleet")
        self.assertEqual(len(fleets), 2)  # max_instances 2
        for params in fleets:
            self.assertEqual(params["Type"], "instant")
            self.assertRegex(params["ClientToken"], r"^[0-9a-f]{48}-sp$")
            self.assertEqual(params["TargetCapacitySpecification.TotalTargetCapacity"], "1")
            self.assertEqual(params["TargetCapacitySpecification.DefaultTargetCapacityType"], "spot")
            self.assertEqual(params["SpotOptions.AllocationStrategy"], "price-capacity-optimized")
            self.assertEqual(params["LaunchTemplateConfigs.1.LaunchTemplateSpecification.LaunchTemplateId"], "lt-0abc")
            overrides = fake_ec2.indexed(params, "LaunchTemplateConfigs.1.Overrides")
            self.assertEqual({(o["InstanceType"], o["SubnetId"], o["ImageId"]) for o in overrides},
                             {(t, s, "ami-0123") for t in ("m7i.large", "m6i.large") for s in ("subnet-a", "subnet-b")})
        self.assertEqual(sorted(self.fleet_tags(p)[TAG_JOB] for p in fleets), ["1", "2"])  # the oldest jobs first
        for params in self.ec2.params("CreateLaunchTemplateVersion"):
            self.assertEqual(params["LaunchTemplateData.InstanceInitiatedShutdownBehavior"], "terminate")
            self.assertEqual(params["SourceVersion"], "$Default")
            self.assertEqual(params["VersionDescription"], "ci-runners launch " + DEPLOYMENT)
        self.assertEqual(list(self.ec2.versions["lt-0abc"]), [1])  # each per-launch version is deleted again
        tags = [item["tags"] for item in self.ec2.instances.values()]
        self.assertEqual({(t[TAG_DEPLOYMENT], t[TAG_CLASS], t[TAG_MARKET], t["cost-center"]) for t in tags},
                         {(DEPLOYMENT, KIND, "spot", "ci")})
        self.assertEqual(len({t[TAG_TOKEN] for t in tags}), 2)  # a token per instance
        # The next pass hands the two instances to the scheduler and launches nothing more (at max_instances).
        creates = await self.plan({KIND: 3})
        self.assertEqual(sorted(creates), sorted((KIND, f"{PROVIDER}:{i}") for i in self.ec2.instances))
        self.assertEqual(len(self.ec2.params("CreateFleet")), 2)
        self.assertEqual(self.fleet.headroom(KIND), 0)
        self.assertEqual(self.fleet.counters["at_max_instances"], 1)

    async def test_a_class_by_vcpus_and_memory_asks_for_instance_requirements(self):
        self.queue(1, kind=OTHER, labels=OTHER_LABELS)
        await self.plan({OTHER: 1})
        [params] = self.ec2.params("CreateFleet")
        self.assertEqual(params["LaunchTemplateConfigs.1.Overrides.1.InstanceRequirements.VCpuCount.Min"], "4")
        self.assertEqual(params["LaunchTemplateConfigs.1.Overrides.1.InstanceRequirements.MemoryMiB.Min"], "16384")

    async def test_no_spot_capacity_in_any_pool_falls_back_to_on_demand(self):
        self.ec2.spot_capacity = False
        self.queue(1)
        await self.plan({KIND: 1})
        markets = [p["TargetCapacitySpecification.DefaultTargetCapacityType"] for p in self.ec2.params("CreateFleet")]
        self.assertEqual(markets, ["spot", "on-demand"])
        [instance] = self.ec2.instances.values()
        self.assertEqual((instance["lifecycle"], instance["tags"][TAG_MARKET]), ("on-demand", "on-demand"))
        self.assertEqual(self.fleet.counters["launched_on-demand"], 1)
        # With no on-demand capacity either, nothing launches: a capacity miss, and the class backs off.
        self.ec2.on_demand_capacity = False
        self.queue(2)
        await self.plan({KIND: 2})  # hands over job 1's instance, launches for job 2
        self.assertEqual(len(self.ec2.params("CreateFleet")), 4)
        self.assertEqual(self.fleet.counters["capacity_misses"], 1)
        self.assertFalse(self.fleet.live(KIND))
        await self.plan({KIND: 1})
        self.assertEqual(len(self.ec2.params("CreateFleet")), 4)  # backing off
        self.clock.advance(61)
        self.assertTrue(self.fleet.live(KIND))

    async def test_a_job_the_scheduler_marks_as_a_retry_launches_on_demand(self):
        self.jobs[1] = job(1)
        self.jobs[1].retry = True  # the reclaim retry's mark
        self.gh.records[1] = {"status": "queued", "labels": LABELS}
        await self.plan({KIND: 1})
        [params] = self.ec2.params("CreateFleet")
        self.assertEqual(params["TargetCapacitySpecification.DefaultTargetCapacityType"], "on-demand")

    async def test_a_job_with_a_launch_on_the_way_gets_no_second_launch(self):
        self.queue(1)
        self.fleet.plan({KIND: 1}, {}, {})
        self.fleet.plan({KIND: 1}, {}, {})  # before the first answer arrives
        await self.fleet.settle()
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)
        await self.plan({KIND: 1})
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)  # handed over; still one

    async def test_untrusted_or_unqueued_jobs_launch_nothing(self):
        self.jobs[1] = job(1, trusted=None)
        self.jobs[2] = job(2, status="in_progress")
        await self.plan({KIND: 2})
        self.assertEqual(self.ec2.calls, [])


class ConfirmTests(FleetCase):
    async def test_a_job_github_does_not_confirm_launches_nothing(self):
        cases = {
            "not_queued": {"status": "in_progress", "labels": LABELS},
            "labels": {"status": "queued", "labels": OTHER_LABELS},
        }
        for index, (reason, record) in enumerate(cases.items(), 1):
            with self.subTest(reason=reason):
                self.jobs[index] = job(index)
                self.gh.records[index] = {"id": index, **record}
                await self.plan({KIND: 1})
                self.assertEqual(self.gh.reads.count(index), 1)  # refused at once: no re-read
                self.assertEqual(self.ec2.actions(), [])
                self.assertIn(("ec2_confirm_refused", {"job": index, "reason": reason, "kind": KIND}), self.logs)
                del self.jobs[index]
        self.assertEqual(self.fleet.counters["confirm_refused"], 2)
        self.assertEqual(self.fleet.counters["confirm_rechecks"], 0)
        # A refused job is not asked about again until launch_backoff_s has passed.
        self.jobs[1] = job(1)
        await self.plan({KIND: 1})
        self.assertEqual(self.gh.reads.count(1), 1)

    async def plan_every_second(self, seconds, readable_at=None, record=None):
        """The scheduler's loop: a tick and a plan pass every tick_s (1 s) for `seconds`; GitHub's API starts answering for
        job 1 at `readable_at` (seconds from now). The time of each GitHub read, from now."""
        start, reads = self.clock(), []
        for _ in range(seconds):
            if readable_at is not None and self.clock() - start >= readable_at:
                self.gh.records[1] = record
            before = len(self.gh.reads)
            await self.tick()  # scheduler.step: the provider's tick, then its plan
            await self.plan({KIND: 1})
            reads += [self.clock() - start] * (len(self.gh.reads) - before)
            self.clock.advance(1)
        return reads

    async def test_a_job_the_api_does_not_know_yet_launches_within_seconds_once_it_does(self):
        # The webhook delivered job 1; GitHub's job API answers 404 for it for 2 s, then has it.
        self.jobs[1] = job(1)
        reads = await self.plan_every_second(10, readable_at=2,
                                             record={"id": 1, "status": "queued", "labels": LABELS})
        [instance] = self.fleet.instances.values()
        self.assertLessEqual(instance.launched_at - T0, 5)  # not launch_backoff_s (60 s) later
        self.assertEqual(reads, [0, 1, 3])  # read at once, again 1 s later, then 2 s after that: found
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)
        self.assertEqual((self.fleet.counters["confirm_rechecks"], self.fleet.counters["confirm_refused"]), (2, 0))
        self.assertIn(("ec2_confirm_recheck", {"job": 1, "kind": KIND, "attempt": 1, "retry_s": 1}), self.logs)
        self.assertEqual(self.fleet.not_found, {})
        self.assertFalse(self.fleet.instances[instance.id].surplus)

    async def test_a_job_the_api_never_finds_is_refused_after_the_rechecks_and_never_launches(self):
        self.jobs[1] = job(1)
        reads = await self.plan_every_second(20)
        self.assertEqual(reads, [0, 1, 3, 7, 15])  # each recheck delay (1, 2, 4, 8 s) after the read before
        self.assertEqual(self.ec2.actions("CreateFleet"), [])
        self.assertEqual((self.fleet.counters["confirm_rechecks"], self.fleet.counters["confirm_refused"]), (4, 1))
        self.assertIn(("ec2_confirm_refused", {"job": 1, "reason": "not_found", "kind": KIND}), self.logs)
        # Held for launch_backoff_s, then read once more: still unknown, refused at once (no second schedule).
        reads = await self.plan_every_second(60)
        self.assertEqual(reads, [55])  # refused at 15 s, held 60 s: read at 75 s, 55 s into this window
        self.assertEqual(self.ec2.actions("CreateFleet"), [])
        self.assertEqual(self.fleet.counters["confirm_refused"], 2)
        # A job that leaves the queue is forgotten.
        self.assertEqual(self.fleet.health()["jobs_rechecking"], 1)
        self.jobs[1].status = "completed"
        await self.tick()
        self.assertEqual(self.fleet.not_found, {})
        self.assertEqual(self.fleet.health()["jobs_rechecking"], 0)

    async def test_a_confirmed_job_launches_and_is_not_read_again_and_polling_mode_reads_nothing(self):
        self.queue(1)
        await self.plan({KIND: 1})
        self.assertEqual((self.gh.reads, len(self.ec2.params("CreateFleet"))), ([1], 1))
        self.assertEqual(self.fleet.confirmed, {1})
        self.jobs[1].status = "completed"
        await self.tick()
        self.assertEqual(self.fleet.confirmed, set())  # forgotten once the job is no longer queued
        polling = self.make(ctx=self.context(cfg=types.SimpleNamespace(polling=True)))
        self.queue(2)
        await self.plan({KIND: 1}, polling)
        self.assertEqual(self.gh.reads, [1])
        off = self.make(ctx=self.context(settings={**settings(self.ec2.url), "confirm_webhook_jobs": False}))
        self.queue(3)
        await self.plan({KIND: 1}, off)
        self.assertEqual(self.gh.reads, [1])


class HelloTests(FleetCase):
    async def launch_one(self):
        self.queue(1)
        await self.plan({KIND: 1})
        [instance_id] = self.ec2.instances
        return instance_id

    async def test_the_runner_config_goes_once_to_the_right_token_only(self):
        instance_id = await self.launch_one()
        token = self.token(instance_id)
        self.assertEqual(await self.call("/host/hello", instance_id, token), (202, {"retry_after_s": 3}))
        [(_, name)] = await self.plan({KIND: 1})
        await self.hand_over(name, "jit-1")
        self.assertEqual(await self.call("/host/hello", instance_id, "wrong-token"), (403, {"error": "forbidden"}))
        self.assertEqual(await self.call("/host/hello", "i-unknown", token), (403, {"error": "forbidden"}))
        code, body = await self.call("/host/hello", instance_id, token)
        self.assertEqual((code, body), (200, {"jitconfig": "jit-1", "runner_name": "ci-" + instance_id}))
        self.assertEqual(await self.call("/host/hello", instance_id, token), (403, {"error": "already_configured"}))
        await self.fleet.settle()
        self.assertIn(TAG_CONFIGURED, self.ec2.instances[instance_id]["tags"])
        # Configured in time: the reaper leaves it.
        self.clock.advance(601)
        await self.tick()
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])

    async def test_a_hello_whose_caller_gave_up_never_hands_out_the_config(self):
        instance_id = await self.launch_one()
        [(_, name)] = await self.plan({KIND: 1})
        await self.hand_over(name, "jit-1")
        self.fleet.request_timeout_s = 0  # the caller gives up at once: the loop is blocked below
        route = self.fleet.routes()["/host/hello"]
        answers = []
        caller = threading.Thread(target=lambda: answers.append(
            route({"instance": instance_id}, f"Bearer {self.token(instance_id)}")))
        caller.start()
        caller.join()  # on the loop's own thread, so the hello cannot run until the caller has its answer
        self.assertEqual(answers, [(503, {"error": "busy", "retry_after_s": 5})])
        for _ in range(5):  # let the loop run what the caller scheduled
            await asyncio.sleep(0)
        self.assertIsNone(self.fleet.instances[instance_id].configured_at)
        self.fleet.request_timeout_s = 30
        code, body = await self.call("/host/hello", instance_id, self.token(instance_id))
        self.assertEqual((code, body["jitconfig"]), (200, "jit-1"))  # the retry still gets the config

    async def test_two_launches_for_one_job_leave_one_runner(self):
        self.queue(1)
        self.fleet.start_launch(self.jobs[1], KIND)
        self.fleet.start_launch(self.jobs[1], KIND)
        await self.fleet.settle()
        self.assertEqual(len(self.ec2.instances), 2)
        first, extra = sorted(self.fleet.instances.values(), key=lambda i: i.surplus)
        self.assertEqual((first.surplus, extra.surplus), (False, True))
        creates = await self.plan({KIND: 2})
        self.assertEqual(creates, [(KIND, f"{PROVIDER}:{first.id}")])  # the extra one is never handed over
        await self.hand_over(creates[0][1], "jit-1")
        self.assertEqual(await self.call("/host/hello", extra.id, self.token(extra.id)), (403, {"error": "no_runner"}))
        self.assertEqual((await self.call("/host/hello", first.id, self.token(first.id)))[0], 200)
        self.clock.advance(599)
        await self.tick()
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])
        self.clock.advance(1)  # hello_timeout_s after launch
        await self.tick()
        self.assertEqual(self.ec2.params("TerminateInstances"), [{"InstanceId.1": extra.id}])
        self.assertEqual(self.ec2.instances[extra.id]["state"], "terminated")
        self.assertEqual(self.ec2.instances[first.id]["state"], "pending")
        self.assertEqual(self.fleet.counters["reaped_hello_timeout"], 1)

    async def test_a_job_whose_instance_ran_another_job_gets_its_own_handed_launch(self):
        # Instance A is launched for job 1 and handed over; GitHub gives its runner job 2 instead, a job of the same
        # labels that arrived meanwhile. Job 1 is unserved again.
        a = await self.launch_one()
        [(_, name)] = await self.plan({KIND: 1})
        vm = await self.hand_over(name)
        self.jobs[2] = job(2, status="in_progress")
        self.jobs[2].vm = vm
        await self.tick()
        await self.plan({KIND: 1})
        [b] = [i for i in self.ec2.instances if i != a]
        self.assertFalse(self.fleet.instances[b].surplus)
        self.assertEqual(self.fleet.by_job, {1: b})
        self.assertIn(("ec2_job_instance_moved", {"job": 1, "instance": a, "bound_job": 2}), self.logs)
        # The next pass hands B over, and nothing more is launched for job 1.
        self.assertEqual(await self.plan({KIND: 1}), [(KIND, f"{PROVIDER}:{b}")])
        for _ in range(5):
            await self.plan({KIND: 1})
        self.assertEqual(len(self.ec2.params("CreateFleet")), 2)
        self.assertEqual(self.fleet.counters["surplus_launches"], 0)
        # A's end does not touch job 1's new instance.
        await self.providers[name].destroy(vm)
        self.assertEqual(self.fleet.by_job, {1: b})

    async def test_a_launch_that_lands_after_a_restart_names_an_instance_now_running_another_job_is_not_surplus(self):
        # After a restart, the sweep reads back a restored instance A tagged for job 1 (sync: by_job[1] = A) while
        # a launch for job 1 is on the way, and A's runner has taken job 2. No plan pass runs in between: the
        # landing launch must itself see that A no longer serves job 1.
        self.queue(1)
        self.fleet.restore(types.SimpleNamespace(id="i-a", kind=KIND, job_id=1, created_t=T0))
        self.jobs[2] = job(2, status="in_progress")
        self.jobs[2].vm = types.SimpleNamespace(id="i-a")
        self.fleet.by_job[1] = "i-a"  # what sync() does for a restored instance tagged for job 1
        self.fleet.launched(self.jobs[1], KIND, "f" * 64, "i-b", provider.SPOT, "m7i.large")
        self.assertFalse(self.fleet.instances["i-b"].surplus)
        self.assertEqual(self.fleet.by_job, {1: "i-b"})
        self.assertEqual(self.fleet.counters["surplus_launches"], 0)

    async def test_surplus_launches_for_one_job_are_capped_whatever_plan_believes(self):
        class Blind(provider.Ec2SpotFleet):
            """A plan that never sees the instance serving the job: every launch it starts comes out surplus."""

            def plan(self, *args):
                self.blind = True
                try:
                    return super().plan(*args)
                finally:
                    self.blind = False

            def serving(self, job_id):
                return None if getattr(self, "blind", False) else super().serving(job_id)

        wide = {**settings(self.ec2.url), "classes": {KIND: {"max_instances": 20, "instance_types": ["m7i.large"]},
                                                      OTHER: {"max_instances": 1, "vcpus": 4}}}
        fleet = self.make(Blind, ctx=self.context(settings=wide))
        self.queue(1)
        for _ in range(10):
            await self.plan({KIND: 1}, fleet)
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1 + provider.SURPLUS_CAP_PER_JOB)
        self.assertEqual(fleet.counters["surplus_launches"], provider.SURPLUS_CAP_PER_JOB)
        self.assertEqual(fleet.counters["surplus_capped"], 1)
        self.assertIn(("ec2_surplus_capped", {"job": 1, "kind": KIND, "surplus": 2}), self.logs)
        # The reaper takes the surplus instances; the cap holds while the job stays queued.
        self.clock.advance(601)
        await self.tick(fleet)
        for _ in range(5):
            await self.plan({KIND: 1}, fleet)
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1 + provider.SURPLUS_CAP_PER_JOB)
        self.assertEqual(fleet.health()["jobs_with_surplus"], 1)
        self.jobs[1].status = "completed"
        await self.tick(fleet)
        self.assertEqual(fleet.surplus_by_job, {})
        self.assertEqual(fleet.health()["jobs_with_surplus"], 0)

    async def test_an_instance_handed_over_but_never_configured_is_reaped_and_the_scheduler_told(self):
        instance_id = await self.launch_one()
        [(_, name)] = await self.plan({KIND: 1})
        await self.hand_over(name)
        self.clock.advance(600)
        await self.tick()
        self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated")
        self.assertEqual(self.gone, [(name, instance_id, "hello_timeout", None)])
        self.assertEqual(await self.call("/host/hello", instance_id, self.token(instance_id)),
                         (403, {"error": "forbidden"}))

    async def test_an_instance_being_terminated_gets_no_runner_config(self):
        instance_id = await self.launch_one()
        [(_, name)] = await self.plan({KIND: 1})
        vm = await self.hand_over(name)
        instance = self.fleet.instances[instance_id]
        release = threading.Event()
        terminate = self.fleet.ec2.terminate_instances

        def slow_terminate(ids):
            release.wait(10)  # held while hello arrives; released below
            return terminate(ids)

        self.fleet.ec2.terminate_instances = slow_terminate
        destroying = asyncio.ensure_future(self.providers[name].destroy(vm))
        while not instance.terminating:
            await asyncio.sleep(0)
        self.assertEqual(await self.call("/host/hello", instance_id, self.token(instance_id)),
                         (403, {"error": "no_runner"}))
        self.assertIsNone(instance.configured_at)
        release.set()
        await destroying
        self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated")

    async def test_exit_tells_the_scheduler_and_destroy_terminates_and_a_late_one_is_reaped(self):
        instance_id = await self.launch_one()
        token = self.token(instance_id)
        [(_, name)] = await self.plan({KIND: 1})
        vm = await self.hand_over(name)
        await self.call("/host/hello", instance_id, token)
        self.assertEqual(await self.call("/host/exit", instance_id, token, exit={"code": 0, "stdout": "x"}),
                         (200, {"recorded": True}))
        self.assertEqual(self.gone, [(name, instance_id, "runner_exited", {"code": 0})])
        self.assertEqual(await self.call("/host/exit", instance_id, token, exit={"code": 0}),
                         (200, {"recorded": False}))
        # The scheduler's retire destroys the VM: the instance is terminated, and it lists nothing more.
        await self.providers[name].destroy(vm)
        self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated")
        self.assertEqual(await self.providers[name].list(), set())
        # The provider forgets it forget_after_s later.
        self.clock.advance(3600)
        await self.tick()
        self.assertNotIn(name, self.providers)

    async def test_an_instance_whose_job_ended_is_terminated_after_exit_grace_s(self):
        instance_id = await self.launch_one()
        [(_, name)] = await self.plan({KIND: 1})
        vm = await self.hand_over(name)
        await self.call("/host/hello", instance_id, self.token(instance_id))
        self.jobs[1].status, self.jobs[1].vm = "completed", vm  # the scheduler saw its job end; no exit came
        await self.tick()
        self.clock.advance(299)
        await self.tick()
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])
        self.clock.advance(1)
        await self.tick()
        self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated")
        self.assertEqual(self.fleet.counters["reaped_exit_grace"], 1)

    async def test_a_spot_notice_is_recorded_once_with_its_job(self):
        instance_id = await self.launch_one()
        token = self.token(instance_id)
        [(_, name)] = await self.plan({KIND: 1})
        vm = await self.hand_over(name)
        self.jobs[1].status, self.jobs[1].vm = "in_progress", vm
        notice = {"action": "terminate", "time": "2027-01-15T08:00:00Z"}
        self.assertEqual(await self.call("/host/interrupt", instance_id, token, **notice), (200, {"recorded": True}))
        self.assertEqual(await self.call("/host/interrupt", instance_id, token, **notice), (200, {"recorded": False}))
        self.assertEqual(await self.call("/host/interrupt", instance_id, "wrong", **notice), (403, {"error": "forbidden"}))
        [record] = self.fleet.interrupts
        self.assertEqual({k: record[k] for k in ("instance", "job_id", "run_id", "run_attempt", "job_name", "action",
                                                 "market")},
                         {"instance": instance_id, "job_id": 1, "run_id": 70, "run_attempt": 1, "job_name": "build 1",
                          "action": "terminate", "market": "spot"})
        await self.fleet.settle()
        self.assertIn(provider.TAG_INTERRUPTED, self.ec2.instances[instance_id]["tags"])

    async def test_an_instance_with_a_notice_gets_no_runner_config_and_its_job_is_launched_again(self):
        # What the agent does: hello (no config yet), the reclaim notice it reads while waiting, hello again.
        instance_id = await self.launch_one()
        token = self.token(instance_id)
        self.assertEqual(await self.call("/host/hello", instance_id, token), (202, {"retry_after_s": 3}))
        [(_, name)] = await self.plan({KIND: 1})
        await self.hand_over(name, "jit-1")  # minted meanwhile, not fetched yet
        self.assertEqual(await self.call("/host/interrupt", instance_id, token, action="terminate"),
                         (200, {"recorded": True}))
        self.assertEqual(await self.call("/host/hello", instance_id, token), (403, {"error": "interrupted"}))
        instance = self.fleet.instances[instance_id]
        self.assertIsNone(instance.configured_at)
        self.assertEqual(self.fleet.reap_policy(instance, self.clock()), "interrupted_unconfigured")
        await self.tick()
        self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated")
        self.assertEqual(self.fleet.counters["reaped_interrupted_unconfigured"], 1)
        self.assertIn((name, instance_id, "interrupted_unconfigured", None), self.gone)
        # Job 1 is unserved again and gets a launch of its own.
        await self.plan({KIND: 1})
        [again] = [i for i in self.ec2.instances if i != instance_id]
        self.assertEqual(self.fleet.by_job, {1: again})
        self.assertEqual(self.ec2.instances[again]["tags"][TAG_JOB], "1")

    async def test_a_configured_instance_with_a_notice_is_not_reaped_for_it(self):
        instance_id = await self.launch_one()
        token = self.token(instance_id)
        [(_, name)] = await self.plan({KIND: 1})
        await self.hand_over(name)
        self.assertEqual((await self.call("/host/hello", instance_id, token))[0], 200)
        await self.call("/host/interrupt", instance_id, token, action="terminate")
        await self.tick()
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])


class LateBoundNoticeTests(FleetCase):
    """A spot notice that came while the instance's runner had no job, then GitHub gives the runner a job."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.forwarded = []  # what the scheduler's reclaim retry is handed (ctx.interrupted)
        self.ctx = self.context(interrupted=self.forwarded.append)
        self.fleet = self.make()

    async def configured(self):
        """An instance launched for job 1, configured, its runner idle: (instance id, token, vm)."""
        self.queue(1)
        await self.plan({KIND: 1})
        [instance_id] = self.ec2.instances
        [(_, name)] = await self.plan({KIND: 1})
        vm = await self.hand_over(name)
        token = self.token(instance_id)
        self.assertEqual((await self.call("/host/hello", instance_id, token))[0], 200)
        return instance_id, token, vm

    def bind(self, job_id, vm):
        """The scheduler sees the runner take `job_id` (scheduler.observe's job_bound)."""
        self.jobs[job_id] = job(job_id, status="in_progress")
        self.jobs[job_id].vm = vm

    def late_logs(self):
        return [fields for event, fields in self.logs if event == "ec2_interrupt_late_bound"]

    async def test_the_job_bound_after_the_notice_gets_the_notice_once(self):
        instance_id, token, vm = await self.configured()
        noticed_at = self.clock()
        self.assertEqual(await self.call("/host/interrupt", instance_id, token, action="terminate",
                                         time="2027-01-15T08:00:00Z"), (200, {"recorded": True}))
        [unbound] = self.forwarded
        self.assertEqual((unbound["job_id"], unbound["run_id"]), (1, None))  # the reclaim retry drops this one
        self.clock.advance(6)
        self.bind(2, vm)
        await self.tick()
        self.assertEqual(len(self.forwarded), 2)
        late = self.forwarded[1]
        self.assertEqual(late, {"instance": instance_id, "class": KIND, "market": "spot", "job_id": 2, "run_id": 70,
                                "run_attempt": 1, "job_name": "build 2", "action": "terminate",
                                "action_time": "2027-01-15T08:00:00Z", "at": noticed_at, "late_bound": True})
        self.assertEqual(self.late_logs(), [{"instance": instance_id, "job": 2, "run": 70, "attempt": 1,
                                             "notice_at": noticed_at}])
        self.assertEqual(self.fleet.counters["interrupts_late_bound"], 1)
        self.assertEqual(list(self.fleet.interrupts)[-1], late)
        self.assertEqual(self.ec2.instances[instance_id]["tags"][provider.TAG_NOTICE_JOB], "2")
        # Later passes, and the instance leaving, hand it over no more.
        for _ in range(3):
            self.clock.advance(5)
            await self.tick()
        await self.providers[f"{PROVIDER}:{instance_id}"].destroy(vm)
        await self.tick()
        self.assertEqual(len(self.forwarded), 2)

    async def test_a_job_bound_to_an_instance_with_no_notice_forwards_nothing(self):
        instance_id, _token, vm = await self.configured()
        self.bind(2, vm)
        for _ in range(3):
            await self.tick()
        self.assertEqual(self.forwarded, [])
        self.assertEqual(self.late_logs(), [])
        self.assertNotIn(provider.TAG_NOTICE_JOB, self.ec2.instances[instance_id]["tags"])

    async def test_a_notice_while_a_job_is_bound_forwards_exactly_one_notice_for_it(self):
        instance_id, token, vm = await self.configured()
        self.bind(1, vm)
        await self.tick()
        await self.call("/host/interrupt", instance_id, token, action="terminate")
        for _ in range(3):
            await self.tick()
        [record] = self.forwarded
        self.assertEqual((record["job_id"], record["run_id"], record["run_attempt"], record["job_name"]),
                         (1, 70, 1, "build 1"))
        self.assertNotIn("late_bound", record)
        self.assertEqual(self.late_logs(), [])
        self.assertEqual(self.ec2.instances[instance_id]["tags"][provider.TAG_NOTICE_JOB], "1")
        # After a restart, the job bound again to the restored instance is not handed over a second time.
        fleet, forwarded = self.restarted(instance_id)
        self.jobs[1].vm = types.SimpleNamespace(id=instance_id)
        for _ in range(3):
            self.clock.advance(30)
            await self.tick(fleet)
        self.assertIsNotNone(fleet.instances[instance_id].interrupted_at)
        self.assertEqual(forwarded, [])

    def restarted(self, instance_id):
        """A restarted scheduler: a fresh fleet, the instance's saved VM row restored. (fleet, its forwards)."""
        forwarded = []
        self.providers.clear()
        fleet = self.make(ctx=self.context(interrupted=forwarded.append))
        fleet.restore(scheduler.Vm(kind=KIND, created_t=T0, id=instance_id, provider=f"{PROVIDER}:{instance_id}",
                                   state="assigned"))
        return fleet, forwarded

    async def test_a_bind_replayed_after_a_restart_forwards_nothing_more(self):
        instance_id, token, vm = await self.configured()
        await self.call("/host/interrupt", instance_id, token, action="terminate")
        self.bind(2, vm)
        await self.tick()
        self.assertEqual(len(self.forwarded), 2)
        fleet, forwarded = self.restarted(instance_id)
        self.jobs[2].vm = types.SimpleNamespace(id=instance_id)  # the scheduler binds the job to the VM row again
        for _ in range(3):
            self.clock.advance(30)
            await self.tick(fleet)  # the first one's sweep reads the tags back
        self.assertTrue(fleet.instances[instance_id].synced)
        self.assertIsNotNone(fleet.instances[instance_id].interrupted_at)
        self.assertEqual(forwarded, [])

    async def test_a_restart_between_the_notice_and_the_bind_still_forwards_once(self):
        instance_id, token, _vm = await self.configured()
        await self.call("/host/interrupt", instance_id, token, action="terminate")
        await self.fleet.settle()
        fleet, forwarded = self.restarted(instance_id)
        await self.tick(fleet)  # the sweep reads back the interrupted tag
        self.bind(2, types.SimpleNamespace(id=instance_id))
        for _ in range(3):
            self.clock.advance(30)
            await self.tick(fleet)
        [late] = forwarded
        self.assertEqual((late["job_id"], late["run_id"], late["late_bound"], late["action"]), (2, 70, True, None))
        self.assertEqual(late["at"], float(int(T0)))  # the notice's time, from its tag


class RestartTests(FleetCase):
    async def test_live_tagged_instances_are_readopted_and_unknown_ones_terminated(self):
        token = "restart-token"
        tags = {TAG_DEPLOYMENT: DEPLOYMENT, TAG_CLASS: KIND, TAG_JOB: "5", TAG_MARKET: "spot",
                TAG_TOKEN: provider.digest(token), TAG_CONFIGURED: str(int(T0 - 100))}
        kept = self.ec2.add_instance(tags, launch_time=T0 - 900)
        unconfigured = {k: v for k, v in tags.items() if k != TAG_CONFIGURED}
        unknown = self.ec2.add_instance({**unconfigured, TAG_TOKEN: provider.digest("other")}, launch_time=T0 - 900)
        other_deployment = self.ec2.add_instance({**tags, TAG_DEPLOYMENT: "another-ci"}, launch_time=T0 - 900)
        untagged = self.ec2.add_instance({k: v for k, v in tags.items() if k != TAG_CONFIGURED},
                                         launch_time=T0 - 900)  # its configured tag was lost before the restart
        lost = "i-0000000000000dead"  # saved by the scheduler, gone from EC2 while it was away
        for instance_id in (kept, untagged, lost):
            self.fleet.restore(scheduler.Vm(kind=KIND, created_t=T0 - 900, id=instance_id, provider=f"{PROVIDER}:{instance_id}",
                                            state="assigned", job_id=5))
        self.assertEqual(await self.providers[f"{PROVIDER}:{kept}"].list(), {kept})  # adopt() lists it before a sweep
        # Before the first sweep reads its tags back, its token cannot be checked yet, and the reaper waits.
        self.assertEqual(await self.call("/host/exit", kept, token, exit={"code": 0}),
                         (503, {"error": "not_ready", "retry_after_s": 5}))
        await self.tick()  # the sweep
        await self.tick()  # the reaper
        self.assertEqual(self.ec2.instances[unknown]["state"], "terminated")
        self.assertEqual(self.ec2.instances[kept]["state"], "running")
        self.assertEqual(self.ec2.instances[untagged]["state"], "running")  # never reaped for hello_timeout
        self.assertEqual(self.ec2.instances[other_deployment]["state"], "running")
        self.assertEqual(self.fleet.counters["reaped_unknown"], 1)
        self.assertIn((f"{PROVIDER}:{lost}", lost, "instance_missing", None), self.gone)
        readopted = self.fleet.instances[kept]
        self.assertEqual((readopted.job_id, readopted.market, readopted.configured_at), (5, "spot", T0 - 100))
        self.assertEqual(await self.call("/host/hello", kept, token), (403, {"error": "already_configured"}))
        self.assertEqual(await self.call("/host/exit", kept, token, exit={"code": 1}), (200, {"recorded": True}))
        self.assertIn((f"{PROVIDER}:{kept}", kept, "runner_exited", {"code": 1}), self.gone)
        # One that stopped (a spot stop, say) is terminated, not left costing its disks.
        self.ec2.instances[kept]["state"] = "stopped"
        self.clock.advance(30)
        await self.tick()
        self.assertEqual(self.ec2.instances[kept]["state"], "terminated")
        self.assertIn((f"{PROVIDER}:{kept}", kept, "instance_stopped", {"code": 1}), self.gone)
        # A launch whose answer has not arrived is never taken for a stray.
        self.fleet.pending[provider.digest("in-flight")] = {"class_": KIND, "job_id": 9, "at": T0}
        racing = self.ec2.add_instance({**tags, TAG_TOKEN: provider.digest("in-flight")})
        self.clock.advance(30)
        await self.tick()
        await self.tick()
        self.assertEqual(self.ec2.instances[racing]["state"], "running")


class ReplacementTests(FleetCase):
    """The controller is replaced: a fresh process, with no state.json, finds the previous one's instances."""

    async def run_one_job(self):
        """Job 1 runs on its instance under the first controller; job 2's instance is still booting. Both ids."""
        self.queue(1, 2)
        await self.plan({KIND: 2})
        creates = await self.plan({KIND: 2})
        running = next(i for i, item in self.ec2.instances.items() if item["tags"][TAG_JOB] == "1")
        booting = next(i for i in self.ec2.instances if i != running)
        for instance_id in (running, booting):
            self.ec2.instances[instance_id]["state"] = "running"  # both booted
        vm = await self.hand_over(next(name for _, name in creates if name.endswith(running)))
        self.assertEqual((await self.call("/host/hello", running, self.token(running)))[0], 200)
        await self.fleet.settle()
        self.jobs[1].status, self.jobs[1].vm, self.jobs[1].runner_name = "in_progress", vm, vm.runner_name
        return running, booting

    def replace(self, jobs=None):
        """A new controller: a new fleet with nothing in memory, and a scheduler that saved no VM rows. Its job view
        is what GitHub's events told it since it started (`jobs`, with no VM bound)."""
        self.jobs = jobs if jobs is not None else {}
        self.providers = {}
        return self.make(ctx=self.context(providers=self.providers))

    async def test_a_running_job_survives_a_controller_replacement_and_its_instance_is_reaped_after(self):
        running, booting = await self.run_one_job()
        self.gh.listed = [{"name": "ci-" + running, "status": "online", "busy": True}]
        terminated_before = len(self.ec2.actions("TerminateInstances"))
        self.gone.clear()
        new = self.replace({1: job(1, status="in_progress", runner_name="ci-" + running)})
        await self.tick(new)  # the sweep
        await self.tick(new)  # the reaper
        self.assertEqual(self.ec2.instances[running]["state"], "running")
        self.assertEqual(self.ec2.instances[booting]["state"], "terminated")  # never configured: a stray
        self.assertEqual((new.counters["adopted"], new.counters["reaped_unknown"]), (1, 1))
        self.assertEqual(new.health()["adopted"], 1)
        [(_, adopted)] = [entry for entry in self.logs if entry[0] == "ec2_adopted"]
        self.assertEqual((adopted["instance"], adopted["job"], adopted["runner_busy"]), (running, 1, True))
        self.assertNotIn("ci-" + running, [name for name, *_ in self.gone])
        self.assertNotIn(f"{PROVIDER}:{running}", self.providers)  # the scheduler is never handed it
        # Its job runs on for an hour, the sweep reading it every 30 s: nothing touches it, nothing launches.
        for _ in range(120):
            self.clock.advance(30)
            await self.tick(new)
        self.assertEqual(self.ec2.instances[running]["state"], "running")
        self.assertEqual(len(self.ec2.actions("TerminateInstances")), terminated_before + 1)
        fleets = len(self.ec2.params("CreateFleet"))
        self.assertEqual(await self.plan({KIND: 1}, fleet=new), [])  # never handed to the scheduler
        self.assertEqual(len(self.ec2.params("CreateFleet")), fleets)
        # A spot notice reaches the new controller with the job's run, found by its runner's name.
        token = self.token(running)
        self.assertEqual(await self.call("/host/interrupt", running, token, fleet=new, action="terminate"),
                         (200, {"recorded": True}))
        [record] = new.interrupts
        self.assertEqual((record["job_id"], record["run_id"], record["run_attempt"]), (1, 70, 1))
        # The job ends: the agent's exit is accepted, the scheduler (with no VM for it) is not told, and the
        # instance is terminated exit_grace_s later if it has not powered off.
        self.assertEqual(await self.call("/host/hello", running, token, fleet=new), (403, {"error": "already_configured"}))
        self.assertEqual(await self.call("/host/exit", running, token, fleet=new, exit={"code": 0}),
                         (200, {"recorded": True}))
        self.assertEqual(self.gone, [])
        self.clock.advance(299)
        await self.tick(new)
        self.assertEqual(self.ec2.instances[running]["state"], "running")
        self.clock.advance(1)
        await self.tick(new)
        self.assertEqual(self.ec2.instances[running]["state"], "terminated")
        self.assertEqual(new.counters["reaped_exit_grace"], 1)
        self.assertEqual(new.health()["adopted"], 0)

    async def test_github_failing_during_the_first_sweep_still_keeps_a_configured_instance(self):
        running, booting = await self.run_one_job()
        self.gh.runner_errors = [scheduler.GithubError(403, "API rate limit exceeded", "/actions/runners")] * 3
        new = self.replace()
        await self.tick(new)
        await self.tick(new)
        # Adopted by its configured tag alone. The booting one, whose busy state GitHub could not give, waits.
        self.assertEqual(self.ec2.instances[running]["state"], "running")
        self.assertEqual(self.ec2.instances[booting]["state"], "running")
        self.assertEqual((new.counters["adopted"], new.counters["runner_list_failed"]), (1, 1))
        self.assertEqual(new.counters["adoption_deferred"], 1)
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])
        # GitHub keeps failing past hello_timeout_s after the booting one's launch: it is taken for a stray. The
        # configured one is still kept.
        self.clock.advance(600)
        await self.tick(new)
        await self.tick(new)
        self.assertEqual(self.ec2.instances[booting]["state"], "terminated")
        self.assertEqual(self.ec2.instances[running]["state"], "running")
        self.assertEqual(new.counters["reaped_unknown"], 1)

    async def test_github_answering_again_decides_a_booting_instance_by_its_runner(self):
        running, booting = await self.run_one_job()
        self.ec2.instances[running]["tags"].pop(TAG_CONFIGURED)  # the first controller died before tagging it
        self.gh.runner_errors = [scheduler.GithubError(None, "timed out", "/actions/runners")]
        new = self.replace()
        await self.tick(new)
        self.assertEqual(new.counters["adoption_deferred"], 2)
        self.gh.listed = [{"name": "ci-" + running, "status": "online", "busy": True},
                          {"name": "ci-" + booting, "status": "online", "busy": False}]
        self.clock.advance(30)
        await self.tick(new)
        await self.tick(new)
        self.assertEqual(self.ec2.instances[running]["state"], "running")  # busy on GitHub: adopted
        self.assertEqual(self.ec2.instances[booting]["state"], "terminated")  # listed, not busy: a stray
        self.assertEqual((new.counters["adopted"], new.counters["reaped_unknown"]), (1, 1))

    async def test_real_strays_are_still_terminated(self):
        """No job, not busy, past their timeout: an instance with no configured tag that GitHub does not list as
        busy, one with no token tag, and one already shutting down."""
        tags = {TAG_DEPLOYMENT: DEPLOYMENT, TAG_CLASS: KIND, TAG_JOB: "5", TAG_MARKET: "spot",
                TAG_TOKEN: provider.digest("old")}
        idle = self.ec2.add_instance(tags, launch_time=T0 - 900)
        listed_idle = self.ec2.add_instance(tags, launch_time=T0 - 900)
        tokenless = self.ec2.add_instance({k: v for k, v in tags.items() if k != TAG_TOKEN}
                                          | {TAG_CONFIGURED: str(int(T0 - 800))}, launch_time=T0 - 900)
        self.gh.listed = [{"name": "ci-" + listed_idle, "status": "online", "busy": False}]
        await self.tick()
        await self.tick()
        for instance_id in (idle, listed_idle, tokenless):
            self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated", instance_id)
        self.assertEqual((self.fleet.counters["reaped_unknown"], self.fleet.counters["adopted"]), (3, 0))

    async def test_an_adopted_instance_whose_runner_github_lists_idle_is_reaped_after_hello_timeout_s(self):
        tags = {TAG_DEPLOYMENT: DEPLOYMENT, TAG_CLASS: KIND, TAG_JOB: "5", TAG_MARKET: "spot",
                TAG_TOKEN: provider.digest("old"), TAG_CONFIGURED: str(int(T0 - 100))}
        idle = self.ec2.add_instance(tags, launch_time=T0 - 200)
        unlisted = self.ec2.add_instance(tags, launch_time=T0 - 200)  # maybe another repository's runner
        self.gh.listed = [{"name": "ci-" + idle, "status": "online", "busy": False}]
        await self.tick()  # adopted by their tags: GitHub's listing is first read by the next sweep
        self.assertEqual(self.fleet.counters["adopted"], 2)
        for _ in range(20):
            self.clock.advance(30)
            await self.tick()
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])
        self.clock.advance(30)  # hello_timeout_s since GitHub first listed it idle
        await self.tick()
        await self.tick()
        self.assertEqual(self.ec2.instances[idle]["state"], "terminated")
        self.assertEqual(self.ec2.instances[unlisted]["state"], "running")
        self.assertEqual(self.fleet.counters["reaped_adopted_idle"], 1)


class TemplateVersionTests(FleetCase):
    async def test_a_version_left_by_a_failed_delete_or_a_crash_is_removed_by_a_later_sweep(self):
        self.queue(1)
        self.ec2.fail_actions["DeleteLaunchTemplateVersions"] = [(500, "InternalError")] * 5  # every retry fails
        await self.plan({KIND: 1})
        [left] = [n for n in self.ec2.versions["lt-0abc"] if n != 1]
        self.assertEqual(self.fleet.counters["template_version_delete_failed"], 1)
        # A crash between create and delete: the version is made, and no delete ever comes.
        crashed = self.fleet.ec2.create_launch_template_version("lt-0abc", "$Default", {"UserData": "dG9rZW4="},
                                                                 self.fleet.version_description())
        # Neither another deployment's version nor one a person made is ever touched; nor is the default.
        foreign = self.ec2.CreateLaunchTemplateVersion({"LaunchTemplateId": "lt-0abc",
                                                        "VersionDescription": "ci-runners launch another-ci"})
        manual = self.ec2.CreateLaunchTemplateVersion({"LaunchTemplateId": "lt-0abc"})
        self.assertEqual(len(self.ec2.versions["lt-0abc"]), 5)
        # A restarted controller: a new fleet, after the versions are older than template_version_max_age_s.
        fleet = self.make()
        await self.tick(fleet)
        self.assertEqual(len(self.ec2.versions["lt-0abc"]), 5)  # too young: a launch may still be using it
        self.clock.advance(900)
        fleet.next_template_sweep = 0
        await self.tick(fleet)
        self.assertNotIn(left, self.ec2.versions["lt-0abc"])
        self.assertNotIn(crashed, self.ec2.versions["lt-0abc"])
        self.assertEqual(len(self.ec2.versions["lt-0abc"]), 3)  # the default, the other deployment's, the manual one
        self.assertTrue(self.ec2.versions["lt-0abc"][1]["default"])
        self.assertEqual(fleet.counters["template_versions_swept"], 2)
        self.assertEqual(foreign[0], 200)
        self.assertEqual(manual[0], 200)
        # The sweep runs every template_sweep_s, not every tick.
        describes = len(self.ec2.params("DescribeLaunchTemplateVersions"))
        await self.tick(fleet)
        self.assertEqual(len(self.ec2.params("DescribeLaunchTemplateVersions")), describes)


    async def test_one_template_that_fails_does_not_stop_the_others_being_swept(self):
        fleet = self.make()
        fleet.used_templates.add("lt-0zzz")  # a hook launched from another template
        self.ec2.CreateLaunchTemplateVersion({"LaunchTemplateId": "lt-0zzz",
                                              "VersionDescription": fleet.version_description()})
        # lt-0abc sorts first, and every describe of it is refused.
        self.ec2.fail_actions["DescribeLaunchTemplateVersions"] = [(403, "UnauthorizedOperation")]
        self.clock.advance(900)
        await self.tick(fleet)
        self.assertEqual(list(self.ec2.versions["lt-0zzz"]), [1])
        self.assertEqual(fleet.counters["template_versions_swept"], 1)
        self.assertEqual(fleet.health()["last_error"]["code"], "UnauthorizedOperation")


class HealthTests(FleetCase):
    async def test_healthy_true_then_false_with_a_reason_when_aws_fails(self):
        self.assertEqual({k: v for k, v in self.fleet.health().items() if k in ("healthy", "reason")},
                         {"healthy": True})
        await self.tick()
        self.assertEqual(self.fleet.health()["healthy"], True)
        self.ec2.fail_actions["DescribeInstances"] = [(403, "UnauthorizedOperation")] * 3
        for _ in range(3):
            self.clock.advance(120)
            await self.tick()
        health = self.fleet.health()
        self.assertEqual((health["healthy"], health["reason"]), (False, "aws_api_error"))
        self.assertEqual(health["last_error"]["code"], "UnauthorizedOperation")
        self.assertFalse(self.fleet.live(KIND))
        self.assertEqual(self.fleet.headroom(KIND), 0)
        self.clock.advance(30)
        await self.tick()  # AWS answers again
        self.assertEqual(self.fleet.health()["healthy"], True)
        self.assertNotIn("reason", self.fleet.health())

    async def test_launch_failures_in_a_row_make_it_unhealthy_until_one_succeeds(self):
        self.queue(1)
        for _ in range(3):
            self.ec2.fail = [(400, "InvalidLaunchTemplateId.NotFound")]
            await self.plan({KIND: 1})
            self.clock.advance(61)
        self.assertEqual(self.ec2.actions(), ["CreateLaunchTemplateVersion"] * 3)  # 4xx: no retry
        health = self.fleet.health()
        self.assertEqual((health["healthy"], health["reason"], health["counters"]["launch_failures"]),
                         (False, "launch_failures", 3))
        await self.plan({KIND: 1})
        self.assertEqual(self.fleet.health()["healthy"], True)

    async def test_a_template_version_conflict_is_tried_again_like_a_throttle(self):
        self.queue(1)
        self.ec2.fail_actions["CreateLaunchTemplateVersion"] = [(409, "RetryableConflict")]
        await self.plan({KIND: 1})
        self.assertEqual(len(self.ec2.instances), 1)
        self.assertEqual(self.fleet.counters["launch_failures"], 0)
        self.assertEqual(self.ec2.actions("CreateLaunchTemplateVersion"), ["CreateLaunchTemplateVersion"] * 2)
        self.assertEqual(list(self.ec2.versions["lt-0abc"]), [1])  # the template's own: none left over
        self.queue(2)
        tries = []
        for code in ("RequestLimitExceeded", "RetryableConflict"):  # on every try
            self.ec2.calls.clear()
            self.ec2.fail_actions["CreateLaunchTemplateVersion"] = [(409, code)] * 20
            await self.plan({KIND: 1})
            await self.plan({KIND: 1})
            tries.append(self.ec2.actions())
            self.clock.advance(61)
        self.assertEqual(tries, [["CreateLaunchTemplateVersion"] * self.fleet.settings["aws_attempts"]] * 2)
        self.assertEqual(self.fleet.counters["launch_failures"], 2)

    async def test_a_class_counts_its_own_failed_launches_until_one_succeeds(self):
        self.queue(1, 2)
        self.queue(3, kind=OTHER, labels=OTHER_LABELS)
        none = {"count": 0, "since": None, "backing_off": False}
        self.assertEqual(self.fleet.launch_failures(KIND), none)
        began = self.clock()
        for count in (1, 2):
            self.ec2.fail = [(403, "UnauthorizedOperation")]
            await self.plan({KIND: 1})
            self.assertEqual(self.fleet.launch_failures(KIND), {"count": count, "since": began, "backing_off": True})
            self.assertEqual((self.fleet.live(KIND), self.fleet.headroom(KIND)), (False, 0))  # no placement
            self.clock.advance(30)
            launches = len(self.ec2.params("CreateFleet"))
            await self.plan({KIND: 1})  # nor a launch, until the backoff ends
            self.assertEqual(len(self.ec2.params("CreateFleet")), launches)
            self.clock.advance(31)
            self.assertIs(self.fleet.launch_failures(KIND)["backing_off"], False)
        await self.plan({OTHER: 1})
        self.assertEqual(self.fleet.health()["launch_failure_streak"], 0)
        self.assertEqual((self.fleet.launch_failures(KIND)["count"], self.fleet.launch_failures(OTHER)), (2, none))
        self.ec2.spot_capacity = self.ec2.on_demand_capacity = False
        await self.plan({KIND: 1})  # a capacity miss is no failed launch, and its backoff is not one's either
        self.assertEqual(self.fleet.launch_failures(KIND), {"count": 2, "since": began, "backing_off": False})
        self.assertIs(self.fleet.live(KIND), False)
        self.clock.advance(30)
        self.fleet.launch_failed(KIND, aws.AwsError("UnauthorizedOperation", "", 403))  # one that was on the way
        self.assertIs(self.fleet.launch_failures(KIND)["backing_off"], False)  # the miss still holds the class too
        self.clock.advance(31)
        self.assertIs(self.fleet.launch_failures(KIND)["backing_off"], True)
        self.ec2.spot_capacity = True
        self.clock.advance(30)
        await self.plan({KIND: 1})
        self.assertEqual(self.fleet.launch_failures(KIND), none)

    async def test_a_run_of_failed_launches_ends_only_after_a_gap_since_the_last_one(self):
        error, began = aws.AwsError("UnauthorizedOperation", "", 403), self.clock()
        for count, gap_s in ((1, 0), (2, 400), (3, 400), (4, 600)):  # one run, though longer than the gap
            self.clock.advance(gap_s)
            self.fleet.launch_failed(KIND, error)
            self.assertEqual(self.fleet.launch_failures(KIND), {"count": count, "since": began, "backing_off": True})
        self.clock.advance(601)
        self.fleet.launch_failed(KIND, error)
        self.assertEqual(self.fleet.launch_failures(KIND), {"count": 1, "since": self.clock(), "backing_off": True})

    async def test_a_class_is_full_only_while_a_limit_holds_demand_back(self):
        self.queue(1, 2, 3)
        self.assertIsNone(self.fleet.full_age_s(KIND))
        await self.plan({KIND: 3})  # max_instances 2: two launches
        await self.plan({KIND: 3})  # both handed over; job 3 waits for room
        self.assertEqual(self.fleet.full_age_s(KIND), 0.0)
        self.assertIsNone(self.fleet.full_age_s(OTHER))
        self.clock.advance(30)
        await self.plan({})  # at the limit still, but no demand waits on it
        self.assertEqual(self.fleet.full_age_s(KIND), 30.0)
        self.fleet.backoff_until[KIND] = self.clock() + 10
        await self.plan({KIND: 1})  # at the limit and backing off: not only the limit
        self.assertEqual(self.fleet.full_age_s(KIND), 30.0)
        self.clock.advance(10)
        self.fleet.failure_streak = 3
        await self.plan({KIND: 1})  # an unhealthy fleet
        self.assertEqual(self.fleet.full_age_s(KIND), 40.0)
        self.fleet.failure_streak = 0
        await self.plan({KIND: 1})
        self.assertEqual(self.fleet.full_age_s(KIND), 0.0)

    async def test_a_class_with_no_headroom_for_a_backoff_or_a_failing_fleet_is_not_full(self):
        self.queue(1)
        for _ in range(3):
            self.ec2.fail = [(400, "InvalidLaunchTemplateId.NotFound")]
            await self.plan({KIND: 1})
            await self.plan({KIND: 1})
            self.assertEqual((self.fleet.headroom(KIND), self.fleet.full_age_s(KIND)), (0, None))
            self.clock.advance(61)
        self.assertEqual(self.fleet.health()["reason"], "launch_failures")


SMALL, MEDIUM, BIG = "spot-4", "spot-8", "spot-16"
POOL_KINDS = {SMALL: ("m8a.xlarge", 4), MEDIUM: ("m8a.2xlarge", 8), BIG: ("m8a.4xlarge", 16)}
POOL_REGISTRY = ci_classes.parse([{"name": kind, "provider": PROVIDER, "labels": ["self-hosted", kind]}
                                  for kind in POOL_KINDS], {PROVIDER})


class PoolCase(FleetCase):
    """The shared vCPU pool (`vcpu_pool`): three classes of 4, 8 and 16 vCPUs against a fake that enforces both of AWS's
    vCPU quotas. Every pass is the scheduler's: tick, then plan for the queued jobs, and a machine handed over has taken
    its job."""

    quotas = {"spot": 64, "on-demand": 32}
    reserve = 8

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ec2.quotas = dict(self.quotas)
        self.fleet = self.remake()

    def remake(self, cls=None, classes=None, pool=None, **over):
        entries = {kind: {"instance_types": [name, name.replace("m8a", "m7a")], "type_order": "strict"}
                   for kind, (name, _) in POOL_KINDS.items()}
        for kind, entry in (classes or {}).items():
            entries[kind].update(entry)
        raw = settings(self.ec2.url, classes=entries, **over)
        raw["vcpu_pool"] = {"on_demand_reserve_vcpus": self.reserve, "endpoint_url": self.ec2.url, **(pool or {})}
        self.fleet = self.make(cls=cls, ctx=self.context(settings=raw, classes=POOL_REGISTRY))
        return self.fleet

    def queue(self, *job_ids, kind=SMALL):
        super().queue(*job_ids, kind=kind, labels=["self-hosted", kind])

    async def step(self, passes=1, advance=1):
        """`passes` planning passes, `advance` seconds apart."""
        for _ in range(passes):
            self.clock.advance(advance)
            await self.tick()
            wanted = {}
            for each in self.jobs.values():
                if each.status == "queued":
                    wanted[each.kind] = wanted.get(each.kind, 0) + 1
            creates = self.fleet.plan(wanted, {}, {}) if wanted else []
            await self.fleet.settle()
            for _, name in creates:
                instance = self.providers[name].instance
                instance.configured_at = self.clock()
                served = self.jobs.get(instance.job_id)
                if served is not None and served.status == "queued":
                    served.status, served.vm = "in_progress", types.SimpleNamespace(id=instance.id)

    async def finish(self, *job_ids):
        for job_id in job_ids:
            self.jobs[job_id].status = "completed"
            await self.fleet.terminate(self.fleet.instances[self.jobs[job_id].vm.id], "destroyed")

    def running(self, kind=None):
        return sorted(each.id for each in self.jobs.values()
                      if each.status == "in_progress" and kind in (None, each.kind))

    def markets(self):
        return [params["TargetCapacitySpecification.DefaultTargetCapacityType"]
                for params in self.ec2.params("CreateFleet")]

    def used(self):
        """The vCPUs live at the fake, by market."""
        used = {"spot": 0, "on-demand": 0}
        for item in self.ec2.instances.values():
            if item["state"] in ("pending", "running"):
                used[item["lifecycle"]] += provider.aws.instance_vcpus(item["type"])
        return used

    def view(self, market="spot"):
        return self.fleet.health()["vcpu_pool"]["markets"][market]


class PoolTests(PoolCase):
    async def test_one_class_fills_the_whole_pool_while_the_others_are_idle(self):
        self.queue(*range(1, 41))  # 160 vCPUs of demand; a class without max_instances once had 10
        await self.step(3)
        self.assertEqual(self.used(), {"spot": 64, "on-demand": 24})  # all of spot, all but the reserve of on-demand
        self.assertEqual(self.running(), list(range(1, 23)))  # the oldest 22
        self.assertEqual(self.ec2.refused, [])
        self.assertEqual((self.view()["limit_vcpus"], self.view()["used_vcpus"], self.view()["room_vcpus"]), (64, 64, 0))
        self.assertEqual((self.view("on-demand")["reserve_vcpus"], self.view("on-demand")["room_vcpus"]), (8, 0))

    async def test_a_full_spot_market_is_not_asked_and_the_launch_goes_on_demand(self):
        self.queue(1, 2, 3, 4, kind=BIG)
        await self.step(2)
        self.assertEqual(self.markets(), ["spot"] * 4)
        self.queue(5)
        await self.step(2)
        self.assertEqual(self.markets(), ["spot"] * 4 + ["on-demand"])
        self.assertEqual(self.running(), [1, 2, 3, 4, 5])

    async def test_a_raised_quota_is_used_without_a_restart_and_a_lowered_one_stops_nothing(self):
        self.queue(*range(1, 61))
        await self.step(3)
        self.assertEqual(len(self.running()), 22)
        self.ec2.quotas["spot"] = 128
        await self.step(advance=181)  # quota_refresh_s: the pass that reads it plans before the answer
        await self.step(2)
        self.assertEqual(self.used(), {"spot": 128, "on-demand": 24})
        self.ec2.quotas["spot"] = 32
        await self.step(advance=181)
        await self.step(3)
        self.assertEqual((self.view()["limit_vcpus"], self.view()["room_vcpus"], self.used()["spot"]), (32, 0, 128))
        self.assertEqual(self.ec2.refused, [])
        # It launches on spot again only once use is under the lower limit.
        await self.finish(*[i for i in self.running() if self.fleet.instances[self.jobs[i].vm.id].market == "spot"][:20])
        launches = len(self.ec2.params("CreateFleet"))
        await self.step(12)
        self.assertEqual((self.used()["spot"], len(self.ec2.params("CreateFleet"))), (48, launches))

    async def test_with_both_markets_full_jobs_wait_and_the_fleet_stays_healthy(self):
        self.queue(*range(1, 24))
        await self.step(3)
        calls = len(self.ec2.params("CreateFleet"))
        for _ in range(20):
            await self.step(advance=30)
            self.assertIsNone(self.fleet.stalled(self.clock()))
        self.assertEqual(len(self.ec2.params("CreateFleet")), calls)  # no launch is tried
        self.assertEqual((self.fleet.full_age_s(SMALL), self.fleet.full_age_s(BIG)), (0.0, None))
        self.assertEqual((self.fleet.live(SMALL), self.fleet.headroom(SMALL), self.fleet.headroom(BIG)), (True, 0, 0))
        self.assertEqual(self.fleet.shared_limit(SMALL), sorted(POOL_KINDS))
        health = self.fleet.health()
        self.assertEqual((health["healthy"], health["launch_failure_streak"], health["capacity_miss_streak"]),
                         (True, 0, 0))
        await self.finish(1)
        await self.step(12)  # the vCPUs are free once a usage read no longer lists the machine
        self.assertIn(23, self.running())

    async def test_vcpu_limit_exceeded_again_and_again_is_full_not_failed(self):
        self.ec2.quotas["spot"] = 0
        for form in ("fleet", "http"):  # an instant fleet's error, and a failed call
            with self.subTest(form=form):
                self.queue(1 if form == "fleet" else 2)
                refused = self.fleet.counters["quota_refused_on-demand"]
                for attempt in range(1, 4):
                    if form == "fleet":
                        self.ec2.fleet_errors = [["VcpuLimitExceeded"]]
                    else:
                        self.ec2.fail_actions["CreateFleet"] = [(400, "VcpuLimitExceeded")]
                    while self.fleet.counters["quota_refused_on-demand"] < refused + attempt:
                        self.assertLess(self.clock(), T0 + 1200)
                        await self.step(advance=10)
                    reads = len(self.ec2.params("DescribeInstances"))
                    asked = len(self.ec2.params("CreateFleet"))
                    await self.step()  # usage is not read again yet: the market is not asked
                    self.assertEqual(len(self.ec2.params("CreateFleet")), asked)
                    self.assertEqual(len(self.ec2.params("DescribeInstances")), reads)
                    health = self.fleet.health()
                    self.assertEqual((health["healthy"], health["launch_failure_streak"]), (True, 0))
                    self.assertEqual((self.fleet.full_age_s(SMALL), self.fleet.live(SMALL)), (0.0, True))
                await self.step(12, advance=10)
                self.assertEqual(len(self.running()), 1 if form == "fleet" else 2)  # it starts once AWS lets it

    async def test_real_launch_failures_while_the_pool_is_full_make_the_fleet_unhealthy(self):
        self.queue(*range(1, 31))
        await self.step(3)
        self.assertEqual(self.fleet.full_age_s(SMALL), 0.0)
        self.ec2.fail_actions["CreateFleet"] = [(403, "UnauthorizedOperation")] * 100
        await self.finish(1)  # a machine that leaves makes room for a launch, which fails each time it is tried
        for failures in (1, 2, 3):
            self.assertIs(self.fleet.health()["healthy"], True)
            await self.step(advance=61)
            await self.step()
            self.assertEqual(self.fleet.counters["launch_failures"], failures)
        health = self.fleet.health()
        self.assertEqual((health["healthy"], health["reason"]), (False, "launch_failures"))
        self.clock.advance(30)
        self.assertGreaterEqual(self.fleet.full_age_s(SMALL), 30)  # an unhealthy fleet is not full

    async def test_a_quota_refusal_between_failures_does_not_clear_them(self):
        self.queue(1)
        self.remake(on_demand_fallback=False)
        for errors in (["UnauthorizedOperation"], ["UnauthorizedOperation"], ["MaxSpotInstanceCountExceeded"],
                       ["MaxSpotInstanceCountExceeded", "UnauthorizedOperation"]):  # the last one names a real failure
            self.ec2.fleet_errors = [errors]
            for _ in range(12):
                if self.ec2.fleet_errors:
                    await self.step(advance=10)
            self.assertEqual(self.ec2.fleet_errors, [])
        self.assertEqual(self.fleet.counters["quota_refused_spot"], 1)
        health = self.fleet.health()
        self.assertEqual((health["reason"], health["last_error"]["code"]), ("launch_failures", "UnauthorizedOperation"))

    async def test_other_instances_in_the_account_take_room_and_the_reserve_is_never_used(self):
        self.ec2.add_instance({}, lifecycle="on-demand", kind="c6a.large")
        self.ec2.add_instance({TAG_DEPLOYMENT: "someone-else"}, lifecycle="on-demand", kind="m7i.xlarge")
        other = self.ec2.add_instance({TAG_DEPLOYMENT: "someone-else"}, kind="m7i.4xlarge")
        self.ec2.add_instance({}, lifecycle="on-demand", kind="g5.12xlarge")  # a quota of its own
        self.ec2.add_instance({}, state="stopped", lifecycle="on-demand", kind="m7i.4xlarge")
        self.queue(*range(1, 41))
        await self.step(4, advance=31)
        self.assertEqual(self.used()["spot"], 64)
        self.assertEqual((self.view("on-demand")["used_vcpus"], self.view("on-demand")["room_vcpus"]), (22, 2))
        self.assertEqual(self.ec2.refused, [])
        self.assertEqual(self.ec2.instances[other]["state"], "running")  # counted, and never touched
        self.assertEqual((self.fleet.strays, self.ec2.actions("TerminateInstances")), ({}, []))

    async def test_an_instance_whose_size_nobody_says_counts_as_a_large_one(self):
        self.ec2.quotas["spot"] = 256
        self.ec2.add_instance({}, kind="m7i.metal")  # no vCPUs in its name, and the fake says none either
        self.queue(*range(1, 41))
        await self.step(3)
        self.assertEqual(self.view()["used_vcpus"], 256)
        self.assertEqual(self.fleet.counters["launched_spot"], 16)  # 256 less 192

    async def test_the_oldest_job_needs_16_vcpus_so_a_younger_small_one_does_not_take_the_4_free(self):
        self.remake(on_demand_fallback=False)
        self.queue(*range(1, 16))  # 60 of spot's 64
        await self.step(2)
        self.queue(16, kind=BIG)
        self.queue(17)
        await self.step(3)
        self.assertEqual((self.view()["room_vcpus"], self.running(BIG)), (4, []))
        self.assertNotIn(17, self.running())
        self.assertEqual(self.fleet.health()["vcpu_pool"]["held_for"],
                         {"class": BIG, "vcpus": 16, "markets": ["spot"], "job_id": 16})
        self.assertEqual((self.fleet.full_age_s(BIG), self.fleet.full_age_s(SMALL)), (0.0, 0.0))
        self.assertEqual(self.fleet.headroom(SMALL), 0)  # held is not room
        for job_id in (1, 2):  # 12 free: still held
            await self.finish(job_id)
            await self.step(12)
        self.assertNotIn(17, self.running())
        await self.finish(3)
        await self.step(12)
        self.assertIn(16, self.running())
        await self.finish(4)
        await self.step(12)
        self.assertIn(17, self.running())

    async def test_a_held_job_github_does_not_confirm_gives_its_room_back(self):
        self.remake(on_demand_fallback=False)
        self.queue(*range(1, 16))
        await self.step(2)
        self.queue(16, kind=BIG)
        self.gh.records[16]["status"] = "completed"  # its webhook was lost
        self.queue(17)
        await self.step(3)
        self.assertIn(17, self.running())

    async def test_a_job_larger_than_the_limits_holds_no_room_and_is_not_full(self):
        self.ec2.quotas.update({"spot": 12, "on-demand": 16})
        self.queue(1, kind=BIG)
        self.queue(2, 3)
        await self.step(4)
        self.assertEqual(self.running(), [2, 3])
        self.assertIsNone(self.fleet.full_age_s(BIG))  # waiting will not help: the guard sees a job nobody serves
        self.assertEqual([fields["kind"] for event, fields in self.logs if event == "ec2_pool_too_small"], [BIG])

    async def test_launches_go_on_when_quota_reads_fail_from_the_start(self):
        self.ec2.fail_actions["servicequotas:GetServiceQuota"] = [(400, "AccessDeniedException")] * 100
        self.queue(*range(1, 41))
        await self.step(8, advance=20)
        self.assertIsNone(self.view()["limit_vcpus"])
        self.assertIsNone(self.view()["quota_read_age_s"])
        # AWS's refusals are the only limit then. It is asked about more than it takes, but not for every job each pass.
        self.assertEqual(self.used()["spot"], 64)
        self.assertGreaterEqual(self.used()["on-demand"], 24)
        self.assertLess(len(self.ec2.refused), 60)
        self.assertEqual((self.fleet.health()["healthy"], self.fleet.full_age_s(SMALL)), (True, 0.0))
        launched = len(self.ec2.instances)
        await self.finish(*self.running()[:4])
        await self.step(12, advance=10)
        self.assertGreater(len(self.ec2.instances), launched)

    async def test_launches_go_on_when_the_account_cannot_be_listed(self):
        self.ec2.fail_actions["DescribeInstances"] = [(403, "UnauthorizedOperation")] * 100
        self.queue(*range(1, 41))
        await self.step(3)
        self.assertEqual(self.used(), {"spot": 64, "on-demand": 24})  # what it launched is counted all the same

    async def test_the_busy_hour_simulation_uses_more_and_is_refused_nothing(self):
        jobs = busy_hour.queue(1, {"spot-4": 16, "spot-8": 4, "spot-16": 2}, hour_s=1200)
        figures = {name: await busy_hour.run(busy_hour.SETUPS["pool"] if name == "pool" else {"max": (4, 2, 1)}, jobs,
                                             {"spot": 48, "on-demand": 64}, 600, {"spot": 64}) for name in ("pool", "fixed")}
        pool, fixed = figures["pool"], figures["fixed"]
        self.assertGreater(pool["vcpus_mean_first_hour"], fixed["vcpus_mean_first_hour"])
        self.assertLess(pool["last_job_ended_min"], fixed["last_job_ended_min"])
        self.assertEqual((pool["refused_for_quota"], pool["always_healthy"]), (0, True))
        self.assertGreater(pool["spot_peak"], 48)  # the raised quota
        self.assertLessEqual(pool["on_demand_peak"], 64 - 32)

    async def test_a_failed_quota_read_keeps_the_last_good_value(self):
        self.queue(1)
        await self.step(2)
        self.ec2.fail_actions["servicequotas:GetServiceQuota"] = [(400, "AccessDeniedException")] * 100
        await self.step(3, advance=181)
        self.queue(*range(2, 31))
        await self.step(3)
        self.assertEqual((self.view()["limit_vcpus"], self.used()), (64, {"spot": 64, "on-demand": 24}))
        self.assertGreater(self.view()["quota_read_age_s"], 500)
        self.assertEqual((self.ec2.refused, self.fleet.health()["healthy"]), ([], True))

    async def test_a_spot_quota_refusal_skips_the_other_types_and_goes_on_demand(self):
        self.ec2.published_quotas["spot"] = 640  # AWS has the last word, whatever it published
        self.queue(1, 2, 3, 4, kind=BIG)
        await self.step(2)
        self.queue(5)
        await self.step(2)
        self.assertEqual(self.markets()[4:], ["spot", "on-demand"])  # one spot type of the two
        self.assertEqual(self.ec2.refused, ["MaxSpotInstanceCountExceeded"])
        self.queue(6)
        await self.step(12)  # usage read again; what it counted is the most AWS has shown it allows
        self.assertEqual(self.markets()[6:], ["on-demand"])
        self.assertEqual(self.view()["room_vcpus"], 0)

    async def test_spot_launches_that_fall_back_share_the_on_demand_room_and_keep_the_reserve(self):
        self.ec2.spot_capacity = False
        self.queue(*range(1, 13))
        await self.step(2)
        self.assertEqual(self.used(), {"spot": 0, "on-demand": 24})
        self.assertEqual((self.ec2.refused, self.fleet.health()["healthy"], self.fleet.live(SMALL)), ([], True, True))
        asked = len(self.ec2.params("CreateFleet"))
        await self.step(20)  # spot has no capacity and on-demand no room: not asked again every pass
        self.assertEqual(len(self.ec2.params("CreateFleet")), asked)
        self.assertEqual(self.fleet.full_age_s(SMALL), 0.0)
        self.ec2.spot_capacity = True
        await self.step(3, advance=30)
        self.assertEqual(self.used()["spot"], 24)

    async def test_a_reclaim_retry_waits_for_on_demand_and_holds_only_that(self):
        self.queue(1, 2, kind=BIG)
        self.jobs[1].retry = self.jobs[2].retry = True
        self.queue(3)
        await self.step(3)
        self.assertEqual((sorted(self.markets()), self.running()), (["on-demand", "spot"], [1, 3]))
        self.assertEqual(self.fleet.health()["vcpu_pool"]["held_for"]["markets"], ["on-demand"])
        for _ in range(12):  # spot has room all along, and job 2 may not use it: no stall, however long that lasts
            await self.step(advance=30)
            self.assertIsNone(self.fleet.stalled(self.clock()))

    async def test_a_job_that_rightly_waits_behind_an_older_ones_hold_is_no_stall(self):
        for younger in (SMALL, MEDIUM):
            with self.subTest(younger=younger):
                self.ec2.instances.clear()
                self.jobs.clear()
                self.remake()
                self.queue(1, kind=BIG)
                self.queue(2, kind=MEDIUM)
                self.jobs[1].retry = self.jobs[2].retry = True  # all 24 on-demand vCPUs
                self.queue(*range(3, 17))  # 56 of spot's 64
                await self.step(3)
                self.assertEqual(self.used(), {"spot": 56, "on-demand": 24})
                self.queue(17)
                self.jobs[17].retry = True  # waits for on-demand
                self.queue(18, kind=BIG)  # waits for spot
                self.queue(19, kind=younger)  # fits spot, which is held for job 18
                for _ in range(12):
                    await self.step(advance=30)
                    self.assertIsNone(self.fleet.stalled(self.clock()))
                self.assertEqual(self.running(), list(range(1, 17)))

    async def test_a_waiting_job_the_pool_has_room_for_and_nobody_launches_is_a_stall(self):
        self.queue(1)
        self.jobs[1].retry = True
        self.queue(2, kind=BIG)
        with mock.patch.object(self.fleet, "plan_pool"):  # a launcher that stopped acting on demand
            await self.step(9, advance=30)
            self.assertIsNone(self.fleet.stalled(self.clock()))
            for _ in range(11):
                await self.step(advance=30)
                stalled = self.fleet.stalled(self.clock())
        self.assertEqual(stalled["stalled_classes"], [SMALL, BIG])
        self.assertEqual([stalled["classes"][kind]["room"] for kind in POOL_KINDS], [1, 0, 1])

    async def test_a_github_read_that_never_answers_for_a_warm_instance_is_a_stall(self):
        self.remake(classes={SMALL: {"min_idle": 1}})
        await self.step(2)
        self.assertEqual(len(self.fleet.idle(SMALL)), 1)
        self.queue(1)
        never = asyncio.Event()

        async def confirm(job, class_):
            await never.wait()

        with mock.patch.object(self.fleet, "confirm", confirm):
            stalls = []
            for _ in range(12):
                self.clock.advance(30)
                self.fleet.tick(self.clock())
                self.fleet.plan({SMALL: 1}, {}, {})
                stalls.append(self.fleet.stalled(self.clock()))
                await asyncio.sleep(0)
            never.set()
            await self.fleet.settle()
        self.assertEqual(stalls[:9], [None] * 9)
        self.assertEqual(stalls[-1]["stalled_classes"], [SMALL])

    async def test_a_github_read_that_never_answers_is_a_stall_in_a_full_pool_too(self):
        self.ec2.quotas = {"spot": 4, "on-demand": 8}  # the warm instance holds the pool's last vCPUs
        self.remake(classes={SMALL: {"min_idle": 1}})
        await self.step(2)
        self.queue(1)
        self.queue(2, kind=BIG)  # rightly waits: never named
        never = asyncio.Event()

        async def confirm(job, class_):
            await never.wait()

        with mock.patch.object(self.fleet, "confirm", confirm):
            stalls = []
            for _ in range(12):
                self.clock.advance(30)
                self.fleet.plan({SMALL: 1, BIG: 1}, {}, {})
                self.assertEqual(self.fleet.pool_rooms(self.clock()), {"spot": 0, "on-demand": 0})
                stalls.append(self.fleet.stalled(self.clock()))
                await asyncio.sleep(0)
            never.set()
            await self.fleet.settle()
        self.assertEqual(stalls[:9], [None] * 9)
        self.assertEqual(stalls[-1]["stalled_classes"], [SMALL])

    async def test_a_listing_from_before_a_lost_launch_does_not_end_its_claim(self):
        await self.step()
        arrived, may_answer = self.ec2.gates["DescribeInstances"] = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)
        listing = asyncio.create_task(self.fleet.sweep())
        self.assertTrue(await asyncio.to_thread(arrived.wait, 10))
        self.clock.advance(1)
        self.ec2.fail_actions["CreateFleet"] = [(500, "InternalError")] * 5
        self.queue(1, kind=BIG)
        self.fleet.plan({BIG: 1}, {}, {})
        while self.fleet.pending:
            await asyncio.wait(self.fleet.tasks, return_when=asyncio.FIRST_COMPLETED)
        may_answer.set()
        await listing
        self.assertEqual((len(self.fleet.lost), self.view()["used_vcpus"]), (1, 16))
        self.clock.advance(119)  # describe_grace_s is 120
        await self.fleet.sweep()
        self.assertEqual((len(self.fleet.lost), self.view()["used_vcpus"]), (1, 16))
        self.clock.advance(1)
        await self.fleet.sweep()
        self.assertEqual((len(self.fleet.lost), self.view()["used_vcpus"]), (0, 0))

    async def test_a_listing_that_lags_behind_a_lost_launch_does_not_end_its_claim(self):
        self.ec2.quotas["spot"] = 16
        self.remake(on_demand_fallback=False, aws_attempts=2)
        await self.step(2)
        self.ec2.drop_reply["CreateFleet"] = 2
        self.queue(1, kind=BIG)
        with mock.patch.object(self.fleet.ec2, "describe_instances", return_value=[]):
            await self.step()
            self.queue(2)  # another class, not in the first one's backoff
            await self.step(3, advance=30)
            self.assertEqual((self.used()["spot"], self.view()["used_vcpus"]), (16, 16))
        self.assertEqual((self.ec2.refused, len(self.fleet.lost)), ([], 1))
        await self.step(advance=30)  # the listing shows it: counted once, as an instance
        self.assertEqual((self.fleet.lost, self.view()["used_vcpus"], self.ec2.refused), ({}, 16, []))

    async def test_a_launch_aws_only_throttled_or_never_got_claims_no_vcpus(self):
        for action, status, code in (("CreateFleet", 503, "RequestLimitExceeded"),
                                     ("CreateLaunchTemplateVersion", 500, "InternalError")):
            with self.subTest(action=action):
                self.jobs.clear()
                self.remake(aws_attempts=2)
                await self.step(2)
                self.ec2.fail_actions[action] = [(status, code)] * 2
                self.queue(1)
                await self.step()
                self.assertEqual((self.fleet.counters["launch_failures"], self.fleet.lost), (1, {}))
                self.assertEqual(self.view()["used_vcpus"], 0)

    async def test_a_retry_larger_than_on_demand_allows_is_no_stall(self):
        self.ec2.quotas["on-demand"] = 16  # 8 under the reserve
        self.queue(1, kind=BIG)
        self.jobs[1].retry = True
        for _ in range(12):
            await self.step(advance=30)
            self.assertIsNone(self.fleet.stalled(self.clock()))
        self.assertIsNone(self.fleet.full_age_s(BIG))  # waiting will not help: the guard may act on it

    async def test_a_launch_whose_answer_is_lost_keeps_its_vcpus_until_a_listing_shows_it(self):
        await self.step()
        self.ec2.quotas["spot"] = 16
        self.remake(on_demand_fallback=False, aws_attempts=2)
        await self.step()
        self.ec2.drop_reply["CreateFleet"] = 2
        self.queue(1, kind=BIG)
        await self.step()
        self.assertEqual((self.used()["spot"], self.fleet.counters["launch_failures"]), (16, 1))
        self.assertEqual((self.fleet.instances, self.fleet.pending), ({}, {}))
        asked = len(self.ec2.params("CreateFleet"))
        self.queue(2)  # another class, not in the first one's backoff
        await self.step()
        self.assertEqual((self.view()["used_vcpus"], len(self.ec2.params("CreateFleet"))), (16, asked))
        await self.step(12)  # read again ahead of the sweep
        self.assertEqual((self.fleet.lost, self.view()["used_vcpus"], self.ec2.refused), ({}, 16, []))

    async def test_a_lost_answer_does_not_hold_vcpus_for_ever_when_the_account_cannot_be_listed(self):
        await self.step(2)
        self.ec2.fail_actions["DescribeInstances"] = [(403, "UnauthorizedOperation")] * 100
        self.ec2.fail_actions["CreateFleet"] = [(500, "InternalError")] * 5  # nothing launched, every retry included
        self.queue(1)
        await self.step()
        self.jobs.clear()
        self.assertEqual(self.view()["used_vcpus"], 4)
        await self.step(advance=301)
        self.assertEqual(self.view()["used_vcpus"], 0)

    async def test_a_launch_not_answered_yet_is_counted_once_across_a_listing(self):
        await self.step()
        arrived, may_answer = self.ec2.gates["CreateFleet"] = threading.Event(), threading.Event()
        self.addCleanup(may_answer.set)
        self.queue(1, kind=BIG)
        self.clock.advance(1)
        self.fleet.plan({BIG: 1}, {}, {})
        self.assertEqual(self.view()["used_vcpus"], 16)  # claimed at once
        self.assertTrue(await asyncio.to_thread(arrived.wait, 10))
        self.assertEqual(self.used()["spot"], 16)
        await self.fleet.sweep()  # lists the instance before its launch was answered
        self.assertEqual((self.view()["used_vcpus"], self.view()["launching_vcpus"]), (16, 16))
        may_answer.set()
        await self.fleet.settle()
        self.assertEqual((self.view()["used_vcpus"], self.view()["launching_vcpus"]), (16, 0))
        await self.fleet.sweep()
        self.assertEqual(self.view()["used_vcpus"], 16)

    async def test_a_younger_jobs_fallback_leaves_the_on_demand_room_held_for_an_older_one(self):
        self.queue(1, 2, kind=BIG)
        self.jobs[1].retry = self.jobs[2].retry = True  # 24 vCPUs: job 1 runs, job 2 waits for on-demand
        await self.step(2)
        self.ec2.spot_capacity = False
        self.queue(3)
        await self.step(3)
        self.assertEqual((self.used(), self.view("on-demand")["room_vcpus"]), ({"spot": 0, "on-demand": 16}, 8))
        self.assertEqual(self.running(), [1])

    async def test_a_warm_instance_launched_on_demand_while_spot_was_full_serves_a_waiting_job(self):
        self.ec2.quotas["spot"] = 0
        self.remake(classes={SMALL: {"min_idle": 1}})
        await self.step(2)
        self.assertEqual([i.market for i in self.fleet.idle(SMALL)], ["on-demand"])
        [warm] = [i.id for i in self.fleet.idle(SMALL)]
        self.queue(1)
        await self.step(2)
        self.assertEqual((self.running(), self.jobs[1].vm.id), ([1], warm))

    async def test_a_job_only_other_servers_leave_no_room_for_waits_without_holding_the_rest(self):
        self.remake(on_demand_fallback=False)
        self.ec2.add_instance({}, kind="m7i.12xlarge")
        self.ec2.add_instance({}, kind="m7i.xlarge")
        self.queue(1, kind=BIG)  # 12 of 64 left, and nothing this launcher could free
        self.queue(2, 3)
        await self.step(3)
        self.assertEqual((self.running(), self.fleet.full_age_s(BIG)), ([2, 3], 0.0))

    async def test_a_restarted_launcher_counts_what_already_runs_before_it_launches(self):
        self.queue(*range(1, 23))
        await self.step(3)
        launches = len(self.ec2.params("CreateFleet"))
        self.providers.clear()
        self.remake()  # no saved VM: every instance is unknown to it
        self.queue(30)
        await self.step()
        self.assertEqual(len(self.ec2.params("CreateFleet")), launches)
        self.assertEqual((self.view()["used_vcpus"], self.view()["room_vcpus"]), (64, 0))

    async def test_max_instances_still_caps_a_class_that_sets_it(self):
        self.remake(classes={SMALL: {"max_instances": 3}})
        self.queue(1, 2, 3, 4, 5)
        self.queue(6, kind=BIG)
        await self.step(3)
        self.assertEqual(self.running(), [1, 2, 3, 6])  # a capped class's jobs hold no room
        self.assertEqual((self.fleet.full_age_s(SMALL), self.fleet.shared_limit(SMALL)), (0.0, None))
        self.assertIsNone(self.fleet.settings["classes"][BIG]["max_instances"])

    async def test_headroom_counts_vcpus_and_reserved_work_of_other_classes(self):
        await self.step()
        self.assertTrue(self.fleet.shared_room)  # a placement answer takes one class's jobs from the others' room
        self.assertEqual([self.fleet.headroom(kind) for kind in POOL_KINDS], [16 + 6, 8 + 3, 4 + 1])
        self.assertEqual(self.fleet.remaining_headroom(SMALL, {BIG: 3}, {}), 4 + 6)
        self.assertEqual(self.fleet.remaining_headroom(BIG, {SMALL: 3, BIG: 1}, {}), 2 + 1)
        self.assertEqual(self.fleet.remaining_headroom(SMALL, {BIG: 6}, {}), 0)  # the sixth waits: room is held for it

    async def test_a_warm_pool_takes_only_vcpus_no_waiting_job_needs(self):
        self.remake(classes={SMALL: {"min_idle": 2}}, on_demand_fallback=False)
        await self.step()
        self.assertEqual(self.fleet.idle(SMALL), [])  # usage was not read yet
        await self.step()
        self.assertEqual(len(self.fleet.idle(SMALL)), 2)
        self.queue(1, 2, 3, 4, kind=BIG)
        await self.step(3)
        for instance in self.fleet.idle(SMALL):  # they leave; the job that waits gets their room, not a replacement
            await self.fleet.terminate(instance, "test")
        await self.step(40)
        self.assertEqual(self.running(BIG), [1, 2, 3, 4])
        self.assertEqual(self.fleet.idle(SMALL), [])

    async def test_launches_that_never_answer_are_still_a_stall(self):
        self.remake(on_demand_fallback=False)
        self.queue(1)
        await self.step()
        self.jobs.clear()
        for number in range(20):
            self.fleet.pending[f"stuck-{number}"] = {"class_": BIG, "job_id": 100 + number, "at": self.clock(),
                                                     "warm": False, "market": "spot", "vcpus": 16}
        self.queue(2)
        stalls = []
        for _ in range(22):
            await self.step(advance=30)
            stalls.append(self.fleet.stalled(self.clock()))
        # Taken for launches on the way for stall_after_s, then for stuck: stall_after_s later the class has stalled.
        self.assertEqual(stalls[:18], [None] * 18)
        self.assertEqual(stalls[-1]["stalled_classes"], [SMALL])
        json.dumps(stalls[-1])

    async def test_the_pool_adds_no_steady_ec2_call(self):
        self.queue(1)
        await self.step(2)
        self.ec2.calls.clear()
        await self.step(600)
        counts = {name: len(self.ec2.params(name)) for name in set(self.ec2.actions())}
        self.assertLessEqual(counts["DescribeInstances"], 600 // 30 + 1)  # the sweep's own, sweep_s apart
        self.assertLessEqual(counts["servicequotas:GetServiceQuota"], 2 * (600 // 180 + 1))
        self.assertEqual(set(counts), {"DescribeInstances", "DescribeLaunchTemplateVersions",
                                       "servicequotas:GetServiceQuota"})

    async def test_a_subclass_that_overrides_the_deployment_hooks_works_with_the_pool(self):
        seen = []

        class Team(provider.Ec2SpotFleet):
            def instance_tags(self, job, class_):
                return {**super().instance_tags(job, class_), "team": "build"}

            def type_groups(self, class_, market):
                return super().type_groups(class_, market)[::-1]

            def launched(self, job, class_, token_hash, instance_id, market, instance_type, warm=False):
                super().launched(job, class_, token_hash, instance_id, market, instance_type, warm=warm)
                seen.append((job.id, market, instance_type))

            def tick(self, now):
                super().tick(now)

        self.remake(cls=Team)
        self.queue(1)
        await self.step(2)
        self.assertEqual(seen, [(1, "spot", "m7a.xlarge")])
        self.assertEqual([item["tags"]["team"] for item in self.ec2.instances.values()], ["build"])

    async def test_pool_settings_are_checked(self):
        base = settings(self.ec2.url)
        cases = [("ec2_invalid_setting", {"on_demand_reserve_vcpus": -1}), ("ec2_invalid_setting", {"quota_refresh_s": 0}),
                 ("ec2_invalid_setting", {"spot_quota_code": ""}), ("ec2_invalid_setting", True),
                 ("ec2_unknown_setting", {"spot_vcpus": 640})]
        for code, raw in cases:
            with self.subTest(raw=raw), self.assertRaises(provider.SettingsError) as caught:
                provider.parse_settings({**base, "vcpu_pool": raw}, REGISTRY.of_provider(PROVIDER))
            self.assertEqual(caught.exception.code, code)
        gpu = {**base, "vcpu_pool": {}, "classes": {**base["classes"], KIND: {"instance_types": ["g5.xlarge"]}}}
        with self.assertRaises(provider.SettingsError) as caught:
            provider.parse_settings(gpu, REGISTRY.of_provider(PROVIDER))
        self.assertEqual(caught.exception.code, "ec2_pool_family")
        # Without a pool, a class that names no max_instances keeps the default.
        plain = {**base, "classes": {**base["classes"], KIND: {"instance_types": ["m7i.large"]}}}
        self.assertEqual(provider.parse_settings(plain, REGISTRY.of_provider(PROVIDER))["classes"][KIND]["max_instances"],
                         10)


class SettingsTests(FleetCase):
    async def test_settings_are_checked_with_named_codes(self):
        base = settings(self.ec2.url)
        cases = {
            "ec2_missing_setting": {**base, "deployment": ""},
            "ec2_unknown_setting": {**base, "spot_price": 1},
            "ec2_class_mismatch": {**base, "classes": {KIND: base["classes"][KIND]}},
            "ec2_invalid_setting": {**base, "hello_timeout_s": -1},
            # Younger than a launch can take: the sweep could delete a version a launch is about to use.
            "ec2_invalid_setting ": {**base, "template_version_max_age_s": 60},
        }
        for code, raw in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(provider.SettingsError) as caught:
                    provider.parse_settings(raw, REGISTRY.of_provider(PROVIDER))
                self.assertEqual(caught.exception.code, code.strip())

    async def test_the_schema_documents_every_setting_with_its_default(self):
        schema = json.loads((Path(provider.__file__).parent / "settings.schema.json").read_text())
        self.assertEqual(set(schema["properties"]), set(provider.DEFAULTS))
        for key, value in provider.DEFAULTS.items():
            with self.subTest(key=key):
                self.assertTrue(schema["properties"][key].get("description"))
                if value is not None and key not in ("classes",):
                    self.assertEqual(schema["properties"][key].get("default"), value)
        pool = schema["properties"]["vcpu_pool"]["properties"]
        self.assertEqual({key: entry["default"] for key, entry in pool.items()}, provider.vcpu_pool.DEFAULTS)
        self.assertTrue(all(entry.get("description") for entry in pool.values()))
        per_class = schema["properties"]["classes"]["additionalProperties"]["properties"]
        self.assertEqual(set(per_class), set(provider.CLASS_DEFAULTS))
        for key, value in provider.CLASS_DEFAULTS.items():
            with self.subTest(key=key):
                self.assertTrue(per_class[key].get("description"))
                if value is not None:
                    self.assertEqual(per_class[key].get("default"), value)


SUBCLASS = '''
from ec2_spot.provider import Ec2SpotFleet, ON_DEMAND


class TeamFleet(Ec2SpotFleet):
    def instance_tags(self, job, class_):
        return {**super().instance_tags(job, class_), "team": "build-farm"}

    def market_for(self, job):
        return ON_DEMAND


def create(ctx):
    return TeamFleet(ctx)
'''


class ArchTests(FleetCase):
    """arm64 (AWS Graviton) classes next to x86_64 ones: each class launches with its own image and instance types, and
    a class whose types do not run its image's architecture is refused when the settings load."""

    X86_IMAGE, ARM_IMAGE = "ami-0aaa00000000086", "ami-0bbb000000000a4"
    X86_TYPES = ["m8a.xlarge", "m7a.xlarge", "m6a.xlarge"]  # andytown's spot classes
    ARM_TYPES = ["m8g.xlarge", "m7g.xlarge", "c8g.xlarge", "c7g.xlarge"]  # its planned Graviton ones

    def mixed(self, **over):
        return settings(self.ec2.url, image_id=self.X86_IMAGE, classes={
            KIND: {"max_instances": 2, "instance_types": self.X86_TYPES},
            OTHER: {"max_instances": 2, "instance_types": self.ARM_TYPES, "image_id": self.ARM_IMAGE, "arch": "arm64"},
        }, **over)

    def refused(self, raw):
        with self.assertRaises(provider.SettingsError) as caught:
            provider.parse_settings(raw, REGISTRY.of_provider(PROVIDER))
        return caught.exception

    async def test_an_x86_class_and_an_arm64_class_each_launch_with_their_own_image_and_types(self):
        self.ec2.add_image(self.X86_IMAGE)
        self.ec2.add_image(self.ARM_IMAGE, name="ubuntu-noble-24.04-arm64-server", architecture="arm64")
        self.fleet = self.make(ctx=self.context(settings=self.mixed()))
        self.assertEqual({name: entry["arch"] for name, entry in self.fleet.settings["classes"].items()},
                         {KIND: "x86_64", OTHER: "arm64"})
        self.queue(1)
        self.queue(2, kind=OTHER, labels=OTHER_LABELS)
        await self.plan({KIND: 1, OTHER: 1})
        launched = {}
        for params in self.ec2.params("CreateFleet"):
            overrides = fake_ec2.indexed(params, "LaunchTemplateConfigs.1.Overrides")
            launched[self.fleet_tags(params)[TAG_CLASS]] = (
                {o["ImageId"] for o in overrides}, sorted({o["InstanceType"] for o in overrides}))
        self.assertEqual(launched, {KIND: ({self.X86_IMAGE}, sorted(self.X86_TYPES)),
                                    OTHER: ({self.ARM_IMAGE}, sorted(self.ARM_TYPES))})
        # Each job's instance runs its class's image on its class's type (the fake refuses a mismatch, as EC2 does).
        ran = {item["tags"][TAG_JOB]: (item["image_id"], item["type"]) for item in self.ec2.instances.values()}
        self.assertEqual(ran, {"1": (self.X86_IMAGE, self.X86_TYPES[0]), "2": (self.ARM_IMAGE, self.ARM_TYPES[0])})
        self.assertEqual(self.fleet.counters["launch_failures"], 0)

    async def test_a_class_whose_instance_types_mix_or_miss_its_arch_fails_to_load_naming_the_class_and_type(self):
        base = self.mixed()
        classes = base["classes"]
        # label: (classes, top-level settings, the class and the types the error must name)
        cases = {
            "types of both arches, no arch": (
                {**classes, KIND: {"instance_types": ["m8a.large", "m8g.large"]}}, {},
                KIND, ("m8a.large", "m8g.large")),
            "an x86 type in an arm64 class": (
                {**classes, OTHER: {**classes[OTHER], "instance_types": ["m8g.large", "m7i.large"]}}, {},
                OTHER, ("m7i.large",)),
            "an arm64 type in a class that says x86_64": (
                {**classes, KIND: {"instance_types": ["c7a.large", "c7g.large"], "arch": "x86_64"}}, {},
                KIND, ("c7g.large",)),
            "an x86 type under a top-level arm64 arch": (
                {**classes, KIND: {"instance_types": ["m7i.large"]}}, {"arch": "arm64", "image_id": self.ARM_IMAGE},
                KIND, ("m7i.large",)),
        }
        for label, (variant, top, name, named) in cases.items():
            with self.subTest(label):
                error = self.refused({**base, **top, "classes": variant})
                self.assertEqual(error.code, "ec2_arch_mismatch")
                self.assertIn(f"classes.{name}:", str(error))
                for kind in named:
                    self.assertIn(kind, str(error))
        # An arm64 class with no image of its own would get the top-level x86 image.
        no_image = {**classes[OTHER]}
        del no_image["image_id"]
        error = self.refused({**base, "classes": {**classes, OTHER: no_image}})
        self.assertEqual(error.code, "ec2_arch_mismatch")
        self.assertIn(f"classes.{OTHER}: arch arm64", str(error))
        # A family the provider cannot read is refused, never guessed.
        for kind in ("mac2.metal", "mac1.metal", "mac2-m2pro.metal", "q7g.large", "m.large"):
            with self.subTest(kind):
                error = self.refused({**base, "classes": {**classes, KIND: {"instance_types": ["m8a.large", kind]}}})
                self.assertEqual(error.code, "ec2_arch_unknown")
                self.assertIn(f"classes.{KIND}", str(error))
                self.assertIn(kind, str(error))
        for bad in ({**base, "arch": "aarch64"}, {**base, "classes": {**classes, KIND: {**classes[KIND], "arch": "amd64"}}}):
            self.assertEqual(self.refused(bad).code, "ec2_invalid_setting")

    async def test_a_config_with_no_arch_loads_and_launches_as_before(self):
        raw = settings(self.ec2.url)
        parsed = provider.parse_settings(raw, REGISTRY.of_provider(PROVIDER))
        self.assertIsNone(parsed["arch"])
        self.assertEqual({name: entry["arch"] for name, entry in parsed["classes"].items()},
                         {KIND: "x86_64", OTHER: "x86_64"})
        # A deployment whose launch template carries a Graviton image (no image_id, no arch) still loads.
        graviton = {**raw, "image_id": None, "classes": {KIND: {"instance_types": self.ARM_TYPES},
                                                         OTHER: {"vcpus": 4}}}
        parsed = provider.parse_settings(graviton, REGISTRY.of_provider(PROVIDER))
        self.assertEqual(parsed["classes"][KIND]["arch"], "arm64")
        # The launch request names no architecture: EC2 takes it from the image.
        self.assertNotIn("arch", json.dumps(self.fleet.launch_request(job(1), KIND, provider.SPOT)))


class WarmPoolTests(FleetCase):
    """A class's min_idle: instances launched ahead of demand, each with its class's own image and instance types,
    handed to a queued job GitHub confirmed, refilled, and recycled when idle too long."""

    def warm(self, **classes):
        raw = settings(self.ec2.url)
        for name, extra in classes.items():
            raw["classes"][name] = {**raw["classes"][name], **extra}
        self.fleet = self.make(ctx=self.context(settings=raw))
        return self.fleet

    def user_data(self, instance_id):
        tag = self.ec2.instances[instance_id]["tags"][TAG_TOKEN]
        for params in self.ec2.params("CreateLaunchTemplateVersion"):
            data = json.loads(base64.b64decode(params["LaunchTemplateData.UserData"]))
            if provider.digest(data["token"]) == tag:
                return data
        raise AssertionError(instance_id)

    async def test_without_min_idle_nothing_launches_ahead_of_demand(self):
        for _ in range(3):
            await self.tick()
            self.clock.advance(60)
        self.assertEqual(self.ec2.params("CreateFleet"), [])
        self.assertNotIn("idle", self.fleet.health()["classes"][KIND])
        self.assertNotIn("hello_deadline_s", json.loads(self.fleet.user_data("t", KIND)))

    async def test_an_x86_class_and_an_arm64_class_keep_warm_instances_of_their_own_image_and_types(self):
        x86, arm = ArchTests.X86_IMAGE, ArchTests.ARM_IMAGE
        self.ec2.add_image(x86)
        self.ec2.add_image(arm, name="ubuntu-noble-24.04-arm64-server", architecture="arm64")
        raw = settings(self.ec2.url, image_id=x86, classes={
            KIND: {"max_instances": 3, "min_idle": 2, "instance_types": ArchTests.X86_TYPES},
            OTHER: {"max_instances": 2, "min_idle": 1, "instance_types": ArchTests.ARM_TYPES, "image_id": arm,
                    "arch": "arm64"}})
        self.fleet = self.make(ctx=self.context(settings=raw))
        await self.tick()
        warm = {item["tags"][TAG_CLASS]: [] for item in self.ec2.instances.values()}
        for instance_id, item in self.ec2.instances.items():
            self.assertEqual((item["tags"][provider.TAG_WARM], item["tags"][TAG_JOB]), ("true", "demand"))
            warm[item["tags"][TAG_CLASS]].append((item["image_id"], item["type"]))
            self.assertEqual(self.user_data(instance_id)["hello_deadline_s"], 1800 + 600)
        self.assertEqual(warm, {KIND: [(x86, ArchTests.X86_TYPES[0])] * 2, OTHER: [(arm, ArchTests.ARM_TYPES[0])]})
        self.assertEqual(self.fleet.counters["launched_warm"], 3)
        self.assertEqual(self.fleet.counters["launch_failures"], 0)
        # An arm64 job takes the arm64 warm instance, never an x86 one, and the arm64 pool is refilled.
        [arm_warm] = [i for i in self.fleet.instances.values() if i.class_ == OTHER]
        self.queue(7, kind=OTHER, labels=OTHER_LABELS)
        self.assertEqual(await self.plan({OTHER: 1}), [])  # GitHub is asked about the job first
        self.assertEqual(await self.plan({OTHER: 1}), [(OTHER, f"{PROVIDER}:{arm_warm.id}")])
        self.assertEqual(self.fleet.by_job, {7: arm_warm.id})
        await self.tick()
        refill = [item for item in self.ec2.instances.values() if item["tags"][TAG_CLASS] == OTHER]
        self.assertEqual([(item["image_id"], item["type"]) for item in refill], [(arm, ArchTests.ARM_TYPES[0])] * 2)
        self.assertEqual(len(self.ec2.params("CreateFleet")), 4)  # the arm64 refill only; the x86 pool is full

    async def test_a_confirmed_job_takes_a_warm_instance_instead_of_a_launch_and_the_pool_refills(self):
        self.warm(**{KIND: {"min_idle": 1}})
        await self.tick()
        [warm_id] = self.ec2.instances
        token = self.token(warm_id)
        self.assertEqual(self.fleet.health()["classes"][KIND]["idle"], 1)
        self.assertEqual(self.fleet.headroom(KIND), 2)  # max_instances 2: the warm one waits for a job
        self.clock.advance(1000)  # idle, polling: never reaped for hello_timeout_s while it waits
        self.assertEqual(await self.call("/host/hello", warm_id, token), (202, {"retry_after_s": 3}))
        await self.tick()
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])
        self.queue(1)
        self.assertEqual(await self.plan({KIND: 1}), [])
        self.assertEqual((self.gh.reads, len(self.ec2.params("CreateFleet"))), ([1], 1))  # read back, no launch
        [(_, name)] = await self.plan({KIND: 1})
        self.assertEqual(name, f"{PROVIDER}:{warm_id}")
        self.assertEqual((self.fleet.by_job, self.fleet.counters["warm_handed"]), ({1: warm_id}, 1))
        await self.hand_over(name, "jit-1")
        self.assertEqual((await self.call("/host/hello", warm_id, token))[0], 200)
        await self.plan({KIND: 1})  # job 1 is served: nothing launched for it
        await self.tick()  # the pool's replacement
        self.assertEqual(len(self.ec2.params("CreateFleet")), 2)
        [refill] = [i for i in self.ec2.instances if i != warm_id]
        self.assertTrue(self.fleet.instances[refill].warm)
        self.assertEqual(self.fleet.headroom(KIND), 1)

    async def test_a_job_github_cannot_confirm_does_not_make_a_class_with_a_warm_instance_full(self):
        for pool in (None, {"on_demand_reserve_vcpus": 0, "endpoint_url": self.ec2.url}):
            with self.subTest(pool=pool is not None):
                self.ec2.instances.clear()
                self.jobs.clear()
                self.gh.job_errors.clear()
                raw = settings(self.ec2.url, vcpu_pool=pool)
                raw["classes"][KIND]["min_idle"] = 1
                if pool is not None:  # room for two m7i.large, and no max_instances
                    self.ec2.quotas = {"spot": 4, "on-demand": 0}
                    del raw["classes"][KIND]["max_instances"]
                self.fleet = self.make(ctx=self.context(settings=raw))
                await self.tick()
                await self.tick()  # with the pool on, once usage has been read
                self.queue(1)
                self.fleet.confirmed.add(1)
                await self.plan({KIND: 1})
                await self.tick()  # job 1 took the warm instance; its replacement takes the last room
                self.assertEqual((len(self.fleet.active(KIND)), len(self.fleet.idle(KIND))), (2, 1))
                self.jobs[1].status = "in_progress"
                self.queue(2)
                self.gh.job_errors[2] = scheduler.GithubError(503, "unavailable", "/actions/jobs/2")
                for _ in range(8):  # every read fails, launch_backoff_s (60 s) apart
                    await self.plan({KIND: 1})
                    self.assertIsNone(self.fleet.full_age_s(KIND))
                    self.clock.advance(20)
                    await self.tick()
                self.assertGreaterEqual(self.fleet.counters["confirm_failed"], 2)
                self.queue(3, 4)  # two GitHub confirms: one takes the warm instance, the other waits for room
                self.fleet.confirmed.update((3, 4))
                await self.plan({KIND: 3})
                await self.plan({KIND: 2})
                self.assertEqual(self.fleet.full_age_s(KIND), 0.0)

    async def test_a_handed_warm_instance_has_hello_timeout_s_from_when_it_was_handed(self):
        self.warm(**{KIND: {"min_idle": 1}})
        await self.tick()
        [warm_id] = self.ec2.instances
        await self.call("/host/hello", warm_id, self.token(warm_id))
        self.clock.advance(1000)
        self.queue(1)
        await self.plan({KIND: 1})
        await self.plan({KIND: 1})
        self.assertTrue(self.fleet.instances[warm_id].handed)
        self.clock.advance(599)
        await self.tick()
        self.assertNotIn({"InstanceId.1": warm_id}, self.ec2.params("TerminateInstances"))
        self.clock.advance(1)
        await self.tick()
        self.assertIn({"InstanceId.1": warm_id}, self.ec2.params("TerminateInstances"))
        self.assertEqual(self.fleet.counters["reaped_hello_timeout"], 1)

    async def test_a_job_github_does_not_confirm_never_gets_a_warm_instance(self):
        self.warm(**{KIND: {"min_idle": 1}})
        await self.tick()
        [warm_id] = self.ec2.instances
        self.jobs[9] = job(9)  # a forged webhook: the API answers 404
        for _ in range(8):  # every recheck (1, 2, 4, 8 s), then refused
            await self.tick()
            self.assertEqual(await self.plan({KIND: 1}), [])
            self.clock.advance(8)
        self.assertEqual((self.gh.reads, self.fleet.counters["confirm_refused"]), ([9] * 5, 1))
        self.assertFalse(self.fleet.instances[warm_id].handed)
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)

    async def test_an_idle_warm_instance_is_recycled_after_max_idle_s_or_a_spot_notice_and_replaced(self):
        notices = []
        self.fleet = self.make(ctx=self.context(settings=settings(self.ec2.url, classes={
            **settings("")["classes"], KIND: {**settings("")["classes"][KIND], "min_idle": 1, "max_idle_s": 900}}),
            interrupted=notices.append))
        await self.tick()
        [first] = self.ec2.instances
        await self.call("/host/hello", first, self.token(first))
        self.clock.advance(899)
        await self.tick()
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])
        self.clock.advance(1)
        await self.tick()
        await self.tick()
        self.assertEqual(self.ec2.params("TerminateInstances"), [{"InstanceId.1": first}])
        self.assertEqual(self.fleet.counters["reaped_warm_expired"], 1)
        [second] = [i for i in self.ec2.instances if i != first]
        # A spot notice on an idle one: no job to re-run, so the scheduler is not told; it is replaced at once.
        self.assertEqual(await self.call("/host/interrupt", second, self.token(second), action="terminate"),
                         (200, {"recorded": True}))
        self.assertEqual(notices, [])
        await self.tick()
        await self.tick()
        self.assertIn({"InstanceId.1": second}, self.ec2.params("TerminateInstances"))
        self.assertEqual(self.fleet.counters["reaped_warm_interrupted"], 1)
        self.assertEqual(len(self.ec2.params("CreateFleet")), 3)
        # One that never says hello is a hung boot: hello_timeout_s after launch.
        [third] = [i for i in self.ec2.instances if i not in (first, second)]
        self.clock.advance(600)
        await self.tick()
        self.assertIn({"InstanceId.1": third}, self.ec2.params("TerminateInstances"))

    async def test_a_warm_instance_reaped_in_a_pass_is_not_handed_over_in_the_same_pass(self):
        self.warm(**{KIND: {"min_idle": 1}})
        await self.tick()
        [first] = self.ec2.instances
        await self.call("/host/hello", first, self.token(first))
        self.queue(1)
        self.fleet.confirmed.add(1)
        self.clock.advance(1800)
        self.fleet.tick(self.clock())  # reaps it (warm_expired), as the scheduler's step does before planning
        self.assertEqual(self.fleet.plan({KIND: 1}, {}, {}), [])
        await self.fleet.settle()
        self.assertEqual(self.ec2.params("TerminateInstances"), [{"InstanceId.1": first}])
        [second] = [i for i in self.ec2.instances if i != first]
        self.assertEqual(await self.plan({KIND: 1}), [(KIND, f"{PROVIDER}:{second}")])  # the refill takes the job

    async def two_warm(self, cls=None, **jobs):
        """A class with min_idle 2 (max_instances 3) and its two warm instances idle, then the queued `jobs`
        (id -> retry), confirmed by GitHub. The warm instance ids."""
        raw = settings(self.ec2.url)
        raw["classes"][KIND] = {**raw["classes"][KIND], "min_idle": 2, "max_instances": 3}
        self.fleet = self.make(cls=cls, ctx=self.context(settings=raw))
        await self.tick()
        warm = set(self.ec2.instances)
        self.assertEqual([self.fleet.instances[i].market for i in warm], ["spot", "spot"])
        for job_id, retry in jobs.items():
            self.queue(int(job_id))
            self.jobs[int(job_id)].retry = retry
            self.fleet.confirmed.add(int(job_id))
        return warm

    def launches(self):
        """(job tag, market) of every launch after the two warm ones."""
        return [(self.fleet_tags(p)[TAG_JOB], p["TargetCapacitySpecification.DefaultTargetCapacityType"])
                for p in self.ec2.params("CreateFleet")[2:]]

    async def test_a_reclaim_retry_launches_on_demand_instead_of_taking_a_warm_spot_instance(self):
        warm = await self.two_warm(**{"1": True})
        self.assertEqual(await self.plan({KIND: 1}), [])
        self.assertEqual(self.launches(), [("1", "on-demand")])  # exactly one launch, in its own market
        self.assertEqual(self.fleet.counters["warm_handed"], 0)
        self.assertEqual({i.id for i in self.fleet.idle(KIND)}, warm)
        launched = self.fleet.instances[self.fleet.by_job[1]]
        self.assertEqual((launched.id in warm, launched.market), (False, "on-demand"))
        # The next pass hands it its on-demand instance, as before the warm pool, and launches nothing more.
        self.assertEqual(await self.plan({KIND: 1}), [(KIND, f"{PROVIDER}:{launched.id}")])
        self.assertEqual(self.launches(), [("1", "on-demand")])

    async def test_a_job_that_is_not_a_retry_still_takes_a_warm_instance(self):
        warm = await self.two_warm(**{"1": False})
        [(_, name)] = await self.plan({KIND: 1})
        self.assertIn(self.fleet.by_job[1], warm)
        self.assertEqual(name, f"{PROVIDER}:{self.fleet.by_job[1]}")
        self.assertEqual(self.launches(), [])
        self.assertTrue(any(event == "ec2_warm_handed" and fields["job"] == 1 for event, fields in self.logs))

    async def test_in_a_mixed_queue_the_normal_job_takes_a_warm_instance_and_the_retry_launches_on_demand(self):
        warm = await self.two_warm(**{"1": True, "2": False})  # the retry is the oldest job
        [(_, name)] = await self.plan({KIND: 2})
        handed = self.fleet.by_job[2]
        self.assertIn(handed, warm)
        self.assertEqual(name, f"{PROVIDER}:{handed}")
        self.assertEqual(self.launches(), [("1", "on-demand")])
        self.assertEqual(self.fleet.instances[self.fleet.by_job[1]].market, "on-demand")
        self.assertEqual({i.id for i in self.fleet.idle(KIND)}, warm - {handed})  # the other one stays idle

    async def test_a_subclass_whose_market_for_picks_spot_for_a_retry_gives_it_a_warm_instance(self):
        class SpotRetries(provider.Ec2SpotFleet):
            def market_for(self, job):
                return provider.SPOT

        warm = await self.two_warm(cls=SpotRetries, **{"1": True})
        self.assertEqual(await self.plan({KIND: 1}), [(KIND, f"{PROVIDER}:{self.fleet.by_job[1]}")])
        self.assertIn(self.fleet.by_job[1], warm)
        self.assertEqual(self.launches(), [])


class OverrideTests(FleetCase):
    async def test_a_subclass_loaded_from_another_directory_changes_tags_and_market(self):
        with tempfile.TemporaryDirectory(prefix="spot-plugin-") as directory:
            name = "ec2_spot_test_team_fleet"
            Path(directory, f"{name}.py").write_text(SUBCLASS)
            self.addCleanup(sys.modules.pop, name, None)
            self.addCleanup(lambda: directory in sys.path and sys.path.remove(directory))
            [plugin] = providers.load([{"module": name, "path": directory, "provider": PROVIDER,
                                        "settings": settings(self.ec2.url)}])
            patch = mock.patch.dict(os.environ, fake_ec2.ENV)  # its create() reads the standard variables
            patch.start()
            self.addCleanup(patch.stop)
            fleet = providers.create(plugin, self.context(settings=plugin.settings))
        self.addCleanup(fleet.executor.shutdown)
        self.assertEqual(type(fleet).__name__, "TeamFleet")
        self.queue(1)
        await self.plan({KIND: 1}, fleet)
        [params] = self.ec2.params("CreateFleet")
        self.assertEqual(self.fleet_tags(params)["team"], "build-farm")
        self.assertEqual(self.fleet_tags(params)[TAG_MARKET], "on-demand")  # the provider's own tag follows the hook
        self.assertEqual(params["TargetCapacitySpecification.DefaultTargetCapacityType"], "on-demand")
        [instance] = self.ec2.instances.values()
        self.assertEqual((instance["tags"]["team"], instance["lifecycle"]), ("build-farm", "on-demand"))

    async def test_a_hook_cannot_drop_the_tags_the_reaper_and_a_restart_need(self):
        class Bare(provider.Ec2SpotFleet):
            def instance_tags(self, job, class_):
                return {}

        fleet = self.make(Bare)
        self.queue(1)
        await self.plan({KIND: 1}, fleet)
        [instance] = self.ec2.instances.values()
        self.assertEqual(set(instance["tags"]), {TAG_DEPLOYMENT, TAG_CLASS, TAG_MARKET, TAG_TOKEN})

    async def test_reap_policy_and_on_interrupt_are_the_only_way_in(self):
        seen = []

        class Keeper(provider.Ec2SpotFleet):
            def reap_policy(self, instance, now):
                return None  # keeps everything, strays included

            def on_interrupt(self, instance, job):
                seen.append((instance.id, job))

        fleet = self.make(Keeper)
        self.queue(1)
        await self.plan({KIND: 1}, fleet)
        [instance_id] = self.ec2.instances
        stray = self.ec2.add_instance({TAG_DEPLOYMENT: DEPLOYMENT})
        self.clock.advance(3000)
        await self.tick(fleet)
        await self.tick(fleet)
        self.assertEqual(self.ec2.actions("TerminateInstances"), [])
        self.assertIn(stray, fleet.strays)
        await self.call("/host/interrupt", instance_id, self.token(instance_id), fleet=fleet, action="terminate")
        self.assertEqual(seen, [(instance_id, None)])


def leak_launch(fleet, job_id, kind=KIND):
    """A pending launch that never answers (the bookkeeping of a launch whose call never returned): plan() counts it
    as on the way, so it starts nothing for the job, and no launch attempt follows."""
    fleet.pending["leaked"] = {"class_": kind, "job_id": job_id, "at": fleet.clock(), "warm": False}


class TypeOrderTests(FleetCase):
    """A class's type_order: "any" (the default) lets AWS pick among its types in one CreateFleet; "strict" asks for
    them on spot one at a time in list order, then on-demand with "prioritized"."""

    FIRST, SECOND = "m7i.large", "m6i.large"  # the KIND class's instance_types, in order

    def strict(self, **extra):
        raw = settings(self.ec2.url)
        raw["classes"][KIND] = {**raw["classes"][KIND], "type_order": "strict", **extra}
        self.fleet = self.make(ctx=self.context(settings=raw))
        return self.fleet

    def fleets(self):
        """(market, [instance types], ClientToken) of each CreateFleet, in order."""
        out = []
        for params in self.ec2.params("CreateFleet"):
            overrides = fake_ec2.indexed(params, "LaunchTemplateConfigs.1.Overrides")
            out.append((params["TargetCapacitySpecification.DefaultTargetCapacityType"],
                        list(dict.fromkeys(o["InstanceType"] for o in overrides)), params["ClientToken"]))
        return out

    def misses(self):
        return [fields for event, fields in self.logs if event == "ec2_type_capacity_miss"]

    def expected_tokens(self, suffixes):
        [token_hash] = {item["tags"][TAG_TOKEN] for item in self.ec2.instances.values()}  # the one launch's
        return [f"{token_hash[:48]}-{suffix}" for suffix in suffixes]

    async def test_strict_asks_for_the_second_type_only_when_the_first_has_no_spot_capacity(self):
        self.strict()
        self.ec2.no_spot_types = {self.FIRST}
        self.queue(1)
        await self.plan({KIND: 1})
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST]), ("spot", [self.SECOND])])
        [(instance_id, item)] = self.ec2.instances.items()
        self.assertEqual((item["type"], item["lifecycle"]), (self.SECOND, "spot"))
        self.assertEqual((self.fleet.by_job[1], self.fleet.instances[instance_id].instance_type),
                         (instance_id, self.SECOND))
        launched = [fields for event, fields in self.logs if event == "ec2_launched"]
        self.assertEqual([(f["type"], f["market"]) for f in launched], [(self.SECOND, "spot")])
        self.assertEqual(self.misses(), [{"kind": KIND, "type": self.FIRST, "job": "1"}])
        # Each request covers every subnet for its one type.
        for params in self.ec2.params("CreateFleet"):
            overrides = fake_ec2.indexed(params, "LaunchTemplateConfigs.1.Overrides")
            self.assertEqual([o["SubnetId"] for o in overrides], ["subnet-a", "subnet-b"])
            self.assertEqual(params["SpotOptions.AllocationStrategy"], "price-capacity-optimized")
            self.assertNotIn("LaunchTemplateConfigs.1.Overrides.1.Priority", params)
        # Distinct tokens of at most 64 characters, derived from the launch's token hash.
        self.assertEqual([f[2] for f in self.fleets()], self.expected_tokens(["sp0", "sp1"]))
        self.assertTrue(all(len(f[2]) <= 64 for f in self.fleets()))

    async def test_strict_never_asks_for_the_second_type_when_the_first_launches(self):
        self.strict()
        self.queue(1)
        await self.plan({KIND: 1})
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST])])
        [item] = self.ec2.instances.values()
        self.assertEqual(item["type"], self.FIRST)
        self.assertEqual(self.misses(), [])

    async def test_strict_fails_at_once_on_an_error_that_is_not_capacity(self):
        self.strict()
        self.ec2.fail_actions["CreateFleet"] = [(403, "UnauthorizedOperation")]
        self.queue(1)
        await self.plan({KIND: 1})
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST])])  # no second type, no on-demand
        self.assertEqual(self.ec2.instances, {})
        self.assertEqual((self.fleet.counters["launch_failures"], self.fleet.counters["capacity_misses"]), (1, 0))
        self.assertEqual(self.fleet.last_error["code"], "UnauthorizedOperation")
        self.assertEqual(self.misses(), [])
        # The same for an error EC2 answers inside a 200 (the fake refuses an image of another architecture).
        self.ec2.calls.clear()
        self.ec2.add_image("ami-0123", architecture="arm64")
        self.clock.advance(61)
        await self.plan({KIND: 1})
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST])])
        self.assertEqual(self.fleet.counters["launch_failures"], 2)
        # An answer that mixes a capacity error with another error is not a capacity miss either.
        self.ec2.images.clear()
        self.ec2.calls.clear()
        self.ec2.fleet_errors = [["InsufficientInstanceCapacity", "UnauthorizedOperation"]]
        self.clock.advance(61)
        await self.plan({KIND: 1})
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST])])
        self.assertEqual(self.fleet.counters["launch_failures"], 3)
        self.assertEqual(self.misses(), [])

    async def test_strict_with_no_spot_capacity_for_any_type_falls_back_to_one_prioritized_on_demand_request(self):
        self.strict()
        self.ec2.no_spot_types = {self.FIRST, self.SECOND}
        self.queue(1)
        await self.plan({KIND: 1})
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST]), ("spot", [self.SECOND]),
                                                         ("on-demand", [self.FIRST, self.SECOND])])
        on_demand = self.ec2.params("CreateFleet")[2]
        self.assertEqual(on_demand["OnDemandOptions.AllocationStrategy"], "prioritized")
        overrides = fake_ec2.indexed(on_demand, "LaunchTemplateConfigs.1.Overrides")
        self.assertEqual([(o["InstanceType"], o["SubnetId"], o["Priority"]) for o in overrides],
                         [(self.FIRST, "subnet-a", "0"), (self.FIRST, "subnet-b", "0"),
                          (self.SECOND, "subnet-a", "1"), (self.SECOND, "subnet-b", "1")])
        [item] = self.ec2.instances.values()
        self.assertEqual((item["type"], item["lifecycle"]), (self.FIRST, "on-demand"))
        self.assertEqual([m["type"] for m in self.misses()], [self.FIRST, self.SECOND])
        tokens = [f[2] for f in self.fleets()]
        self.assertEqual(tokens, self.expected_tokens(["sp0", "sp1", "od"]))
        self.assertEqual(len(set(tokens)), 3)
        self.assertTrue(all(len(token) <= 64 for token in tokens))
        # The same launch gives the same tokens.
        requests = [("spot", {}), ("spot", {}), ("on-demand", {})]
        self.assertEqual(provider.Ec2SpotFleet.client_tokens(requests, "f" * 64),
                         provider.Ec2SpotFleet.client_tokens(requests, "f" * 64))

    async def test_strict_without_on_demand_fallback_is_a_capacity_miss_after_every_type(self):
        raw = settings(self.ec2.url, on_demand_fallback=False)
        raw["classes"][KIND]["type_order"] = "strict"
        self.fleet = self.make(ctx=self.context(settings=raw))
        self.ec2.no_spot_types = {self.FIRST, self.SECOND}
        self.queue(1)
        await self.plan({KIND: 1})
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST]), ("spot", [self.SECOND])])
        self.assertEqual(self.ec2.instances, {})
        self.assertEqual(self.fleet.counters["capacity_misses"], 1)
        self.assertEqual([event for event, _ in self.logs if event.endswith("capacity_miss")],
                         ["ec2_type_capacity_miss", "ec2_type_capacity_miss", "ec2_capacity_miss"])

    async def test_a_strict_on_demand_launch_such_as_the_reclaim_retry_is_one_prioritized_request(self):
        self.strict()
        self.jobs[1] = job(1)
        self.jobs[1].retry = True  # the reclaim retry's mark: market_for answers on-demand
        self.gh.records[1] = {"status": "queued", "labels": LABELS}
        await self.plan({KIND: 1})
        [params] = self.ec2.params("CreateFleet")
        self.assertEqual(params["TargetCapacitySpecification.DefaultTargetCapacityType"], "on-demand")
        self.assertEqual(params["OnDemandOptions.AllocationStrategy"], "prioritized")
        overrides = fake_ec2.indexed(params, "LaunchTemplateConfigs.1.Overrides")
        self.assertEqual([(o["InstanceType"], o["Priority"]) for o in overrides],
                         [(self.FIRST, "0"), (self.FIRST, "0"), (self.SECOND, "1"), (self.SECOND, "1")])
        self.assertEqual(self.fleets()[0][2], self.expected_tokens(["od"])[0])
        self.assertEqual(self.misses(), [])

    async def test_a_lost_answer_retried_for_one_type_launches_no_second_instance(self):
        self.strict()
        self.ec2.drop_reply["CreateFleet"] = 1  # the answer that launched the first type is lost, then retried
        self.queue(1)
        await self.plan({KIND: 1})
        self.assertEqual([f[2] for f in self.fleets()], self.expected_tokens(["sp0", "sp0"]))
        self.assertEqual(len(self.ec2.instances), 1)
        self.assertEqual(self.fleet.counters["launched_spot"], 1)
        # A lost capacity answer for the first type is retried with its own token, then the second type is asked.
        self.ec2.calls.clear()
        self.ec2.instances.clear()
        self.ec2.no_spot_types = {self.FIRST}
        self.ec2.drop_reply["CreateFleet"] = 1
        self.queue(2)
        await self.plan({KIND: 2})
        self.assertEqual([f[2] for f in self.fleets()], self.expected_tokens(["sp0", "sp0", "sp1"]))
        self.assertEqual(len(self.ec2.instances), 1)
        self.assertEqual([m["type"] for m in self.misses()], [self.FIRST])

    async def test_a_warm_launch_of_a_strict_class_follows_the_same_order(self):
        self.strict(min_idle=1)
        self.ec2.no_spot_types = {self.FIRST}
        await self.tick()
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST]), ("spot", [self.SECOND])])
        [item] = self.ec2.instances.values()
        self.assertEqual((item["type"], item["tags"][provider.TAG_WARM]), (self.SECOND, "true"))
        self.assertEqual(self.misses(), [{"kind": KIND, "type": self.FIRST, "job": "demand", "warm": True}])

    async def test_type_order_is_checked_when_the_settings_load(self):
        base = settings(self.ec2.url)
        cases = {
            "invalid value": {KIND: {**base["classes"][KIND], "type_order": "fastest"}},
            "strict by vcpus": {OTHER: {**base["classes"][OTHER], "type_order": "strict"}},
        }
        for name, classes in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(provider.SettingsError) as caught:
                    provider.parse_settings({**base, "classes": {**base["classes"], **classes}},
                                            REGISTRY.of_provider(PROVIDER))
                self.assertEqual(caught.exception.code, "ec2_invalid_setting")
                self.assertIn("type_order", str(caught.exception))
        parsed = provider.parse_settings(base, REGISTRY.of_provider(PROVIDER))
        self.assertEqual(parsed["classes"][KIND]["type_order"], "any")

    async def test_a_subclass_can_reorder_the_groups_and_an_old_launch_request_override_still_works(self):
        class Reversed(provider.Ec2SpotFleet):
            def type_groups(self, class_, market):
                return [[kind] for kind in reversed(self.settings["classes"][class_]["instance_types"])]

        class OldHook(provider.Ec2SpotFleet):
            def launch_request(self, job, class_, market):  # the signature before instance_types
                return super().launch_request(job, class_, market)

        self.ec2.no_spot_types = {self.SECOND}
        self.queue(1)
        await self.plan({KIND: 1}, fleet=self.make(cls=Reversed))
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.SECOND]), ("spot", [self.FIRST])])
        self.ec2.calls.clear()
        self.queue(2)
        await self.plan({KIND: 1}, fleet=self.make(cls=OldHook))
        self.assertEqual([f[:2] for f in self.fleets()], [("spot", [self.FIRST, self.SECOND])])


class StallTests(FleetCase):
    """stalled(): demand, room, no backoff and no launch attempt for stall_after_s. Driven as the scheduler drives
    it: tick, plan with the scheduler's wanted counts, then the check, every `step` seconds."""

    def remake(self, **over):
        self.fleet = self.make(ctx=self.context(settings=settings(self.ec2.url, **over)))

    async def drive(self, wanted, seconds, step=60):
        """Every stalled() answer that was not None over `seconds`, one pass every `step`."""
        found = []
        end = self.clock() + seconds
        while self.clock() < end:
            await self.tick()
            if wanted:
                await self.plan(wanted)
            stall = self.fleet.stalled(self.clock())
            if stall is not None:
                found.append((self.clock() - T0, stall))
            self.clock.advance(step)
        return found

    async def test_demand_with_room_and_no_launch_attempt_for_stall_after_s_is_a_stall_with_a_snapshot(self):
        self.queue(1)
        leak_launch(self.fleet, 1)
        [(at, stall), *_] = await self.drive({KIND: 1}, 400)
        self.assertEqual(at, 300)  # stall_after_s, the default
        self.assertEqual(self.ec2.params("CreateFleet"), [])
        self.assertEqual((stall["stalled_classes"], stall["stall_after_s"]), ([KIND], 300))
        cls = stall["classes"][KIND]
        self.assertEqual((cls["demand"], cls["live"], cls["room"], cls["launching"], cls["backoff_until"],
                          cls["quiet_since"], cls["last_attempt"]), (1, 0, 2, 1, None, T0, None))
        self.assertEqual(stall["classes"][OTHER]["demand"], 0)
        self.assertEqual(stall["pending"], {"count": 1, "oldest": [
            {"class": KIND, "job_id": 1, "warm": False, "age_s": 300.0}]})
        self.assertNotIn("leaked", json.dumps(stall))  # pending launches are keyed by token hash: never logged
        for key in ("last_aws_error", "last_github_error", "executor", "tasks", "last_sweep_age_s", "counters"):
            self.assertIn(key, stall)
        json.dumps(stall)  # one JSON line

    async def test_a_launch_attempt_restarts_the_count(self):
        self.queue(1, 2)
        leak_launch(self.fleet, 1)
        self.assertEqual(await self.drive({KIND: 1}, 240), [])
        # The scheduler wants a second runner: the fleet launches for job 2, an attempt.
        self.assertEqual(await self.drive({KIND: 2}, 60), [])
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)
        self.assertEqual(self.fleet.last_attempt[KIND], {"at": T0 + 240, "outcome": "launched"})
        [(at, _), *_] = await self.drive({KIND: 1}, 600)
        self.assertEqual(self.fleet.last_attempt[KIND], {"at": T0 + 300, "outcome": "handed"})
        self.assertEqual(at, 300 + 300)  # stall_after_s after the instance was handed to the scheduler

    async def test_demand_in_backoff_never_stalls(self):
        self.remake(launch_backoff_s=100_000, on_demand_fallback=False)
        self.ec2.spot_capacity = False
        self.queue(1)
        self.assertEqual(await self.drive({KIND: 1}, 7200), [])
        self.assertEqual(self.fleet.counters["capacity_misses"], 1)  # one miss, then backing off throughout

    async def test_demand_at_max_instances_never_stalls(self):
        self.remake(hello_timeout_s=100_000)
        self.queue(1, 2, 3)
        await self.drive({KIND: 3}, 60)  # max_instances 2: two launches
        self.assertEqual(len(self.ec2.instances), 2)
        self.assertEqual(await self.drive({KIND: 1}, 7200), [])  # the third job waits for room
        self.assertEqual(len(self.ec2.params("CreateFleet")), 2)

    async def test_launches_refused_for_capacity_again_and_again_never_stall(self):
        self.remake(on_demand_fallback=False)
        self.ec2.spot_capacity = False
        self.queue(1)
        self.assertEqual(await self.drive({KIND: 1}, 7200, step=30), [])
        self.assertGreater(self.fleet.counters["capacity_misses"], 50)

    async def test_no_demand_never_stalls(self):
        self.queue(1)  # queued, but the scheduler asks for nothing (a hold of its own, say)
        leak_launch(self.fleet, 1)
        self.assertEqual(await self.drive({}, 7200), [])
        self.assertEqual(await self.drive({OTHER: 0}, 600), [])


class SchedulerTests(providers_test.PluginCase):
    """The provider inside the real scheduler and its real listener: a webhook's job gets an instance, the
    instance's hello gets the runner config the scheduler minted, and its exit terminates it."""

    async def asyncSetUp(self):
        self.ec2 = fake_ec2.FakeEc2(lambda: self.clock())
        self.addCleanup(self.ec2.close)
        spot = {**settings(self.ec2.url), "classes": {KIND: {"max_instances": 2, "instance_types": ["m7i.large"]}}}
        self.raw = {**providers_test.BASE,
                    "providers": {"plugins": [{"module": "ec2_spot", "provider": PROVIDER, "settings": spot}]},
                    "classes": [{"name": "small"}, {"name": KIND, "provider": PROVIDER, "labels": LABELS}]}
        patch = mock.patch.dict(os.environ, fake_ec2.ENV)
        patch.start()
        self.addCleanup(patch.stop)
        await super().asyncSetUp()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)

    def load(self, raw=None, **kwargs):
        return super().load(raw, importer=importlib.import_module)

    async def settle(self, passes=5):
        for _ in range(passes):
            await self.sched.idle()
            await self.fleet.settle()
            self.sched.step()
        await self.sched.idle()
        await self.fleet.settle()

    async def test_a_webhook_job_runs_on_its_own_instance_and_an_unconfirmed_one_launches_nothing(self):
        self.assertIsInstance(self.fleet, provider.Ec2SpotFleet)
        self.gh.jobs[1] = {"id": 1, "status": "queued", "labels": LABELS}
        self.sched.on_webhook("workflow_job", payload(1, "queued", labels=LABELS))
        # A delivery for a job the API answers 404 for launches nothing.
        self.sched.on_webhook("workflow_job", payload(2, "queued", labels=LABELS, run_id=8))
        await self.settle()
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)
        self.assertEqual(self.fleet.counters["confirm_rechecks"], 1)  # read again shortly: the API may lag
        [instance_id] = self.ec2.instances
        [vm] = self.sched.vms
        self.assertEqual((vm.provider, vm.id, vm.state), (f"{PROVIDER}:{instance_id}", instance_id, "assigned"))
        self.assertIs(self.sched.status()["remote"]["healthy"], True)
        data = json.loads(base64.b64decode(
            self.ec2.params("CreateLaunchTemplateVersion")[0]["LaunchTemplateData.UserData"]))
        server = self.listen(**self.sched.listener_options())
        hello = json.dumps({"instance": instance_id}).encode()
        code, answer = await asyncio.to_thread(providers_test.post, server, "/host/hello", hello,
                                               f"Bearer {data['token']}")
        self.assertEqual((code, answer["jitconfig"]), (200, "jit-" + vm.runner_name))
        self.sched.on_webhook("workflow_job", payload(1, "in_progress", labels=LABELS, runner=vm.runner_name))
        exit_body = json.dumps({"instance": instance_id, "exit": {"code": 0}}).encode()
        self.assertEqual(await asyncio.to_thread(providers_test.post, server, "/host/exit", exit_body,
                                                 f"Bearer {data['token']}"), (200, {"recorded": True}))
        self.sched.on_webhook("workflow_job", payload(1, "completed", labels=LABELS, runner=vm.runner_name))
        await self.settle()
        self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated")
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)  # single use: nothing launched after it
        # Job 2 stays unknown to the API through every recheck: refused, never launched.
        for _ in range(20):
            self.clock.advance(1)
            await self.settle(passes=1)
        self.assertEqual(self.fleet.counters["confirm_refused"], 1)
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)

    async def test_the_status_says_a_class_is_full_in_the_published_shape(self):
        for job_id in (1, 2, 3):
            self.gh.jobs[job_id] = {"id": job_id, "status": "queued", "labels": LABELS}
            self.sched.on_webhook("workflow_job", payload(job_id, "queued", labels=LABELS, run_id=job_id))
        self.assertIsNone(self.sched.status()["remote"]["classes"][KIND]["full_age_s"])
        await self.settle()
        remote = json.loads(json.dumps(self.sched.status()["remote"]))
        self.assertEqual((remote["classes"][KIND]["live"], remote["classes"][KIND]["headroom"],
                          remote["classes"][KIND]["full_age_s"]), (True, 0, 0.0))
        published = json.loads((Path(__file__).parents[2] / "schemas/status.v1.schema.json").read_text())
        self.assertEqual(json_schema.errors({"$ref": "#/$defs/remote", "$defs": published["$defs"]}, remote), [])

    async def guarded(self, *pooled):
        """The real route guard over the real scheduler's status, every route on: KIND full with jobs running and
        waiting, OTHER with room. With `pooled` classes too, all of them share a full vCPU pool, KIND's jobs run and
        one of each other class waits. `self.github.vars` are the routes."""
        classes = self.raw["providers"]["plugins"][0]["settings"]["classes"]
        kinds = (KIND, OTHER, *pooled)
        for kind in kinds[1:]:
            classes[kind] = {"max_instances": 50, "instance_types": ["m7i.large"]}
            self.raw["classes"].append({"name": kind, "provider": PROVIDER, "labels": [*LABELS[:3], kind]})
        if pooled:
            self.raw["providers"]["plugins"][0]["settings"]["vcpu_pool"] = {"endpoint_url": self.ec2.url,
                                                                            "on_demand_reserve_vcpus": 0}
            self.ec2.quotas = {"spot": 4, "on-demand": 0}  # two m7i.large
        self.raw["providers"]["plugins"][0]["settings"]["aws_retry_s"] = 0
        self.sched = self.make()
        self.sched.fork_check_at = float("inf")  # the setting read as off stays so
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        routes = {f"RUNNER_{kind[-1].upper()}": kind for kind in kinds}
        cfg = route_guard.Config(repo="o/r", app={}, root=self.tmp, status_url="", enabled=True, controller=True,
                                 classes=kinds, known_classes=kinds, routes=routes,
                                 labels={kind: [kind] for kind in kinds},
                                 reconcile_stale_s=1e9)  # no reconcile runs here
        self.github = route_guard_test.FakeGithub()
        self.guard = route_guard.Guard(
            cfg, route_guard.Variables("o/r", route_guard_test.Token(), self.github, routes=routes), clock=self.clock,
            scheduler_probe=lambda: (self.sched.status(), None), fcd_probe=lambda: None,
            public_probe=lambda: (False, ""), root_free_probe=lambda: 695 * route_guard.GB)
        patch = mock.patch.object(route_guard, "log")
        patch.start()
        self.addCleanup(patch.stop)
        self.guard.tick()
        self.clock.advance(cfg.restore_after_s)
        self.guard.tick()
        self.assertEqual(sorted(self.github.vars), sorted(routes))
        for job_id in range(1, 9):
            kind = kinds[job_id - 2] if pooled and 2 < job_id < 5 else KIND
            self.job(job_id, "queued", [*LABELS[:3], kind])
        await self.settle()
        await self.run_guarded(120)
        self.assertEqual(sorted(self.guard.full), sorted(kinds) if pooled else [KIND])

    def job(self, job_id, action, labels=LABELS, **extra):
        self.gh.jobs[job_id] = {"id": job_id, "status": action, "labels": labels}
        queued = {"created_at": iso(self.clock() - scheduler_test.T0)} if action == "queued" else {}
        self.sched.on_webhook("workflow_job",
                              payload(job_id, action, labels=labels, run_id=job_id, **{**queued, **extra}))

    async def run_guarded(self, seconds):
        """The scheduler and the guard, every 5 s; a job starts on its machine as soon as it has one."""
        for _ in range(seconds // 5):
            self.clock.advance(5)
            await self.settle(passes=2)
            for vm in list(self.sched.vms):
                waiting = [job_id for job_id, record in self.gh.jobs.items()
                           if record["status"] == "queued" and vm.kind in record["labels"]]
                if vm.job_id is None and vm.runner_name and waiting:
                    self.job(waiting[0], "in_progress", self.gh.jobs[waiting[0]]["labels"], runner=vm.runner_name)
            self.guard.tick()

    def finish(self, kind=KIND):
        vm = next(vm for vm in self.sched.vms if vm.kind == kind)
        self.job(vm.job_id, "completed", self.gh.jobs[vm.job_id]["labels"], runner=vm.runner_name)

    def refusing(self, kind):
        """AWS refuses every launch of `kind`, and no other."""
        create_fleet = self.fleet.ec2.create_fleet

        def refuse(request):
            if {"Key": TAG_CLASS, "Value": kind} in request["TagSpecification"][0]["Tag"]:
                raise aws.AwsError("UnauthorizedOperation", "", 403)
            return create_fleet(request)

        return mock.patch.object(self.fleet.ec2, "create_fleet", refuse)

    async def finish_and_fail(self):
        """The oldest job ends, and the launch its room allows fails (once usage is read again, with the pool on)."""
        before = self.fleet.counters["launch_failures"]
        self.finish(self.sched.vms[0].kind)
        for _ in range(12):
            await self.run_guarded(5)
            if self.fleet.counters["launch_failures"] > before:
                return
        self.fail("no launch failed")

    async def test_one_failed_launch_of_a_full_class_leaves_the_routes_on(self):
        await self.guarded()
        cases = {"a throttle": [(503, "RequestLimitExceeded")] * 5, "a 500": [(500, "InternalError")] * 5,
                 "a 403": [(403, "UnauthorizedOperation")]}
        for failures, (name, fail) in enumerate(cases.items(), 1):
            with self.subTest(name):
                self.ec2.fail_actions["CreateLaunchTemplateVersion"] = list(fail)
                self.finish()
                await self.run_guarded(15)
                self.assertEqual(self.fleet.counters["launch_failures"], failures)
                self.assertIs(self.fleet.live(KIND), False)
                await self.run_guarded(120)
                self.assertEqual(sorted(self.github.vars), ["RUNNER_X", "RUNNER_Y"])
                self.assertEqual(self.fleet.launch_failures(KIND)["count"], 0)  # launched again

    async def test_one_failed_launch_while_the_shared_pool_is_full_leaves_every_route_on(self):
        await self.guarded("spot-z")
        self.ec2.fail_actions["CreateLaunchTemplateVersion"] = [(403, "UnauthorizedOperation")]
        self.finish()
        await self.run_guarded(15)
        self.assertEqual((self.fleet.launch_failures(OTHER)["count"], self.fleet.live(OTHER)), (1, False))
        for _ in range(4):  # the others take the room; then the failed class launches again
            await self.run_guarded(60)
            self.assertEqual(sorted(self.github.vars), ["RUNNER_X", "RUNNER_Y", "RUNNER_Z"])
            self.finish(self.sched.vms[0].kind)
        self.assertEqual(self.fleet.launch_failures(OTHER)["count"], 0)

    async def test_three_failed_launches_in_a_row_of_one_class_unset_every_route_while_the_shared_pool_is_full(self):
        await self.guarded("spot-z")
        self.fleet.settings["launch_backoff_s"] = 10  # three failures well within failure_hold_s
        with self.refusing(OTHER):
            for count in (1, 2, 3):
                self.assertEqual(sorted(self.github.vars), ["RUNNER_X", "RUNNER_Y", "RUNNER_Z"])
                await self.finish_and_fail()
                failures = self.fleet.launch_failures(OTHER)
                self.assertEqual(failures["count"], count)
                self.assertIs(self.fleet.health()["healthy"], True)
                self.assertLess(self.clock() - failures["since"], self.guard.cfg.failure_hold_s)
                if count < 3:
                    await self.run_guarded(10)  # the others launch
        self.assertEqual(self.github.vars, {})

    async def two_failures(self, gap_s):
        """OTHER fails a launch, has no job for a while, and fails its next launch `gap_s` later; none succeeds. The
        shared pool stays full throughout, and the other classes keep launching."""
        await self.guarded("spot-z")
        with self.refusing(OTHER):
            await self.finish_and_fail()
            self.job(3, "completed", OTHER_LABELS)  # cancelled
            for _ in range(4):  # the other classes' backlog of five takes the room
                await self.run_guarded(gap_s // 5)
                self.finish(self.sched.vms[0].kind)
            await self.run_guarded(gap_s // 5 - 100)
            self.job(20, "queued", OTHER_LABELS)
            await self.run_guarded(100)
            self.assertEqual(self.fleet.launch_failures(OTHER)["count"], 1)
            await self.finish_and_fail()
            await self.run_guarded(45)
        self.assertEqual((self.fleet.counters["launch_failures"], self.fleet.live(OTHER)), (2, False))

    async def test_two_failed_launches_far_apart_leave_every_route_on(self):
        await self.two_failures(700)
        self.assertEqual(self.fleet.launch_failures(OTHER)["count"], 1)
        self.assertEqual(sorted(self.github.vars), ["RUNNER_X", "RUNNER_Y", "RUNNER_Z"])

    async def test_two_failed_launches_less_than_a_run_gap_apart_unset_every_route(self):
        await self.two_failures(550)
        self.assertEqual(self.fleet.launch_failures(OTHER)["count"], 2)
        self.assertEqual(self.github.vars, {})

    async def test_a_class_whose_launches_keep_failing_unsets_the_routes_while_another_one_launches(self):
        await self.guarded()
        with self.refusing(KIND):
            self.finish()
            for job_id in range(100, 112):  # OTHER launches every 15 s
                self.job(job_id, "queued", OTHER_LABELS)
                await self.run_guarded(15)
                self.assertIs(self.fleet.health()["healthy"], True)
                if job_id == 102:
                    self.assertEqual(sorted(self.github.vars), ["RUNNER_X", "RUNNER_Y"])  # brief so far
        self.assertEqual(self.fleet.counters["launched_spot"], 14)
        self.assertEqual(self.github.vars, {})

    async def test_the_status_publishes_the_shared_pool_in_the_published_shape(self):
        spot = self.raw["providers"]["plugins"][0]["settings"]
        spot["vcpu_pool"] = {"on_demand_reserve_vcpus": 4, "endpoint_url": self.ec2.url}
        del spot["classes"][KIND]["max_instances"]
        self.ec2.quotas = {"spot": 4, "on-demand": 4}  # m7i.large: two on spot, none on-demand under the reserve
        self.sched = self.make()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        for job_id in (1, 2, 3):
            self.gh.jobs[job_id] = {"id": job_id, "status": "queued", "labels": LABELS}
            self.sched.on_webhook("workflow_job", payload(job_id, "queued", labels=LABELS, run_id=job_id))
        published = json.loads((Path(__file__).parents[2] / "schemas/status.v1.schema.json").read_text())
        for _ in range(2):  # before any quota was read, then with the pool full
            remote = json.loads(json.dumps(self.sched.status()["remote"]))
            self.assertEqual(json_schema.errors({"$ref": "#/$defs/remote", "$defs": published["$defs"]}, remote), [])
            await self.settle()
        self.assertEqual((remote["classes"][KIND]["live"], remote["classes"][KIND]["headroom"],
                          remote["classes"][KIND]["shared_limit"]), (True, 0, [KIND]))
        self.assertEqual(remote["vcpu_pool"]["markets"]["spot"], {
            "limit_vcpus": 4, "used_vcpus": 4, "launching_vcpus": 0, "reserve_vcpus": 0, "room_vcpus": 0,
            "quota_read_age_s": 0.0, "refused_age_s": None})
        self.assertEqual(remote["vcpu_pool"]["held_for"]["job_id"], 3)

    async def test_a_webhook_job_runs_on_a_warm_instance_launched_before_it(self):
        self.raw["providers"]["plugins"][0]["settings"]["classes"][KIND]["min_idle"] = 1
        self.sched = self.make()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        await self.settle()
        [warm_id] = self.ec2.instances
        self.assertEqual(self.sched.vms, [])  # waiting for a job, not a runner yet
        self.assertEqual(self.fleet.health()["classes"][KIND]["idle"], 1)
        self.assertEqual(self.sched.status()["remote"]["classes"][KIND]["headroom"], 2)
        self.gh.jobs[1] = {"id": 1, "status": "queued", "labels": LABELS}
        self.sched.on_webhook("workflow_job", payload(1, "queued", labels=LABELS))
        await self.settle()
        [vm] = self.sched.vms
        self.assertEqual((vm.provider, vm.id, vm.state), (f"{PROVIDER}:{warm_id}", warm_id, "assigned"))
        token = json.loads(base64.b64decode(
            self.ec2.params("CreateLaunchTemplateVersion")[0]["LaunchTemplateData.UserData"]))["token"]
        server = self.listen(**self.sched.listener_options())
        hello = json.dumps({"instance": warm_id}).encode()
        code, answer = await asyncio.to_thread(providers_test.post, server, "/host/hello", hello, f"Bearer {token}")
        self.assertEqual((code, answer["jitconfig"]), (200, "jit-" + vm.runner_name))
        # No launch for the job itself; one for the pool's replacement.
        self.assertEqual(len(self.ec2.params("CreateFleet")), 2)
        self.assertEqual([item["tags"].get(provider.TAG_WARM) for item in self.ec2.instances.values()],
                         ["true", "true"])

    async def test_a_fresh_controller_with_no_state_leaves_a_running_job_to_finish(self):
        self.gh.jobs[1] = {"id": 1, "status": "queued", "labels": LABELS}
        self.sched.on_webhook("workflow_job", payload(1, "queued", labels=LABELS))
        await self.settle()
        [instance_id] = self.ec2.instances
        self.ec2.instances[instance_id]["state"] = "running"
        [vm] = self.sched.vms
        token = json.loads(base64.b64decode(
            self.ec2.params("CreateLaunchTemplateVersion")[0]["LaunchTemplateData.UserData"]))["token"]
        old = self.listen(**self.sched.listener_options())
        hello = json.dumps({"instance": instance_id}).encode()
        code, _ = await asyncio.to_thread(providers_test.post, old, "/host/hello", hello, f"Bearer {token}")
        self.assertEqual(code, 200)
        self.sched.on_webhook("workflow_job", payload(1, "in_progress", labels=LABELS, runner=vm.runner_name))
        await self.settle()
        # The controller is replaced: a new scheduler process with no state.json, its listener on the new
        # controller. GitHub's events for the running job reach it.
        self.sched = self.make()
        self.fleet = self.sched.remote
        self.addCleanup(self.fleet.executor.shutdown)
        await self.sched.adopt()
        self.sched.on_webhook("workflow_job", payload(1, "in_progress", labels=LABELS, runner=vm.runner_name))
        for _ in range(8):  # four minutes of sweeps
            self.clock.advance(30)
            await self.settle(passes=1)
        self.assertEqual(self.ec2.instances[instance_id]["state"], "running")
        self.assertEqual(self.fleet.counters["adopted"], 1)
        self.assertEqual(self.sched.status()["remote"]["adopted"], 1)
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(len(self.ec2.params("CreateFleet")), 1)
        server = self.listen(**self.sched.listener_options())
        exit_body = json.dumps({"instance": instance_id, "exit": {"code": 0}}).encode()
        self.assertEqual(await asyncio.to_thread(providers_test.post, server, "/host/exit", exit_body,
                                                 f"Bearer {token}"), (200, {"recorded": True}))
        self.sched.on_webhook("workflow_job", payload(1, "completed", labels=LABELS, runner=vm.runner_name))
        self.clock.advance(300)
        await self.settle()
        self.assertEqual(self.ec2.instances[instance_id]["state"], "terminated")
        self.assertEqual(self.fleet.counters["reaped_exit_grace"], 1)

    def get(self, server, path):
        try:
            response = urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}{path}", timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, json.loads(response.read())

    def stall_lines(self, logged):
        return [fields for event, fields in (call.args[:1] + (call.kwargs,) for call in logged.call_args_list)
                if event == "scheduler_stall"]

    async def stalled_fleet(self, logged):
        """Job 1 queued and wanted, with a launch for it that never answers: the fleet acts on nothing."""
        before = len(self.stall_lines(logged))
        leak_launch(self.fleet, 1)
        # A full record: a restarted scheduler takes the webhook for a late one and reads the job back.
        self.gh.jobs[1] = {"id": 1, "status": "queued", "labels": LABELS, "run_id": 7, "run_attempt": 1}
        self.sched.on_webhook("workflow_job", payload(1, "queued", labels=LABELS))
        await self.settle()
        self.clock.advance(299)
        await self.settle(passes=1)
        self.assertEqual((len(self.stall_lines(logged)), self.sched.exit_code, self.sched.health_response()[0]),
                         (before, None, 200))

    async def test_a_stall_logs_one_scheduler_stall_line_answers_503_and_exits_non_zero(self):
        (self.tmp / "sched").mkdir(exist_ok=True)
        self.sched.stall_path = self.tmp / "sched" / scheduler.STALL_RECORD
        # A stall exit 16 minutes ago is not "soon after a stall restart": this one restarts too.
        self.sched.stall_path.write_text(json.dumps({"exited_at": self.clock() - 960}))
        server = self.listen(health=self.sched.health_response, **self.sched.listener_options())
        with mock.patch.object(scheduler, "log") as logged:
            await self.stalled_fleet(logged)
            self.assertEqual(self.get(server, "/health")[0], 200)
            self.clock.advance(2)
            exit_code = await self.sched.run(asyncio.Event())  # one pass: the stall stops the main loop
            self.assertEqual(exit_code, scheduler.STALL_EXIT_CODE)
            [line] = self.stall_lines(logged)
        self.assertEqual(self.ec2.params("CreateFleet"), [])
        self.assertEqual((line["action"], line["exit_code"], line["stalled_classes"]),
                         ("restart", scheduler.STALL_EXIT_CODE, [KIND]))
        self.assertEqual((line["classes"][KIND]["demand"], line["classes"][KIND]["room"], line["pending"]["count"]),
                         (1, 2, 1))
        self.assertIn("last_error", line["github"])
        json.dumps(line)
        code, body = self.get(server, "/health")
        self.assertEqual((code, body["stalled"], body["stall"]["classes"], body["stall"]["action"]),
                         (503, True, [KIND], "restart"))
        self.assertNotIn("pending", body)  # /health is public: the snapshot stays in the journal
        self.assertEqual(json.loads(self.sched.stall_path.read_text())["exited_at"], self.clock())
        # The process's exit status is the scheduler's.
        with mock.patch.object(scheduler, "serve_forever", return_value=exit_code), \
                mock.patch.object(scheduler, "load_config"):
            self.assertEqual(scheduler.main(["run", "--root", str(self.tmp)]), scheduler.STALL_EXIT_CODE)
        # The shutdown has a deadline: a daemon timer that exits the process with the stall's status, so a worker
        # thread stuck in a call cannot hold the exit (and the timer itself never does).
        timers = []

        class Timer:
            def __init__(self, interval, function, args):
                self.interval, self.function, self.args, self.daemon, self.started = interval, function, args, False, False
                timers.append(self)

            def start(self):
                self.started = True

        with mock.patch.object(scheduler.threading, "Timer", Timer):
            scheduler.exit_deadline(exit_code)
        [timer] = timers
        self.assertEqual((timer.interval, timer.function, timer.args, timer.daemon, timer.started),
                         (scheduler.STALL_EXIT_GRACE_S, os._exit, (scheduler.STALL_EXIT_CODE,), True, True))

    async def test_a_second_stall_soon_after_a_stall_restart_stays_up_at_503(self):
        (self.tmp / "sched").mkdir(exist_ok=True)
        record = self.tmp / "sched" / scheduler.STALL_RECORD
        self.sched.stall_path = record
        with mock.patch.object(scheduler, "log") as logged:
            await self.stalled_fleet(logged)
            self.clock.advance(2)
            await self.settle(passes=1)
            self.assertEqual(self.sched.exit_code, scheduler.STALL_EXIT_CODE)
            # systemd starts a fresh scheduler 2 s later; the fleet stalls the same way.
            self.clock.advance(2)
            self.sched = self.make()
            self.fleet = self.sched.remote
            self.addCleanup(self.fleet.executor.shutdown)
            self.sched.stall_path = record
            server = self.listen(health=self.sched.health_response, **self.sched.listener_options())
            await self.stalled_fleet(logged)
            self.clock.advance(2)
            await self.settle(passes=1)
            first, second = self.stall_lines(logged)
            self.assertEqual((first["action"], second["action"], second["exit_code"]), ("restart", "held", None))
            self.assertIsNone(self.sched.exit_code)
            self.assertEqual(self.get(server, "/health")[0], 503)
            # It stays up at 503, and logs nothing more, however long the stall lasts.
            for _ in range(30):
                self.clock.advance(60)
                await self.settle(passes=1)
            self.assertEqual((len(self.stall_lines(logged)), self.sched.exit_code), (2, None))
            code, body = self.get(server, "/health")
            self.assertEqual((code, body["stalled"], body["stall"]["action"]), (503, True, "held"))
            # The fleet acts again: /health is 200 again.
            del self.fleet.pending["leaked"]
            await self.settle()
            self.assertEqual(len(self.ec2.params("CreateFleet")), 1)
            self.assertIn("scheduler_stall_cleared", [call.args[0] for call in logged.call_args_list])
        code, body = self.get(server, "/health")
        self.assertEqual((code, "stalled" in body), (200, False))


if __name__ == "__main__":
    unittest.main()
