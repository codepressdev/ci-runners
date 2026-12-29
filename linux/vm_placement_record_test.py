#!/usr/bin/env python3
"""The NUMA placement in a job's record (scheduler.Scheduler.record): what fcd said, where the memory was, how busy the
host was, and that none of them can fail or hold up a job's end."""

import json
import unittest

import json_schema
import runtime_schemas_test
import scheduler_test
from scheduler_test import FcdError, iso

GIVEN = {"policy": "node", "node": 1, "share": 0.5}


class PlacementRecordTests(scheduler_test.SchedulerCase, runtime_schemas_test.SchemaCase):
    memory = {"0": 100, "1": 900}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.placement = dict(GIVEN)
        real = self.fcd.call

        async def call(op, timeout, **fields):
            if op == "memory_nodes":
                self.fcd.calls.append((op, fields))
                self.assertLessEqual(timeout, 1)  # the most a job's end can wait for it
                if isinstance(self.memory, Exception):
                    raise self.memory
                return {"vm": fields["vm"], "memory_by_node": self.memory}
            reply = await real(op, timeout, **fields)
            if op == "create" and self.placement:
                reply.update(placement=self.placement, boot="restore")
            return reply

        self.fcd.call = call

    async def started(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        return vm

    async def finished(self, vm, at=100):
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success", completed_at=iso(at),
                     steps=[{"started_at": iso(10)}])
        await self.settle()
        (row,) = [json.loads(line) for line in self.rows]
        self.assertValid("timelines", row)
        self.assertEqual(self.sched.vms, [])
        return row

    def busy(self, *samples):
        """Host samples: (from, to, busy threads), in the seconds `iso` counts."""
        first = self.sched.jobs[1].first_step_at - 10
        self.sched.busy_threads.extend((first + since, first + to, value) for since, to, value in samples)

    async def test_the_record_has_the_placement_the_memory_the_start_and_the_load(self):
        vm = await self.started()
        self.busy((-15, 5, 999.0), (5, 20, 30.0), (20, 65, 120.0), (65, 95, 60.0))  # the job: 10 to 100
        row = await self.finished(vm)
        self.assertEqual(row["placement"], {**GIVEN, "memory_by_node": {"0": 100, "1": 900}})
        self.assertEqual((row["boot"], row["host_busy_threads"]), ("restore", 88.2))  # (10*30 + 45*120 + 30*60) / 85
        self.assertEqual(len(self.fcd.ops("memory_nodes")), 1)

    async def test_what_cannot_be_read_is_empty_and_the_job_ends_as_ever(self):
        for failure in (FcdError("timeout", "memory_nodes"), FcdError("bad_request", "unknown op"), ValueError("not JSON")):
            with self.subTest(failure=failure):
                await self.asyncSetUp()
                self.memory = failure
                row = await self.finished(await self.started())
                self.assertEqual(row["placement"], {**GIVEN, "memory_by_node": None})
                self.assertIsNone(row["host_busy_threads"])
                self.assertEqual(len(self.fcd.ops("destroy")), 1)
                self.assertIsNone(self.sched.local.last_error)  # an observation, not fcd's health

    async def test_an_fcd_without_placement_is_asked_nothing_and_the_record_has_none(self):
        self.placement = None
        row = await self.finished(await self.started())
        self.assertEqual({"placement", "boot"} & set(row), set())
        self.assertEqual(self.fcd.ops("memory_nodes"), [])

    async def test_a_vm_fcd_destroyed_first_brings_its_memory_in_fcds_last_word(self):
        vm = await self.started()
        self.fcd.runner_exits(vm.id)
        self.fcd.recent[-1]["memory_by_node"] = {"1": 7}
        self.sched.sampled_at = 0.0
        await self.sched.sample()
        await self.settle()
        self.assertEqual((await self.finished(vm))["placement"]["memory_by_node"], {"1": 7})

    async def test_a_restarted_scheduler_still_knows_the_placement_of_the_vms_it_adopts(self):
        vm = await self.started()
        self.sched.state_path = self.tmp / "state.json"
        self.sched.save()
        path, self.sched = self.sched.state_path, self.make()
        self.sched.state_path = path
        await self.sched.adopt()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        row = await self.finished(self.only_vm())
        self.assertEqual((row["placement"]["policy"], row["placement"]["node"], row["boot"]), ("node", 1, "restore"))

    async def test_with_the_switch_at_0_the_memory_is_not_asked_for(self):
        self.placement = {"policy": "none", "node": None, "share": 0.0}
        row = await self.finished(await self.started())
        self.assertEqual(row["placement"], {**self.placement, "memory_by_node": None})
        self.assertEqual(self.fcd.ops("memory_nodes"), [])

    async def test_the_load_is_that_of_the_job_and_none_when_half_is_missing(self):
        load = self.sched.host_busy_threads
        self.assertIsNone(load(1000, 1100))
        self.sched.busy_threads.extend((1000 + 15 * i, 1015 + 15 * i, float(i)) for i in range(10))  # 1000 to 1150
        self.assertEqual(load(1000, 1150), 4.5)
        self.assertEqual(load(1040, 1055), 2.7)  # 5 s of the third and 10 s of the fourth
        self.assertEqual(load(1061, 1064), 4.0)  # a short job inside one sample
        self.assertEqual(load(1135, 1160), 9.0)  # its last seconds are not sampled yet
        self.assertIsNone(load(1149, 1160))  # nothing about it but its first second: the load before it is not its own
        self.assertIsNone(load(1150, 1160))
        self.assertIsNone(load(800, 1150))  # the scheduler started in the middle
        for start, end in ((None, 1100), (1000, None), (1100, 1100), (1100, 1000)):
            self.assertIsNone(load(start, end))

    async def test_a_host_sample_is_kept_with_the_time_it_is_about_or_not_at_all(self):
        now = self.clock()
        full, before = {"cpu_cores": 192, "cpu_idle_cores": 42.0}, {"sample_at": now - 15}
        for last, sample, kept in ((before, full, [(now - 15, now, 150.0)]), ({}, full, []),
                                   (before, {"cpu_idle_cores": 42.0}, []),
                                   (before, {"cpu_cores": 192, "cpu_idle_cores": None}, []), (before, {}, [])):
            with self.subTest(last=last, sample=sample):
                self.sched.busy_threads.clear()
                self.sched.host_sampled_at = -float("inf")
                self.sched.host_sample = dict(last)
                self.sched.resource_reader.read = lambda now: sample
                self.sched.sample_host(now)
                self.assertEqual(list(self.sched.busy_threads), kept)
        self.assertEqual(self.sched.counters["host_probe_failed"], 0)

    def test_the_schema_refuses_a_policy_it_does_not_know(self):
        row = {**runtime_schemas_test.timeline_row(), "placement": {**GIVEN, "memory_by_node": None}}
        self.assertEqual(json_schema.errors(runtime_schemas_test.schema("timelines"), row), [])
        row["placement"]["policy"] = "bind"
        self.assertRefused("timelines", row, "placement.policy")


if __name__ == "__main__":
    unittest.main()
