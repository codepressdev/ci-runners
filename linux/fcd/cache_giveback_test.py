#!/usr/bin/env python3
"""Guest file-cache give-back (FCD_CACHE_GIVEBACK) tests: the setting, what the host says to the guest agent over the real vsock
framing, what fcd reports, and that none of it exists with the setting off.

No KVM, root or sleeps: the guest is a fake agent on a temporary socket and every wait is on an event."""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


base = load("fcd_test")
fcd = base.fcd
GIB = 1024**3


class ConfigTest(unittest.TestCase):
    def test_it_is_off_by_default_and_the_flag_is_the_whole_rollback(self):
        self.assertFalse(fcd.Config().cache_giveback)
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(fcd.Config.from_env().cache_giveback)
        for value, expected in (("1", True), ("true", True), ("0", False), ("", False), ("off", False)):
            with patch.dict(os.environ, {"FCD_CACHE_GIVEBACK": value}, clear=True):
                self.assertIs(fcd.Config.from_env().cache_giveback, expected, value)

    def test_the_mode_its_settings_and_the_classes_are_configurable(self):
        cfg = fcd.Config()
        self.assertEqual(
            (cfg.cache_giveback_mode, cfg.cache_classes),
            ("cap", {"small", "medium-lite", "medium-4c", "medium", "large"}),
        )
        self.assertEqual(cfg.cache_giveback_cap_headroom_gib_by_class, {"medium": 3.0})
        self.assertEqual(cfg.cache_giveback_fields(), {"mode": "cap", "interval_s": 2.0, "headroom_bytes": 3 * GIB // 2})
        for klass, gib in (("small", 1.5), ("medium-lite", 1.5), ("medium-4c", 1.5), ("medium", 3.0), ("large", 1.5)):
            self.assertEqual(cfg.cache_giveback_fields(klass)["headroom_bytes"], int(gib * GIB))
        env = {"FCD_CACHE_GIVEBACK": "1", "FCD_CACHE_GIVEBACK_MODE": "drop", "FCD_CACHE_GIVEBACK_DROP_INTERVAL_S": "0.5",
               "FCD_CACHE_GIVEBACK_CLASSES": "medium, large"}
        with patch.dict(os.environ, env, clear=True):
            cfg = fcd.Config.from_env()
        self.assertEqual(cfg.cache_giveback_fields(), {"mode": "drop", "interval_s": 0.5})
        self.assertEqual(cfg.cache_classes, {"medium", "large"})
        env = {"FCD_CACHE_GIVEBACK_CAP_INTERVAL_S": "5", "FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB": "0.5"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(fcd.Config.from_env().cache_giveback_fields(), {"mode": "cap", "interval_s": 5.0, "headroom_bytes": GIB // 2})

    def test_class_headroom_overrides_the_global_fallback_independently(self):
        env = {"FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB": "2",
               "FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB_BY_CLASS": '{"small": 0.125, "medium": 64}'}
        with patch.dict(os.environ, env, clear=True):
            cfg = fcd.Config.from_env()
        self.assertFalse(cfg.cache_giveback)
        self.assertEqual(cfg.cache_giveback_cap_headroom_gib_by_class, {"small": 0.125, "medium": 64})
        for klass, gib in (("medium", 64), ("large", 2), ("small", 0.125), (None, 2)):
            self.assertEqual(cfg.cache_giveback_fields(klass),
                             {"mode": "cap", "interval_s": 2.0, "headroom_bytes": int(gib * GIB)})
        cfg.cache_giveback_cap_headroom_gib_by_class["large"] = 4
        self.assertEqual(fcd.Config().cache_giveback_cap_headroom_gib_by_class, {"medium": 3.0})
        with patch.dict(os.environ, {"FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB_BY_CLASS": '{"small": 3}'}, clear=True):
            cfg = fcd.Config.from_env()
            self.assertEqual(cfg.cache_giveback_fields("medium")["headroom_bytes"], 3 * GIB // 2)
        with patch.dict(os.environ, {"FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB_BY_CLASS": '{}'}, clear=True):
            cfg = fcd.Config.from_env()
            self.assertEqual(cfg.cache_giveback_cap_headroom_gib_by_class, {})
            self.assertEqual(cfg.cache_giveback_fields("medium")["headroom_bytes"], 3 * GIB // 2)

    def test_bad_headroom_is_rejected_at_start_even_when_the_setting_is_off(self):
        global_name = "FCD_CACHE_GIVEBACK_CAP_HEADROOM_GIB"
        map_name = global_name + "_BY_CLASS"
        bad_global = ("0", "-1", "0.01", "65", "nan", "inf", "-inf", "nonnumeric", "true")
        bad_maps = ([], None, 3, True, "small", {"tiny": 3})
        bad_values = (0, -1, 0.01, 65, float("nan"), float("inf"), -float("inf"), "nonnumeric", "3", True, None, {}, [])
        bad = ([(global_name, value) for value in bad_global]
               + [(map_name, json.dumps(value)) for value in bad_maps]
               + [(map_name, json.dumps({"medium": value})) for value in bad_values]
               + [(map_name, "{not json")])
        for name, value in bad:
            for enabled in ("0", "1"):
                with self.subTest(name=name, value=value, enabled=enabled):
                    with patch.dict(os.environ, {name: value, "FCD_CACHE_GIVEBACK": enabled}, clear=True):
                        with self.assertRaisesRegex(ValueError, name):
                            fcd.Config.from_env()

    def test_other_bad_settings_are_errors_at_start_only_with_the_setting_on(self):
        bad = (("MODE", "tiny"), ("CAP_INTERVAL_S", "0.05"), ("DROP_INTERVAL_S", "3601"),
               ("CLASSES", "tiny"), ("CLASSES", " , "))
        for name, value in bad:
            env = {"FCD_CACHE_GIVEBACK_" + name: value}
            with self.subTest(name=name, value=value):
                with patch.dict(os.environ, env, clear=True):
                    fcd.Config.from_env()  # off: a stale value keeps nothing from starting
                with patch.dict(os.environ, {**env, "FCD_CACHE_GIVEBACK": "1"}, clear=True), self.assertRaises(ValueError):
                    fcd.Config.from_env()


class GuestCallTest(base.VsockCase):
    """What the host says to the guest agent about cache give-back, over the real vsock framing."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.host.cfg.cache_giveback = True
        self.results["cache_giveback"] = {"state": "on", "mode": "cap", "interval_s": 2.0}

    def cache_op(self):
        return [r for r in self.requests if r["op"] == "cache_giveback"]

    async def test_a_vm_of_a_listed_class_is_told_the_interval_before_it_is_asked_if_it_is_ready(self):
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["cache_giveback", "ready"])
        (request,) = self.cache_op()
        self.assertEqual({k: v for k, v in request.items() if k not in ("v", "id", "request_id", "op")},
                         {"mode": "cap", "interval_s": 2.0, "headroom_bytes": 3 * GIB // 2})
        self.assertEqual((self.vm.cache_state, self.vm.cache_done), ("on", True))

    async def test_each_vm_is_told_only_its_own_class_headroom_or_the_global_fallback(self):
        cases = (({"medium": 3.0}, (("medium", 3), ("large", 1.5), ("small", 1.5))),
                 ({"small": 0.5, "medium": 4}, (("medium", 4), ("large", 1.5), ("small", 0.5))))
        self.assertEqual(self.host.cfg.cache_giveback_cap_headroom_gib_by_class, cases[0][0])
        for overrides, classes in cases:
            self.host.cfg.cache_giveback_cap_headroom_gib_by_class = overrides
            for klass, gib in classes:
                vm = fcd.VM(self.host.cfg, klass, fcd.build_slots(self.host.cfg)[0], 0.0)
                vm.vsock = self.vm.vsock
                await self.host.probe(vm, 2)
                request = self.cache_op()[-1]
                self.assertEqual(request["id"], vm.id)
                self.assertEqual({k: v for k, v in request.items() if k not in ("v", "id", "request_id", "op")},
                                 {"mode": "cap", "interval_s": 2.0, "headroom_bytes": int(gib * GIB)})
                self.assertEqual((vm.cache_state, vm.cache_done), ("on", True))
        self.assertEqual(self.ops(), ["cache_giveback", "ready"] * 6)

    async def test_drop_mode_asks_for_a_drop_interval_and_no_headroom(self):
        self.host.cfg.cache_giveback_mode = "drop"
        self.host.cfg.cache_giveback_cap_headroom_gib_by_class = {"small": 3}
        await self.host.probe(self.vm, 2)
        (request,) = self.cache_op()
        self.assertEqual({k: v for k, v in request.items() if k not in ("v", "id", "request_id", "op")},
                         {"mode": "drop", "interval_s": 30.0})

    async def test_cold_boot_medium_classes_receive_cache_giveback_by_default(self):
        slots = fcd.build_slots(self.host.cfg)
        for index, klass in enumerate(("medium-lite", "medium-4c")):
            vm = fcd.VM(self.host.cfg, klass, slots[index], 0.0)
            vm.vsock = self.vm.vsock
            await self.host.probe(vm, 2)
            request = self.cache_op()[-1]
            self.assertEqual(request["id"], vm.id)
            self.assertEqual(
                {k: v for k, v in request.items() if k not in ("v", "id", "request_id", "op")},
                {"mode": "cap", "interval_s": 2.0, "headroom_bytes": 3 * GIB // 2},
            )
            self.assertEqual((vm.cache_state, vm.cache_done), ("on", True))
        self.assertEqual(self.ops(), ["cache_giveback", "ready"] * 2)

    async def test_a_class_that_is_not_listed_is_told_nothing_so_it_runs_exactly_as_before(self):
        self.host.cfg.cache_giveback_classes = "medium"
        self.host.cfg.cache_giveback_cap_headroom_gib_by_class = {"small": 3}
        await self.host.probe(self.vm, 2)  # the VM is small
        self.assertEqual(self.ops(), ["ready"])
        self.assertEqual((self.vm.cache_state, self.vm.cache_done), ("off:class_disabled", True))

    async def test_the_guest_is_told_once_however_often_readiness_is_probed(self):
        self.results["ready"] = {"ready": False, "docker_ready": False}
        for _ in range(3):
            with self.assertRaises(fcd.HostError):
                await self.host.probe(self.vm, 2)  # not ready yet: the loop asks again
        self.assertEqual(len(self.cache_op()), 1)

    async def test_a_restored_guest_is_told_after_it_has_its_own_identity_and_a_cold_boot_after_a_failed_restore_is_told_again(self):
        self.vm.use_snapshot(base.a_snapshot())
        self.vm.vsock = self.root / "v.sock"

        def agent(request):
            if request["op"] == "reidentify":
                return {
                    **{k: request[k] for k in ("v", "id", "request_id")},
                    "op": "reidentify",
                    "ok": True,
                    "result": {
                        "id": request["new_id"], "hostname": request["hostname"], "machine_id": request["machine_id"],
                        "address": request["address"], "mac": request["mac"],
                    },
                }
            return base.VsockCase.agent(self, request)

        self.respond = agent
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["reidentify", "cache_giveback", "ready"])
        self.assertEqual(self.cache_op()[0]["id"], self.vm.id)
        self.vm.use_snapshot(None)
        self.assertEqual((self.vm.cache_state, self.vm.cache_done, self.vm.cache_stats), (None, False, None))

    async def test_an_agent_from_before_the_op_leaves_the_job_as_it_was_and_the_vm_is_ready_all_the_same(self):
        self.unknown_ops = {"cache_giveback"}
        self.host.cfg.cache_giveback_cap_headroom_gib_by_class = {"small": 3}
        self.assertEqual(await self.host.probe(self.vm, 2), {"ready": True, "docker_ready": True})
        self.assertEqual(self.vm.cache_state, "off:agent_without_cache_giveback")
        self.assertEqual(self.cache_op()[0]["headroom_bytes"], 3 * GIB)
        self.assertEqual(self.ops(), ["cache_giveback", "ready"])

    async def test_an_answer_that_is_not_on_is_off_with_the_agents_reason(self):
        self.results["cache_giveback"] = {"state": "off", "reason": "not_asked"}
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.vm.cache_state, "off:not_asked")

    async def test_a_refusal_is_off_with_its_code_and_the_vm_is_ready_all_the_same(self):
        def refusing(request):
            if request["op"] != "cache_giveback":
                return base.VsockCase.agent(self, request)
            return {**{k: request[k] for k in ("v", "id", "request_id")}, "op": "cache_giveback", "ok": False, "error": "invalid_cache_giveback"}

        self.respond = refusing
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.vm.cache_state, "off:guest_refused:invalid_cache_giveback")
        self.assertEqual(self.ops(), ["cache_giveback", "ready"])

    async def test_a_guest_that_does_not_answer_yet_is_a_failed_attempt_to_retry_not_a_decision(self):
        self.respond = lambda request: None  # the connection closes without a reply
        with self.assertRaises(fcd.HostError):
            await self.host.probe(self.vm, 2)
        self.assertFalse(self.vm.cache_done)

    async def test_with_the_setting_off_the_guest_is_never_told_anything(self):
        self.host.cfg.cache_giveback = False
        self.host.cfg.cache_giveback_cap_headroom_gib_by_class = {"small": 3}
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["ready"])
        self.assertEqual((self.vm.cache_state, self.vm.cache_done), (None, False))

    async def test_scratch_is_decided_first_when_both_are_on(self):
        self.host.cfg.scratch = True
        self.results["scratch"] = {"state": "off", "reason": "x"}
        await self.host.probe(self.vm, 2)
        self.assertEqual(self.ops(), ["scratch", "cache_giveback", "ready"])


class ToldHost(base.FakeHost):
    """A FakeHost whose probe records the answer the real host would have: what the guest agent was told."""

    def __init__(self, state="on"):
        super().__init__()
        self.state = state

    async def probe(self, vm, timeout):
        result = await super().probe(vm, timeout)
        vm.cache_state, vm.cache_done = self.state, True
        return result


class ReportTest(base.DaemonCase):
    cfg_overrides = {"cache_giveback": True, "cache_giveback_mode": "drop", "cache_giveback_drop_interval_s": 12.0,
                     "cache_giveback_classes": "small,medium", "status_interval": 0.0}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fcd.host = self.host = ToldHost()  # swapped before the first create

    async def test_metrics_and_health_say_how_each_vm_ended_and_the_drops_the_guest_reported(self):
        client = await self.client()
        created = await self.create(client)
        vm = self.fcd.vms[created["vm"]]
        await client.call(op="assign", vm=vm.id, jit_config="x")
        stats = {"ticks": 3, "failed": 0, "last_ms": 41.5, "max_ms": 90.0, "total_ms": 130.0}
        self.host.statuses.put_nowait({"state": "running", "cache_giveback": {"state": "on", "mode": "drop", "interval_s": 12.0, "stats": stats}})
        await self.host.reached("status", 2)
        metrics = await client.call(op="metrics")
        self.assertEqual(metrics["vms"][0]["cache_giveback"], {"state": "on", "stats": stats})
        self.assertEqual(metrics["counters"]["cache_giveback"], {"on": 1, "off": {}})
        self.assertEqual(metrics["cache_giveback"], {"mode": "drop", "interval_s": 12.0, "classes": ["medium", "small"], "vms": 1,
                                                    "counters": {"on": 1, "off": {}}})
        self.assertEqual((await client.call(op="health"))["cache_giveback"]["vms"], 1)

    async def test_a_vm_that_did_not_give_back_is_counted_with_its_reason(self):
        self.host.state = "off:agent_without_cache_giveback"
        client = await self.client()
        await self.create(client)
        counters = (await client.call(op="metrics"))["counters"]["cache_giveback"]
        self.assertEqual(counters, {"on": 0, "off": {"agent_without_cache_giveback": 1}})

    async def test_cap_metrics_and_health_expose_the_global_fallback_and_class_overrides(self):
        self.cfg.cache_giveback_mode = "cap"
        client = await self.client()
        await self.create(client)
        expected = {"mode": "cap", "interval_s": 2.0, "headroom_bytes": 3 * GIB // 2,
                    "headroom_bytes_by_class": {"medium": 3 * GIB},
                    "classes": ["medium", "small"], "vms": 1, "counters": {"on": 1, "off": {}}}
        self.assertEqual((await client.call(op="metrics"))["cache_giveback"], expected)
        self.assertEqual((await client.call(op="health"))["cache_giveback"], expected)
        self.cfg.cache_giveback_cap_headroom_gib_by_class = {"small": 0.5, "medium": 4, "large": 8}
        expected["headroom_bytes_by_class"] = {"small": GIB // 2, "medium": 4 * GIB, "large": 8 * GIB}
        self.assertEqual((await client.call(op="metrics"))["cache_giveback"], expected)
        self.assertEqual((await client.call(op="health"))["cache_giveback"], expected)


class CacheOffTest(base.DaemonCase):
    """FCD_CACHE_GIVEBACK unset: nothing about it is asked, done or reported."""

    cfg_overrides = {"cache_giveback_cap_headroom_gib_by_class": {"small": 3}}

    async def test_a_daemon_without_it_reports_none_and_asks_nothing(self):
        client = await self.client()
        created = await self.create(client)
        self.assertTrue(created["ok"])
        metrics = await client.call(op="metrics")
        self.assertNotIn("cache_giveback", metrics)
        self.assertNotIn("cache_giveback", metrics["vms"][0])
        self.assertNotIn("cache_giveback", metrics["counters"])
        self.assertNotIn("cache_giveback", await client.call(op="health"))
        vm = self.fcd.vms[created["vm"]]
        self.assertEqual((vm.cache_state, vm.cache_done), (None, False))

    async def test_a_runner_status_with_stats_changes_nothing_when_off(self):
        self.cfg.status_interval = 0.0
        client = await self.client()
        vm = self.fcd.vms[(await self.create(client))["vm"]]
        await client.call(op="assign", vm=vm.id, jit_config="x")
        self.host.statuses.put_nowait({"state": "running", "cache_giveback": {"stats": {"ticks": 1}}})
        await self.host.reached("status", 2)
        self.assertIsNone(vm.cache_stats)


if __name__ == "__main__":
    unittest.main()
