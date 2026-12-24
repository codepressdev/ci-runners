import asyncio
import contextlib
import gzip
import http.client
import io
import json
from pathlib import Path
import shutil
import tempfile
import types
import unittest
from unittest.mock import patch
import urllib.error

import ci_classes
import dynamic_admission
import maintenance_hold
import route_guard
import scheduler
from scheduler import FcdError, GithubError

REPO = "acme/widgets"
SMALL = ["self-hosted", "Linux", "X64", "ci-runners-small"]
MEDIUM = ["self-hosted", "Linux", "X64", "ci-runners-medium"]
FAST = ["self-hosted", "Linux", "X64", "ci-runners-fast"]
LINUX = scheduler.ci_classes.DEFAULT.names  # the classes of the default registry
# The route variables a guard in these tests owns (config.json `route_guard.route_variables`; there is no default).
GUARD_ROUTES = {"RUNNER_LINUX_X64_SMALL": "small", "RUNNER_LINUX_X64_MEDIUM": "medium",
                "RUNNER_LINUX_X64_LARGE": "large", "RUNNER_LINUX_X64_FAST": "fast"}


def route_value(kind):
    return route_guard.route_value(kind, scheduler.ci_classes.DEFAULT.label_prefix)
T0 = scheduler.parse_time("2026-10-21T06:00:00Z")


def iso(offset):
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(T0 + offset))


class Clock:
    def __init__(self):
        self.t = float(T0 + 1)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeFcd:
    """fcd's socket API over a dict; `gates` hold an op until the test lets it go."""

    def __init__(self, clock):
        self.clock = clock
        self.vms = {}
        self.calls = []
        self.jit = {}
        self.fail = {}
        self.gates = {}
        self.recent = []
        self.usage = {}
        self.made = 0
        self.events = []
        self.scratch = None  # fcd's `scratch` report, when the test runs it with RAM scratch
        self.slot_ips = []  # guest addresses the next creates report, in order (fcd's `guest_ip`); none when empty
        self.shapes = {"small": {"vcpus": 2, "memory_gib": 8}, "medium": {"vcpus": 4, "memory_gib": 16}, "large": {"vcpus": 8, "memory_gib": 32}}
        self.restore = None  # fcd's `restore` report (restore.classes.<size>.state), when the test needs one

    def ops(self, name):
        return [fields for op, fields in self.calls if op == name]

    async def call(self, op, timeout, **fields):
        self.calls.append((op, {k: v for k, v in fields.items() if k != "jit_config"}))
        if op in self.gates:
            await self.gates[op].wait()
        if self.fail.get(op):
            raise self.fail[op].pop(0)
        if op == "create":
            self.made += 1
            vm = f"{self.made:032x}"
            self.vms[vm] = {"class": fields["class"], "state": "ready", "shape": dict(self.shapes[fields["class"]])}
            self.clock.advance(5)
            return {
                "vm": vm,
                "class": fields["class"],
                "shape": dict(self.shapes[fields["class"]]),
                "runner_name": "fc-ci-" + vm,
                "phases_ms": {"clone": 1.0, "ready": 5000.0},
                **({"guest_ip": self.slot_ips.pop(0)} if self.slot_ips else {}),
            }
        if op == "assign":
            if self.vms.get(fields["vm"], {}).get("state") != "ready":
                raise FcdError("bad_state")
            self.vms[fields["vm"]]["state"] = "assigned"
            self.jit[fields["vm"]] = fields.get("jit_config")
            self.clock.advance(2)
            return {"vm": fields["vm"], "state": "assigned", "phases_ms": {"assign": 2000.0}}
        if op == "destroy":
            self.events.append(("destroy", fields["vm"]))
            self.vms.pop(fields["vm"], None)
            return {"vm": fields["vm"], "gone": True}
        if op == "list":
            return {"vms": [{"vm": vm, **v} for vm, v in self.vms.items()]}
        if op == "metrics":
            return {
                "shapes": self.shapes,
                "vms": [
                    {"vm": vm, "pid": 1000 + i, "shape": entry.get("shape"), **self.usage.get(vm, {})}
                    for i, (vm, entry) in enumerate(self.vms.items())
                ],
                "recent": self.recent,
                "slice": {"memory_current": 1},
                "slots": {"free": 100},
                "clone_ms": {},
                "counters": {},
                **({"scratch": self.scratch} if self.scratch else {}),
                **({"restore": self.restore} if self.restore is not None else {}),
            }
        raise AssertionError(op)

    def runner_exits(self, vm, reason="runner_exited"):
        self.vms.pop(vm)
        self.recent.append({"vm": vm, "reason": reason, "runner": {"state": "terminal", "exit_code": 0}})


def run(rec_id, name="runner"):
    return {"id": rec_id, "name": name}


class FakeGithub:
    def __init__(self):
        self.minted, self.deleted, self.registered = [], [], []
        self.extra_labels = {}  # runner name -> the labels minted beside its class's
        self.mint_errors = []
        self.mint_timeouts = []  # each mint call's timeout, as the scheduler asked for it
        self.active, self.jobs = [], {}
        self.run_repo = {}
        self.run_calls = []
        self.active_calls = 0
        self.listed_runners = 0
        self.delete_errors = []
        self.events = []
        self.offline_names = set()  # minted runners that never reach GitHub
        self.active_run_list = []  # run dicts as the runs listing returns them
        self.run_records = {}  # run id -> the flat job records of that run
        self.poll_errors = []
        self.poll_calls = 0
        self.job_reads = []  # run ids whose jobs were read
        self.rate_remaining = None
        self.fork_prs, self.fork_errors, self.fork_reads = False, [], 0  # the repo's fork-PR workflow setting

    def mint(self, name, kind, extra_labels=None, timeout=None):
        self.mint_timeouts.append(timeout)
        if self.mint_errors:
            raise self.mint_errors.pop(0)
        self.minted.append((name, kind))
        if extra_labels:
            self.extra_labels[name] = list(extra_labels)  # a class's tools label (ci_classes.py)
        return "jit-" + name, 100 + len(self.minted)

    def delete_runner(self, runner_id, timeout=None):
        if self.delete_errors:
            raise self.delete_errors.pop(0)
        self.events.append(("delete_runner", runner_id))
        self.deleted.append(runner_id)

    def runners(self, timeout=None):
        """The registered list plus every runner minted so far, online unless the test says not."""
        self.listed_runners += 1
        minted = [
            {"id": 100 + i, "name": name, "status": "offline" if name in self.offline_names else "online", "busy": False}
            for i, (name, _kind) in enumerate(self.minted, 1)
            if 100 + i not in self.deleted
        ]
        return [*self.registered, *minted]

    def active_runs(self):
        self.poll_calls += 1
        if self.poll_errors:
            raise self.poll_errors.pop(0)
        return [dict(run) for run in self.active_run_list]

    def run_jobs(self, run):
        self.job_reads.append(run["id"])
        return list(self.run_records.get(run["id"], []))

    def forget_memo(self, older_than):
        pass

    def fork_pr_workflows(self):
        self.fork_reads += 1
        if self.fork_errors:
            raise self.fork_errors.pop(0)
        return self.fork_prs

    def run(self, run_id):
        self.run_calls.append(run_id)
        return {"head_repository": {"full_name": self.run_repo.get(run_id, REPO)}}

    def active_jobs(self):
        self.active_calls += 1
        return list(self.active)

    def job(self, job_id):
        return self.jobs.get(job_id)


class FakeHost:
    def __init__(self):
        self.snap = {
            "mem_available_gib": 250.0,
            "mem_psi": 0.0,
            "cpu_psi": 1.0,
            "slice_current": 10 * scheduler.GIB,
            "slice_high": 240 * scheduler.GIB,
            "slice_max": 280 * scheduler.GIB,
            "slice_peak": 0,
        }
        self.groups = dict.fromkeys(scheduler.NO_GROUP_PRESSURE, 0.0)
        self.procs = {}

    def snapshot(self):
        return dict(self.snap)

    def group_pressure(self):
        return dict(self.groups)

    def usage(self, pid):
        return self.procs.get(pid, {"rss_peak": None, "disk_written": None})


async def inline(fn, *args):
    return fn(*args)


async def no_sleep(_seconds):
    await asyncio.sleep(0)


def payload(job_id, status, labels=SMALL, run_id=7, runner=None, steps=None, **extra):
    job = {
        "id": job_id,
        "run_id": run_id,
        "name": f"burst-{job_id}",
        "workflow_name": "CI burst test",
        "labels": labels,
        "status": status,
        "conclusion": None,
        "runner_name": runner,
        "runner_id": 5 if runner else None,
        "created_at": iso(0),
        "steps": steps or [],
        **extra,
    }
    return {"repository": {"full_name": REPO}, "workflow_job": job}


def config(root, **overrides):
    return scheduler.Config(
        **{
            "repo": REPO,
            "app": {"app_id": 1, "private_key_path": "/unused"},
            "secret_path": "unused",
            "root": Path(root),
            "warm": {},
            "poll_workflows": [],
            # The growth reserve has its own tests (GrowthTests); elsewhere a VM is expected to
            # stay at its boot charge, so a burst of dozens does not wait for room.
            "peak_default_gib": {"small": 1.0, "medium": 1.0, "large": 1.0, "fast": 1.0},
            **overrides,
        }
    )


class SchedulerCase(unittest.IsolatedAsyncioTestCase):
    cfg_overrides = {}

    async def asyncSetUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sched-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.clock = Clock()
        self.fcd, self.gh, self.host = FakeFcd(self.clock), FakeGithub(), FakeHost()
        self.events = self.fcd.events = self.gh.events = []  # one order for both
        self.rows = []
        self.sched = self.make()

    def make(self, **overrides):
        sched = scheduler.Scheduler(
            config(self.tmp, **{**self.cfg_overrides, **overrides}),
            self.fcd,
            self.gh,
            self.host,
            clock=self.clock,
            sleep=no_sleep,
            blocking=inline,
            sink=self.rows.append,
        )
        sched.reconcile_at = float("inf")  # tests that need a listing ask for it
        sched.resource_reader = types.SimpleNamespace(read=lambda now: {})
        # The repository's fork PR setting as already read off (FakeGithub.fork_prs): warm targets need it.
        # WarmForkTests start from the unread state.
        sched.fork_runs = False
        sched.fork_check_at = self.clock() + sched.cfg.host_fork_check_s  # just read: the next read is not due yet
        return sched

    async def settle(self, passes=4):
        for _ in range(passes):
            await self.sched.idle()
            self.sched.step()
        await self.sched.idle()

    def deliver(self, job_id, status, **kwargs):
        self.sched.on_webhook("workflow_job", payload(job_id, status, **kwargs))

    def only_vm(self):
        [vm] = self.sched.vms
        return vm


class CallerLookupTests(SchedulerCase):
    """#25504: callers.json tells the host services which repository (and ref) the job at a guest address has."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sched.callers_path = self.tmp / "callers.json"
        self.gh.run = lambda run_id: {"head_repository": {"full_name": REPO}, "event": "push", "head_branch": "main",
                                      "repository": {"full_name": REPO, "id": 4242}}

    def callers(self):
        return json.loads(self.sched.callers_path.read_text())

    async def test_a_minted_runners_address_names_its_repository_until_the_vm_is_torn_down(self):
        self.fcd.slot_ips = ["172.31.240.6"]
        seen = {}  # callers.json as fcd's assign and destroy found it
        real = self.fcd.call

        async def call(op, timeout, **fields):
            if op in ("assign", "destroy"):
                seen[op] = self.callers()["callers"]
            return await real(op, timeout, **fields)

        self.fcd.call = call
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        # Written once the runner is minted and before the runner starts: the guest asks the mirror as it starts.
        self.assertEqual(seen["assign"], {"172.31.240.6": {
            "repository": REPO, "repository_id": 4242, "runner_name": vm.runner_name, "vm": vm.id, "job_id": None,
            "head_branch": None, "event": None}})  # the run lookup that checked the job's trust gave the id
        self.deliver(1, "in_progress", runner=vm.runner_name, head_branch="main", steps=[{"started_at": iso(10)}])
        await self.settle()
        written = self.callers()
        self.assertEqual(written["version"], 1)
        self.assertEqual(written["written_at"], self.clock())
        self.assertEqual(written["callers"]["172.31.240.6"],
                         {"repository": REPO, "repository_id": 4242, "runner_name": vm.runner_name, "vm": vm.id, "job_id": 1,
                          "head_branch": "main", "event": "push"})
        self.assertEqual((vm.dump()["guest_ip"], vm.dump()["repository"]), ("172.31.240.6", REPO))  # kept across a restart

        # Torn down: the address is cleared before fcd is asked to destroy the VM (and so before it can reuse the slot).
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success", completed_at=iso(20), steps=[{"started_at": iso(10)}])
        await self.settle()
        self.assertEqual(seen["destroy"], {})
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.callers()["callers"], {})

    async def test_a_reused_address_never_keeps_the_previous_jobs_repository(self):
        # fcd hands the slot to a new VM before the scheduler has seen the old one leave: the newest VM decides.
        self.fcd.slot_ips = ["172.31.240.6", "172.31.240.6"]
        self.deliver(1, "queued")
        await self.settle()
        first = self.only_vm()
        self.assertEqual(self.callers()["callers"]["172.31.240.6"]["runner_name"], first.runner_name)
        self.sched.vms.append(scheduler.Vm(kind="small", created_t=self.clock() + 1, id="f" * 32, runner_name="fc-ci-" + "f" * 32,
                                           state="ready", guest_ip="172.31.240.6"))
        self.sched.publish_callers()
        self.assertEqual(self.callers()["callers"], {})  # the new VM there has no runner yet: nobody is named

    def test_only_local_minted_vms_that_are_not_leaving_are_named(self):
        def vm(state, address, provider="local", repository=REPO):
            return scheduler.Vm(kind="small", created_t=T0, id=address, runner_name="fc-ci-" + address, state=state,
                                provider=provider, guest_ip=address, repository=repository)

        self.sched.vms = [vm("ready", "192.0.2.1", repository=None), vm("assigning", "192.0.2.2"), vm("assigned", "192.0.2.3"),
                          vm("destroying", "192.0.2.4"), vm("assigned", "192.0.2.5", provider="remote:host-a")]
        self.assertEqual(sorted(self.sched.callers()), ["192.0.2.2", "192.0.2.3"])

    def test_it_is_rewritten_at_least_every_heartbeat_and_never_before_adoption(self):
        self.sched.adoption_pending = True
        self.sched.publish_callers()
        self.assertFalse(self.sched.callers_path.exists())  # the previous run's file stays until it goes stale
        self.sched.adoption_pending = False
        self.sched.step()
        first = self.callers()["written_at"]
        self.clock.advance(self.sched.cfg.callers_heartbeat_s - 1)
        self.sched.step()
        self.assertEqual(self.callers()["written_at"], first)
        self.clock.advance(1)
        self.sched.step()
        self.assertEqual(self.callers()["written_at"], first + self.sched.cfg.callers_heartbeat_s)


class LabelTests(unittest.TestCase):
    def test_only_an_exact_class_label_set_matches(self):
        matches = {
            "small": SMALL,
            "medium": [v.upper() for v in MEDIUM],
            "large": ["ci-runners-large", "X64", "Linux", "self-hosted"],
        }
        for kind, requested in matches.items():
            self.assertEqual(scheduler.class_of(requested), kind)
        for requested in (
            SMALL + ["gpu"],
            SMALL[:3],
            ["ci-runners-small"],
            ["self-hosted", "Linux", "X64", "ci-runners-huge"],
            ["ubuntu-24.04"],
            [],
            None,
        ):
            self.assertIsNone(scheduler.class_of(requested), requested)


class FastLaneLabelTests(unittest.TestCase):
    def test_the_fast_lane_is_its_own_label_set_and_a_small_job_can_never_match_it(self):
        self.assertEqual(scheduler.class_of(FAST), "fast")
        self.assertEqual(scheduler.class_of(SMALL), "small")
        # A runner registered with `labels("fast")` carries no small label, so a job asking for
        # ci-runners-small is not one it can take; a job asking for both matches neither class.
        self.assertEqual(scheduler.labels("fast"), FAST)
        self.assertNotIn("ci-runners-small", scheduler.labels("fast"))
        self.assertNotIn("ci-runners-fast", scheduler.labels("small"))
        self.assertIsNone(scheduler.class_of(SMALL + ["ci-runners-fast"]))
        self.assertIsNone(scheduler.class_of(FAST + ["ci-runners-small"]))

    def test_a_fast_vm_is_created_as_the_small_size_and_nothing_else_is_resized(self):
        self.assertEqual(
            {kind: scheduler.size_of(kind) for kind in LINUX},
            {"small": "small", "medium": "medium", "large": "large", "fast": "small"},
        )


class AdmissionTests(unittest.TestCase):
    def test_each_gate_names_its_reason(self):
        cfg = config("/nowhere", max_creating=2)
        good = FakeHost().snap
        gib = scheduler.GIB
        cases = [
            ({}, 0, 0, None),
            ({"mem_available_gib": 49.9}, 0, 0, "available_memory"),  # 48 reserve + 2 charge
            ({"mem_available_gib": 54.0}, 5, 0, "available_memory"),  # boots still to fault in
            ({"mem_available_gib": 60.0}, 5, 0, None),
            ({"mem_psi": 20.0}, 0, 0, "memory_pressure"),
            ({"cpu_psi": 50.0}, 0, 0, "cpu_pressure"),
            ({"slice_current": 239 * gib}, 0, 0, "slice_high"),
            ({"slice_current": 237 * gib}, 0, 0, None),
            ({"slice_high": None, "slice_current": 255 * gib}, 0, 0, "slice_high"),  # 0.9 x max
            ({"slice_high": None, "slice_max": None, "slice_current": 999 * gib}, 0, 0, None),
            ({}, 0, 2, "starting_limit"),
            ({"mem_psi": None}, 0, 0, "unknown_metrics"),
            ({"mem_available_gib": None}, 0, 0, "unknown_metrics"),
        ]
        for change, pending, creating, expected in cases:
            self.assertEqual(
                scheduler.admission(cfg, {**good, **change}, pending, creating, "small"),
                expected,
                change,
            )

    def test_the_class_charge_scales_the_memory_floor(self):
        cfg = config("/nowhere")
        snap = {**FakeHost().snap, "mem_available_gib": 55.0}
        self.assertIsNone(scheduler.admission(cfg, snap, 0, 0, "small"))
        self.assertEqual(scheduler.admission(cfg, snap, 0, 0, "large"), "available_memory")


GIB = scheduler.GIB


def peaks(**by_class):
    """expected_peaks as the scheduler holds them, with every class at 9 GiB unless named."""
    classes = {"small": 9.0, "medium": 9.0, "large": 9.0, "fast": 9.0, **by_class}
    return {"class": classes, "job": {}}


def young(kind, count, rss_gib, job=None):
    return [(kind, job, int(rss_gib * GIB))] * count


class GrowthAdmissionTests(unittest.TestCase):
    """admission() with `fleet` and `peaks`: what the VMs already admitted still owe the slice."""

    def snap(self, current_gib, high_gib=280):
        return {**FakeHost().snap, "slice_current": current_gib * GIB, "slice_high": high_gib * GIB}

    def test_thirty_medium_vms_that_have_yet_to_grow_hold_the_next_one_back(self):
        cfg = config("/nowhere")  # margin 12 GiB: the ceiling is 268
        snap = self.snap(30 * 2)
        fleet = young("medium", 30, 2)
        # 60 GiB in the slice looks like room, and is: 30 x (9 - 2) = 210 GiB are still to come.
        self.assertIsNone(scheduler.admission(cfg, snap, 0, 0, "medium"))
        self.assertEqual(
            scheduler.admission(cfg, snap, 0, 0, "medium", fleet, peaks()), "slice_growth"
        )

    def test_the_same_vms_fully_grown_leave_only_the_real_headroom(self):
        cfg = config("/nowhere")
        for current, high, expected in (
            (30 * 2, 280, "slice_growth"),  # 60 + 210 + 9 = 279 > 268
            (30 * 9, 280, "slice_growth"),  # 270 + 0 + 9 = 279 > 268: the same sum, grown
            (30 * 2, 300, None),  # 279 <= 288
            (30 * 9, 300, None),  # nothing owed: only the 18 GiB left below the ceiling count
        ):
            rss = 2 if current == 60 else 9
            self.assertEqual(
                scheduler.admission(
                    cfg, self.snap(current, high), 0, 0, "medium", young("medium", 30, rss), peaks()
                ),
                expected,
                (current, high),
            )

    def test_a_vm_past_its_expected_peak_owes_nothing_and_takes_nothing_back(self):
        self.assertEqual(scheduler.growth_owed(young("medium", 30, 12), peaks()), 0)
        mixed = young("medium", 1, 12) + young("medium", 1, 2)
        self.assertEqual(scheduler.growth_owed(mixed, peaks()), 7)

    def test_a_vm_whose_rss_is_not_known_yet_owes_its_whole_peak(self):
        self.assertEqual(scheduler.growth_owed([("small", None, None)], peaks(small=7.5)), 7.5)

    def test_a_job_with_history_owes_toward_its_own_peak_not_its_classs(self):
        expected = {"class": {"small": 8.0, "medium": 9.0, "large": 20.0, "fast": 9.0}, "job": {("CI", "ci-gate"): 0.6}}
        fleet = [("small", ("CI", "ci-gate"), int(0.5 * GIB)), ("small", ("CI", "js"), int(0.5 * GIB))]
        self.assertAlmostEqual(scheduler.growth_owed(fleet, expected), 0.1 + 7.5)

    def test_a_single_vm_is_always_admissible(self):
        cfg = config("/nowhere")
        absurd = peaks(small=1000.0, medium=1000.0, large=1000.0)
        self.assertIsNone(scheduler.admission(cfg, self.snap(0, 240), 0, 0, "large", [], absurd))
        self.assertEqual(
            scheduler.admission(cfg, self.snap(0, 240), 0, 0, "large", [("small", None, None)], absurd),
            "slice_growth",
        )

    def test_the_new_vm_owes_at_least_its_boot_charge(self):
        cfg = config("/nowhere")
        # 266 + max(1, charge 8) > 268: a peak below the charge never reserves less than it
        tiny = peaks(large=1.0)
        self.assertEqual(
            scheduler.admission(cfg, self.snap(262), 0, 0, "large", young("large", 1, 9), tiny),
            "slice_growth",
        )

    def test_the_existing_checks_still_come_first(self):
        cfg = config("/nowhere")
        snap = {**self.snap(30 * 2), "mem_psi": 30.0}
        self.assertEqual(
            scheduler.admission(cfg, snap, 0, 0, "medium", young("medium", 30, 2), peaks()),
            "memory_pressure",
        )
        self.assertEqual(
            scheduler.admission(cfg, self.snap(239, 240), 0, 0, "small", young("small", 1, 2), peaks()),
            "slice_high",
        )

    def test_no_memory_high_falls_back_to_nine_tenths_of_memory_max(self):
        cfg = config("/nowhere")
        snap = {**self.snap(60), "slice_high": None, "slice_max": 300 * GIB}  # 270 - 12 = 258
        fleet = young("medium", 30, 2)
        self.assertEqual(scheduler.admission(cfg, snap, 0, 0, "medium", fleet, peaks()), "slice_growth")
        self.assertIsNone(scheduler.admission(cfg, snap, 0, 0, "medium", fleet[:20], peaks()))


class ExpectedPeakTests(unittest.TestCase):
    def test_no_history_expects_a_conservative_default_never_zero(self):
        cfg = config("/nowhere")
        cfg.peak_default_gib = {"small": 8.0, "medium": 12.0, "large": 20.0, "fast": 2.0}
        self.assertEqual(
            scheduler.expected_peaks(cfg, {}),
            {"class": {"small": 8.0, "medium": 12.0, "large": 20.0, "fast": 2.0}, "job": {}},
        )
        # a default below the boot charge is lifted to it
        cfg.peak_default_gib = {"small": 0.0, "medium": 0.0, "large": 0.0, "fast": 0.0}
        self.assertEqual(scheduler.expected_peaks(cfg, {})["class"], cfg.charge_gib)

    def test_a_class_needs_peak_min_jobs_before_its_history_counts(self):
        cfg = config("/nowhere")
        cfg.peak_default_gib = {"small": 8.0, "medium": 12.0, "large": 20.0, "fast": 2.0}
        history = {"medium": [float(v) for v in range(1, 20)]}  # 19 jobs
        self.assertEqual(scheduler.expected_peaks(cfg, history)["class"]["medium"], 12.0)
        history = {"medium": [float(v) for v in range(1, 21)]}  # 20 jobs: p90 is the 18th
        self.assertEqual(scheduler.expected_peaks(cfg, history)["class"]["medium"], 18.0)
        cfg.peak_quantile = 50
        self.assertEqual(scheduler.expected_peaks(cfg, history)["class"]["medium"], 10.0)

    def test_a_job_with_enough_runs_expects_its_own_peak(self):
        cfg = config("/nowhere")
        by_job = {("CI", "ci-gate"): [0.5] * 20, ("CI", "js"): [11.0] * 19, ("CI", "new"): [3.0]}
        expected = scheduler.expected_peaks(cfg, {}, by_job)
        self.assertEqual(expected["job"], {("CI", "ci-gate"): 0.5})
        self.assertEqual(scheduler.peak_of(expected, "small", ("CI", "ci-gate")), 0.5)
        self.assertEqual(scheduler.peak_of(expected, "small", ("CI", "js")), expected["class"]["small"])
        self.assertEqual(scheduler.peak_of(expected, "medium", None), expected["class"]["medium"])


def guest_row(kind, name, rss_gib, in_use_gib, size_gib=16):
    """A timeline row of one finished run: its host peak RSS and, unless in_use_gib is None, its guest's least
    MemAvailable (size - in use)."""
    resources = {"peak_rss_bytes": int(rss_gib * GIB)}
    if in_use_gib is not None:
        resources["guest_available_min_bytes"] = int((size_gib - in_use_gib) * GIB)
    return {"class": kind, "workflow": "CI", "job_name": name, "shape": {"vcpus": 4, "memory_gib": size_gib},
            "resources": resources}


class GuestInUseEstimateTests(unittest.TestCase):
    """scheduler.growth_estimate: expected peaks from the guest's in-use peak, else exactly today's."""

    def histories(self, rows):
        by_class, by_job, guest_class, guest_job = {}, {}, {}, {}
        for row in rows:
            key = (row["workflow"], row["job_name"])
            by_class.setdefault(row["class"], []).append(row["resources"]["peak_rss_bytes"] / GIB)
            by_job.setdefault(key, []).append(row["resources"]["peak_rss_bytes"] / GIB)
            guest = dynamic_admission.guest_in_use_gib(row)
            if guest is not None:
                guest_class.setdefault(row["class"], []).append(guest)
                guest_job.setdefault(key, []).append(guest)
        return by_class, by_job, guest_class, guest_job

    def fixture(self):
        """medium: a job with 30 runs at 10 GiB RSS / 3 GiB in use, one with 30 at 12 RSS and too few (19) guest
        reports, one with 5 runs (class figure), plus 25 small runs from before guest reports existed."""
        rows = [guest_row("medium", "tests", 10.0, 3.0 + i % 3 * 0.5) for i in range(30)]
        rows += [guest_row("medium", "e2e", 12.0, 6.0 if i < 19 else None) for i in range(30)]
        rows += [guest_row("medium", "lint", 2.0, 1.0) for _ in range(5)]
        rows += [guest_row("small", "gate", 4.0, None, 8) for _ in range(25)]
        return rows

    def fleet(self):
        return [("medium", ("CI", "tests"), int(1 * GIB)), ("medium", ("CI", "e2e"), int(2 * GIB)),
                ("medium", ("CI", "lint"), None), ("medium", None, int(0.5 * GIB)),
                ("small", ("CI", "gate"), int(1 * GIB)), ("small", None, None)]

    def test_knob_off_with_guest_data_present_is_todays_figures(self):
        cfg = config("/nowhere")
        self.assertEqual(cfg.growth_estimate, "rss")
        by_class, by_job, guest_class, guest_job = self.histories(self.fixture())
        today = scheduler.expected_peaks(cfg, by_class, by_job)
        with_guest = scheduler.expected_peaks(cfg, by_class, by_job, None, None, guest_class, guest_job)
        self.assertEqual(with_guest, today)
        snap = {**FakeHost().snap, "slice_current": 100 * GIB, "slice_high": 240 * GIB}
        for kind in ("small", "medium", "large"):
            for current in (100, 180, 215):
                snap["slice_current"] = current * GIB
                self.assertEqual(scheduler.admission(cfg, snap, 0, 0, kind, self.fleet(), with_guest),
                                 scheduler.admission(cfg, snap, 0, 0, kind, self.fleet(), today))
        self.assertEqual(scheduler.growth_owed(self.fleet(), with_guest), scheduler.growth_owed(self.fleet(), today))

    def test_a_job_with_enough_guest_peaks_owes_their_quantile_less_its_rss(self):
        cfg = config("/nowhere", growth_estimate="guest_in_use")
        by_class, by_job, guest_class, guest_job = self.histories(self.fixture())
        peaks = scheduler.expected_peaks(cfg, by_class, by_job, None, None, guest_class, guest_job)
        in_use = sorted(guest_job[("CI", "tests")])
        expected = scheduler.percentile(in_use, cfg.peak_quantile)  # 4.0: p90 of 3, 3.5, 4
        self.assertEqual(expected, 4.0)
        self.assertEqual(scheduler.peak_of(peaks, "medium", ("CI", "tests")), expected)
        self.assertEqual(scheduler.growth_owed([("medium", ("CI", "tests"), int(1 * GIB))], peaks), 3.0)
        self.assertEqual(scheduler.growth_owed([("medium", ("CI", "tests"), int(6 * GIB))], peaks), 0.0)  # floored at 0

    def test_too_few_guest_peaks_or_old_rows_owe_exactly_the_rss_figure(self):
        cfg = config("/nowhere", growth_estimate="guest_in_use")
        rows = self.fixture()
        by_class, by_job, guest_class, guest_job = self.histories(rows)
        guest = scheduler.expected_peaks(cfg, by_class, by_job, None, None, guest_class, guest_job)
        today = scheduler.expected_peaks(config("/nowhere"), by_class, by_job)
        # 19 guest reports of 30 runs: the job's peak RSS, not its class's guest figure
        for entry in (("medium", ("CI", "e2e"), int(2 * GIB)), ("small", ("CI", "gate"), int(1 * GIB)),
                      ("small", None, None)):
            self.assertEqual(scheduler.growth_owed([entry], guest), scheduler.growth_owed([entry], today), entry)
        # the small class has no guest report at all (old rows): its class figure is today's too
        self.assertEqual(guest["class"]["small"], today["class"]["small"])
        # a class without peak_min_jobs history keeps its default, whatever guest reports it has
        self.assertEqual(guest["class"]["large"], today["class"]["large"])
        # a VM whose guest stopped reporting owes the rss figure even for a job with guest history
        stale = ("medium", scheduler.RssFallback(("CI", "tests")), int(1 * GIB))
        self.assertEqual(scheduler.growth_owed([stale], guest), scheduler.growth_owed([stale[:1] + (("CI", "tests"),) + stale[2:]], today))
        self.assertEqual(scheduler.growth_owed([stale], guest), 9.0)
        # the VM about to start is charged its class's peak RSS (`own`), never the guest figure
        self.assertEqual(guest["rss_class"], today["class"])

    def test_load_logs_the_cpu_reserve_and_names_unknown_dynamic_admission_keys(self):
        # Unknown keys stay merged and ignored, but serve_forever names them once at startup with the
        # effective reserve.
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"repositories": [REPO], "github_app": {"app_id": 1, "private_key_path": "/k"},
                                        "webhook": {"secret_path": "/s"}}))
            for env, reserve, cap, unknown in (
                    ({}, 0, 0, None),
                    ({"SCHED_DYNAMIC_ADMISSION": '{"cpu_reserve_cores": 24, "max_active_vcpus": 176}'}, 24, 176, None),
                    ({"SCHED_DYNAMIC_ADMISSION": '{"cpu_reserv_cores": 24}'}, 0, 0, ["cpu_reserv_cores"])):
                with self.subTest(env=env), patch.object(scheduler, "log") as logged:
                    cfg = scheduler.load_config(path, env=env, root=tmp)
                    self.assertEqual(cfg.dynamic_admission["cpu_reserve_cores"], reserve)
                    self.assertEqual(cfg.dynamic_admission["max_active_vcpus"], cap)
                    self.assertEqual(logged.call_args_list, [])  # load_config itself stays quiet
                    scheduler.log_dynamic_admission(cfg)
                    calls = [(call.args[0], call.kwargs) for call in logged.call_args_list
                             if call.args[0].startswith("dynamic_admission_")]
                    self.assertEqual(calls, ([("dynamic_admission_unknown_keys", {"keys": unknown})] if unknown else [])
                                     + [("dynamic_admission_settings",
                                         {"cpu_reserve_cores": reserve, "max_active_vcpus": cap})])
            for key in ("cpu_reserve_cores", "max_active_vcpus", "vcpu_recover_margin"):
                for bad in (-1, "176", True, None):
                    with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, key):
                        scheduler.load_config(path, env={"SCHED_DYNAMIC_ADMISSION": json.dumps({key: bad})}, root=tmp)
            # serve_forever logs it before anything else (its event loop is not run here).
            with patch.object(scheduler, "log") as logged, \
                    patch.object(scheduler.asyncio, "run", side_effect=lambda coroutine: coroutine.close()):
                scheduler.serve_forever(scheduler.load_config(path, env={}, root=tmp))
            # A config naming no router_oidc.audience is said once too: every /place is refused.
            self.assertEqual([call.args[0] for call in logged.call_args_list],
                             ["dynamic_admission_settings", "router_oidc_audience_unset"])

    def test_an_unknown_estimate_is_refused_at_load(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            section = {"repositories": [REPO], "github_app": {"app_id": 1, "private_key_path": "/k"}, "webhook": {"secret_path": "/s"}}
            path.write_text(json.dumps(section))
            self.assertEqual(scheduler.load_config(path, env={}, root=tmp).growth_estimate, "rss")
            env = {"SCHED_GROWTH_ESTIMATE": "guest_in_use"}
            self.assertEqual(scheduler.load_config(path, env=env, root=tmp).growth_estimate, "guest_in_use")
            path.write_text(json.dumps({**section, "scheduler": {"growth_estimate": "guest_in_use"}}))
            self.assertEqual(scheduler.load_config(path, env={}, root=tmp).growth_estimate, "guest_in_use")
            for bad_file, bad_env in (("guest", {}), ("rss", {"SCHED_GROWTH_ESTIMATE": "RSS"}), (None, {})):
                path.write_text(json.dumps({**section, "scheduler": {"growth_estimate": bad_file}}))
                with self.assertRaisesRegex(ValueError, "growth_estimate"):
                    scheduler.load_config(path, env=bad_env, root=tmp)


class GuestReportingTests(SchedulerCase):
    """Which VMs the guest_in_use estimate may charge from guest history, and the restart seed."""

    def running(self, sched, started_ago, guest_ago=None):
        job = scheduler.Job(1, "medium", self.clock() - 600, trusted=True, name="tests", workflow="CI",
                            status="in_progress", first_step_at=None if started_ago is None else self.clock() - started_ago)
        sched.jobs[1] = job
        vm = scheduler.Vm("medium", self.clock() - 600, id="vm1", state="assigned", job_id=1, rss=int(1 * GIB))
        vm.guest_at = None if guest_ago is None else self.clock() - guest_ago
        sched.vms.append(vm)
        return vm

    async def test_missing_or_stale_guest_reports_fall_back_to_rss(self):
        sched = self.make(growth_estimate="guest_in_use")
        sched.seed_peaks([guest_row("medium", "tests", 10.0, 3.0) for _ in range(25)])
        cases = ((None, None, 3.0 - 1.0),  # not started: no reports expected yet
                 (30, None, 3.0 - 1.0),  # started 30 s ago: the first report is not due
                 (600, 10, 3.0 - 1.0),  # reporting
                 (600, None, 10.0 - 1.0),  # never reported: an old image or a dead agent
                 (600, 300, 10.0 - 1.0))  # stopped reporting
        for started_ago, guest_ago, owed in cases:
            with self.subTest(started_ago=started_ago, guest_ago=guest_ago):
                sched.vms.clear()
                self.running(sched, started_ago, guest_ago)
                self.assertAlmostEqual(scheduler.growth_owed(sched.fleet_now(), sched.peaks), owed)
        rss = self.make()
        rss.seed_peaks([guest_row("medium", "tests", 10.0, 3.0) for _ in range(25)])
        self.running(rss, 600, 10)
        self.assertEqual(rss.fleet_now(), [("medium", ("CI", "tests"), int(1 * GIB))])
        self.assertNotIsInstance(rss.fleet_now()[0][1], scheduler.RssFallback)
        self.assertAlmostEqual(scheduler.growth_owed(rss.fleet_now(), rss.peaks), 9.0)

    async def test_a_guest_report_from_fcd_marks_the_vm_reporting(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.fcd.usage[vm.id] = {"rss_bytes": 4 * GIB, "guest": {"available_bytes": 12 * GIB}}
        await self.sched.sample()
        self.assertEqual((vm.guest_at, vm.guest_available_min), (self.clock(), 12 * GIB))
        self.assertNotIn("guest_at", vm.dump())  # not persisted: after a restart the next sample refills it

    async def test_the_seed_after_a_restart_reads_guest_peaks_and_tolerates_old_rows(self):
        rows = [guest_row("medium", "tests", 10.0, 3.0) for _ in range(25)]
        rows += [guest_row("medium", "old", 8.0, None) for _ in range(25)]
        rows += [{"class": "medium", "resources": None}, {"class": "medium", "resources": {"peak_rss_bytes": GIB}}]
        guest, today = self.make(growth_estimate="guest_in_use"), self.make()
        guest.seed_peaks(rows)
        today.seed_peaks(rows)
        self.assertEqual(guest.peaks["job"][("CI", "tests")], 3.0)
        self.assertEqual(guest.peaks["job"][("CI", "old")], today.peaks["job"][("CI", "old")])
        self.assertEqual(guest.peaks["rss"], {key: today.peaks[key] for key in ("class", "job")})
        self.assertNotIn("rss", today.peaks)


class FastLaneGrowthTests(unittest.TestCase):
    """Fast VMs are charged what their jobs peak at, not what a small class does."""

    def test_a_fast_vm_owes_its_jobs_own_peak_and_an_idle_one_its_class_figure(self):
        cfg = config("/nowhere")
        gate = ("CI", "ci-gate")
        expected = scheduler.expected_peaks(cfg, {}, {gate: [0.5] * 20})
        self.assertEqual(expected["class"]["fast"], 2.0)  # the default, never below the boot charge
        owed = scheduler.growth_owed([("fast", gate, None), ("fast", None, None)], expected)
        self.assertEqual(owed, 0.5 + 2.0)
        # ...and what has been reached is not owed twice
        self.assertEqual(scheduler.growth_owed([("fast", gate, int(0.5 * GIB))], expected), 0.0)

    def test_the_fast_class_learns_its_own_peak_from_the_jobs_it_ran(self):
        cfg = config("/nowhere")
        expected = scheduler.expected_peaks(cfg, {"fast": [0.7] * 20, "small": [7.0] * 20})
        self.assertEqual((expected["class"]["fast"], expected["class"]["small"]), (2.0, 7.0))  # 0.7 is lifted to the charge
        expected = scheduler.expected_peaks(cfg, {"fast": [3.0] * 20})
        self.assertEqual(expected["class"]["fast"], 3.0)

    def test_a_full_slice_still_refuses_a_fast_vm(self):
        cfg = config("/nowhere")
        snap = {**FakeHost().snap, "slice_current": 238 * GIB}  # 240 high: the 2 GiB charge no longer fits
        self.assertEqual(scheduler.admission(cfg, snap, 0, 0, "fast"), "slice_high")
        snap = {**FakeHost().snap, "mem_available_gib": 49.0}  # 48 reserve + the 2 GiB charge
        self.assertEqual(scheduler.admission(cfg, snap, 0, 0, "fast"), "available_memory")
        # a slice that is not full but whose guests still owe their growth refuses it too
        fleet = [("medium", None, None)] * 20
        snap = {**FakeHost().snap, "slice_current": 100 * GIB}
        expected = scheduler.expected_peaks(cfg, {})
        expected["class"]["medium"] = 7.0
        self.assertEqual(scheduler.admission(cfg, snap, 0, 0, "fast", fleet, expected), "slice_growth")
        self.assertIsNone(scheduler.admission(cfg, snap, 0, 0, "fast", fleet[:10], expected))


class PlanCreatesTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config("/nowhere")
        # 24 medium VMs at 2 GiB owe 168 GiB; with 90 in the slice that is 258 of the ceiling's 268
        self.snap = {**FakeHost().snap, "slice_current": 90 * GIB, "slice_high": 280 * GIB}
        self.fleet = young("medium", 24, 2)
        self.peaks = peaks(small=3.0)  # a small VM fits the 10 GiB left, a medium (9) does not twice

    def test_one_create_per_class_per_round_and_the_oldest_job_first(self):
        snap = {**self.snap, "slice_current": 10 * GIB}
        creates, refused = scheduler.plan_creates(
            self.cfg, snap, {"small": 3, "medium": 1}, {"medium": 100.0, "small": 200.0}, [], [], self.peaks
        )
        self.assertEqual(creates, ["medium", "small", "small", "small"])
        self.assertEqual(refused, [])

    def test_a_refused_older_job_keeps_a_younger_smaller_vm_off_its_room(self):
        snap = {**self.snap, "slice_current": 94 * GIB}  # 262: one small (3) fits, a medium (9) does not
        wanted = {"small": 2, "medium": 1}
        creates, refused = scheduler.plan_creates(
            self.cfg, snap, wanted, {"medium": 100.0, "small": 200.0}, self.fleet, [], self.peaks
        )
        self.assertEqual((creates, refused), ([], ["slice_growth", "slice_growth"]))
        # With the small job the older one it is the small VMs that get the room.
        creates, refused = scheduler.plan_creates(
            self.cfg, snap, wanted, {"medium": 200.0, "small": 100.0}, self.fleet, [], self.peaks
        )
        self.assertEqual((creates, refused), (["small", "small"], ["slice_growth"]))

    def test_a_class_only_short_of_its_warm_target_waits_behind_a_queued_job(self):
        snap = {**self.snap, "slice_current": 94 * GIB}
        creates, refused = scheduler.plan_creates(
            self.cfg, snap, {"small": 4, "medium": 1}, {"medium": 100.0}, self.fleet, [], self.peaks
        )
        self.assertEqual((creates, refused), ([], ["slice_growth", "slice_growth"]))
        # With no job refused for room, the warm VMs are created
        creates, _ = scheduler.plan_creates(
            self.cfg, snap, {"small": 2}, {}, self.fleet, [], self.peaks
        )
        self.assertEqual(creates, ["small", "small"])

    def test_a_refusal_for_another_reason_does_not_hold_other_classes(self):
        snap = {**self.snap, "mem_available_gib": 55.0, "slice_current": 10 * GIB}  # 48 + 8 for a large
        creates, refused = scheduler.plan_creates(
            self.cfg, snap, {"large": 1, "small": 1}, {"large": 100.0, "small": 200.0}, [], [], self.peaks
        )
        self.assertEqual((creates, refused), (["small"], ["available_memory"]))

    def test_the_starting_limit_counts_creates_made_in_the_same_pass(self):
        cfg = config("/nowhere", max_creating=3)
        creates, refused = scheduler.plan_creates(
            cfg, self.snap, {"small": 5}, {}, [], ["small"], self.peaks
        )
        self.assertEqual((len(creates), refused), (2, ["starting_limit"]))


class FastReservePlanTests(unittest.TestCase):
    """The fast lane's reserve: fast VMs skip the growth model, up to fast_reserve_vms of them."""

    GROWTH = ["slice_growth"]

    def setUp(self):
        self.cfg = config("/nowhere")
        # 24 medium VMs at 2 GiB owe 168 GiB, so 100 in the slice is 268 of the ceiling's 268: not even a fast VM
        # (2) fits the growth model, and a medium (9) is held. The slice itself (240 high) has room to spare.
        self.snap = {**FakeHost().snap, "slice_current": 100 * GIB, "slice_high": 280 * GIB}
        self.fleet = young("medium", 24, 2)
        self.peaks = peaks(small=3.0, fast=2.0)

    def plan(self, wanted, oldest=None, fleet=None, snap=None, cfg=None, booting=()):
        return scheduler.plan_creates(
            cfg or self.cfg, snap or self.snap, wanted, oldest or {},
            self.fleet if fleet is None else fleet, list(booting), self.peaks,
        )  # fmt: skip

    def test_the_growth_model_alone_refuses_a_fast_vm_at_the_ceiling(self):
        # the premise of the tests below: without the reserve nothing fast is created either
        cfg = config("/nowhere", fast_reserve_vms=0)
        self.assertEqual(self.plan({"fast": 1}, cfg=cfg), ([], self.GROWTH))

    def test_a_fast_job_and_a_fast_warm_refill_are_created_behind_a_held_older_job(self):
        # a medium job queued first is held by slice_growth; a fast job queued after it is not held by it
        queued = self.plan({"medium": 1, "fast": 1}, {"medium": 100.0, "fast": 200.0})
        self.assertEqual(queued, (["fast"], self.GROWTH))
        # a warm refill has no job, so no `oldest`: it is created as well, both of the pair
        warm = self.plan({"medium": 1, "fast": 2}, {"medium": 100.0})
        self.assertEqual(warm, (["fast", "fast"], self.GROWTH))
        # the oldest job being a fast one changes nothing
        first = self.plan({"medium": 1, "fast": 1}, {"fast": 100.0, "medium": 200.0})
        self.assertEqual(first, (["fast"], self.GROWTH))

    def test_a_reserve_of_zero_holds_them_as_it_always_did(self):
        cfg = config("/nowhere", fast_reserve_vms=0)
        self.assertEqual(
            self.plan({"medium": 1, "fast": 1}, {"medium": 100.0, "fast": 200.0}, cfg=cfg),
            ([], self.GROWTH * 2),
        )
        self.assertEqual(self.plan({"medium": 1, "fast": 2}, {"medium": 100.0}, cfg=cfg), ([], self.GROWTH * 2))

    def test_the_fast_vms_it_creates_stay_in_the_growth_arithmetic_of_the_other_classes(self):
        snap = {**self.snap, "slice_current": 94 * GIB}  # 262 of 268: a small VM (3) fits, but not after two fast (2 each)
        self.assertEqual(self.plan({"small": 1}, snap=snap), (["small"], []))
        # fast is planned first, charged like any VM, and the small VM that would have fitted before them waits
        self.assertEqual(self.plan({"small": 1, "fast": 2}, snap=snap), (["fast", "fast"], self.GROWTH))

    def test_past_the_cap_a_fast_vm_is_refused_for_growth_like_any_other(self):
        fast = [("fast", None, None)]
        # one short of the cap: that one is created, the next is a fast VM past the cap
        self.assertEqual(self.plan({"fast": 2}, fleet=self.fleet + fast * 3), (["fast"], self.GROWTH))
        # at the cap: refused as today
        self.assertEqual(self.plan({"fast": 1}, fleet=self.fleet + fast * 4), ([], self.GROWTH))
        # and behind a held older job, as today
        held = self.plan({"medium": 1, "fast": 1}, {"medium": 100.0, "fast": 200.0}, fleet=self.fleet + fast * 4)
        self.assertEqual(held, ([], self.GROWTH * 2))
        # past the cap with room in the growth model it is still created: the cap is not a limit on fast VMs
        room = {**self.snap, "slice_current": 10 * GIB}
        self.assertEqual(self.plan({"fast": 1}, fleet=self.fleet + fast * 4, snap=room), (["fast"], []))

    def test_the_cap_counts_the_fast_vms_created_in_the_same_pass(self):
        room = {**self.snap, "slice_current": 10 * GIB}
        cfg = config("/nowhere", fast_reserve_vms=2)
        self.assertEqual(self.plan({"fast": 3}, snap=self.snap, cfg=cfg), (["fast", "fast"], self.GROWTH))
        # the cap is the number of fast VMs in the fleet, not the number of creates
        self.assertEqual(self.plan({"fast": 3}, fleet=self.fleet + [("fast", None, None)], cfg=cfg), (["fast"], self.GROWTH))
        self.assertEqual(self.plan({"fast": 3}, fleet=[], snap=room, cfg=cfg), (["fast"] * 3, []))

    def test_the_hard_limits_still_refuse_a_fast_vm_in_the_reserve(self):
        gib = GIB
        cases = [
            ({"mem_available_gib": 49.9}, (), "available_memory"),  # the 48 GiB floor + the 2 GiB charge
            ({"mem_available_gib": 53.9}, ["medium"], "available_memory"),  # ... + the 4 GiB of a booting medium
            ({"slice_current": 239 * gib, "slice_high": 240 * gib}, (), "slice_high"),
            ({"slice_current": 100 * gib, "slice_high": 100 * gib}, (), "slice_high"),
            ({"mem_psi": 20.0}, (), "memory_pressure"),
            ({"cpu_psi": 50.0}, (), "cpu_pressure"),
            ({"mem_psi": None}, (), "unknown_metrics"),
            ({"mem_available_gib": None}, (), "unknown_metrics"),
        ]
        for change, booting, reason in cases:
            with self.subTest(change=change, booting=booting):
                snap = {**FakeHost().snap, "slice_current": 10 * gib, **change}
                self.assertEqual(self.plan({"fast": 2}, fleet=[], snap=snap, booting=booting), ([], [reason]))
        # the starting limit counts the VMs booting, and the fast ones made in the pass
        cfg = config("/nowhere", max_creating=3)
        self.assertEqual(
            self.plan({"fast": 5}, fleet=[], snap={**FakeHost().snap}, cfg=cfg, booting=["small"]),
            (["fast", "fast"], ["starting_limit"]),
        )  # fmt: skip

    def test_just_inside_the_hard_limits_a_fast_vm_is_created_at_the_growth_ceiling(self):
        snap = {**self.snap, "mem_available_gib": 50.0, "slice_current": 100 * GIB, "slice_high": 280 * GIB}
        self.assertEqual(self.plan({"fast": 1}, snap=snap), (["fast"], []))

    def test_a_hard_refusal_of_a_fast_vm_holds_nothing_back(self):
        snap = {**self.snap, "mem_available_gib": 49.9, "slice_current": 10 * GIB}  # a fast VM does not fit; no room for a small either
        self.assertEqual(self.plan({"fast": 1, "small": 1}, fleet=[], snap=snap), ([], ["available_memory"] * 2))
        snap = {**snap, "mem_available_gib": 54.0}  # 48 + 2 (fast) + 2 (small)... fast first, the small one still fits
        self.assertEqual(self.plan({"fast": 1, "small": 1}, fleet=[], snap=snap), (["fast", "small"], []))

    def test_the_other_classes_are_planned_as_they_were(self):
        # none of them wants a fast VM: the reserve has nothing to plan, and a held class holds the younger
        snap = {**self.snap, "slice_current": 94 * GIB}
        self.assertEqual(
            self.plan({"small": 2, "medium": 1}, {"medium": 100.0, "small": 200.0}, snap=snap),
            ([], self.GROWTH * 2),
        )

    def test_a_reserve_of_zero_plans_every_mix_as_before_the_reserve_existed(self):
        # (wanted, oldest, current GiB, fast VMs in the fleet) -> what plan_creates returned before the fast lane stopped waiting behind the growth hold
        cfg = config("/nowhere", fast_reserve_vms=0)
        table = [
            ({"medium": 1, "fast": 1}, {"medium": 100.0, "fast": 200.0}, 100, 0, ([], self.GROWTH * 2)),
            ({"medium": 1, "fast": 2}, {"medium": 100.0}, 100, 0, ([], self.GROWTH * 2)),
            ({"fast": 2}, {}, 10, 0, (["fast", "fast"], [])),
            ({"small": 1, "fast": 2}, {}, 10, 0, (["small", "fast", "fast"], [])),
            ({"small": 1, "fast": 2}, {}, 94, 0, (["small", "fast"], self.GROWTH)),
            ({"fast": 1, "small": 1}, {"fast": 100.0, "small": 200.0}, 94, 0, (["fast", "small"], [])),
            ({"fast": 1, "small": 1}, {"small": 100.0, "fast": 200.0}, 94, 4, ([], self.GROWTH * 2)),
            ({"medium": 1, "fast": 1}, {"fast": 100.0, "medium": 200.0}, 94, 4, ([], self.GROWTH * 2)),
        ]
        for wanted, oldest, current, fast_vms, expected in table:
            with self.subTest(wanted=wanted, oldest=oldest, current=current):
                fleet = self.fleet + [("fast", None, None)] * fast_vms
                snap = {**self.snap, "slice_current": current * GIB}
                self.assertEqual(self.plan(wanted, oldest, fleet=fleet, snap=snap, cfg=cfg), expected)


class JobLifecycleTests(SchedulerCase):
    async def test_a_queued_job_gets_a_runner_and_its_timeline_and_resources_are_recorded(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.assertEqual(self.fcd.ops("create"), [{"class": "small"}])
        self.assertEqual(self.gh.minted, [(vm.runner_name, "small")])
        self.assertEqual(self.fcd.jit[vm.id], "jit-" + vm.runner_name)
        self.assertEqual(self.fcd.ops("assign")[0]["runner_name"], vm.runner_name)

        self.deliver(
            1, "in_progress", runner=vm.runner_name,
            steps=[{"name": "Set up job", "started_at": iso(10)}],
        )  # fmt: skip
        self.assertEqual(vm.job_id, 1)
        self.fcd.usage[vm.id] = {"rss_bytes": 2 * 10**9, "cpu_usec": 12_500_000}
        self.host.procs[1000] = {"rss_peak": 3 * 10**9, "disk_written": 456_789}
        await self.sched.sample()
        self.fcd.usage[vm.id] = {"rss_bytes": 1 * 10**9, "cpu_usec": 31_000_000}
        self.host.procs[1000] = {"rss_peak": 3 * 10**9, "disk_written": 987_654}

        self.clock.t = T0 + 40
        self.deliver(
            1, "completed", runner=vm.runner_name, conclusion="success",
            completed_at=iso(40), steps=[{"name": "Set up job", "started_at": iso(10)}],
        )  # fmt: skip
        await self.settle()

        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.gh.deleted, [101])
        [row] = [json.loads(line) for line in self.rows]
        self.assertEqual(
            (row["workflow"], row["job_name"], row["class"], row["conclusion"]),
            ("CI burst test", "burst-1", "small", "success"),
        )
        self.assertEqual(row["t"]["queued"], T0)
        self.assertEqual(
            row["span_s"],
            {
                "queued_to_vm_ready": 6.0,
                "vm_ready_to_runner_online": 2.0,
                "runner_online_to_first_step": 2.0,
                "queued_to_first_step": 10.0,
                "first_step_to_done": 30.0,
            },
        )
        # Peak RSS is the highest reading, CPU and disk are the last counters.
        self.assertEqual(
            row["resources"],
            {"peak_rss_bytes": 3 * 10**9, "cpu_seconds": 31.0, "disk_written_bytes": 987_654},
        )
        self.assertEqual(row["vm"], vm.id)
        self.assertEqual(row["origin"], "created")

    async def test_a_job_records_the_guests_own_memory_peaks_when_fcd_reports_them(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        # fcd reports the guest only while it runs a job; the peaks are the highest anon and cache readings and
        # the lowest available one, and a reading that is not a number (a half-formed report) changes nothing.
        for anon, cache, available in ((2 * GIB, 1 * GIB, 6 * GIB), (3 * GIB, 2 * GIB, 4 * GIB), (1 * GIB, 3 * GIB, 5 * GIB)):
            self.fcd.usage[vm.id] = {"rss_bytes": 4 * GIB, "guest": {"anon_bytes": anon, "cache_bytes": cache, "available_bytes": available}}
            await self.sched.sample()
        self.fcd.usage[vm.id] = {"rss_bytes": 4 * GIB, "guest": {"anon_bytes": None, "cache_bytes": "n/a", "available_bytes": -1}}
        await self.sched.sample()
        self.fcd.usage[vm.id] = {"rss_bytes": 4 * GIB}  # no report this time: the peaks stay
        await self.sched.sample()
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success", completed_at=iso(20),
                     steps=[{"started_at": iso(10)}])  # fmt: skip
        await self.settle()
        (row,) = [json.loads(r) for r in self.rows]
        self.assertEqual(
            row["resources"],
            {
                "peak_rss_bytes": 4 * GIB, "cpu_seconds": 0.0, "disk_written_bytes": 0,
                "guest_anon_peak_bytes": 3 * GIB, "guest_cache_peak_bytes": 3 * GIB, "guest_available_min_bytes": 4 * GIB,
            },
        )  # fmt: skip
        [group] = self.sched.status()["resources"]
        self.assertEqual((group["guest_anon_peak_bytes"]["max"], group["guest_cache_peak_bytes"]["max"]), (3 * GIB, 3 * GIB))
        self.assertNotIn("guest_available_min_bytes", group)  # a high percentile of a minimum means nothing

    async def test_a_job_whose_guest_never_reported_has_none_of_the_guest_fields(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        self.fcd.usage[vm.id] = {"rss_bytes": 2 * GIB, "cpu_usec": 1_000_000}  # an fcd that predates the field
        await self.sched.sample()
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success", completed_at=iso(20),
                     steps=[{"started_at": iso(10)}])  # fmt: skip
        await self.settle()
        (row,) = [json.loads(r) for r in self.rows]
        self.assertEqual(set(row["resources"]), {"peak_rss_bytes", "cpu_seconds", "disk_written_bytes"})
        self.assertFalse(any(key.startswith("guest_") for key in self.sched.status()["resources"][0]))

    async def test_a_job_whose_labels_match_no_class_exactly_never_gets_a_vm(self):
        self.deliver(1, "queued", labels=SMALL + ["gpu"])
        self.deliver(2, "queued", labels=["ci-runners-small"])
        self.deliver(3, "queued", labels=["ubuntu-24.04"])
        await self.settle()
        self.assertEqual(self.fcd.calls, [])
        self.assertEqual(self.gh.minted, [])
        self.assertEqual(self.sched.jobs, {})
        self.assertEqual(self.sched.counters["ignored_label_mismatch"], 3)

    async def test_a_job_from_a_fork_run_creates_no_demand(self):
        self.gh.run_repo[7] = "stranger/widgets"
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.fcd.calls, [])
        self.assertFalse(self.sched.jobs[1].trusted)

    async def test_a_run_is_looked_up_once_for_all_its_jobs(self):
        for job_id in range(1, 6):
            self.deliver(job_id, "queued")
        await self.settle()
        self.assertEqual(self.gh.run_calls, [7])
        self.assertEqual(len(self.fcd.ops("create")), 5)

    async def test_duplicate_and_out_of_order_deliveries_never_double_provision(self):
        self.deliver(1, "queued")
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name)
        self.deliver(1, "queued")  # late: must not move the job backwards
        self.assertEqual(self.sched.jobs[1].status, "in_progress")
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 1)
        self.assertEqual(len(self.gh.minted), 1)

    async def test_jobs_of_other_classes_get_their_own_class(self):
        self.deliver(1, "queued")
        self.deliver(2, "queued", labels=MEDIUM)
        await self.settle()
        self.assertEqual(
            sorted(f["class"] for f in self.fcd.ops("create")), ["medium", "small"]
        )
        self.assertEqual(sorted(kind for _name, kind in self.gh.minted), ["medium", "small"])

    async def test_a_burst_creates_every_vm_at_once_not_one_after_another(self):
        sched = self.make(max_creating=100)
        self.fcd.gates["create"] = asyncio.Event()
        for job_id in range(1, 71):
            sched.on_webhook("workflow_job", payload(job_id, "queued"))
        await sched.idle()
        sched.step()
        await asyncio.sleep(0)  # one loop turn: every create is in flight together
        self.assertEqual(len(self.fcd.ops("create")), 70)
        self.assertEqual(self.fcd.vms, {})
        self.fcd.gates["create"].set()
        for _ in range(3):
            await sched.idle()
            sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("assign")), 70)
        self.assertEqual(len({f["vm"] for f in self.fcd.ops("assign")}), 70)

    async def test_a_flood_of_one_class_does_not_starve_another_of_creates(self):
        sched = self.make(max_creating=3)
        self.fcd.gates["create"] = asyncio.Event()
        for job_id in range(1, 9):
            sched.on_webhook("workflow_job", payload(job_id, "queued"))
        sched.on_webhook("workflow_job", payload(20, "queued", labels=MEDIUM))
        await sched.idle()
        sched.step()
        await asyncio.sleep(0)
        self.assertEqual(
            sorted(f["class"] for f in self.fcd.ops("create")), ["medium", "small", "small"]
        )
        self.fcd.gates["create"].set()
        await sched.idle()

    async def test_the_starting_limit_paces_creates(self):
        sched = self.make(max_creating=24)
        self.fcd.gates["create"] = asyncio.Event()
        for job_id in range(1, 41):
            sched.on_webhook("workflow_job", payload(job_id, "queued"))
        await sched.idle()
        sched.step()
        await asyncio.sleep(0)
        self.assertEqual(len(self.fcd.ops("create")), 24)
        self.assertEqual(sched.refusals["starting_limit"], 1)
        self.fcd.gates["create"].set()
        for _ in range(6):
            await sched.idle()
            sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("assign")), 40)


class MintRetryTests(SchedulerCase):
    """A runner mint that fails on a transient network error is tried again (at most MINT_ATTEMPTS calls,
    backing off without holding mint_gate) before the booted VM is thrown away."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sleeps = []
        self.during_sleep = None  # a test's hook, run inside each backoff

        async def sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.advance(seconds)
            if self.during_sleep is not None:
                await self.during_sleep()
            await asyncio.sleep(0)

        self.sched.sleep = sleep
        self.mint_calls = 0
        mint = self.gh.mint

        def counted(*args, **kwargs):
            self.mint_calls += 1
            return mint(*args, **kwargs)

        self.gh.mint = counted

    async def run_logged(self, passes=4):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            await self.settle(passes)
        return [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]

    @staticmethod
    def named(events, *names):
        return [event for event in events if event["event"] in names]

    async def test_a_transient_failure_then_success_assigns_the_vm_after_two_mints(self):
        self.gh.mint_errors = [GithubError(None, "URLError(TimeoutError('_ssl.c:984: The handshake operation timed out'))")]
        self.deliver(1, "queued")
        events = await self.run_logged()
        vm = self.only_vm()
        self.assertEqual(vm.state, "assigned")
        self.assertEqual(self.mint_calls, 2)
        self.assertEqual(self.fcd.ops("destroy"), [])
        self.assertEqual(self.sleeps, [scheduler.MINT_RETRY_S[0]])
        retry, recovered = self.named(events, "mint_retry", "mint_recovered")
        self.assertEqual((retry["event"], retry["vm"], retry["attempt"], retry["status"]), ("mint_retry", vm.id, 1, None))
        self.assertIn("handshake", retry["detail"])
        self.assertEqual(recovered, {"event": "mint_recovered", "vm": vm.id, "attempts": 2})
        self.assertEqual(self.named(events, "mint_failed"), [])
        counters = self.sched.status()["counters"]
        self.assertEqual((counters["mint_retry"], counters["mint_recovered"], counters.get("failed_mint", 0)), (1, 1, 0))
        self.assertFalse(self.sched.blocked("small"))

    async def test_a_409_after_an_unanswered_mint_deletes_that_runner_and_mints_again(self):
        answers = []

        def mint(name, kind, extra_labels=None, timeout=None):
            self.mint_calls += 1
            if self.mint_calls == 1:  # GitHub registered it, but the answer never arrived
                self.gh.registered.append({"id": 77, "name": name})
                answers.append(None)
                raise GithubError(None, "RemoteDisconnected('Remote end closed connection without response')")
            if any(r["name"] == name for r in self.gh.registered if r["id"] not in self.gh.deleted):
                answers.append(409)
                raise GithubError(409, "Already exists - A runner with the name already exists.")
            answers.append(201)
            self.gh.minted.append((name, kind))
            return "jit-" + name, 501

        self.gh.mint = mint
        self.gh.registered.append({"id": 66, "name": "fc-ci-someone-else"})
        self.deliver(1, "queued")
        events = await self.run_logged()
        vm = self.only_vm()
        self.assertEqual((vm.state, vm.runner_id), ("assigned", 501))
        self.assertEqual(answers, [None, 409, 201])
        self.assertEqual(self.gh.deleted, [77])  # the same-named runner, nobody else's
        self.assertEqual([e["status"] for e in self.named(events, "mint_retry")], [None, 409])
        self.assertEqual(self.named(events, "mint_recovered")[0]["attempts"], 3)
        self.assertEqual(self.sleeps, [scheduler.MINT_RETRY_S[0]])  # the clean-up is not a backoff

    async def test_a_failed_clean_up_after_a_409_retires_the_vm_with_its_registration_unknown(self):
        self.gh.mint_errors = [GithubError(None, "timed out"), GithubError(409, "Already exists")]
        listings = []

        def runners(timeout=None):
            listings.append(1)
            raise GithubError(None, "timed out")

        self.gh.runners = runners
        retired = []
        retire = self.sched.retire

        async def watch(vm, reason):
            retired.append((reason, vm.registration_unknown))
            await retire(vm, reason)

        self.sched.retire = watch
        self.deliver(1, "queued")
        events = await self.run_logged()
        self.assertEqual(self.mint_calls, 2)
        self.assertEqual(retired, [("mint_failed", True)])
        self.assertEqual(len(listings), 2)  # the clean-up's, then retire's own look for the registration
        [failed] = self.named(events, "mint_failed")
        self.assertEqual(failed["status"], 409)
        self.assertEqual(self.sched.counters["failed_mint"], 1)

    async def test_three_transient_failures_retire_the_vm_as_before_and_make_no_fourth_attempt(self):
        self.gh.mint_errors = [GithubError(502, "bad gateway"), GithubError(None, "timed out"),
                               GithubError(504, "gateway timeout"), GithubError(503, "unused")]
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]
        self.deliver(1, "queued")
        events = await self.run_logged()
        self.assertEqual(self.mint_calls, 3)
        self.assertEqual(len(self.gh.mint_errors), 1)  # no 4th attempt
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(len(self.fcd.ops("destroy")), 1)
        self.assertEqual(self.gh.deleted, [77])  # the last attempt was unanswered: retire looked the name up
        self.assertEqual(self.sched.counters["failed_mint"], 1)  # fail(kind, "mint"), once
        self.assertTrue(self.sched.blocked("small"))
        self.assertEqual(self.sched.mint_block["small"], self.sched.blocked_until["small"])
        self.assertEqual([e["attempt"] for e in self.named(events, "mint_retry")], [1, 2])
        [failed] = self.named(events, "mint_failed")
        self.assertEqual((failed["status"], failed["detail"]), (504, "gateway timeout"))
        self.assertEqual([e["reason"] for e in self.named(events, "vm_gone")], ["mint_failed"])
        self.assertEqual(self.sleeps, list(scheduler.MINT_RETRY_S))
        self.assertLess(sum(self.sleeps), scheduler.MINT_RETRY_BUDGET_S)

    async def test_a_refusal_other_than_409_is_not_tried_again(self):
        for status in (422, 404, 409, 500):  # a 409 with no unanswered attempt before it is GitHub's answer too
            with self.subTest(status=status):
                await self.asyncSetUp()
                self.gh.mint_errors = [GithubError(status, "no")]
                self.deliver(1, "queued")
                events = await self.run_logged()
                self.assertEqual(self.mint_calls, 1)
                self.assertEqual(self.sched.vms, [])
                self.assertEqual(self.sleeps, [])
                self.assertEqual(self.named(events, "mint_retry"), [])
                self.assertEqual(self.sched.counters["failed_mint"], 1)

    async def test_a_rate_limit_answer_is_not_tried_again(self):
        for status in (403, 429):
            with self.subTest(status=status):
                await self.asyncSetUp()
                self.gh.mint_errors = [GithubError(status, "rate limit", reset_at=self.clock() + 60)]
                self.deliver(1, "queued")
                await self.run_logged()
                self.assertEqual((self.mint_calls, self.sleeps), (1, []))
                self.assertEqual(self.sched.vms, [])
                self.assertTrue(self.sched.blocked("small"))

    async def test_the_gate_is_free_while_a_vm_backs_off_and_another_vm_mints_meanwhile(self):
        self.sched = sched = self.make(mint_concurrency=1)
        self.gh.mint_errors = [GithubError(None, "timed out")]
        seen = []

        async def sleep(seconds):
            seen.append(sched.mint_gate.locked())
            for _ in range(50):  # let the other VM's hand-over run while this one waits
                if len(self.gh.minted) == 1:
                    break
                await asyncio.sleep(0)
            seen.append([name for name, _ in self.gh.minted])

        sched.sleep = sleep
        for job_id in (1, 2):
            sched.on_webhook("workflow_job", payload(job_id, "queued"))
        await self.settle()
        first_retrying = seen[1]
        self.assertFalse(seen[0])  # mint_gate (one slot) is not held during the backoff
        self.assertEqual(len(first_retrying), 1)  # the second VM minted before the first's backoff ended
        self.assertEqual(sorted(vm.state for vm in sched.vms), ["assigned", "assigned"])

    async def test_when_every_attempt_times_out_the_whole_mint_stays_inside_the_budget(self):
        started = []

        def timed_out(*_args, timeout=None, **_kwargs):
            started.append(self.clock())
            self.mint_calls += 1
            self.gh.mint_timeouts.append(timeout)
            self.clock.advance(timeout)  # the POST hangs until its own timeout
            raise GithubError(None, "URLError(TimeoutError('_ssl.c:984: The handshake operation timed out'))")

        self.gh.mint = timed_out
        self.deliver(1, "queued")
        retired = []
        retire = self.sched.retire

        async def watch(vm, reason):
            retired.append((reason, self.clock()))
            await retire(vm, reason)

        self.sched.retire = watch
        await self.run_logged()
        # 8 s, a 1 s wait, 8 s: a third attempt (3 s wait + 8 s) would end past MINT_RETRY_BUDGET_S, so it never starts.
        self.assertEqual(self.mint_calls, 2)
        self.assertEqual(self.gh.mint_timeouts, [scheduler.MINT_TIMEOUT_S] * 2)
        self.assertEqual(self.sleeps, [scheduler.MINT_RETRY_S[0]])
        [(reason, retired_at)] = retired
        self.assertEqual(reason, "mint_failed")
        self.assertLessEqual(retired_at - started[0], scheduler.MINT_RETRY_BUDGET_S)
        self.assertEqual(retired_at - started[0], 2 * scheduler.MINT_TIMEOUT_S + scheduler.MINT_RETRY_S[0])

    async def test_each_mint_call_asks_for_the_short_mint_timeout(self):
        self.gh.mint_errors = [GithubError(503, "unavailable"), GithubError(None, "reset")]
        self.deliver(1, "queued")
        await self.run_logged()
        self.assertEqual(self.only_vm().state, "assigned")
        self.assertEqual(self.gh.mint_timeouts, [scheduler.MINT_TIMEOUT_S] * 3)
        self.assertEqual(self.sleeps, list(scheduler.MINT_RETRY_S))

    async def test_the_whole_retry_fits_the_budget(self):
        self.assertEqual(len(scheduler.MINT_RETRY_S), scheduler.MINT_ATTEMPTS - 1)
        self.assertLessEqual(scheduler.MINT_RETRY_BUDGET_S, 20)
        # Fast failures: all three attempts fit. Timeouts: the budget stops them (test above).
        self.assertLessEqual(sum(scheduler.MINT_RETRY_S) + scheduler.MINT_TIMEOUT_S, scheduler.MINT_RETRY_BUDGET_S)

    async def test_a_vm_that_goes_away_during_the_409_clean_up_is_not_minted_again(self):
        self.gh.mint_errors = [GithubError(None, "timed out"), GithubError(409, "Already exists")]
        name = "fc-ci-" + f"{1:032x}"
        self.gh.registered = [{"id": 77, "name": name}]
        runners = self.gh.runners

        def runners_while_the_host_goes(timeout=None):
            [vm] = self.sched.vms
            self.sched.vm_done(vm, "host_lost")  # what remote_vm_gone does for a VM that is minting
            return runners(timeout)

        self.gh.runners = runners_while_the_host_goes
        self.deliver(1, "queued")
        events = await self.run_logged(passes=1)
        events += await self.run_logged(passes=1)
        self.assertEqual(self.mint_calls, 2)  # no third POST for a VM that is gone
        self.assertIn(77, self.gh.deleted)
        self.assertEqual([e["reason"] for e in self.named(events, "vm_gone")], ["host_lost"])

    async def test_a_409_whose_runner_is_not_listed_retires_the_vm_with_its_registration_unknown(self):
        self.gh.mint_errors = [GithubError(None, "timed out"), GithubError(409, "Already exists")]
        listed = []
        runners = self.gh.runners

        def lagging(timeout=None):
            listed.append(timeout)
            return [] if len(listed) == 1 else runners()  # the clean-up's listing lags; retire's sees it

        self.gh.runners = lagging
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]
        retired = []
        retire = self.sched.retire

        async def watch(vm, reason):
            retired.append((reason, vm.registration_unknown))
            await retire(vm, reason)

        self.sched.retire = watch
        self.deliver(1, "queued")
        await self.run_logged()
        self.assertEqual(self.mint_calls, 2)
        self.assertEqual(retired[0], ("mint_failed", True))
        self.assertIn(77, self.gh.deleted)  # retire looked again and found it
        self.assertIsNotNone(listed[0])  # the clean-up's listing ran on what was left of the budget
        self.assertLessEqual(listed[0], scheduler.MINT_RETRY_BUDGET_S)

    async def test_a_vm_that_goes_away_during_the_backoff_stops_the_retries(self):
        self.gh.mint_errors = [GithubError(503, "unavailable")]
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]

        async def cancel():
            [vm] = self.sched.vms
            self.sched.jobs[1].status = "completed"  # no VM is planned for the job again
            self.sched.vm_done(vm, "host_lost")

        self.during_sleep = cancel
        retired = []
        retire = self.sched.retire

        async def watch(vm, reason):
            retired.append((reason, vm.registration_unknown))
            await retire(vm, reason)

        self.sched.retire = watch
        self.deliver(1, "queued")
        await self.run_logged()
        self.assertEqual(self.mint_calls, 1)
        self.assertEqual(retired, [("host_lost", True)])
        self.assertEqual(self.gh.deleted, [77])  # the unanswered attempt's runner is still looked for
        self.assertEqual(self.sched.counters["failed_mint"], 0)
        self.assertEqual(self.sched.vms, [])

    async def test_a_vm_that_goes_away_while_the_mint_fails_is_not_tried_again(self):
        def mint(name, kind, extra_labels=None, timeout=None):
            self.mint_calls += 1
            [vm] = self.sched.vms
            self.sched.jobs[1].status = "completed"  # no VM is planned for the job again
            self.sched.vm_done(vm, "host_lost")  # the host is lost while the request is out
            raise GithubError(None, "timed out")

        self.gh.mint = mint
        self.deliver(1, "queued")
        events = await self.run_logged()
        self.assertEqual((self.mint_calls, self.sleeps), (1, []))
        self.assertEqual(self.named(events, "mint_retry"), [])
        self.assertEqual([e["reason"] for e in self.named(events, "vm_gone")], ["host_lost"])
        self.assertEqual(self.sched.vms, [])

    async def test_a_vm_that_goes_away_during_the_held_clean_up_is_retired_not_made_ready(self):
        self.gh.mint_errors = [GithubError(None, "timed out")]
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]
        runners = self.gh.runners

        async def hold():
            self.sched.blocked_until["small"] = self.clock() + 600

        def runners_while_the_host_goes(timeout=None):
            [vm] = self.sched.vms
            self.sched.vm_done(vm, "host_lost")
            return runners(timeout)

        self.during_sleep = hold
        self.gh.runners = runners_while_the_host_goes
        self.deliver(1, "queued")
        events = await self.run_logged()
        self.assertEqual(self.mint_calls, 1)
        self.assertEqual(self.sched.vms, [])  # retired, never back in the pool
        self.assertEqual([e["reason"] for e in self.named(events, "vm_gone")], ["host_lost"])

    async def test_a_restart_between_attempts_looks_up_the_runner_an_unanswered_attempt_may_have_registered(self):
        self.gh.mint_errors = [GithubError(None, "timed out")]
        name = "fc-ci-" + f"{1:032x}"
        self.gh.registered = [{"id": 77, "name": name}]
        saved = []

        async def restart():
            if not saved:
                self.sched.state_path = self.tmp / "state.json"
                self.sched.save()  # the state a stop during the backoff leaves behind: the VM still minting
                shutil.copy(self.sched.state_path, self.tmp / "stopped.json")
                saved.append(True)

        self.during_sleep = restart
        self.deliver(1, "queued")
        await self.run_logged()  # this scheduler then carries on; its retry succeeds, so it looks nothing up
        self.assertEqual(saved, [True])
        self.assertNotIn(77, self.gh.deleted)
        later = self.make()  # a scheduler started on the saved state
        later.state_path = self.tmp / "stopped.json"
        await later.adopt()
        for _ in range(3):
            await later.idle()
        self.assertIn(77, self.gh.deleted)

    async def test_a_restart_that_finds_a_minting_vm_gone_still_looks_up_its_runner(self):
        self.gh.mint_errors = [GithubError(None, "timed out")]
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]
        saved = []

        async def stop():
            if not saved:
                self.sched.state_path = self.tmp / "state.json"
                self.sched.save()
                shutil.copy(self.sched.state_path, self.tmp / "stopped.json")
                saved.append(True)

        self.during_sleep = stop
        self.deliver(1, "queued")
        await self.run_logged()
        self.assertNotIn(77, self.gh.deleted)
        self.fcd.vms.clear()  # fcd lost the VM while the scheduler was away
        later = self.make()
        later.state_path = self.tmp / "stopped.json"
        await later.adopt()
        for _ in range(3):
            await later.idle()
        self.assertIn(77, self.gh.deleted)

    async def test_a_failed_held_clean_up_flags_the_registration_even_if_the_vm_went_away_meanwhile(self):
        self.gh.mint_errors = [GithubError(None, "timed out")]
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]
        runners = self.gh.runners
        tries = []

        async def hold():
            self.sched.blocked_until["small"] = self.clock() + 600

        def runners_fail_while_the_host_goes(timeout=None):
            tries.append(timeout)
            if len(tries) == 1:
                [vm] = self.sched.vms
                self.sched.vm_done(vm, "host_lost")
                raise GithubError(None, "timed out")
            return runners(timeout)

        self.during_sleep = hold
        self.gh.runners = runners_fail_while_the_host_goes
        retired = []
        retire = self.sched.retire

        async def watch(vm, reason):
            retired.append((reason, vm.registration_unknown))
            await retire(vm, reason)

        self.sched.retire = watch
        self.deliver(1, "queued")
        await self.run_logged()
        self.assertEqual(retired[0], ("host_lost", True))
        self.assertIn(77, self.gh.deleted)  # retire's own lookup found it

    async def test_a_hold_that_begins_during_the_backoff_sends_the_vm_back_to_ready_without_minting(self):
        self.gh.mint_errors = [GithubError(None, "timed out")]
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]

        async def hold():
            self.sched.blocked_until["small"] = self.clock() + 600  # a sibling VM's failure holds the class

        self.during_sleep = hold
        self.deliver(1, "queued")
        await self.run_logged()
        vm = self.only_vm()
        self.assertEqual((vm.state, vm.repository, vm.claimed_t), ("ready", None, None))
        self.assertEqual(self.mint_calls, 1)  # never minted after the hold began
        self.assertEqual(self.gh.deleted, [77])  # the unanswered attempt's runner went first
        self.assertEqual(self.fcd.ops("destroy"), [])


class FailureTests(SchedulerCase):
    async def test_a_jit_mint_failure_destroys_the_vm_and_retries_on_a_new_one(self):
        # may have registered; every attempt times out
        self.gh.mint_errors = [GithubError(None, "timed out")] * scheduler.MINT_ATTEMPTS
        self.deliver(1, "queued")
        await self.settle()
        [failed] = [f["vm"] for f in self.fcd.ops("destroy")]
        self.assertNotIn(failed, self.fcd.vms)
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.gh.listed_runners, 1)  # looked the name up: maybe registered
        self.assertEqual(self.sched.jobs[1].status, "queued")
        self.assertEqual(self.fcd.ops("assign"), [])
        failed_at = self.clock()
        # The route guard reads the streak behind the hold, and when it began, over the wire.
        admission = json.loads(json.dumps(self.sched.status()))["admission"]
        self.assertGreater(admission["blocked_until"]["small"], failed_at)
        self.assertEqual(admission["failure_streak"]["small"], {"count": 1, "since": failed_at})
        self.assertEqual(admission["failure_streak"]["medium"], {"count": 0, "since": None})

        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 1)  # backing off, not hammering

        self.clock.advance(self.sched.cfg.backoff_min_s)
        await self.settle()
        vm = self.only_vm()
        self.assertNotEqual(vm.id, failed)
        self.assertEqual(vm.state, "assigned")
        self.assertEqual(list(self.fcd.vms), [vm.id])  # nothing leaked
        self.assertEqual(len(self.fcd.ops("create")), 2)
        self.assertEqual(self.sched.status()["admission"]["failure_streak"]["small"], {"count": 0, "since": None})

    async def test_a_failure_streak_outlives_a_ready_vm_and_keeps_when_it_began(self):
        self.gh.mint_errors = [GithubError(502, "bad gateway")] * (2 * scheduler.MINT_ATTEMPTS)  # two VMs fail
        self.deliver(1, "queued")
        await self.settle()
        first = self.clock()
        self.clock.advance(self.sched.cfg.backoff_min_s)
        await self.settle()
        self.assertEqual(self.sched.status()["admission"]["failure_streak"]["small"], {"count": 2, "since": first})

    async def test_a_failure_long_after_the_last_one_starts_a_new_run(self):
        self.gh.mint_errors = [GithubError(502, "bad gateway")] * scheduler.MINT_ATTEMPTS
        self.deliver(1, "queued")
        await self.settle()
        first = self.clock()
        self.assertEqual(self.sched.status()["admission"]["failure_streak"]["small"], {"count": 1, "since": first})
        # The class goes quiet: nothing is handed over, so nothing resets the run.
        self.clock.advance(3600)
        self.sched.fail("small", "mint")
        second = self.clock()
        status = json.loads(json.dumps(self.sched.status()))
        self.assertEqual(status["admission"]["failure_streak"]["small"], {"count": 1, "since": second})
        self.assertNotIn("last_failure", json.dumps(status))  # kept internal
        # The guard reads a lone failure, not a sustained one.
        self.assertTrue(status["admission"]["blocked_until"]["small"] > status["now"])
        self.assertEqual(route_guard.admission_view(status)[2], frozenset())
        # Within the window, failures still count up from the run's start.
        self.clock.advance(scheduler.FAILURE_RUN_GAP_S)
        self.sched.fail("small", "mint")
        self.assertEqual(self.sched.status()["admission"]["failure_streak"]["small"], {"count": 2, "since": second})

    async def test_an_ambiguous_mint_failure_removes_a_registration_that_did_happen(self):
        self.gh.mint_errors = [GithubError(502, "bad gateway")] * scheduler.MINT_ATTEMPTS
        self.gh.registered = [{"id": 77, "name": "fc-ci-" + f"{1:032x}"}]
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.gh.deleted, [77])

    async def test_a_definitive_mint_refusal_looks_for_no_registration(self):
        self.gh.mint_errors = [GithubError(403, "forbidden")]
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.gh.listed_runners, 0)
        self.assertEqual(self.gh.deleted, [])
        self.assertEqual(self.sched.vms, [])

    async def test_a_failed_mint_does_not_destroy_the_vms_waiting_behind_it(self):
        sched = self.make(mint_concurrency=1)
        self.gh.mint_errors = [GithubError(403, "secondary rate limit")]
        for job_id in (1, 2, 3):
            sched.on_webhook("workflow_job", payload(job_id, "queued"))
        for _ in range(3):
            await sched.idle()
            sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("destroy")), 1)
        self.assertEqual(sorted(vm.state for vm in sched.vms), ["ready", "ready"])
        self.clock.advance(sched.cfg.backoff_min_s)
        for _ in range(4):
            sched.step()
            await sched.idle()
        self.assertEqual(sorted(vm.state for vm in sched.vms), ["assigned"] * 3)
        self.assertEqual(len(self.fcd.vms), 3)

    async def test_an_assign_failure_removes_the_vm_and_its_registration(self):
        self.fcd.fail["assign"] = [FcdError("assign_failed")]
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.gh.deleted, [101])
        self.assertEqual(len(self.fcd.ops("destroy")), 1)

    async def test_an_unexpected_error_while_handing_over_still_cleans_up(self):
        self.fcd.fail["assign"] = [ValueError("garbled reply")]
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(self.gh.deleted, [101])
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 1)  # backing off
        self.clock.advance(self.sched.cfg.backoff_min_s)
        await self.settle()
        self.assertEqual(self.only_vm().state, "assigned")

    async def test_fcd_capacity_is_a_wait_not_a_failure(self):
        self.fcd.fail["create"] = [FcdError("capacity")]
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.sched.streak["small"], 0)
        self.assertEqual(self.sched.vms, [])
        self.clock.advance(self.sched.cfg.backoff_min_s)
        await self.settle()
        self.assertEqual(self.only_vm().state, "assigned")

    async def test_a_failed_boot_does_not_hold_back_vms_that_are_ready(self):
        sched = self.make(backoff_min_s=1000.0)
        self.fcd.fail["create"] = [FcdError("ready_timeout")]
        for job_id in (1, 2):
            sched.on_webhook("workflow_job", payload(job_id, "queued"))
        for _ in range(4):
            await sched.idle()
            sched.step()
        await sched.idle()
        # One boot failed and creation waits; the other VM went out regardless.
        self.assertEqual([vm.state for vm in sched.vms], ["assigned"])
        self.assertEqual(len(self.gh.minted), 1)
        self.assertEqual(len(self.fcd.ops("create")), 2)
        self.clock.advance(1000)
        for _ in range(4):
            sched.step()
            await sched.idle()
        self.assertEqual([vm.state for vm in sched.vms], ["assigned"] * 2)

    async def test_a_destroy_fcd_cannot_answer_is_retried_until_it_does(self):
        self.fcd.fail["destroy"] = [FcdError("unavailable"), FcdError("destroy_incomplete")]
        self.gh.mint_errors = [GithubError(403, "no")]
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(len(self.fcd.ops("destroy")), 3)
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(self.sched.vms, [])


class AdmissionPlanTests(SchedulerCase):
    async def test_resource_refusals_survive_later_settle_and_starting_limit(self):
        self.sched.cfg.dynamic_classes = ["small"]
        self.sched.jobs[1] = scheduler.Job(1, "small", self.clock(), queued_at=self.clock(), trusted=True)
        self.assertIsNone(self.sched.status()["admission"]["last_capacity_refusal"])
        resources = ("slice_growth", "slice_high", "available_memory", "memory_pressure",
                     "cpu_pressure", "slice_max", "cpu_idle", "cpu_vcpu_cap", "io_pressure", "disk_write",
                     "memory_start_budget")
        for resource in resources:
            with self.subTest(resource=resource):
                self.clock.advance(15)
                refused_at = self.clock()
                for reason in (resource, "settle", "starting_limit", "unknown_metrics"):
                    with patch.object(self.sched.dynamic_policy, "decide", return_value={"allowed": False, "signal": reason}):
                        self.sched.plan(self.clock())
                    admission = json.loads(json.dumps(self.sched.status()))["admission"]
                    self.assertEqual(admission["last_refusal"], [reason, self.clock()])
                    self.assertEqual(admission["last_capacity_refusal"], [resource, refused_at])
                    self.clock.advance(15)

    async def test_capacity_refusal_persists_separately_from_the_latest_refusal(self):
        self.sched.cfg.dynamic_classes = ["small"]
        self.sched.jobs[1] = scheduler.Job(1, "small", self.clock(), queued_at=self.clock(), trusted=True)
        self.sched.state_path = self.tmp / "state.json"
        refused_at = self.clock()
        for reason in ("disk_write", "settle", "starting_limit"):
            with patch.object(self.sched.dynamic_policy, "decide", return_value={"allowed": False, "signal": reason}):
                self.sched.plan(self.clock())
            self.clock.advance(15)
        latest = self.sched.last_refusal
        self.sched.save()
        restarted = self.make()
        restarted.state_path = self.sched.state_path
        restarted.restore_refusal()
        admission = json.loads(json.dumps(restarted.status()))["admission"]
        self.assertEqual(admission["last_refusal"], list(latest))
        self.assertEqual(admission["last_capacity_refusal"], ["disk_write", refused_at])
        self.assertEqual(admission["refusals"], {})

    async def test_normal_step_persists_resource_refusals_without_creates_or_events(self):
        self.sched.state_path = self.tmp / "state.json"
        self.sched.poll_at = float("inf")
        self.sched.jobs[1] = scheduler.Job(1, "small", self.clock(), queued_at=self.clock(), trusted=True)
        self.host.snap["mem_psi"] = 99.0
        for advance in (0, 60):
            with self.subTest(advance=advance):
                self.clock.advance(advance)
                self.assertFalse(self.sched.dirty)
                self.sched.step()
                state = json.loads(self.sched.state_path.read_text())
                self.assertEqual(state["last_capacity_refusal"], ["memory_pressure", self.clock()])
                self.assertEqual(state["last_refusal"], ["memory_pressure", self.clock()])
                self.assertFalse(self.sched.dirty)
                self.assertEqual(self.fcd.calls, [])
                self.assertFalse(self.sched.tasks)

    async def test_refresh_creation_pause_drains_idle_runners_and_preserves_running_jobs(self):
        self.sched = self.make(warm={"small": 2})
        await self.settle()
        running, idle = self.sched.vms
        self.deliver(1, "in_progress", runner=running.runner_name)
        await self.settle()
        creates_before = len(self.fcd.ops("create"))

        # The refresh applies these existing knobs at the scheduler restart.
        self.sched.cfg.warm = dict.fromkeys(LINUX, 0)
        self.sched.cfg.max_creating = 0
        self.deliver(2, "queued", labels=FAST)
        self.clock.advance(self.sched.cfg.orphan_s)
        await self.settle()
        self.assertNotIn(idle.id, self.fcd.vms)
        self.assertIn(running.id, self.fcd.vms)
        self.assertEqual(self.sched.jobs[1].status, "in_progress")
        self.assertLess(self.sched.cfg.orphan_s, 900, "idle retirement fits the drain wait")

        for job_id, kind in enumerate(LINUX, 3):
            self.deliver(job_id, "queued", labels=scheduler.labels(kind))
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), creates_before)
        self.deliver(1, "completed", runner=running.runner_name, conclusion="success", completed_at=iso(200))
        await self.settle()
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(self.sched.jobs[1].conclusion, "success")

        self.sched.cfg.max_creating = scheduler.Config.max_creating
        await self.settle()
        self.assertGreater(len(self.fcd.ops("create")), creates_before)

    async def test_a_loaded_host_defers_creation_until_it_recovers(self):
        self.host.snap["mem_psi"] = 35.0
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.fcd.calls, [])
        self.assertEqual(self.sched.last_refusal[0], "memory_pressure")
        self.host.snap["mem_psi"] = 1.0
        await self.settle()
        self.assertEqual(self.only_vm().state, "assigned")

    async def test_the_warm_target_is_filled_only_while_the_host_has_room(self):
        sched = self.make(warm={"small": 2})
        self.host.snap["cpu_psi"] = 99.0
        for _ in range(2):
            sched.step()
            await sched.idle()
        self.assertEqual(self.fcd.ops("create"), [])
        self.host.snap["cpu_psi"] = 1.0
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual([vm.state for vm in sched.vms], ["assigned", "assigned"])


class MaintenanceHoldTests(SchedulerCase):
    """#28008: under a maintenance hold no VM starts on this host; after release the queue is served."""

    def hold(self, max_s=1800.0):
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("imgswap", self.clock(), max_s))

    async def test_no_vm_starts_under_a_hold_and_the_queue_gets_vms_one_loop_after_release(self):
        self.sched = self.make(warm={"small": 2})
        self.hold()
        self.deliver(1, "queued")
        self.deliver(2, "queued", labels=["self-hosted", "Linux", "X64", "ci-runners-medium"])
        await self.settle()
        self.clock.advance(600)
        await self.settle()
        self.assertEqual(self.fcd.ops("create"), [])
        status = self.sched.status()
        self.assertEqual(status["maintenance_hold"]["reason"], "imgswap")
        self.assertEqual(status["admission"]["decision"]["maintenance_hold"]["wanted"], {"small": 3, "medium": 1})
        self.assertEqual(maintenance_hold.main(["--root", str(self.tmp), "release"], out=io.StringIO()), 0)
        self.sched.step()
        await self.sched.idle()
        self.assertEqual(sorted(op["class"] for op in self.fcd.ops("create")), ["medium", "small", "small", "small"])
        self.assertIsNone(self.sched.status()["maintenance_hold"])

    async def test_a_runner_already_up_is_kept_and_an_expired_hold_holds_nothing(self):
        self.sched = self.make(warm={"small": 1})
        await self.settle()
        [vm] = self.sched.vms
        self.hold(max_s=60.0)
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 1)  # only the warm runner from before the hold
        self.assertEqual(self.sched.vms, [vm])
        self.clock.advance(60)
        self.sched.step()
        await self.sched.idle()
        self.assertGreater(len(self.fcd.ops("create")), 1)
        self.assertIsNone(self.sched.status()["maintenance_hold"])


class GrowthTests(SchedulerCase):
    cfg_overrides = {"peak_default_gib": {"small": 10.0, "medium": 10.0, "large": 10.0, "fast": 10.0}}

    async def test_a_job_waits_in_the_queue_for_the_growth_of_the_vms_already_running(self):
        self.host.snap["slice_current"] = 209 * GIB  # + 10 owed by the first + 10 for this = 229 > 228
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.only_vm().state, "assigned")  # alone, it is always admissible
        self.deliver(2, "queued")
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 1)
        self.assertGreater(self.sched.refusals["slice_growth"], 0)  # once for each pass
        self.assertEqual(self.sched.last_refusal[0], "slice_growth")
        self.assertEqual(self.sched.status()["queue"]["small"]["queued"], 2)
        self.host.snap["slice_current"] = 100 * GIB  # a job finished somewhere
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 2)

    async def test_a_job_held_for_room_still_counts_as_queued_unserved_to_the_route_guard(self):
        self.host.snap["slice_current"] = 209 * GIB
        self.deliver(1, "queued")
        await self.settle()
        self.deliver(2, "queued")
        await self.settle()
        self.assertGreater(self.sched.refusals["slice_growth"], 0)
        self.clock.advance(100)
        await self.sched.check_online()  # this test's first runner is healthy, not a failed boot
        small = self.sched.status()["queue"]["small"]
        self.assertEqual((small["queued"], small["unserved"]), (2, 1))
        age = self.clock() - T0  # job 2 was queued at T0 and no VM was made for it
        self.assertEqual(small["oldest_unserved_s"], age)
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        self.assertEqual(
            route_guard.judge(guard, self.sched.status()),
            ([], [f"queued_unserved:small:{age:.0f}s"]),
        )

    async def test_a_job_held_for_room_is_a_full_class_to_the_route_guard_over_the_wire(self):
        self.host.snap["slice_current"] = 209 * GIB
        self.deliver(1, "queued")
        await self.settle()
        self.deliver(2, "queued")
        await self.settle()
        self.clock.advance(100)
        await self.settle()  # the scheduler refuses again on its next pass, as it does every second while full
        wire = json.loads(json.dumps(self.sched.status()))  # what the guard reads from /status.json
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        explained = {}
        age = self.clock() - T0
        self.assertEqual(route_guard.judge(guard, wire, explained), ([], []))
        self.assertEqual(explained["blocked"], {"small": f"queued_unserved:small:{age:.0f}s:slice_growth"})
        self.assertEqual(wire["admission"]["last_refusal"][0], "slice_growth")
        self.assertEqual(route_guard.read_capacity(wire, explained).busy, frozenset({"small"}))

    async def refuse_for_room_then_restart(self):
        """(refusal, the scheduler that took over a minute later): a second job refused for room, state.json saved
        as a stop does, and a fresh Scheduler from the same state path, with the waits of the backlog seeded."""
        self.sched.state_path = self.tmp / "state.json"
        self.host.snap["slice_current"] = 209 * GIB
        self.deliver(1, "queued")
        await self.settle()
        self.deliver(2, "queued")
        await self.settle()
        refusal = self.sched.last_refusal
        self.assertEqual(refusal[0], "slice_growth")
        self.sched.save()
        self.clock.advance(60)
        restarted = self.make()
        restarted.state_path = self.sched.state_path
        restarted.seed_starts(
            [
                {"job_id": job, "class": "small", "t": {"queued": T0 - 400, "first_step": T0 - 100}}
                for job in range(100, 112)
            ]  # 12 jobs that waited 300 s, inside the guard's 600 s window
        )
        return refusal, restarted

    async def test_the_last_refusal_for_room_survives_a_restart(self):
        refusal, restarted = await self.refuse_for_room_then_restart()
        restarted.restore_refusal()
        wire = json.loads(json.dumps(restarted.status()))  # what /status.json serves
        self.assertEqual(wire["admission"]["last_refusal"], ["slice_growth", refusal[1]])
        self.assertEqual(wire["admission"]["last_capacity_refusal"], ["slice_growth", refusal[1]])
        self.assertEqual(wire["admission"]["refusals"], {})  # the counters are since this start

    async def test_a_backlogs_slow_starts_after_a_restart_are_capacity_not_a_sick_server(self):
        refusal, restarted = await self.refuse_for_room_then_restart()
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        forgot = json.loads(json.dumps(restarted.status()))  # the status after a restart
        slow = "slow_start:p95=300.0s:n=12"
        self.assertEqual(route_guard.judge(guard, forgot, {}), ([], [slow]))
        restarted.restore_refusal()
        wire = json.loads(json.dumps(restarted.status()))
        explained = {}
        self.assertEqual(route_guard.judge(guard, wire, explained), ([], []))
        self.assertEqual(explained["slow"], slow)

    async def test_what_a_vm_has_already_grown_to_is_not_reserved_twice(self):
        self.host.snap["slice_current"] = 218 * GIB
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(2, "queued")
        await self.settle()
        self.assertGreater(self.sched.refusals["slice_growth"], 0)  # 218 + 10 owed + 10 = 238 > 228
        self.fcd.usage[vm.id] = {"rss_bytes": 10 * GIB}  # at its expected peak: owes nothing
        await self.sched.sample()
        self.assertEqual(vm.rss, 10 * GIB)
        self.assertEqual(self.sched.growth_view()["owed_gib"], 0.0)
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 2)  # 218 + 0 + 10 = 228: the ceiling is met

    async def test_a_vm_that_stopped_reporting_keeps_its_last_rss(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.fcd.usage[vm.id] = {"rss_bytes": 4 * GIB}
        await self.sched.sample()
        self.fcd.usage[vm.id] = {"cpu_usec": 5}
        await self.sched.sample()
        self.assertEqual(vm.rss, 4 * GIB)

    async def test_the_history_before_a_restart_sets_the_expected_peaks(self):
        def row(kind, name, gib):
            return {"class": kind, "workflow": "CI", "job_name": name,
                    "resources": {"peak_rss_bytes": int(gib * GIB)}}  # fmt: skip

        history = [row("medium", f"shard {i % 5}", 5 + i % 5) for i in range(100)]
        history += [row("small", "ci-gate", 0.5)] * 25 + [{"class": "small", "resources": None}]
        self.sched.seed_peaks(history)
        peaks = self.sched.peaks
        self.assertEqual(peaks["class"]["medium"], 9.0)  # p90 of 5..9
        self.assertEqual(peaks["class"]["small"], 2.0)  # 0.5, lifted to the boot charge
        self.assertEqual(peaks["class"]["large"], 10.0)  # no history: the default
        self.assertEqual(peaks["job"][("CI", "ci-gate")], 0.5)
        self.assertEqual(peaks["job"][("CI", "shard 3")], 8.0)
        view = self.sched.growth_view()
        self.assertEqual((view["job_peaks"], view["samples"]["medium"]), (6, 100))
        self.assertEqual(view["job_history"], 6)

    async def test_the_history_of_one_off_job_names_does_not_pile_up(self):
        sched = self.make(window=3)
        for name in ("a", "b", "c", "a", "d", "e"):
            sched.note_peak({"class": "small", "workflow": "CI", "job_name": name,
                             "resources": {"peak_rss_bytes": GIB}})  # fmt: skip
        # "a" ran again after "c", so it outlasts "b" and "c"
        self.assertEqual([key[1] for key in sched.job_peaks], ["a", "d", "e"])
        self.assertEqual(len(sched.job_peaks[("CI", "a")]), 2)
        self.assertEqual(sched.growth_view()["job_history"], 3)
        for _ in range(sched.cfg.peak_job_runs + 5):
            sched.note_peak({"class": "small", "workflow": "CI", "job_name": "a",
                             "resources": {"peak_rss_bytes": GIB}})  # fmt: skip
        self.assertEqual(len(sched.job_peaks[("CI", "a")]), sched.cfg.peak_job_runs)

    async def test_a_finished_job_adds_its_peak_to_the_history(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        self.fcd.usage[vm.id] = {"rss_bytes": 6 * GIB}
        await self.sched.sample()
        self.deliver(
            1, "completed", runner=vm.runner_name, conclusion="success",
            completed_at=iso(40), steps=[{"started_at": iso(10)}],
        )  # fmt: skip
        await self.settle()
        self.assertEqual(list(self.sched.peak_samples["small"]), [6.0])
        self.assertEqual(list(self.sched.job_peaks[("CI burst test", "burst-1")]), [6.0])

    async def test_the_expected_peaks_are_refreshed_on_their_own_interval(self):
        self.sched.fleet(self.clock())
        self.sched.peak_samples["medium"].extend([4.0] * 20)
        self.sched.fleet(self.clock() + 1)
        self.assertEqual(self.sched.peaks["class"]["medium"], 10.0)  # not yet
        self.sched.fleet(self.clock() + self.sched.cfg.peak_refresh_s)
        self.assertEqual(self.sched.peaks["class"]["medium"], 4.0)

    async def test_active_vcpus_counts_local_pipeline_excludes_destroying_and_publishes_to_status_and_samples(self):
        sched = self.make(dynamic_admission={**dynamic_admission.DEFAULTS, "max_active_vcpus": 176})
        sched.shapes = {"small": {"vcpus": 2, "memory_gib": 8}, "medium": {"vcpus": 6, "memory_gib": 16}}
        sched.vms = [
            scheduler.Vm("medium", self.clock(), id="v1", state="assigned", shape={"vcpus": 6, "memory_gib": 16}),
            scheduler.Vm("medium", self.clock(), id="v2", state="creating",
                         admission_reservation={"shape": {"vcpus": 6, "memory_gib": 16}}),
            scheduler.Vm("small", self.clock(), id="v3", state="ready", shape={"vcpus": 2, "memory_gib": 8},
                         repository="acme/other"),
            scheduler.Vm("medium", self.clock(), id="v4", state="destroying", shape={"vcpus": 6, "memory_gib": 16}),
            scheduler.Vm("medium", self.clock(), id="v5", state="assigned", provider="remote",
                         shape={"vcpus": 6, "memory_gib": 16}),
        ]
        # 6 (assigned) + 6 (creating reservation) + 2 (other-repo ready) = 14; destroying and remote excluded.
        self.assertEqual(sched.active_vcpus(), 14)
        self.assertEqual(sched.status()["admission"]["dynamic"]["active_vcpus"], 14)
        self.assertEqual(sched.status()["admission"]["dynamic"]["max_active_vcpus"], 176)
        sched.host_sink = scheduler.host_samples.HostSamples(self.tmp)
        sched.resource_reader.read = lambda now: {
            "cpu_idle_cores": 100.0, "disk_device": "259:0", "disk_write_bps": 0.0, "io_full_psi": 0.0,
        }
        sched.sample_host(self.clock())
        sched.record_host(self.clock())
        [sample_path] = (self.tmp / "sched" / "host-samples").glob("*.jsonl")
        row = json.loads(sample_path.read_text())
        self.assertEqual(row["active_vcpus"], 14)
        self.assertEqual(row["max_active_vcpus"], 176)

    async def test_pool_speed_tracks_host_samples_medium_timelines_and_probe_failures(self):
        sched = self.make()
        sched.shapes = {"medium": {"vcpus": 6, "memory_gib": 16}}
        sched.vms = [scheduler.Vm("medium", self.clock(), id="v1", state="assigned", shape={"vcpus": 6, "memory_gib": 16})]
        # Cold start fails closed in /status.json.
        self.assertEqual((sched.status()["pool_speed"]["degraded"], sched.status()["pool_speed"]["basis"]),
                         (True, "no_samples"))
        # Quiet host sample clears degraded and records active_vcpus.
        self.host.snap["cpu_psi"] = 0.2
        sched.resource_reader.read = lambda _now: {
            "cpu_cores": 192, "cpu_idle_cores": 152.0, "disk_device": "259:0", "disk_write_bps": 0.0, "io_full_psi": 0.0,
        }
        sched.sample_host(self.clock())
        self.assertIs(sched.status()["pool_speed"]["degraded"], False)
        self.assertEqual(sched.status()["pool_speed"]["active_vcpus"], 6)
        # Record 5 quiet medium completions (100s each) to train the quiet baseline.
        now = self.clock()
        for idx in range(5):
            vm = scheduler.Vm("medium", now - 120, id=f"q{idx}", runner_name=f"fc-ci-q{idx}")
            job = scheduler.Job(100 + idx, "medium", now - 120, run_id=10, workflow="CI",
                                name="Backend Test (1/8)", first_step_at=now - 100, completed_at=now, vm=vm)
            sched.record(job)
        self.assertEqual(sched.status()["pool_speed"]["slowdown_ratio"], 1.0)
        # Advance past 900s, sample moderate load (75/192 = 0.391, below busy degrade threshold),
        # and record 5 slowed medium completions (130s -> 1.30x >= 1.20x) -> degrades on slowdown_ratio.
        self.clock.advance(1000.0)
        now = self.clock()
        sched.resource_reader.read = lambda _now: {
            "cpu_cores": 192, "cpu_idle_cores": 117.0, "disk_device": "259:0", "disk_write_bps": 0.0, "io_full_psi": 0.0,
        }
        sched.sample_host(now)
        for idx in range(5):
            vm = scheduler.Vm("medium", now - 140, id=f"s{idx}", runner_name=f"fc-ci-s{idx}")
            job = scheduler.Job(200 + idx, "medium", now - 140, run_id=11, workflow="CI",
                                name="Backend Test (1/8)", first_step_at=now - 130, completed_at=now, vm=vm)
            sched.record(job)
        degraded = sched.status()["pool_speed"]
        self.assertEqual((degraded["degraded"], degraded["basis"], degraded["slowdown_ratio"]),
                         (True, "slowdown_ratio", 1.3))
        # A host probe error fails closed immediately with missing_metrics.
        self.clock.advance(20.0)
        def boom(_now):
            raise OSError("proc unreadable")
        sched.resource_reader.read = boom
        sched.sample_host(self.clock())
        failed = sched.status()["pool_speed"]
        self.assertEqual((failed["degraded"], failed["basis"]), (True, "missing_metrics"))

    async def room_for_a_small_vm_not_a_medium(self, first, second):
        """One small VM runs; 209 GiB are in the slice, so a small VM (8) fits below the ceiling of
        228 and a medium (12) does not. Then a job of each class is queued, `first` the older."""
        sched = self.make(peak_default_gib={"small": 8.0, "medium": 12.0, "large": 10.0, "fast": 10.0})
        self.host.snap["slice_current"] = 209 * GIB
        sched.on_webhook("workflow_job", payload(1, "queued", created_at=iso(0)))
        await sched.idle()
        sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("create")), 1)
        for job_id, labels, offset in ((2, *first), (3, *second)):
            sched.on_webhook("workflow_job", payload(job_id, "queued", labels=labels, created_at=iso(offset)))
        for _ in range(3):
            sched.step()
            await sched.idle()
        return sched

    async def test_a_medium_job_refused_for_room_keeps_a_younger_small_job_off_it(self):
        sched = await self.room_for_a_small_vm_not_a_medium((MEDIUM, 5), (SMALL, 10))
        self.assertEqual([f["class"] for f in self.fcd.ops("create")], ["small"])
        self.assertEqual(sched.refusals["slice_growth"], 2 * 3)  # the medium job and the held small, 3 passes

    async def test_a_small_job_older_than_the_medium_one_gets_the_room(self):
        sched = await self.room_for_a_small_vm_not_a_medium((SMALL, 5), (MEDIUM, 10))
        self.assertEqual([f["class"] for f in self.fcd.ops("create")], ["small", "small"])
        self.assertEqual(sched.refusals["slice_growth"], 1 * 3)


class WarmPoolTests(SchedulerCase):
    async def test_a_job_that_arrives_finds_an_idle_runner_and_the_pool_refills(self):
        sched = self.make(warm={"small": 2})
        for _ in range(3):
            sched.step()
            await sched.idle()
        idle = {vm.id: vm for vm in sched.vms}
        self.assertEqual(len(idle), 2)
        self.assertEqual({vm.state for vm in idle.values()}, {"assigned"})
        self.assertEqual(len(self.gh.minted), 2)  # registered before any job exists

        # The job is queued; GitHub hands it to a runner that is already waiting.
        sched.clock = self.clock
        self.clock.t = T0 + 600
        queued = payload(1, "queued", created_at=iso(600))
        sched.on_webhook("workflow_job", queued)
        taker = next(iter(idle.values()))
        sched.on_webhook(
            "workflow_job",
            payload(1, "in_progress", runner=taker.runner_name, created_at=iso(600),
                    steps=[{"started_at": iso(601)}]),
        )  # fmt: skip
        for _ in range(3):
            sched.step()
            await sched.idle()
        # One runner is busy; the pool is back to two idle ones behind it.
        self.assertEqual(len([vm for vm in sched.vms if vm.job_id is None]), 2)
        self.assertEqual(len(self.fcd.ops("create")), 3)

        sched.on_webhook(
            "workflow_job",
            payload(1, "completed", runner=taker.runner_name, completed_at=iso(615),
                    created_at=iso(600), conclusion="success",
                    steps=[{"started_at": iso(601)}]),
        )  # fmt: skip
        await sched.idle()
        sched.step()
        await sched.idle()
        [row] = [json.loads(line) for line in self.rows]
        self.assertEqual(row["origin"], "warm")
        # It was online before the job existed, so only the pickup is measured.
        self.assertEqual(row["span_s"]["queued_to_vm_ready"], 0.0)
        self.assertEqual(row["span_s"]["vm_ready_to_runner_online"], 0.0)
        self.assertEqual(row["span_s"]["runner_online_to_first_step"], 1.0)
        self.assertNotIn(taker.id, self.fcd.vms)
        self.assertEqual(len(self.fcd.vms), 2)

    async def test_idle_runners_within_the_warm_target_are_never_reaped(self):
        sched = self.make(warm={"small": 2})
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.clock.advance(sched.cfg.orphan_s * 10)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(len(sched.vms), 2)
        self.assertEqual(self.fcd.ops("destroy"), [])

    async def test_runners_beyond_the_warm_target_are_reaped_after_the_grace_period(self):
        sched = self.make(warm={"small": 3})
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(len(sched.vms), 3)
        sched.cfg.warm["small"] = 1  # the target was lowered
        self.clock.advance(sched.cfg.orphan_s)
        for _ in range(2):
            sched.step()
            await sched.idle()
        self.assertEqual(len(sched.vms), 1)


class WarmForkTests(SchedulerCase):
    """#25505: GitHub hands a queued job to an idle registered runner before the scheduler sees its webhook, so no
    warm runner is kept while a fork pull request's workflow can run: a public repository, or a private one whose
    fork PR workflow setting is on (or not read yet)."""

    def unread(self, **overrides):
        sched = self.make(**{"warm": {"small": 2, "medium": 1}, **overrides})
        sched.fork_runs, sched.fork_check_at = None, 0.0  # as the scheduler starts: the setting not read yet
        self.sched = sched  # what settle() and deliver() drive
        return sched

    async def test_no_warm_runner_while_fork_workflows_can_run_or_the_setting_is_unknown(self):
        for setting in (True, None, "unexpected"):
            with self.subTest(setting=setting):
                self.gh.minted.clear()
                self.fcd.calls.clear()
                self.gh.fork_prs = setting
                sched = self.unread()
                self.assertEqual((sched.warm("small"), sched.warm("medium")), (0, 0))  # unknown counts as on
                await self.settle()
                self.assertGreaterEqual(self.gh.fork_reads, 1)
                self.assertTrue(sched.fork_runs)
                self.assertEqual((sched.warm("small"), sched.warm("medium")), (0, 0))
                self.assertEqual((sched.vms, self.gh.minted, self.fcd.ops("create")), ([], [], []))

    async def test_a_failed_first_read_keeps_no_warm_runner(self):
        self.gh.fork_errors = [GithubError(500, "unavailable")]
        sched = self.unread()
        await self.settle()
        self.assertIsNone(sched.fork_runs)
        self.assertEqual((sched.warm("small"), self.gh.minted), (0, []))

    async def test_warm_runners_return_once_the_setting_is_read_off(self):
        self.gh.fork_prs = False
        sched = self.unread()
        await self.settle()
        self.assertIs(sched.fork_runs, False)
        self.assertEqual(sorted(kind for _name, kind in self.gh.minted), ["medium", "small", "small"])

    async def test_fork_workflows_turned_on_release_the_idle_warm_runners_but_not_a_queued_jobs(self):
        self.gh.fork_prs = False
        sched = self.unread()
        await self.settle()
        self.assertEqual(len([vm for vm in sched.vms if vm.state == "assigned"]), 3)
        self.deliver(1, "queued")  # a trusted small job, not yet taken: one idle small runner is its
        await self.settle()
        self.gh.fork_prs = True
        self.clock.advance(sched.cfg.host_fork_check_s)
        await self.settle()
        self.assertTrue(sched.fork_runs)
        idle = [vm for vm in sched.vms if vm.state == "assigned" and vm.job_id is None]
        self.assertEqual([vm.kind for vm in idle], ["small"])  # the queued job's runner; the 3 warm ones are gone
        self.assertEqual(len(self.gh.deleted), 3)
        self.assertEqual(sched.warm("small"), 0)
        creates = len(self.fcd.ops("create"))
        self.clock.advance(sched.cfg.orphan_s)
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), creates)  # and none is started again

    def test_a_public_repository_always_counts_as_running_fork_workflows(self):
        replies = {f"/repos/{REPO}": {"private": False, "visibility": "public"},
                   f"/repos/{REPO}/actions/permissions/fork-pr-workflows-private-repos":
                       {"run_workflows_from_fork_pull_requests": False}}
        client = scheduler.GitHub.__new__(scheduler.GitHub)
        client.repo, asked = REPO, []

        def request(method, path, body=None, memo=False):
            asked.append(path)
            return replies[path]

        client.request = request
        self.assertIs(client.fork_pr_workflows(), True)
        self.assertEqual(asked, [f"/repos/{REPO}"])  # the private-repository setting does not apply to it
        replies[f"/repos/{REPO}"] = {"private": True, "visibility": "private"}
        self.assertIs(client.fork_pr_workflows(), False)
        replies[f"/repos/{REPO}/actions/permissions/fork-pr-workflows-private-repos"] = {
            "run_workflows_from_fork_pull_requests": True}
        self.assertIs(client.fork_pr_workflows(), True)
        replies[f"/repos/{REPO}"] = {}  # an answer that does not say private counts as public
        self.assertIs(client.fork_pr_workflows(), True)


class FastLaneTests(SchedulerCase):
    async def test_a_fast_job_gets_a_small_vm_registered_with_only_the_fast_label(self):
        self.deliver(1, "queued", labels=FAST)
        await self.settle()
        vm = self.only_vm()
        self.assertEqual(vm.kind, "fast")
        self.assertEqual(self.fcd.ops("create"), [{"class": "small"}])  # no snapshot of its own
        self.assertEqual(self.gh.minted, [(vm.runner_name, "fast")])
        self.assertEqual(self.sched.status()["vms"], {"fast.assigned": 1})

        self.deliver(1, "in_progress", labels=FAST, runner=vm.runner_name, steps=[{"started_at": iso(8)}])
        self.clock.t = T0 + 12
        self.deliver(1, "completed", labels=FAST, runner=vm.runner_name, conclusion="success",
                     completed_at=iso(12), steps=[{"started_at": iso(8)}])  # fmt: skip
        await self.settle()
        [row] = [json.loads(line) for line in self.rows]
        self.assertEqual(row["class"], "fast")
        self.assertEqual(self.fcd.vms, {})

    async def test_a_small_job_and_a_fast_job_are_served_by_their_own_runners_only(self):
        self.deliver(1, "queued", labels=SMALL)
        self.deliver(2, "queued", labels=FAST)
        await self.settle()
        self.assertEqual(sorted(kind for _name, kind in self.gh.minted), ["fast", "small"])
        self.assertEqual({vm.kind for vm in self.sched.vms}, {"small", "fast"})
        self.assertEqual([self.sched.jobs[i].kind for i in (1, 2)], ["small", "fast"])

    async def test_two_fast_runners_stay_warm_when_the_small_class_is_saturated(self):
        sched = self.make(warm={"fast": 2})
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual([vm.kind for vm in sched.vms], ["fast", "fast"])
        self.assertEqual([kind for _name, kind in self.gh.minted], ["fast", "fast"])  # none carries the small label

        # Small is full: its jobs queue, nothing can be created for them, and no small runner is idle.
        self.host.snap["cpu_psi"] = 99.0
        for job_id in (1, 2, 3):
            sched.on_webhook("workflow_job", payload(job_id, "queued", labels=SMALL, created_at=iso(1)))
        self.clock.t = T0 + 30
        sched.step()
        await sched.idle()
        queue = sched.status()["queue"]
        self.assertEqual((queue["small"]["queued"], queue["small"]["idle_runners"], queue["small"]["unserved"]), (3, 0, 3))
        # A fast job finds a runner already online: it is not waiting for a VM, whatever small is doing.
        sched.on_webhook("workflow_job", payload(4, "queued", labels=FAST, created_at=iso(29)))
        queue = sched.status()["queue"]
        self.assertEqual((queue["fast"]["queued"], queue["fast"]["idle_runners"]), (1, 2))
        self.assertEqual((queue["fast"]["unserved"], queue["fast"]["oldest_unserved_s"]), (0, None))
        self.assertGreater(queue["small"]["oldest_unserved_s"], 20)

    async def test_the_fast_warm_target_is_a_knob_and_zero_turns_the_lane_off(self):
        sched = self.make(warm={"fast": 0})
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(sched.vms, [])
        self.assertEqual(self.fcd.ops("create"), [])

    async def test_a_full_slice_refuses_a_fast_vm_like_any_other(self):
        self.host.snap["slice_current"] = 239 * scheduler.GIB  # 240 high: not even its 2 GiB charge fits
        self.deliver(1, "queued", labels=FAST)
        await self.settle()
        self.assertEqual(self.fcd.ops("create"), [])
        self.assertEqual(self.sched.last_refusal[0], "slice_high")
        self.assertIsNotNone(self.sched.status()["queue"]["fast"]["oldest_unserved_s"])
        self.host.snap["slice_current"] = 10 * scheduler.GIB
        await self.settle()
        self.assertEqual(self.only_vm().state, "assigned")

    async def test_fast_vms_are_charged_their_jobs_own_peaks_in_the_growth_reserve(self):
        gate = ("CI", "ci-gate")
        sched = self.make(warm={"fast": 1}, peak_default_gib={"small": 10.0, "medium": 10.0, "large": 10.0, "fast": 3.0})
        sched.job_peaks[gate] = scheduler.collections.deque([0.5] * 20)
        sched.refresh_peaks(self.clock())
        sched.step()
        await sched.idle()
        sched.step()
        await sched.idle()
        self.assertEqual(sched.growth_view()["owed_gib"], 3.0)  # a warm fast VM with no job yet: its class figure
        # its job is now known to be ci-gate: it owes that job's 0.5 GiB
        sched.jobs[9] = scheduler.Job(id=9, kind="fast", seen_at=self.clock(), workflow="CI", name="ci-gate")
        [vm] = sched.vms
        vm.job_id = 9
        self.assertEqual(sched.growth_view()["owed_gib"], 0.5)

    async def held_medium_job(self, **overrides):
        """The 11:33 state: one small VM running, and an older queued medium job the growth model refuses room
        (a medium VM is expected to peak at 300 GiB, which fits only an empty fleet), so it holds younger classes."""
        peaks = {"small": 1.0, "medium": 300.0, "large": 1.0, "fast": 1.0}
        self.sched = self.make(peak_default_gib=peaks, **overrides)
        self.deliver(1, "queued", labels=SMALL)
        await self.settle()
        self.deliver(2, "queued", labels=MEDIUM, created_at=iso(1))
        await self.settle()
        self.assertEqual([kind for _name, kind in self.gh.minted], ["small"])
        self.assertGreater(self.sched.refusals["slice_growth"], 0)
        return self.sched

    async def test_a_queued_fast_job_gets_its_vm_while_an_older_medium_job_waits_for_growth_room(self):
        sched = await self.held_medium_job()
        self.deliver(3, "queued", labels=FAST, created_at=iso(2))
        await self.settle()
        self.assertEqual(sorted(kind for _name, kind in self.gh.minted), ["fast", "small"])
        self.assertEqual(sched.growth_view()["fast_reserve"], {"vms": 1, "cap": 4})
        self.assertEqual(sched.jobs[2].status, "queued")  # the medium job is still waiting its turn

    async def test_the_fast_warm_pair_is_refilled_while_an_older_medium_job_waits_for_growth_room(self):
        sched = await self.held_medium_job()
        sched.cfg.warm = {"fast": 2}  # the pair is wanted only now, behind the held job
        await self.settle()
        self.assertEqual(sorted(kind for _name, kind in self.gh.minted), ["fast", "fast", "small"])
        self.assertEqual(sched.status()["queue"]["fast"]["idle_runners"], 2)
        self.assertEqual(sched.growth_view()["fast_reserve"], {"vms": 2, "cap": 4})

    async def test_a_reserve_of_zero_leaves_the_fast_job_and_the_warm_pair_behind_the_held_job(self):
        sched = await self.held_medium_job(fast_reserve_vms=0)
        sched.cfg.warm = {"fast": 2}
        self.deliver(3, "queued", labels=FAST, created_at=iso(2))
        await self.settle()
        self.assertEqual([kind for _name, kind in self.gh.minted], ["small"])
        self.assertEqual(sched.growth_view()["fast_reserve"], {"vms": 0, "cap": 0})


class RunnerOnlineTests(SchedulerCase):
    """An assigned runner counts as idle capacity only once GitHub lists it online."""

    async def warm_pool(self, **overrides):
        sched = self.make(**{"warm": {"small": 2}, **overrides})
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual({vm.state for vm in sched.vms}, {"assigned"})
        return sched

    async def test_a_runner_that_never_comes_online_is_replaced_and_its_registration_removed(self):
        sched = await self.warm_pool()
        dead, alive = sched.vms
        self.gh.offline_names = {dead.runner_name}
        self.clock.advance(sched.cfg.runner_never_online_s)
        for _ in range(4):
            sched.step()
            await sched.idle()
        self.assertEqual(sched.counters["runner_never_online"], 1)
        self.assertIn(dead.id, [fields["vm"] for fields in self.fcd.ops("destroy")])
        self.assertIn(101, self.gh.deleted)  # the dead runner's registration
        self.assertNotIn(dead, sched.vms)
        self.assertIn(alive, sched.vms)
        self.assertEqual(alive.state, "assigned")
        self.assertEqual(len(sched.vms), 2)  # the warm target is met again by a new VM
        self.assertEqual(len(self.fcd.ops("create")), 3)

    async def test_a_runner_that_came_online_after_the_listing_keeps_its_vm_and_its_job(self):
        # GitHub refuses to delete a runner that has a job: the registration goes first.
        sched = await self.warm_pool()
        dead, alive = sched.vms
        self.gh.offline_names = {dead.runner_name}
        self.gh.delete_errors = [GithubError(422, "runner has a job")]
        self.clock.advance(sched.cfg.runner_never_online_s)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(sched.counters["idle_runner_kept"], 1)
        self.assertEqual(self.fcd.ops("destroy"), [])
        self.assertIn(dead, sched.vms)
        self.assertEqual(dead.state, "assigned")
        self.assertFalse(dead.releasing)
        # and it is looked at again once the backoff has passed
        self.clock.advance(sched.cfg.backoff_max_s)
        for _ in range(4):
            sched.step()
            await sched.idle()
        self.assertNotIn(dead, sched.vms)
        self.assertEqual([e for e in self.events if e[0] == "delete_runner"][0], ("delete_runner", 101))

    async def test_a_runner_is_given_the_time_to_register_before_it_is_judged(self):
        sched = await self.warm_pool()
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        self.clock.advance(sched.cfg.runner_online_s - 10)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(self.gh.listed_runners, 0)
        self.assertEqual(self.fcd.ops("destroy"), [])

    async def test_a_runner_the_listing_shows_offline_for_a_while_is_never_counted_once_it_shows_online(self):
        # Once: GitHub listed every idle runner offline for ~30 s at a time while jobs still
        # reached them; one offline reading replaced 7 healthy warm VMs and turned every route off.
        sched = await self.warm_pool()
        flapping = sched.vms[0]
        self.gh.offline_names = {flapping.runner_name}
        self.clock.advance(sched.cfg.runner_online_s)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertGreater(self.gh.listed_runners, 0)  # it was looked up and read offline
        self.assertIsNone(flapping.online_t)
        self.gh.offline_names = set()
        self.clock.advance(sched.cfg.runner_check_s)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertIsNotNone(flapping.online_t)
        self.clock.advance(max(sched.cfg.runner_never_online_s, sched.cfg.orphan_s))
        for _ in range(4):
            sched.step()
            await sched.idle()
        self.assertEqual(sched.counters["runner_never_online"], 0)  # no breaker, no route-guard reason
        # The replacement made while it was doubted is a surplus idle runner now: one VM retires, as any surplus.
        self.assertEqual(len(self.fcd.ops("destroy")), 1)
        self.assertEqual([vm.state for vm in sched.vms], ["assigned", "assigned"])

    async def test_a_runner_read_offline_gets_its_replacement_at_once_and_keeps_its_vm_until_the_grace(self):
        # The warm target (and any job behind it) must not wait out runner_never_online_s for a dead runner.
        sched = await self.warm_pool()
        dead, alive = sched.vms
        self.gh.offline_names = {dead.runner_name}
        self.clock.advance(sched.cfg.runner_online_s)
        for _ in range(4):
            sched.step()
            await sched.idle()
        self.assertTrue(dead.offline_seen)
        self.assertIn(dead, sched.vms)  # not judged yet
        self.assertEqual((sched.counters["runner_never_online"], self.fcd.ops("destroy")), (0, []))
        self.assertEqual(len(self.fcd.ops("create")), 3)  # its replacement was created anyway
        self.assertEqual(len(sched.vms), 3)

    async def test_a_queued_job_behind_a_runner_read_offline_gets_a_runner_before_the_grace(self):
        sched = await self.warm_pool(warm={"small": 1})
        [dead] = sched.vms
        self.gh.offline_names = {dead.runner_name}
        sched.on_webhook("workflow_job", payload(1, "queued", created_at=iso(0)))
        self.clock.advance(sched.cfg.runner_online_s)
        for _ in range(6):
            sched.step()
            await sched.idle()
        self.assertLess(sched.cfg.runner_online_s + 6, sched.cfg.runner_never_online_s)
        fresh = [vm for vm in sched.vms if vm is not dead]
        # the job's runner and the warm target's: minted and assigned, not left ready
        self.assertEqual([vm.state for vm in fresh], ["assigned", "assigned"])
        self.assertEqual(len(self.gh.minted), 3)
        self.assertIn(dead, sched.vms)
        self.assertEqual(sched.counters["runner_never_online"], 0)

    async def test_a_runner_still_offline_is_judged_only_once_the_never_online_grace_has_passed(self):
        sched = await self.warm_pool()
        dead = sched.vms[0]
        self.gh.offline_names = {dead.runner_name}
        self.clock.advance(sched.cfg.runner_never_online_s - sched.cfg.runner_check_s)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(sched.counters["runner_never_online"], 0)
        self.assertIn(dead, sched.vms)
        self.clock.advance(sched.cfg.runner_check_s)
        for _ in range(4):
            sched.step()
            await sched.idle()
        self.assertEqual(sched.counters["runner_never_online"], 1)
        self.assertNotIn(dead, sched.vms)

    async def test_an_online_runner_is_verified_once_and_never_listed_for_again(self):
        sched = await self.warm_pool()
        self.clock.advance(sched.cfg.runner_online_s)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual([vm.online_t is not None for vm in sched.vms], [True, True])
        listed = self.gh.listed_runners
        self.clock.advance(sched.cfg.orphan_s * 5)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(self.gh.listed_runners, listed)
        self.assertEqual(self.fcd.ops("destroy"), [])

    async def test_a_runner_with_a_job_is_not_judged_by_its_registration(self):
        sched = await self.warm_pool()
        taker = sched.vms[0]
        self.gh.offline_names = {taker.runner_name}
        sched.on_webhook("workflow_job", payload(1, "queued"))
        sched.on_webhook(
            "workflow_job", payload(1, "in_progress", runner=taker.runner_name, steps=[{"started_at": iso(1)}])
        )
        self.assertEqual(taker.job_id, 1)
        self.clock.advance(sched.cfg.runner_online_s * 3)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertIn(taker, sched.vms)
        self.assertEqual(taker.job_id, 1)
        self.assertEqual(sched.counters["runner_never_online"], 0)

    async def test_a_listing_showing_a_running_jobs_runner_offline_is_stale_and_judges_nothing(self):
        # Once: GitHub listed every fc-ci runner offline, a busy one too; 12 healthy small
        # runners were counted never online and small creates backed off for an hour.
        sched = await self.warm_pool(warm={"small": 3})
        taker, *idle = sched.vms
        sched.on_webhook("workflow_job", payload(1, "queued"))
        sched.on_webhook(
            "workflow_job", payload(1, "in_progress", runner=taker.runner_name, steps=[{"started_at": iso(1)}])
        )
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        self.clock.advance(sched.cfg.runner_never_online_s)
        await sched.check_online()
        await sched.idle()
        self.assertEqual((sched.counters["online_check_stale"], sched.counters["runner_never_online"]), (1, 0))
        self.assertTrue(all(vm in sched.vms for vm in idle))
        # Once one of its runners reads online the listing is trusted: the idle runners still offline are judged.
        self.gh.offline_names = {vm.runner_name for vm in idle}
        await sched.check_online()
        await sched.idle()
        self.assertEqual((sched.counters["online_check_stale"], sched.counters["runner_never_online"]), (1, 2))

    async def test_a_failed_listing_replaces_nothing_and_is_retried(self):
        sched = await self.warm_pool()
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        real = self.gh.runners
        self.gh.runners = lambda: (_ for _ in ()).throw(GithubError(502, "bad gateway"))
        self.clock.advance(sched.cfg.runner_never_online_s)
        sched.step()
        await sched.idle()
        self.assertEqual((sched.counters["online_check_failed"], self.fcd.ops("destroy")), (1, []))
        self.gh.runners = real
        self.clock.advance(sched.cfg.runner_check_s)
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual(sched.counters["runner_never_online"], 2)

    async def test_five_never_online_vms_back_off_replacements_until_the_first_online_runner(self):
        sched = await self.warm_pool(warm={"small": 5})
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        self.clock.advance(sched.cfg.runner_never_online_s)
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            await sched.check_online()
            await sched.idle()
        events = [json.loads(line) for line in captured.getvalue().splitlines()]
        self.assertIn({"event": "never_online_backoff", "kind": "small", "count": 5,
                       "delay_s": 300.0}, events)
        self.assertEqual(sched.never_online_streak["small"], 5)
        self.assertEqual(sched.vms, [])
        failed_at = self.clock()
        self.clock.advance(299)
        sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("create")), 5)
        self.clock.advance(1)
        sched.step()
        await sched.idle()
        self.assertGreaterEqual(sched.vms[0].created_t - failed_at, 300)
        self.assertEqual(len(self.fcd.ops("create")), 6)  # one probe, not the whole warm pool
        sched.step()
        await sched.idle()
        sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("create")), 6)
        await sched.check_online()  # the replacement's runner is now listed online
        self.assertEqual(sched.never_online_streak["small"], 0)
        self.assertEqual(sched.never_online_until["small"], 0)
        sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("create")), 10)  # normal warm replenishment resumes

    async def test_never_online_backoff_doubles_to_its_configured_cap(self):
        sched = await self.warm_pool(warm={"small": 1}, never_online_threshold=1,
                                     never_online_backoff_s=10, never_online_backoff_max_s=20)
        for expected in (10, 20, 20):
            self.gh.offline_names = {vm.runner_name for vm in sched.vms}
            self.clock.advance(sched.cfg.runner_never_online_s)
            await sched.check_online()
            await sched.idle()
            self.assertEqual(sched.never_online_until["small"] - self.clock(), expected)
            self.clock.advance(expected - 1)
            sched.step()
            await sched.idle()
            self.assertEqual(sched.vms, [])
            self.clock.advance(1)
            for _ in range(3):
                sched.step()
                await sched.idle()
            self.assertEqual([vm.state for vm in sched.vms], ["assigned"])

    async def test_fast_never_online_backoff_does_not_delay_small(self):
        sched = await self.warm_pool(warm={"fast": 5})
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        self.clock.advance(sched.cfg.runner_never_online_s)
        await sched.check_online()
        await sched.idle()
        sched.cfg.warm["small"] = 1
        for _ in range(3):
            sched.step()
            await sched.idle()
        self.assertEqual([vm.kind for vm in sched.vms], ["small"])
        self.assertEqual(sched.never_online_streak["fast"], 5)
        self.assertEqual(sched.never_online_streak["small"], 0)

    async def test_a_refused_registration_delete_counts_each_never_online_vm_once(self):
        sched = await self.warm_pool(warm={"small": 1})
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        self.gh.delete_errors = [GithubError(422, "runner has a job")]
        self.clock.advance(sched.cfg.runner_never_online_s)
        await sched.check_online()
        await sched.idle()
        self.clock.advance(sched.cfg.backoff_max_s)
        await sched.check_online()
        await sched.idle()
        self.assertEqual(sched.counters["runner_never_online"], 1)
        self.assertEqual(sched.never_online_streak["small"], 1)

    def assigned_runner(self, n, assigned_t, kind="small"):
        return scheduler.Vm(id=f"v{n}", kind=kind, state="assigned", runner_name=f"r{n}", created_t=assigned_t,
                            assigned_t=assigned_t)

    async def test_runners_booting_when_the_breaker_trips_hold_one_step_not_an_escalation(self):
        # The runners already booting at the trip fail of the same cause; they are not probes.
        sched, cfg = self.sched, self.sched.cfg
        booted = self.clock() - 60
        for n in range(cfg.never_online_threshold):
            sched.runner_never_online(self.assigned_runner(n, booted), self.clock())
        tripped_at = self.clock()
        self.assertEqual((sched.never_online_delay["small"], sched.never_online_until["small"],
                          sched.never_online_hold_t["small"]), (300.0, tripped_at + 300, tripped_at))
        for n in range(30):
            self.clock.advance(5)
            sched.runner_never_online(self.assigned_runner(100 + n, booted + n), self.clock())
        self.assertEqual(sched.never_online_streak["small"], cfg.never_online_threshold + 30)
        self.assertEqual(len(sched.runner_events["small"]["runner_never_online"]), cfg.never_online_threshold + 30)
        self.assertEqual((sched.never_online_delay["small"], sched.never_online_until["small"]),
                         (300.0, tripped_at + 300))
        self.assertTrue(sched.status()["admission"]["runner_failure_hold"]["small"])  # the route guard's view

    async def test_each_failed_probe_doubles_the_hold_to_its_maximum(self):
        sched, cfg = self.sched, self.sched.cfg
        for n in range(cfg.never_online_threshold):
            sched.runner_never_online(self.assigned_runner(n, self.clock() - 60), self.clock())
        for n, expected in enumerate((600.0, 1200.0, 2400.0, 3600.0, 3600.0)):
            self.clock.advance(sched.never_online_until["small"] - self.clock())
            probe_at = self.clock()  # the hold ran out: create() starts a probe
            self.clock.advance(cfg.runner_never_online_s)
            sched.runner_never_online(self.assigned_runner(10 + n, probe_at), self.clock())
            self.assertEqual((sched.never_online_delay["small"], sched.never_online_until["small"]),
                             (expected, self.clock() + expected))
            if n == 2:
                self.assertEqual(expected, 2400.0)  # three failed probes in a row

    async def test_warm_vms_handed_out_during_a_hold_double_it_at_most_once(self):
        # The hold stops creates, not hand-outs of ready VMs: ten handed out within one runner_never_online_s window
        # during the hold all fail. The first escalates and starts a new episode; the rest were in flight for it.
        sched, cfg = self.sched, self.sched.cfg
        for n in range(cfg.never_online_threshold):
            sched.runner_never_online(self.assigned_runner(n, self.clock() - 60), self.clock())
        tripped_at = self.clock()
        handed = [tripped_at + 10 + 15 * n for n in range(10)]  # 10 s to 145 s into the hold
        for n, assigned in enumerate(handed):
            self.clock.t = assigned + cfg.runner_never_online_s
            sched.runner_never_online(self.assigned_runner(20 + n, assigned), self.clock())
        first_failed = handed[0] + cfg.runner_never_online_s
        self.assertEqual((sched.never_online_delay["small"], sched.never_online_until["small"],
                          sched.never_online_hold_t["small"]), (600.0, first_failed + 600, first_failed))

    async def test_a_probe_coming_online_clears_the_breaker_and_its_episode(self):
        sched, cfg = self.sched, self.sched.cfg
        for n in range(cfg.never_online_threshold):
            sched.runner_never_online(self.assigned_runner(n, self.clock() - 60), self.clock())
        self.clock.advance(300)
        probe = self.assigned_runner(50, self.clock())
        self.clock.advance(30)
        sched.runner_online(probe, self.clock())
        self.assertEqual((sched.never_online_streak["small"], sched.never_online_until["small"],
                          sched.never_online_delay["small"], sched.never_online_hold_t["small"]), (0, 0.0, 0.0, 0.0))
        # A late in-flight failure afterwards starts counting a new streak; it does not resume the old episode.
        sched.runner_never_online(self.assigned_runner(51, self.clock() - 600), self.clock())
        self.assertEqual((sched.never_online_streak["small"], sched.never_online_until["small"]), (1, 0.0))

    async def test_dec_2_replay_serves_the_small_class_again_minutes_after_github_recovers(self):
        # Once about 40 small runners booting from 03:15 never came online, judged one by one until 03:29
        # (ten never_online_backoff lines from 03:19). The old escalation reached 3600 s at 03:28 and held the
        # class until 04:28. GitHub recovered by 03:40.
        sched, cfg = self.sched, self.sched.cfg
        three = self.clock()  # stands for 03:00 UTC
        at = lambda hh, mm, ss=0: three + (hh - 3) * 3600 + mm * 60 + ss
        self.clock.t = at(3, 15)
        judged = [at(3, 19) + i * 600 / 39 for i in range(40)]  # 03:19 .. 03:29
        hold_t = None
        for n, when in enumerate(judged):
            self.clock.t = when
            # Booting before the trip; the judgement lags runner_never_online_s by the check cadence and retries.
            assigned = min(when - cfg.runner_never_online_s, at(3, 19) - 1)
            sched.runner_never_online(self.assigned_runner(n, assigned), self.clock())
            hold_t = hold_t or sched.never_online_hold_t["small"] or None
            self.assertEqual(sched.never_online_delay["small"], 300.0 if hold_t else 0.0)
        self.assertLessEqual(sched.never_online_until["small"], at(3, 34, 1))
        self.clock.t = sched.never_online_until["small"]
        probe = self.assigned_runner(99, self.clock())  # the hold ran out: one probe
        self.clock.t = at(3, 40)
        sched.runner_online(probe, self.clock())
        self.assertEqual((sched.never_online_streak["small"], sched.never_online_until["small"]), (0, 0.0))
        self.assertFalse(sched.status()["admission"]["runner_failure_hold"]["small"])
        self.assertLess(sched.never_online_until["small"], at(3, 45))  # serving by 03:45, not 04:28

    async def full_medium_runners(self, count):
        from route_guard_test import FakeGithub as GuardGithub, Token

        sched = self.sched
        sched.poll_at = float("inf")
        cfg = route_guard.Config(repo="o/r", app={}, root=self.tmp, status_url="unused",
                                 enabled=True, classes=LINUX, restore_after_s=0, routes=GUARD_ROUTES)
        variables = GuardGithub()
        states = []
        guard = route_guard.Guard(
            cfg, route_guard.Variables("o/r", Token(), variables, routes=GUARD_ROUTES), clock=self.clock,
            scheduler_probe=lambda: (json.loads(json.dumps(sched.status())), None),
            fcd_probe=lambda: None, public_probe=lambda: (False, "healthy"),
        )
        guard.save_state = states.append
        guard.tick()
        self.assertEqual(guard.desired, "on")
        self.assertTrue(all(guard.routes.values()))

        self.host.snap["mem_psi"] = 99.0
        for identifier in range(1, count + 1):
            self.deliver(identifier, "queued", labels=MEDIUM)
        self.clock.advance(cfg.queued_unserved_s + 1)
        await self.settle()
        self.assertEqual(sched.last_capacity_refusal, ("memory_pressure", self.clock()))
        self.assertEqual(self.fcd.ops("create"), [])
        guard.tick()
        self.assertEqual(set(guard.full), {"medium"})
        self.assertEqual(guard.desired, "on")
        self.assertEqual(guard.routes["RUNNER_LINUX_X64_MEDIUM"], route_value("medium"))
        self.assertEqual(guard.routes["RUNNER_LINUX_X64_SMALL"], route_value("small"))

        self.host.snap["mem_psi"] = 0.0
        await self.settle()
        self.assertEqual(len(sched.vms), count)
        self.assertTrue(all((vm.kind, vm.state, vm.online_t) == ("medium", "assigned", None) for vm in sched.vms))
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        return guard, states

    async def test_runner_failure_hold_uses_the_configured_breaker_threshold(self):
        for threshold in (2, 5, 8):
            self.sched.cfg.never_online_threshold = threshold
            for failures in (0, threshold - 1, threshold):
                with self.subTest(threshold=threshold, failures=failures):
                    self.sched.never_online_streak["medium"] = failures
                    hold = self.sched.status()["admission"]["runner_failure_hold"]
                    self.assertEqual({kind for kind, held in hold.items() if held},
                                     {"medium"} if failures == threshold else set())

    async def test_one_overdue_runner_and_an_online_sibling_keep_a_resource_backlog_as_capacity(self):
        guard, states = await self.full_medium_runners(2)
        sched, cfg = self.sched, guard.cfg
        dead, alive = sched.vms
        self.gh.offline_names = {dead.runner_name}
        self.gh.delete_errors = [GithubError(403, "registration deletion forbidden")]
        self.clock.advance(max(cfg.capacity_restore_s, sched.cfg.runner_never_online_s) + 1)
        await sched.check_online()
        await sched.idle()
        self.assertEqual(dead.state, "assigned")
        self.assertIsNone(dead.online_t)
        self.assertGreater(dead.retry_at, self.clock())
        self.assertIsNotNone(alive.online_t)
        self.assertEqual(sched.never_online_streak["medium"], 0)
        status = json.loads(json.dumps(sched.status()))
        queue = status["queue"]["medium"]
        self.assertEqual(queue["unserved"], 1)
        self.assertGreater(queue["oldest_never_online_s"], cfg.queued_unserved_s)
        self.assertEqual(status["runner_health_windows"]["300"]["medium"],
                         {"runner_never_online": 1, "job_bound": 0})
        self.assertEqual(status["admission"]["blocked_until"]["medium"], 0)
        self.assertEqual(status["admission"]["no_create_until"]["medium"], 0)
        self.assertIs(status["admission"]["runner_failure_hold"]["medium"], False)
        self.assertGreater(status["now"] - status["admission"]["last_capacity_refusal"][1], cfg.capacity_restore_s)
        guard.tick()
        self.assertEqual(guard.desired, "on")
        self.assertEqual(set(guard.full), {"medium"})
        self.assertEqual(guard.routes["RUNNER_LINUX_X64_SMALL"], route_value("small"))
        self.assertEqual(guard.routes["RUNNER_LINUX_X64_MEDIUM"], route_value("medium"))
        self.assertEqual(states[-1]["reasons"], [])

        self.gh.offline_names.clear()
        await sched.check_online()
        self.assertIsNotNone(dead.online_t)
        recovered = json.loads(json.dumps(sched.status()))
        self.assertIsNone(recovered["queue"]["medium"]["oldest_never_online_s"])
        self.assertIs(recovered["admission"]["runner_failure_hold"]["medium"], False)
        self.assertFalse(sched.tasks)

    async def test_one_never_online_runner_during_a_resource_backlog_keeps_all_routes_on(self):
        guard, states = await self.full_medium_runners(1)
        sched, cfg = self.sched, guard.cfg
        vm = self.only_vm()
        self.gh.delete_errors = [GithubError(403, "registration deletion forbidden")]
        self.clock.advance(max(cfg.capacity_restore_s, sched.cfg.runner_never_online_s) + 1)
        await sched.check_online()
        await sched.idle()
        self.assertEqual(vm.state, "assigned")
        self.assertGreater(vm.retry_at, self.clock())
        self.assertIn(vm.id, self.fcd.vms)
        self.assertEqual(self.gh.deleted, [])
        sched.plan(self.clock())
        self.assertEqual(sched.last_decision["creates"], [])
        self.assertEqual(len(self.fcd.ops("create")), 1)

        status = json.loads(json.dumps(sched.status()))
        queue = status["queue"]["medium"]
        self.assertEqual(queue["unserved"], 1)
        self.assertGreater(queue["oldest_never_online_s"], cfg.queued_unserved_s)
        self.assertGreater(status["now"] - status["admission"]["last_capacity_refusal"][1], cfg.capacity_restore_s)
        health = status["runner_health_windows"]["300"]["medium"]
        self.assertEqual(health, {"runner_never_online": 1, "job_bound": 0})
        self.assertLess(health["runner_never_online"], cfg.never_online_min_samples)
        self.assertEqual(status["admission"]["blocked_until"]["medium"], 0)
        self.assertEqual(status["admission"]["no_create_until"]["medium"], 0)
        self.assertIs(status["admission"]["runner_failure_hold"]["medium"], False)

        guard.tick()
        self.assertEqual(guard.desired, "on")
        self.assertEqual(set(guard.full), {"medium"})
        self.assertEqual(guard.routes["RUNNER_LINUX_X64_SMALL"], route_value("small"))
        self.assertEqual(guard.routes["RUNNER_LINUX_X64_MEDIUM"], route_value("medium"))
        self.assertEqual(states[-1]["reasons"], [])
        self.assertFalse(sched.tasks)

    async def test_a_resource_backlog_does_not_hide_never_online_failures_after_all_vms_are_forgotten(self):
        guard, states = await self.full_medium_runners(5)
        sched, cfg = self.sched, guard.cfg
        self.clock.advance(max(cfg.capacity_restore_s, sched.cfg.runner_never_online_s) + 1)
        await sched.check_online()
        await sched.idle()
        self.assertEqual(sched.vms, [])
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(len(self.gh.deleted), 5)
        self.assertEqual(len(self.fcd.ops("destroy")), 5)
        self.assertGreater(sched.never_online_until["medium"], self.clock())
        sched.plan(self.clock())
        self.assertEqual(sched.last_decision["creates"], [])
        self.assertEqual(len(self.fcd.ops("create")), 5)

        status = json.loads(json.dumps(sched.status()))
        queue = status["queue"]["medium"]
        self.assertEqual(queue["unserved"], 5)
        self.assertIsNone(queue["oldest_never_online_s"])
        self.assertGreater(queue["oldest_unserved_s"], cfg.queued_unserved_s)
        self.assertGreater(status["now"] - status["admission"]["last_capacity_refusal"][1], cfg.capacity_restore_s)
        health = status["runner_health_windows"]["300"]["medium"]
        self.assertEqual(health, {"runner_never_online": 5, "job_bound": 0})
        self.assertLess(health["runner_never_online"], cfg.never_online_min_samples)
        self.assertEqual(status["admission"]["blocked_until"]["medium"], 0)
        self.assertEqual(status["admission"]["no_create_until"]["medium"], 0)
        self.assertIs(status["admission"]["runner_failure_hold"]["medium"], True)

        guard.tick()
        self.assertEqual(guard.desired, "off")
        self.assertEqual(guard.routes, dict.fromkeys(GUARD_ROUTES))
        self.assertEqual(states[-1]["reasons"], [f"queued_unserved:medium:{queue['oldest_unserved_s']:.0f}s"])
        self.assertFalse(sched.tasks)

    async def test_a_bound_job_resets_the_never_online_streak(self):
        sched = await self.warm_pool(warm={"small": 2}, never_online_threshold=1)
        dead = sched.vms[0]
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        self.clock.advance(sched.cfg.runner_never_online_s)
        self.gh.delete_errors = [GithubError(422, "runner has a job")]
        await sched.check_online()
        await sched.idle()
        self.assertGreater(sched.never_online_until["small"], self.clock())
        self.assertIs(sched.status()["admission"]["runner_failure_hold"]["small"], True)
        sched.on_webhook("workflow_job", payload(1, "in_progress", runner=dead.runner_name,
                                                  steps=[{"started_at": iso(1)}]))
        self.assertEqual(sched.never_online_streak["small"], 0)
        self.assertEqual(sched.never_online_until["small"], 0)
        self.assertIs(sched.status()["admission"]["runner_failure_hold"]["small"], False)

    async def test_six_never_online_vms_publish_the_health_reason_the_guard_consumes(self):
        sched = await self.warm_pool(warm={"small": 6})
        self.gh.offline_names = {vm.runner_name for vm in sched.vms}
        self.clock.advance(sched.cfg.runner_never_online_s)
        await sched.check_online()
        await sched.idle()
        cfg = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        self.assertEqual(route_guard.judge(cfg, sched.status()),
                         ([], ["runners_never_online:small:n=6"]))

    async def test_runner_health_windows_count_failures_and_bound_jobs_once_per_class(self):
        sched = await self.warm_pool()
        dead, alive = sched.vms
        self.gh.offline_names = {dead.runner_name}
        self.clock.advance(sched.cfg.runner_never_online_s)
        await sched.check_online()
        await sched.idle()
        sched.on_webhook("workflow_job", payload(1, "in_progress", runner=alive.runner_name,
                                                  steps=[{"started_at": iso(1)}]))
        sched.on_webhook("workflow_job", payload(1, "in_progress", runner=alive.runner_name))
        window = sched.status()["runner_health_windows"]["300"]
        self.assertEqual(window["small"], {"runner_never_online": 1, "job_bound": 1})
        self.assertEqual(window["fast"], {"runner_never_online": 0, "job_bound": 0})
        self.clock.advance(300)
        self.assertEqual(sched.status()["runner_health_windows"]["300"]["small"], window["small"])
        self.clock.advance(1)
        self.assertEqual(sched.status()["runner_health_windows"]["300"]["small"],
                         {"runner_never_online": 0, "job_bound": 0})
        self.assertEqual(sched.status()["runner_health_windows"]["600"]["small"], window["small"])
        self.clock.advance(86400)
        sched.status()
        self.assertTrue(all(not times for events in sched.runner_events.values() for times in events.values()))


class LateWebhookTests(SchedulerCase):
    """GitHub's webhooks can arrive minutes late; a late "queued" says nothing about now."""

    def late_queued(self, job_id=1, age=600):
        self.clock.advance(age)
        return payload(job_id, "queued", created_at=iso(0))

    async def test_a_queued_webhook_for_a_job_that_has_since_finished_makes_no_demand(self):
        sched = self.make()
        self.gh.jobs[1] = {**scheduler.parse_job(payload(1, "completed", conclusion="success")["workflow_job"]), "head_repo": REPO}
        sched.on_webhook("workflow_job", self.late_queued())
        await sched.idle()
        sched.step()
        await sched.idle()
        self.assertEqual((sched.jobs[1].status, sched.demand("small"), sched.counters["webhook_stale"]), ("completed", 0, 1))
        self.assertEqual(self.fcd.ops("create"), [])

    async def test_a_late_queued_webhook_for_a_job_still_waiting_is_served(self):
        sched = self.make()
        self.gh.jobs[1] = {**scheduler.parse_job(payload(1, "queued", created_at=iso(0))["workflow_job"]), "head_repo": REPO}
        sched.on_webhook("workflow_job", self.late_queued())
        for _ in range(3):
            await sched.idle()
            sched.step()
        await sched.idle()
        self.assertEqual(len(self.fcd.ops("create")), 1)

    async def test_a_prompt_queued_webhook_is_taken_at_its_word_without_a_lookup(self):
        sched = self.make()
        self.clock.advance(3)
        sched.on_webhook("workflow_job", payload(1, "queued", created_at=iso(3)))
        self.assertEqual((sched.jobs[1].status, sched.counters["webhook_stale"]), ("queued", 0))

    async def test_a_job_github_no_longer_knows_is_dropped_and_a_failed_lookup_keeps_the_webhook(self):
        sched = self.make()
        sched.on_webhook("workflow_job", self.late_queued(1))  # FakeGithub.job: no such job
        await sched.idle()
        self.assertNotIn(1, sched.jobs)
        real = self.gh.job
        self.gh.job = lambda job_id: (_ for _ in ()).throw(GithubError(502, "bad gateway"))
        sched.on_webhook("workflow_job", payload(2, "queued", created_at=iso(0)))
        await sched.idle()
        self.assertEqual(sched.jobs[2].status, "queued")
        self.gh.job = real


class HeldJobTests(SchedulerCase):
    """GitHub holds a job back from every runner while it waits in a job-level concurrency group
    ("pending"; `queue: max` keeps a line) or for an environment approval ("waiting"). It says
    nothing until it lets the job go, and then sends "queued" with the job's creation time
    (2026-11-12: Terminal Delivery's admit jobs waited 358-546 s in line behind each other, each
    starting 2 s after the one before finished, and the route guard read slow_start p95=516s)."""

    def held(self, job_id, status="pending", **extra):
        return {**scheduler.parse_job(payload(job_id, status, **extra)["workflow_job"]), "head_repo": REPO}

    def window(self):
        return self.sched.status()["latency_windows"]["600"]

    async def test_a_job_held_in_a_concurrency_group_is_not_demand(self):
        self.gh.active = [self.held(1)]
        await self.sched.reconcile()
        await self.settle()
        self.assertEqual((self.sched.jobs[1].status, self.sched.demand("small")), ("pending", 0))
        self.assertEqual(self.fcd.ops("create"), [])
        self.assertEqual(self.sched.status()["queue"]["small"]["oldest_unserved_s"], None)

    async def test_the_wait_of_a_job_let_go_late_counts_from_its_release_not_its_creation(self):
        # The incident: created at T0, held 500 s, let go; GitHub hands it to a warm runner at once
        # and sends "queued" 2 s after the start, "in_progress" 0.2 s after that. The "queued" is
        # stale, so the job is read again, and the in_progress delivery arrives before that read.
        self.clock.advance(502)
        started = int(self.clock() - T0) - 2
        steps = [{"started_at": iso(started)}]
        self.gh.jobs[1] = self.held(1, "in_progress", steps=steps)
        self.deliver(1, "queued")
        self.deliver(1, "in_progress", steps=steps)
        await self.settle()
        job = self.sched.jobs[1]
        self.assertEqual((job.created_at, job.released_at, job.queued_at), (T0, self.clock(), T0 + started))
        self.assertEqual((self.window()["count"], self.window()["max"]), (1, 0.0))
        self.assertEqual(self.sched.counters["jobs_released"], 1)

    async def test_a_job_first_seen_started_then_let_go_has_its_wait_corrected(self):
        # The poll can see the started job before the "queued" delivery arrives.
        self.clock.advance(500)
        steps = [{"started_at": iso(499)}]
        self.deliver(1, "in_progress", steps=steps)
        self.assertEqual(self.window()["max"], 499.0)
        self.clock.advance(2)
        self.gh.jobs[1] = self.held(1, "in_progress", steps=steps)
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual((self.window()["count"], self.window()["max"]), (1, 0.0))

    async def test_a_job_seen_held_and_then_queued_waits_from_then_and_is_served(self):
        self.gh.active = [self.held(1)]
        await self.sched.reconcile()
        await self.settle()
        self.clock.advance(400)
        self.gh.active = [self.held(1, "queued")]
        let_go = self.clock()
        await self.sched.reconcile()
        job = self.sched.jobs[1]
        self.assertEqual((job.status, job.queued_at, self.sched.demand("small")), ("queued", let_go, 1))
        await self.settle()
        self.assertEqual(len(self.fcd.ops("create")), 1)
        vm = self.only_vm()
        self.clock.advance(5)
        first = int(self.clock() - T0) - 1
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success",
                     completed_at=iso(first + 1), steps=[{"started_at": iso(first)}])  # fmt: skip
        await self.settle()
        [row] = [json.loads(line) for line in self.rows]
        self.assertEqual((row["t"]["created"], row["t"]["queued"]), (T0, let_go))
        self.assertEqual(row["span_s"]["queued_to_first_step"], T0 + first - let_go)
        self.assertLess(row["span_s"]["queued_to_first_step"], 30)  # not the 400 s it was held

    async def test_a_late_delivery_for_a_job_seen_waiting_for_a_runner_keeps_its_whole_wait(self):
        # Webhooks can be minutes late; the poll saw this job queued, so its wait is the server's.
        self.deliver(1, "queued")
        self.clock.advance(300)
        self.gh.jobs[1] = self.held(1, "queued")
        self.deliver(1, "queued")
        await self.settle()
        self.assertIsNone(self.sched.jobs[1].released_at)
        self.assertEqual(self.sched.jobs[1].queued_at, T0)
        self.start(1, 300)
        self.assertEqual(self.window()["max"], 300.0)

    async def test_a_queued_delivery_long_after_the_start_is_late_not_a_release(self):
        self.clock.advance(500)
        steps = [{"started_at": iso(499)}]
        self.deliver(1, "in_progress", steps=steps)
        self.clock.advance(self.sched.cfg.webhook_stale_s + 60)
        self.gh.jobs[1] = self.held(1, "in_progress", steps=steps)
        self.deliver(1, "queued")
        await self.settle()
        self.assertIsNone(self.sched.jobs[1].released_at)
        self.assertEqual(self.window()["max"], 499.0)

    def start(self, job_id, first, **kwargs):
        self.deliver(job_id, "in_progress", steps=[{"started_at": iso(first)}], **kwargs)


class PollDemandTests(SchedulerCase):
    """Webhooks can be minutes late: the repository's runs are listed and the jobs of the ones that
    may hold a server job are read directly."""

    def record(self, job_id, status="queued", labels=SMALL, run_id=7, **extra):
        rec = scheduler.parse_job(payload(job_id, status, labels=labels, run_id=run_id, **extra)["workflow_job"])
        return {**rec, "path": self.paths.get(run_id)}

    def a_run(self, run_id, path=".github/workflows/ci.yml", status="in_progress", updated="a", age=0, attempt=1):
        self.paths[run_id] = path
        return {
            "id": run_id, "run_attempt": attempt, "status": status, "path": path,
            "created_at": iso(self.clock() - T0 - age), "updated_at": updated,
            "head_repository": {"full_name": REPO},
        }  # fmt: skip

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.paths = {}

    async def poll(self, sched, advance=0.0):
        self.clock.advance(advance)
        sched.step()
        await sched.idle()

    async def test_a_server_job_in_a_workflow_nobody_named_is_served_without_any_webhook(self):
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1), self.record(2), self.record(3, labels=["ubuntu-24.04"])]
        for _ in range(4):
            await self.poll(sched)
        self.assertEqual(sorted(j.id for j in sched.jobs.values()), [1, 2])  # the hosted job is not ours
        self.assertEqual(len(self.fcd.ops("create")), 2)
        self.assertEqual(sched.counters["webhooks"], 0)
        self.assertEqual(sched.counters["ignored_label_mismatch"], 0)
        self.assertIn(".github/workflows/ci.yml", sched.server_paths)

    async def test_a_run_whose_jobs_were_read_is_read_again_only_when_it_changes(self):
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1)]
        await self.poll(sched)
        for _ in range(3):
            await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(self.gh.job_reads, [7])
        self.gh.active_run_list = [self.a_run(7, updated="b")]
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(self.gh.job_reads, [7, 7])

    async def test_a_held_job_the_poll_sees_let_go_waits_from_its_release_not_its_creation(self):
        # Its run is "pending" while GitHub holds it; once let go the run is in progress and the poll
        # can read the job queued before GitHub's stale "queued" delivery arrives.
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7, status="pending")]
        self.gh.run_records[7] = [self.record(1, "pending")]
        await self.poll(sched)
        self.assertEqual((sched.jobs[1].status, sched.demand("small")), ("pending", 0))
        self.clock.advance(500)
        self.gh.active_run_list = [self.a_run(7, updated="b", age=500)]
        self.gh.run_records[7] = [self.record(1)]
        let_go = self.clock()
        await self.poll(sched)
        self.assertEqual((sched.jobs[1].status, sched.jobs[1].queued_at, sched.demand("small")), ("queued", let_go, 1))
        self.assertLess(sched.status()["queue"]["small"]["oldest_s"], 30)
        self.gh.jobs[1] = {**self.record(1), "head_repo": REPO}
        sched.on_webhook("workflow_job", payload(1, "queued"))  # the stale delivery changes nothing
        await sched.idle()
        self.assertEqual((sched.jobs[1].queued_at, sched.counters["jobs_released"]), (let_go, 1))

    async def test_a_young_held_run_is_read_again_though_it_has_not_changed(self):
        # A held run's job can be created after the run's first read, and the run does not change while
        # GitHub holds the job: it must be seen held before it is let go.
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7, status="pending")]
        await self.poll(sched)
        self.gh.run_records[7] = [self.record(1, "pending")]
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(self.gh.job_reads, [7, 7])
        self.assertEqual(sched.jobs[1].status, "pending")
        await self.poll(sched, advance=sched.cfg.poll_young_s)  # old now: only a change makes it read again
        reads = len(self.gh.job_reads)
        for _ in range(3):
            await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(len(self.gh.job_reads), reads)

    async def test_a_changed_run_is_not_read_more_often_than_the_rescan_interval(self):
        sched = self.make(poll_s=0.1, poll_rescan_s=5)
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1, "in_progress", runner="fc-ci-x")]  # no VM, so the fake clock stays put
        await self.poll(sched)
        self.gh.active_run_list = [self.a_run(7, updated="b")]
        await self.poll(sched, advance=1)
        self.assertEqual(self.gh.job_reads, [7])
        await self.poll(sched, advance=5)
        self.assertEqual(self.gh.job_reads, [7, 7])

    async def test_a_young_run_of_an_unknown_workflow_is_watched_as_it_changes_an_old_one_is_not(self):
        sched = self.make()
        young, old = self.a_run(7, age=10), self.a_run(8, path=".github/workflows/deploy.yml", age=sched.cfg.poll_young_s + 60)
        self.gh.active_run_list = [young, old]
        await self.poll(sched)
        self.assertEqual(sorted(self.gh.job_reads), [7, 8])  # first sight of each
        self.gh.active_run_list = [{**young, "updated_at": "b"}, {**old, "updated_at": "b"}]
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(sorted(self.gh.job_reads), [7, 7, 8])  # a hosted first stage may be followed by server jobs

    async def test_a_known_server_workflow_is_watched_however_old_the_run(self):
        sched = self.make(poll_workflows=["server-jobs.yml"])
        path = ".github/workflows/server-jobs.yml"
        old = self.a_run(7, path=path, age=3600)
        self.gh.active_run_list = [old]
        await self.poll(sched)
        self.gh.active_run_list = [{**old, "updated_at": "b"}]
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(self.gh.job_reads, [7, 7])

    async def test_a_rerun_is_a_new_run_and_a_finished_run_is_forgotten(self):
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7)]
        await self.poll(sched)
        self.gh.active_run_list = [self.a_run(7, attempt=2)]
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(self.gh.job_reads, [7, 7])
        self.gh.active_run_list = []
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(sched.runs_seen, {})

    async def test_runs_that_may_hold_server_jobs_are_read_first_when_there_are_more_than_the_cap(self):
        sched = self.make(poll_scan_cap=2, poll_workflows=["server-jobs.yml"])
        burst = self.a_run(9, path=".github/workflows/server-jobs.yml", age=50)
        self.gh.active_run_list = [self.a_run(7, age=1), self.a_run(8, age=2), burst]
        await self.poll(sched)
        self.assertEqual(sorted(self.gh.job_reads), [7, 9])  # the known workflow, then the newest
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(sorted(self.gh.job_reads), [7, 8, 9])  # the rest on the next poll

    async def test_a_job_the_webhook_already_reported_is_not_counted_twice(self):
        sched = self.make()
        sched.on_webhook("workflow_job", payload(1, "queued"))
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1)]
        for _ in range(4):
            await self.poll(sched)
        self.assertEqual(len(sched.jobs), 1)
        self.assertEqual(len(self.fcd.ops("create")), 1)

    async def test_a_late_queued_webhook_does_not_move_a_listed_job_backwards(self):
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1, "in_progress", runner="fc-ci-x")]
        await self.poll(sched)
        sched.on_webhook("workflow_job", payload(1, "queued"))  # ten minutes late
        self.assertEqual(sched.jobs[1].status, "in_progress")
        self.assertEqual(sched.demand("small"), 0)

    async def test_the_next_look_is_quick_while_a_server_job_is_pending_and_slow_otherwise(self):
        sched = self.make()
        await self.poll(sched)
        self.assertEqual(self.gh.poll_calls, 1)
        await self.poll(sched, advance=sched.cfg.poll_busy_s)
        self.assertEqual(self.gh.poll_calls, 1)  # nothing is going: wait the long interval
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1)]
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(self.gh.poll_calls, 2)
        await self.poll(sched, advance=sched.cfg.poll_busy_s)  # a job is queued: look again at once
        self.assertEqual(self.gh.poll_calls, 3)

    async def test_running_jobs_alone_do_not_speed_the_polling_up_but_a_brand_new_server_run_does(self):
        sched = self.make(poll_workflows=["server-jobs.yml"])
        burst = ".github/workflows/server-jobs.yml"
        self.gh.active_run_list = [self.a_run(7, age=600)]
        self.gh.run_records[7] = [self.record(1, "in_progress", runner="fc-ci-x")]
        await self.poll(sched)
        await self.poll(sched, advance=sched.cfg.poll_busy_s)
        self.assertEqual(self.gh.poll_calls, 1)  # a job is running, none waits: the long interval
        self.gh.active_run_list = [self.a_run(8, path=burst, age=1)]
        await self.poll(sched, advance=sched.cfg.poll_s)
        await self.poll(sched, advance=sched.cfg.poll_busy_s)
        self.assertEqual(self.gh.poll_calls, 3)  # its jobs are about to appear
        self.gh.active_run_list = [self.a_run(8, path=burst, age=sched.cfg.poll_hot_s + 5)]
        await self.poll(sched, advance=sched.cfg.poll_busy_s)
        await self.poll(sched, advance=sched.cfg.poll_busy_s)
        self.assertEqual(self.gh.poll_calls, 4)  # older: back to the long interval

    async def test_a_nearly_spent_rate_limit_slows_the_polling_down(self):
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1)]
        self.gh.rate_remaining = sched.cfg.poll_rate_floor - 1
        await self.poll(sched)
        await self.poll(sched, advance=sched.cfg.poll_busy_s)
        self.assertEqual(self.gh.poll_calls, 1)
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual(self.gh.poll_calls, 2)

    async def test_a_failed_listing_is_counted_and_tried_again(self):
        sched = self.make()
        self.gh.poll_errors = [GithubError(502, "bad gateway")]
        self.gh.active_run_list = [self.a_run(7)]
        self.gh.run_records[7] = [self.record(1)]
        await self.poll(sched)
        self.assertEqual((sched.counters["poll_failed"], len(sched.jobs)), (1, 0))
        await self.poll(sched, advance=sched.cfg.poll_s)
        self.assertEqual((sched.counters["polls"], len(sched.jobs)), (1, 1))

    async def test_one_run_whose_jobs_cannot_be_read_does_not_hide_the_others(self):
        sched = self.make()
        self.gh.active_run_list = [self.a_run(7), self.a_run(8)]
        self.gh.run_records[8] = [self.record(2, run_id=8)]
        real = self.gh.run_jobs

        def run_jobs(run):
            if run["id"] == 7:
                raise GithubError(502, "bad gateway")
            return real(run)

        self.gh.run_jobs = run_jobs
        await self.poll(sched)
        self.assertEqual((sorted(sched.jobs), sched.counters["poll_run_failed"]), ([2], 1))
        self.assertNotIn((7, 1), sched.runs_seen)  # tried again next time


class ReconcileTests(SchedulerCase):
    def listed(self, job_id, status="queued", **kwargs):
        rec = scheduler.parse_job(payload(job_id, status, **kwargs)["workflow_job"], {
            "head_repository": {"full_name": REPO}
        })  # fmt: skip
        return rec

    async def test_a_missed_webhook_is_picked_up_by_the_full_listing(self):
        self.gh.active = [self.listed(job_id) for job_id in (1, 2, 3)]
        self.sched.reconcile_at = 0
        await self.settle()
        self.assertEqual(self.gh.active_calls, 1)
        self.assertEqual(len(self.fcd.ops("create")), 3)
        self.assertEqual(len(self.gh.minted), 3)
        self.assertEqual([vm.state for vm in self.sched.vms], ["assigned"] * 3)

    async def test_the_listing_repeats_on_its_interval_and_not_before(self):
        self.sched.reconcile_at = 0
        await self.settle()
        self.assertEqual(self.gh.active_calls, 1)
        self.clock.advance(self.sched.cfg.reconcile_s - 1)
        await self.settle()
        self.assertEqual(self.gh.active_calls, 1)
        self.clock.advance(1)
        await self.settle()
        self.assertEqual(self.gh.active_calls, 2)

    async def test_a_job_that_finished_while_webhooks_were_lost_is_closed_out(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name)
        self.gh.active = []  # the run is no longer listed: it has finished
        self.gh.jobs[1] = self.listed(
            1, "completed", runner=vm.runner_name, conclusion="success",
            completed_at=iso(30), steps=[{"started_at": iso(10)}],
        )  # fmt: skip
        self.sched.reconcile_at = 0
        await self.settle()
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(len(self.rows), 1)

    async def test_a_listed_job_of_a_fork_run_creates_no_demand(self):
        rec = self.listed(1)
        rec["head_repo"] = "stranger/widgets"
        self.gh.active = [rec]
        self.sched.reconcile_at = 0
        await self.settle()
        self.assertEqual(self.fcd.ops("create"), [])
        self.assertEqual(self.gh.minted, [])

    async def test_offline_registrations_of_vms_that_are_gone_are_swept(self):
        await self.sched.sample()  # fcd's view must be known before judging a runner
        keep = "fc-ci-" + f"{9:032x}"
        self.fcd.vms[f"{9:032x}"] = {"class": "small", "state": "assigned"}
        await self.sched.sample()
        self.gh.registered = [
            {"id": 1, "name": "fc-ci-" + "a" * 32, "status": "offline", "busy": False},
            {"id": 2, "name": keep, "status": "offline", "busy": False},  # its VM exists
            {"id": 3, "name": "fc-ci-" + "b" * 32, "status": "online", "busy": False},
            {"id": 4, "name": "someone-elses", "status": "offline", "busy": False},
        ]
        self.sched.reconcile_at = 0
        await self.settle()
        self.assertEqual(self.gh.deleted, [1])


class ReconcileRetryTests(SchedulerCase):
    """The real GitHub client behind the scheduler, answering from a fake network, so a response
    cut off mid-body is the exception the standard library raises for it."""

    RUN = {"id": 7, "name": "CI", "head_repository": {"full_name": REPO}}

    def network(self, queued):
        """`queued`: what each try of the queued runs list gets (the last answer repeats). Every
        other page GitHub is asked for answers normally: no other run, one queued job, no runner."""
        self.sent, self.sleeps, queued = [], [], list(queued)
        job = payload(1, "queued")["workflow_job"]

        def opener(request, timeout):
            path = request.full_url.split("api.github.com")[1]
            self.sent.append(path)
            if "status=queued" in path:
                return queued.pop(0) if len(queued) > 1 else queued[0]
            if "/jobs" in path:
                return FakeResponse({"jobs": [job]})
            if "/actions/runners" in path:
                return FakeResponse({"runners": []})
            return FakeResponse({"workflow_runs": []})

        github = scheduler.GitHub(self.sched.cfg, opener=opener, sleep=self.sleeps.append)
        github.token = types.SimpleNamespace(get=lambda: "ghs_SECRET", expires_at=1)
        self.sched.github = github

    def listing(self):
        return FakeResponse({"workflow_runs": [self.RUN]})

    async def reconcile_logged(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            await self.sched.reconcile()
        events = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
        return events, err.getvalue()

    async def test_a_runs_list_cut_off_on_the_first_try_still_completes_the_reconcile(self):
        self.network([Truncated({"workflow_runs": [self.RUN]}), self.listing()])
        self.assertIsNone(self.sched.reconciled_at)
        events, _ = await self.reconcile_logged()
        self.assertEqual(self.sched.reconciled_at, self.clock())
        self.assertEqual(self.sched.counters["reconciles"], 1)
        self.assertEqual(self.sched.counters["reconcile_failed"], 0)
        self.assertIn(1, self.sched.jobs)  # the listing's job was adopted
        self.assertEqual(self.sleeps, [0.5])
        [retry] = [e for e in events if e["event"] == "github_retry"]
        self.assertEqual(retry["path"], f"/repos/{REPO}/actions/runs?status=queued&per_page=30&page=1")
        self.assertEqual(self.sent.count(retry["path"]), 2)

    async def test_a_page_that_fails_on_every_try_fails_the_reconcile_and_the_timestamp_stays(self):
        self.network([self.listing()])
        await self.sched.reconcile()
        good = self.sched.reconciled_at
        self.assertEqual(good, self.clock())
        self.network([Truncated({"workflow_runs": [self.RUN]})])
        self.clock.advance(300)
        events, text = await self.reconcile_logged()
        self.assertEqual(self.sched.reconciled_at, good)
        self.assertEqual(self.sched.counters["reconciles"], 1)
        self.assertEqual(self.sched.counters["reconcile_failed"], 1)
        path = f"/repos/{REPO}/actions/runs?status=queued&per_page=30&page=1"
        self.assertEqual(self.sent, [path] * self.sched.cfg.github_attempts)
        self.assertEqual(self.sleeps, [0.5, 1.0, 2.0])
        [failed] = [e for e in events if e["event"] == "reconcile_failed"]
        self.assertEqual(failed["path"], path)
        self.assertIn("IncompleteRead", failed["detail"])
        self.assertEqual(len([e for e in events if e["event"] == "github_retry"]), 3)
        self.assertNotIn("ghs_SECRET", text)
        self.assertEqual(self.sched.reconcile_at, self.clock() + self.sched.cfg.tick_s * 10)

    async def test_jobs_of_an_unreadable_run_are_kept_and_the_reconcile_completes(self):
        self.gh.active = []
        self.gh.unreadable_runs = {77}
        looked_up = []
        self.gh.job = lambda job_id: looked_up.append(job_id)  # would drop the job: None
        self.sched.jobs[5] = scheduler.Job(id=5, kind="small", seen_at=self.clock(), run_id=77)
        await self.sched.reconcile()
        self.assertEqual(self.sched.reconciled_at, self.clock())
        self.assertIn(5, self.sched.jobs)
        self.assertEqual(looked_up, [])

    async def test_any_failed_reconcile_is_tried_again_in_seconds_not_a_whole_interval(self):
        def fail():
            raise RuntimeError("not a GitHub error at all")

        self.gh.active_jobs = fail
        self.sched.reconcile_at = 0
        with contextlib.redirect_stderr(io.StringIO()):
            await self.settle()
        self.assertIsNone(self.sched.reconciled_at)
        self.assertEqual(self.sched.counters["reconcile_failed"], 1)
        self.gh.active_jobs = lambda: []
        self.clock.advance(self.sched.cfg.tick_s * 10)
        await self.settle()
        self.assertEqual(self.sched.reconciled_at, self.clock())

    async def test_the_second_try_of_a_listing_reads_the_pages_the_first_got_for_free(self):
        self.network([Truncated({"workflow_runs": [self.RUN]}), self.listing()])
        sent = []
        opener = self.sched.github.opener

        def seeing(request, timeout):
            sent.append((request.full_url.split("api.github.com")[1], request.get_header("If-none-match")))
            return opener(request, timeout)

        self.sched.github.opener = seeing
        self.sched.github.memo["/repos/%s/actions/runs?status=in_progress&per_page=30&page=1" % REPO] = (
            '"p1"', {"workflow_runs": []}, self.clock(),
        )  # fmt: skip
        with contextlib.redirect_stderr(io.StringIO()):
            await self.sched.reconcile()
        conditional = [path for path, etag in sent if etag]
        self.assertEqual(conditional, [f"/repos/{REPO}/actions/runs?status=in_progress&per_page=30&page=1"])


class VmLossTests(SchedulerCase):
    async def test_a_runner_exit_removes_the_vm_registration_and_keeps_the_last_counters(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name)
        self.fcd.usage[vm.id] = {"rss_bytes": 5 * 10**8, "cpu_usec": 2_000_000}
        self.host.procs[1000] = {"rss_peak": 7 * 10**8, "disk_written": 4096}
        await self.sched.sample()
        self.clock.advance(3)
        self.fcd.runner_exits(vm.id)
        await self.sched.sample()
        await self.sched.idle()
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.gh.deleted, [101])

        self.deliver(
            1, "completed", runner=vm.runner_name, conclusion="success",
            completed_at=iso(30), steps=[{"started_at": iso(9)}],
        )  # fmt: skip
        [row] = [json.loads(line) for line in self.rows]
        self.assertEqual(row["vm_end"]["reason"], "runner_exited")
        self.assertEqual(row["vm_end"]["runner"]["exit_code"], 0)
        self.assertEqual(
            row["resources"],
            {"peak_rss_bytes": 7 * 10**8, "cpu_seconds": 2.0, "disk_written_bytes": 4096},
        )

    async def test_a_vm_that_vanishes_is_cleaned_up_and_the_job_gets_a_new_one(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.fcd.runner_exits(vm.id, reason="vm_exited")  # fcd restarted, say
        await self.sched.sample()
        await self.settle()
        self.assertEqual(self.gh.deleted, [101])
        self.assertEqual(self.sched.jobs[1].status, "queued")
        replacement = self.only_vm()
        self.assertNotEqual(replacement.id, vm.id)
        self.assertEqual(replacement.state, "assigned")

    async def test_a_vm_created_after_the_reading_is_not_mistaken_for_lost(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        stale = self.clock() - 1
        vm.ready_t = self.clock()
        self.fcd.vms.pop(vm.id)  # absent from a reading taken before it existed
        original = self.sched.clock
        self.sched.clock = lambda: stale
        try:
            await self.sched.sample()
        finally:
            self.sched.clock = original
        self.assertEqual(vm.state, "assigned")

    async def test_a_runner_nobody_needs_is_removed_after_the_grace_period(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        # The job was cancelled before any runner took it.
        self.deliver(1, "completed", conclusion="cancelled", completed_at=iso(5))
        self.clock.advance(self.sched.cfg.orphan_s - 1)
        await self.settle()
        self.assertEqual(self.only_vm().id, vm.id)
        self.clock.advance(1)
        await self.settle()
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(self.gh.deleted, [101])  # once: retire need not repeat it
        # The registration goes first: GitHub refuses it if a job just reached the runner.
        self.assertEqual(self.events, [("delete_runner", 101), ("destroy", vm.id)])

    async def test_an_idle_runner_github_says_is_busy_keeps_its_vm_and_its_job(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "completed", conclusion="cancelled", completed_at=iso(5))
        # GitHub handed it a job whose webhook has not reached us yet.
        self.gh.delete_errors = [GithubError(422, "Runner is still running a job")]
        self.clock.advance(self.sched.cfg.orphan_s)
        await self.settle()
        self.assertEqual(self.only_vm().id, vm.id)
        self.assertEqual(self.fcd.ops("destroy"), [])
        self.assertEqual(self.sched.counters["idle_runner_kept"], 1)
        await self.settle()  # not retried at once
        self.assertEqual(self.sched.counters["idle_runner_kept"], 1)
        self.deliver(2, "queued")
        self.deliver(2, "in_progress", runner=vm.runner_name)
        self.clock.advance(self.sched.cfg.backoff_max_s)
        await self.settle()
        self.assertEqual(self.only_vm().job_id, 2)  # it is running that job
        self.assertEqual(self.fcd.ops("destroy"), [])
        self.assertEqual(self.gh.deleted, [])

    async def test_a_job_finishing_before_its_assign_returns_still_ends_with_a_clean_vm(self):
        self.fcd.gates["assign"] = asyncio.Event()
        self.deliver(1, "queued")
        for _ in range(2):
            await self.sched.idle() if False else await asyncio.sleep(0)
            self.sched.step()
            await asyncio.sleep(0)
        vm = self.only_vm()
        await asyncio.sleep(0)
        self.assertEqual(vm.state, "assigning")
        self.deliver(
            1, "completed", runner=vm.runner_name, conclusion="success",
            completed_at=iso(9), steps=[{"started_at": iso(8)}],
        )  # fmt: skip
        self.fcd.gates["assign"].set()
        await self.sched.idle()
        self.assertEqual(self.sched.vms, [])
        self.assertEqual(self.fcd.vms, {})
        self.assertEqual(len(self.rows), 1)


class RestartTests(SchedulerCase):
    async def test_memory_start_ledger_survives_restart_independently_of_vm_adoption(self):
        settings = {**scheduler.dynamic_admission.DEFAULTS, "memory_start_limit_gib": 30}
        first = self.make(dynamic_admission=settings)
        first.state_path = self.tmp / "state.json"
        first.dynamic_policy.commit_start(self.clock() - 60, 100)
        first.dynamic_policy.commit_start(self.clock() - 15, 10)
        first.dynamic_policy.commit_start(self.clock(), 12, pace=False)
        first.shadow_policy.commit_start(self.clock(), 25)
        first.save()
        state = json.loads(first.state_path.read_text())
        self.assertEqual(state["memory_starts"], [[self.clock() - 15, 10], [self.clock(), 12]])
        restarted = self.make(dynamic_admission=settings)
        restarted.state_path = first.state_path
        restarted.restore_refusal()
        self.assertEqual(restarted.dynamic_policy.memory_starts(self.clock()),
                         [(self.clock() - 15, 10), (self.clock(), 12)])
        self.assertEqual(restarted.shadow_policy.memory_starts(self.clock()), [])
        self.assertFalse(restarted.vms)
        self.clock.advance(45)
        restarted.save()
        self.assertEqual(json.loads(first.state_path.read_text())["memory_starts"], [[self.clock() - 45, 12]])

    async def test_a_restart_preserves_never_online_backoff_and_health_until_that_class_recovers(self):
        first = self.make(warm={"small": 5, "fast": 5})
        first.state_path = self.tmp / "state.json"
        for _ in range(3):
            first.step()
            await first.idle()
        self.gh.offline_names = {vm.runner_name for vm in first.vms}
        self.clock.advance(first.cfg.runner_never_online_s)
        await first.check_online()
        await first.idle()
        first.save()
        failed_at = self.clock()

        second = self.make(warm={"small": 5, "fast": 5})
        second.state_path = first.state_path
        await second.adopt()
        await second.idle()
        window = second.status()["runner_health_windows"]["300"]
        self.assertEqual(window["small"], {"runner_never_online": 5, "job_bound": 0})
        self.assertEqual(window["fast"], window["small"])
        self.assertEqual(json.loads(json.dumps(second.status()))["admission"]["runner_failure_hold"],
                         {"small": True, "medium": False, "large": False, "fast": True})
        self.clock.advance(299)
        second.step()
        await second.idle()
        self.assertEqual(len(self.fcd.ops("create")), 10)
        self.clock.advance(1)
        for _ in range(3):
            second.step()
            await second.idle()
        self.assertEqual(len(self.fcd.ops("create")), 12)  # one probe per class
        self.assertTrue(all(vm.created_t - failed_at >= 300 for vm in second.vms))
        fast = next(vm for vm in second.vms if vm.kind == "fast")
        self.gh.offline_names.add(fast.runner_name)
        await second.check_online()
        self.assertEqual(second.never_online_streak["small"], 0)
        self.assertEqual(second.never_online_streak["fast"], 5)
        self.assertEqual(json.loads(json.dumps(second.status()))["admission"]["runner_failure_hold"],
                         {"small": False, "medium": False, "large": False, "fast": True})
        self.assertGreater(second.never_online_until["fast"], self.clock())
        second.step()
        await second.idle()
        self.assertEqual(len(self.fcd.ops("create")), 16)  # only small replenishes normally

    async def test_a_restart_mid_episode_keeps_its_start_and_an_old_state_file_escalates_as_before(self):
        first = self.make()
        first.state_path = self.tmp / "state.json"
        booted = self.clock() - 60
        for n in range(first.cfg.never_online_threshold):
            first.runner_never_online(scheduler.Vm(id=f"v{n}", kind="small", state="assigned", runner_name=f"r{n}",
                                                   created_t=booted, assigned_t=booted), self.clock())
        tripped_at = self.clock()
        first.save()
        late = dict(kind="small", state="assigned", created_t=booted, assigned_t=booted)

        second = self.make()
        second.state_path = first.state_path
        await second.adopt()
        self.assertEqual(second.never_online_hold_t["small"], tripped_at)
        self.clock.advance(60)
        second.runner_never_online(scheduler.Vm(id="v9", runner_name="r9", **late), self.clock())
        self.assertEqual((second.never_online_delay["small"], second.never_online_until["small"]),
                         (300.0, tripped_at + 300))  # an in-flight runner after the restart: no escalation

        state = json.loads(first.state_path.read_text())
        for health in state["runner_health"].values():
            del health["hold_t"]  # a state file written before only failed probes escalated
        first.state_path.write_text(json.dumps(state))
        third = self.make()
        third.state_path = first.state_path
        await third.adopt()
        self.assertEqual(third.never_online_hold_t["small"], 0.0)
        third.runner_never_online(scheduler.Vm(id="v9", runner_name="r9", **late), self.clock())
        self.assertEqual((third.never_online_delay["small"], third.never_online_until["small"]),
                         (600.0, self.clock() + 600))  # judged already escalated: today's doubling

    async def test_a_restart_does_not_recount_a_vm_whose_registration_delete_was_refused(self):
        first = self.make(warm={"small": 1}, never_online_threshold=1)
        first.state_path = self.tmp / "state.json"
        for _ in range(3):
            first.step()
            await first.idle()
        vm = first.vms[0]
        self.gh.offline_names = {vm.runner_name}
        self.gh.delete_errors = [GithubError(422, "runner has a job")]
        self.clock.advance(first.cfg.runner_never_online_s)
        await first.check_online()
        await first.idle()
        first.save()
        second = self.make(warm={"small": 1}, never_online_threshold=1)
        second.state_path = first.state_path
        await second.adopt()
        await second.idle()
        await second.check_online()
        await second.idle()
        self.assertEqual(second.never_online_streak["small"], 1)
        self.assertEqual(second.status()["runner_health_windows"]["300"]["small"]["runner_never_online"], 1)

    async def test_a_restart_takes_back_only_the_vms_it_made(self):
        first = self.make()
        first.state_path = self.tmp / "state.json"
        first.reconcile_at = float("inf")
        first.on_webhook("workflow_job", payload(1, "queued"))
        for _ in range(3):
            await first.idle()
            first.step()
        await first.idle()
        mine = first.vms[0]
        self.assertEqual(mine.state, "assigned")
        self.fcd.vms["f" * 32] = {"class": "small", "state": "ready"}  # someone else's

        second = self.make()
        second.state_path = first.state_path
        await second.adopt()
        await second.idle()
        self.assertEqual([vm.id for vm in second.vms], [mine.id])
        self.assertEqual(second.vms[0].runner_id, mine.runner_id)
        self.assertEqual(self.fcd.ops("destroy"), [])
        self.assertIn("f" * 32, self.fcd.vms)

        # Its job is already running when the first webhook after the restart arrives.
        second.on_webhook(
            "workflow_job", payload(1, "in_progress", runner=mine.runner_name)
        )
        self.assertEqual(second.vms[0].job_id, 1)

    async def test_adoption_waits_for_fcd_and_never_overwrites_the_state_it_has_not_read(self):
        first = self.make()
        first.state_path = self.tmp / "state.json"
        first.on_webhook("workflow_job", payload(1, "queued"))
        for _ in range(3):
            await first.idle()
            first.step()
        await first.idle()
        mine = first.vms[0].id
        self.fcd.fail["list"] = [FcdError("unavailable"), FcdError("unavailable")]
        seen = []

        async def sleep_and_try_to_save(_seconds):
            second.dirty = True
            second.save()  # must not replace state.json with an empty fleet
            seen.append([v["id"] for v in json.loads(first.state_path.read_text())["vms"]])

        second = scheduler.Scheduler(
            config(self.tmp), self.fcd, self.gh, self.host, clock=self.clock,
            sleep=sleep_and_try_to_save, blocking=inline, sink=self.rows.append,
        )  # fmt: skip
        second.state_path = first.state_path
        await second.adopt()
        self.assertEqual(seen, [[mine], [mine]])
        self.assertEqual([vm.id for vm in second.vms], [mine])
        self.assertFalse(second.adoption_pending)

    async def test_a_state_file_from_before_the_refusal_was_saved_starts_with_none(self):
        vm_id = "a" * 32
        path = self.tmp / "state.json"
        path.write_text(
            json.dumps(  # as the previous scheduler.py wrote it: no last_refusal
                {
                    "v": 1,
                    "vms": [
                        {
                            "kind": "small", "created_t": T0, "id": vm_id, "runner_name": "fc-ci-small-1",
                            "state": "assigned", "runner_id": 101,
                        }  # fmt: skip
                    ],
                }
            )
        )
        self.fcd.vms[vm_id] = {"class": "small", "state": "ready"}
        restarted = self.make()
        restarted.state_path = path
        restarted.restore_refusal()
        await restarted.adopt()
        await restarted.idle()
        self.assertEqual([vm.id for vm in restarted.vms], [vm_id])
        self.assertIsNone(json.loads(json.dumps(restarted.status()))["admission"]["last_refusal"])
        self.assertIsNone(restarted.status()["admission"]["last_capacity_refusal"])

    async def test_legacy_state_seeds_capacity_only_from_a_resource_refusal(self):
        path = self.tmp / "state.json"
        for reason in ("disk_write", "slice_growth", "settle", "starting_limit", "unknown_metrics"):
            with self.subTest(reason=reason):
                path.write_text(json.dumps({"v": 1, "vms": [], "last_refusal": [reason, T0]}))
                restarted = self.make()
                restarted.state_path = path
                restarted.restore_refusal()
                self.assertEqual(restarted.last_refusal, (reason, T0))
                expected = (reason, T0) if reason in ("disk_write", "slice_growth") else None
                self.assertEqual(restarted.last_capacity_refusal, expected)

    async def test_an_explicit_null_or_garbled_capacity_refusal_is_not_seeded_from_latest(self):
        path = self.tmp / "state.json"
        for value in (None, "disk_write", ["disk_write"], ["disk_write", "12:02"],
                      [3, T0], ["disk_write", True], ["settle", T0], ["disk_write", T0, 1]):
            with self.subTest(value=value):
                path.write_text(json.dumps({"v": 1, "vms": [], "last_refusal": ["slice_high", T0],
                                            "last_capacity_refusal": value}))
                restarted = self.make()
                restarted.state_path = path
                restarted.restore_refusal()
                self.assertEqual(restarted.last_refusal, ("slice_high", T0))
                self.assertIsNone(restarted.last_capacity_refusal)

    async def test_a_missing_or_garbled_refusal_in_the_state_file_is_none(self):
        path = self.tmp / "state.json"
        restarted = self.make()
        restarted.state_path = path
        restarted.restore_refusal()  # no file
        self.assertIsNone(restarted.last_refusal)
        self.assertIsNone(restarted.last_capacity_refusal)
        garbled = {
            "null": None,
            "a string": "slice_growth",
            "no time": ["slice_growth"],
            "a time that is text": ["slice_growth", "12:02"],
            "a reason that is a number": [3, T0],
            "a time that is a flag": ["slice_growth", True],
            "three items": ["slice_growth", T0, 1],
            "an object": {"slice_growth": T0},
        }
        for name, value in garbled.items():
            with self.subTest(name):
                path.write_text(json.dumps({"v": 1, "vms": [], "last_refusal": value}))
                restarted.restore_refusal()
                self.assertIsNone(restarted.last_refusal)
                self.assertIsNone(restarted.last_capacity_refusal)
        path.write_text("{not json")
        restarted.restore_refusal()
        self.assertIsNone(restarted.last_refusal)

    async def test_a_vm_lost_while_the_scheduler_was_away_loses_its_registration(self):
        first = self.make()
        first.state_path = self.tmp / "state.json"
        first.reconcile_at = float("inf")
        first.on_webhook("workflow_job", payload(1, "queued"))
        for _ in range(3):
            await first.idle()
            first.step()
        await first.idle()
        self.fcd.vms.clear()
        second = self.make()
        second.state_path = first.state_path
        await second.adopt()
        await second.idle()
        self.assertEqual(second.vms, [])
        self.assertEqual(self.gh.deleted, [101])

    async def test_a_vm_caught_mid_handover_is_destroyed_not_guessed_at(self):
        first = self.make()
        first.state_path = self.tmp / "state.json"
        first.reconcile_at = float("inf")
        first.on_webhook("workflow_job", payload(1, "queued"))
        self.fcd.gates["assign"] = asyncio.Event()
        for _ in range(3):
            await asyncio.sleep(0)
            first.step()
        await asyncio.sleep(0)
        self.assertEqual(first.vms[0].state, "assigning")
        first.save()
        self.fcd.gates.clear()
        second = self.make()
        second.state_path = first.state_path
        await second.adopt()
        await second.idle()
        self.assertEqual(second.vms, [])
        self.assertEqual(len(self.fcd.ops("destroy")), 1)
        first.tasks.clear()


class RecordTests(unittest.TestCase):
    def test_percentiles_are_nearest_rank(self):
        values = list(range(1, 101))
        self.assertEqual(scheduler.percentile(values, 50), 50)
        self.assertEqual(scheduler.percentile(values, 95), 95)
        self.assertEqual(scheduler.percentile([7], 95), 7)
        self.assertIsNone(scheduler.percentile([], 50))

    def test_spans_skip_missing_stamps_and_never_go_negative(self):
        self.assertEqual(
            scheduler.span_values({"queued": 10, "vm_ready": 8, "runner_online": None}),
            {"queued_to_vm_ready": 0.0},
        )

    def test_resources_group_by_workflow_and_job_name(self):
        def record(workflow, job, rss, cpu, disk):
            return {
                "workflow": workflow,
                "job_name": job,
                "resources": {
                    "peak_rss_bytes": rss, "cpu_seconds": cpu, "disk_written_bytes": disk,
                },
            }  # fmt: skip

        groups = scheduler.summarize(
            [
                record("CI", "lint", 100, 1.5, 10),
                record("CI", "lint", 300, 2.5, 30),
                record("CI", "lint", 200, 2.0, 20),
                record("CI", "test", 900, 9.0, 90),
                {"workflow": "CI", "job_name": "never-ran", "resources": None},
            ]
        )
        self.assertEqual([(g["workflow"], g["job_name"], g["jobs"]) for g in groups],
                         [("CI", "lint", 3), ("CI", "test", 1)])  # fmt: skip
        self.assertEqual(
            groups[0]["peak_rss_bytes"], {"max": 300, "p95": 300, "p50": 200}
        )
        self.assertEqual(groups[0]["cpu_seconds"]["max"], 2.5)
        text = scheduler.render_summary(groups)
        self.assertIn("CI / lint", text)
        self.assertIn("CI / test", text)

    def test_summary_reads_a_timelines_file_and_skips_torn_lines(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "timelines.jsonl"
            path.write_text(
                json.dumps(
                    {"workflow": "CI", "job_name": "lint",
                     "resources": {"peak_rss_bytes": 5, "cpu_seconds": 1, "disk_written_bytes": 2}}
                )  # fmt: skip
                + '\n{"torn'
            )
            [group] = scheduler.summarize(scheduler.read_records(path))
            self.assertEqual(group["jobs"], 1)


class StatusTests(SchedulerCase):
    async def test_status_reports_latency_percentiles_and_is_json(self):
        for job_id in range(1, 5):
            self.deliver(job_id, "queued")
        await self.settle()
        for vm in list(self.sched.vms):
            # Each runner takes the next job; first steps land 10, 12, 14, 16 s after queueing.
            job_id = 1 + self.sched.vms.index(vm)
            first = 10 + 2 * (job_id - 1)
            self.deliver(
                job_id, "in_progress", runner=vm.runner_name,
                steps=[{"started_at": iso(first)}],
            )  # fmt: skip
            self.deliver(
                job_id, "completed", runner=vm.runner_name, conclusion="success",
                completed_at=iso(first + 5), steps=[{"started_at": iso(first)}],
            )  # fmt: skip
        await self.settle()
        status = self.sched.status()
        json.dumps(status)
        latency = status["latency_s"]["queued_to_first_step"]
        self.assertEqual((latency["count"], latency["p50"], latency["p95"], latency["max"]),
                         (4, 12.0, 16.0, 16.0))  # fmt: skip
        self.assertEqual(status["counters"]["recorded"], 4)
        self.assertEqual(status["jobs"], {"queued": {}, "in_progress": {}})
        self.assertEqual(sum(group["jobs"] for group in status["resources"]), 4)


class QueueAndWindowTests(SchedulerCase):
    cfg_overrides = {"warm": {"small": 2}}

    def start(self, job_id, first, **kwargs):
        self.deliver(
            job_id, "in_progress", steps=[{"started_at": iso(first)}], **kwargs
        )

    async def test_an_assigned_vm_without_an_online_runner_is_unserved_after_the_boot_grace(self):
        self.sched.cfg.warm = {}
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.gh.offline_names = {vm.runner_name}
        self.clock.advance(self.sched.cfg.runner_online_s - 1)
        self.assertIsNone(self.sched.status()["queue"]["small"]["oldest_unserved_s"])
        self.clock.advance(2)
        queue = self.sched.status()["queue"]["small"]
        self.assertEqual(queue["unserved"], 1)
        self.assertEqual(queue["oldest_unserved_s"], self.clock() - T0)
        self.assertEqual(queue["oldest_never_online_s"], self.clock() - T0)
        # A failed GitHub listing cannot hide the unserved queue again.
        self.gh.runners = lambda: (_ for _ in ()).throw(GithubError(502))
        await self.sched.check_online()
        self.assertEqual(self.sched.status()["queue"]["small"], queue)

    async def test_the_queue_counts_a_job_unserved_until_an_online_runner_is_there_for_it(self):
        self.host.snap["mem_psi"] = 99.0  # admission refuses every create
        for job_id in (1, 2):
            self.deliver(job_id, "queued")
        await self.settle()
        self.clock.advance(120)
        small = self.sched.status()["queue"]["small"]
        self.assertEqual(
            (small["queued"], small["idle_runners"], small["unserved"]), (2, 0, 2)
        )
        self.assertEqual((small["oldest_s"], small["oldest_unserved_s"]), (121.0, 121.0))
        self.assertEqual(self.sched.status()["queue"]["large"]["oldest_unserved_s"], None)
        self.host.snap["mem_psi"] = 0.0
        await self.settle()
        small = self.sched.status()["queue"]["small"]
        self.assertEqual((small["idle_runners"], small["unserved"]), (4, 0))
        self.assertIsNone(small["oldest_unserved_s"])
        self.assertGreaterEqual(small["oldest_s"], 121.0)  # still queued, but covered

    async def test_a_job_beyond_the_idle_runners_is_the_one_that_is_unserved(self):
        self.sched.cfg.warm = {}
        self.deliver(1, "queued", created_at=iso(0))
        self.deliver(2, "queued", created_at=iso(1), run_id=8)
        await self.settle()
        self.assertEqual(self.sched.status()["queue"]["small"]["idle_runners"], 2)
        self.host.snap["mem_psi"] = 99.0
        self.clock.advance(100)
        late = int(self.clock() - T0) - 10  # queued ten seconds ago
        self.deliver(3, "queued", created_at=iso(late), run_id=9)
        await self.settle()
        small = self.sched.status()["queue"]["small"]
        self.assertEqual((small["queued"], small["idle_runners"], small["unserved"]), (3, 2, 1))
        # The oldest two jobs are the ones the idle runners take; the newest waits.
        self.assertEqual(small["oldest_unserved_s"], self.clock() - (T0 + late))
        self.assertGreater(small["oldest_s"], 100)

    async def test_a_held_job_whose_idle_runner_a_newer_job_takes_waits_from_then_not_from_its_queueing(self):
        # A matrix's `max-parallel` (terminal-full-nightly's 14 shards, 7 at a time): GitHub sends every job
        # "queued" at once and holds the rest back from the idle runners booted for them. Once a
        # burst of newer jobs took those runners, and the held shards read as unserved for 809 s at once.
        self.sched.cfg.warm = {}
        self.deliver(1, "queued", created_at=iso(0))
        self.deliver(2, "queued", created_at=iso(0))
        await self.settle()
        self.clock.advance(800)
        await self.sched.check_online()
        small = self.sched.status()["queue"]["small"]
        self.assertEqual((small["queued"], small["idle_runners"], small["unserved"]), (2, 2, 0))
        self.host.snap["mem_psi"] = 99.0  # no replacement VM: the class stays a runner short
        late = int(self.clock() - T0)
        self.deliver(3, "queued", created_at=iso(late), run_id=9)
        self.deliver(3, "in_progress", run_id=9, runner=self.sched.vms[0].runner_name,
                     steps=[{"started_at": iso(late + 1)}])
        await self.settle()
        self.clock.advance(5)
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        small = self.sched.status()["queue"]["small"]
        self.assertEqual((small["queued"], small["idle_runners"], small["unserved"]), (2, 1, 1))
        self.assertGreater(small["oldest_s"], 800)
        self.assertEqual(small["oldest_unserved_s"], 5.0)
        self.assertEqual(route_guard.judge(guard, self.sched.status())[1], [])
        # A runner that stays missing is still ill health once the class has been short for 90 s.
        self.clock.advance(guard.queued_unserved_s)
        status = self.sched.status()
        self.assertEqual(status["queue"]["small"]["oldest_unserved_s"], 95.0)
        self.assertEqual(route_guard.judge(guard, status)[1], ["queued_unserved:small:95s"])

    async def test_a_held_matrix_job_is_not_unserved_until_a_job_of_its_matrix_finishes(self):
        # Once: terminal-full-nightly's shards 8-14 (`max-parallel: 7`) sat beside idle runners,
        # a burst of PR jobs took them, and the scheduler could not refill the cover in 90 s: the held shards
        # read as `queued_unserved:medium:172s` and sent every route to Blacksmith while shards 1-7 still ran.
        # GitHub lets a held shard go only when a shard finishes, so its wait for the server starts there.
        self.sched.cfg.warm = {}
        shard = "terminal-full-shard ({}/14)"
        for job_id, n in ((10, 1), (11, 2)):
            self.deliver(job_id, "in_progress", name=shard.format(n), runner=f"fc-ci-elsewhere-{n}",
                         steps=[{"started_at": iso(0)}])
        self.deliver(1, "queued", name=shard.format(8), created_at=iso(0))
        self.deliver(2, "queued", name=shard.format(9), created_at=iso(0))
        await self.settle()
        self.clock.advance(30)
        await self.sched.check_online()
        for _ in range(4):  # the guard and reporter read /status.json every 15 s
            self.clock.advance(15)
            self.sched.status()
        self.assertGreaterEqual(self.sched.jobs[1].held_s, self.sched.cfg.held_proof_s)
        self.host.snap["mem_psi"] = 99.0  # no replacement VMs: the shards stay uncovered
        late = int(self.clock() - T0)
        for job_id, vm in ((3, self.sched.vms[0]), (4, self.sched.vms[1])):
            self.deliver(job_id, "queued", created_at=iso(late), run_id=9)
            self.deliver(job_id, "in_progress", run_id=9, runner=vm.runner_name, steps=[{"started_at": iso(late + 1)}])
        await self.settle()
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        for _ in range(20):
            self.clock.advance(15)
            status = self.sched.status()
        small = status["queue"]["small"]
        self.assertEqual((small["queued"], small["idle_runners"], small["unserved"]), (2, 0, 2))
        self.assertIsNone(small["oldest_unserved_s"])
        self.assertEqual(route_guard.judge(guard, status)[1], [])
        # Shard 1 finishes: GitHub may now let one go, and a server with no runner for it is ill again,
        # counted from that first finish (shard 2's later finish does not restart the wait).
        done = int(self.clock() - T0)
        self.deliver(10, "completed", name=shard.format(1), runner="fc-ci-elsewhere-1", conclusion="success",
                     completed_at=iso(done), steps=[{"started_at": iso(0)}])
        self.deliver(11, "completed", name=shard.format(2), runner="fc-ci-elsewhere-2", conclusion="success",
                     completed_at=iso(done + 30), steps=[{"started_at": iso(0)}])
        await self.settle()
        self.clock.advance(guard.queued_unserved_s + 5)
        status = self.sched.status()
        self.assertEqual(status["queue"]["small"]["oldest_unserved_s"], self.clock() - (T0 + done))
        self.assertEqual(route_guard.judge(guard, status)[1],
                         [f"queued_unserved:small:{int(self.clock() - (T0 + done))}s"])

    async def test_a_matrix_job_beside_a_runner_for_less_than_the_proof_still_waits_from_its_cover(self):
        # Under held_proof_s beside an idle runner is not proof of a GitHub hold (a slow hand-out looks the same):
        # with a shard of its matrix still running, a class a runner short still flips after 90 s.
        self.sched.cfg.warm = {}
        self.sched.cfg.held_proof_s = 1000.0
        shard = "terminal-full-shard ({}/14)"
        self.deliver(10, "in_progress", name=shard.format(1), runner="fc-ci-elsewhere",
                     steps=[{"started_at": iso(0)}])
        self.deliver(1, "queued", name=shard.format(8), created_at=iso(0))
        await self.settle()
        self.clock.advance(30)
        await self.sched.check_online()
        for _ in range(4):
            self.clock.advance(15)
            self.sched.status()
        self.assertGreater(self.sched.jobs[1].held_s, 0.0)
        self.assertLess(self.sched.jobs[1].held_s, self.sched.cfg.held_proof_s)
        self.host.snap["mem_psi"] = 99.0
        late = int(self.clock() - T0)
        self.deliver(3, "queued", created_at=iso(late), run_id=9)
        self.deliver(3, "in_progress", run_id=9, runner=self.sched.vms[0].runner_name,
                     steps=[{"started_at": iso(late + 1)}])
        await self.settle()
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        self.clock.advance(guard.queued_unserved_s + 5)
        status = self.sched.status()
        self.assertEqual(status["queue"]["small"]["oldest_unserved_s"], guard.queued_unserved_s + 5)
        self.assertEqual(route_guard.judge(guard, status)[1],
                         [f"queued_unserved:small:{int(guard.queued_unserved_s + 5)}s"])

    async def test_a_job_held_beside_a_runner_with_no_matrix_job_running_still_waits_from_its_cover(self):
        # The exemption needs a running job of the same matrix: with none, GitHub is not holding the job for
        # `max-parallel`, and a server that cannot give it a runner flips after 90 s as before.
        self.sched.cfg.warm = {}
        shard = "terminal-full-shard ({}/14)"
        self.deliver(1, "queued", name=shard.format(8), created_at=iso(0))
        await self.settle()
        self.clock.advance(30)
        await self.sched.check_online()
        for _ in range(4):
            self.clock.advance(15)
            self.sched.status()
        self.assertGreaterEqual(self.sched.jobs[1].held_s, self.sched.cfg.held_proof_s)
        self.host.snap["mem_psi"] = 99.0
        late = int(self.clock() - T0)
        self.deliver(3, "queued", created_at=iso(late), run_id=9)
        self.deliver(3, "in_progress", run_id=9, runner=self.sched.vms[0].runner_name,
                     steps=[{"started_at": iso(late + 1)}])
        await self.settle()
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        self.clock.advance(guard.queued_unserved_s + 5)
        status = self.sched.status()
        self.assertEqual(status["queue"]["small"]["oldest_unserved_s"], guard.queued_unserved_s + 5)
        self.assertEqual(route_guard.judge(guard, status)[1],
                         [f"queued_unserved:small:{int(guard.queued_unserved_s + 5)}s"])

    async def test_a_job_github_holds_beside_an_idle_runner_records_the_hold_and_one_with_no_runner_does_not(self):
        # Once: terminal-full-nightly's held shards (`max-parallel: 7`) read as 18-21 min server waits in
        # the router's p90 and fired "CI is slow" for medium. Only time beside a verified idle runner is a hold.
        self.sched.cfg.warm = {}
        self.deliver(1, "queued", created_at=iso(0))
        self.deliver(2, "queued", created_at=iso(0))
        await self.settle()
        self.clock.advance(30)
        await self.sched.check_online()
        self.host.snap["mem_psi"] = 99.0  # no more VMs: a third job stays a runner short
        late = int(self.clock() - T0)
        self.deliver(3, "queued", created_at=iso(late))
        await self.settle()
        for _ in range(40):  # the guard and reporter read /status.json every 15 s
            self.clock.advance(15)
            self.sched.status()
        self.assertEqual((self.sched.jobs[1].held_s, self.sched.jobs[2].held_s), (585.0, 585.0))
        self.assertEqual(self.sched.jobs[3].held_s, 0.0)
        runner = self.sched.vms[0].runner_name
        first = int(self.clock() - T0) + 2
        self.deliver(1, "in_progress", runner=runner, steps=[{"started_at": iso(first)}])
        self.deliver(1, "completed", conclusion="success", runner=runner, completed_at=iso(first + 5),
                     steps=[{"started_at": iso(first)}])
        await self.settle()
        t = self.sched.router_timelines["1"]["t"]
        self.assertEqual(t["held_s"], 585.0)
        self.assertGreater(t["first_step"] - t["queued"], 600)
        self.assertNotIn("held_s", self.sched.window[-1]["span_s"])

    async def test_the_route_guards_start_wait_leaves_out_githubs_hold_and_keeps_a_wait_with_no_runner(self):
        # Once: terminal-full-nightly's seven held shards (`max-parallel: 7`) started after 18-21 min
        # beside idle runners and made the guard's slow_start p95 1045 s on a healthy server: every route went to
        # Blacksmith. The hold is GitHub's; a job that really had no runner still reports its whole wait.
        self.sched.cfg.warm = {}
        self.deliver(1, "queued", created_at=iso(0))
        self.deliver(2, "queued", created_at=iso(0))
        await self.settle()
        self.clock.advance(30)
        await self.sched.check_online()
        self.host.snap["mem_psi"] = 99.0  # no more VMs: a third job stays a runner short
        late = int(self.clock() - T0)
        self.deliver(3, "queued", created_at=iso(late))
        await self.settle()
        for _ in range(40):  # the guard and reporter read /status.json every 15 s
            self.clock.advance(15)
            self.sched.status()
        first = int(self.clock() - T0) + 2
        for job_id, vm in ((1, self.sched.vms[0]), (2, self.sched.vms[1])):
            self.deliver(job_id, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(first)}])
        await self.settle()
        self.assertEqual(self.sched.starts[1][1], first - 585.0)  # 632 s since queueing, 585 s of it held
        self.assertEqual(self.sched.starts[2][1], first - 585.0)
        self.host.snap["mem_psi"] = 0.0
        await self.settle()
        vm = next(vm for vm in self.sched.vms if vm.job_id is None)
        self.deliver(3, "in_progress", runner=vm.runner_name, created_at=iso(late),
                     steps=[{"started_at": iso(first + 10)}])
        await self.settle()
        self.assertEqual(self.sched.starts[3][1], first + 10 - late)  # no runner was there: its whole wait
        window = self.sched.status()["latency_windows"]["600"]
        self.assertEqual((window["count"], window["max"]), (3, float(first + 10 - late)))
        # One slow job must be enough here (latency_min_slow=1): this test is about the hold, not the slow count.
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused", latency_min_samples=2,
                                   latency_min_slow=1, latency_p95_max_s=first - 585.0 + 1)
        held_only = self.sched.status()
        held_only["latency_windows"]["600"] = {"count": 2, "p50": first - 585.0, "p95": first - 585.0,
                                               "max": first - 585.0}
        self.assertNotIn("slow_start", " ".join(route_guard.judge(guard, held_only)[1]))
        self.assertTrue(any(r.startswith("slow_start:") for r in route_guard.judge(guard, self.sched.status())[1]))

    async def test_one_slow_start_among_fifteen_is_not_a_slow_server_to_the_route_guard(self):
        # Once: the nightly's eight medium jobs met seven idle runners; the eighth waited
        # 87 s for a VM while the other fourteen starts took 1-16 s. Nearest-rank p95 of 15 is the max.
        for job_id in range(1, 16):
            self.deliver(job_id, "queued")
        await self.settle()
        for job_id in range(1, 16):
            self.start(job_id, 87 if job_id == 15 else job_id)
        self.clock.advance(100)
        window = self.sched.status()["latency_windows"]["600"]
        self.assertEqual((window["count"], window["p95"], window["longest"]), (15, 87.0, [11.0, 12.0, 13.0, 14.0, 87.0]))
        guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="unused")
        self.assertEqual(route_guard.judge(guard, self.sched.status()), ([], []))
        for job_id in (16, 17):  # two more slow starts make three: the server is slow
            self.deliver(job_id, "queued")
            await self.settle()
            self.start(job_id, 145)
        window = self.sched.status()["latency_windows"]["600"]
        self.assertEqual(sum(wait > 30 for wait in window["longest"]), 3)
        self.assertEqual(route_guard.judge(guard, self.sched.status()),
                         ([], [f"slow_start:p95={window['p95']:.1f}s:n=17"]))

    async def test_starts_are_counted_when_the_job_starts_not_when_it_finishes(self):
        for job_id in (1, 2, 3):
            self.deliver(job_id, "queued")
        await self.settle()
        for job_id, first in ((1, 10), (2, 20), (3, 50)):
            self.start(job_id, first)  # still running: no timeline yet
        self.clock.advance(100)
        window = self.sched.status()["latency_windows"]["600"]
        self.assertEqual(
            (window["count"], window["p50"], window["p95"], window["max"]), (3, 20.0, 50.0, 50.0)
        )
        by_class = self.sched.status()["latency_windows_by_class"]["600"]
        self.assertEqual(by_class["small"], {"count": 3, "p50": 20.0, "p90": 50.0, "max": 50.0})
        self.assertEqual(by_class["medium"], {"count": 0, "p50": None, "p90": None, "max": None})
        self.assertEqual(self.sched.counters["recorded"], 0)
        self.deliver(1, "completed", conclusion="success", completed_at=iso(30),
                     steps=[{"started_at": iso(10)}])  # fmt: skip
        self.assertEqual(self.sched.status()["latency_windows"]["600"]["count"], 3)

    async def test_each_horizon_holds_only_the_jobs_that_started_inside_it(self):
        self.deliver(1, "queued")
        await self.settle()
        self.start(1, 10)
        self.clock.advance(700)  # 10 s waited, started 690 s ago
        windows = self.sched.status()["latency_windows"]
        self.assertEqual(
            (windows["600"]["count"], windows["900"]["count"], windows["86400"]["count"]), (0, 1, 1)
        )
        self.assertIsNone(windows["600"]["p95"])
        self.clock.advance(90_000)
        self.assertEqual(self.sched.status()["latency_windows"]["86400"]["count"], 0)
        self.assertEqual(self.sched.starts, {})  # forgotten, not just hidden

    async def test_a_forks_wait_says_nothing_about_the_server(self):
        self.gh.run_repo[7] = "stranger/widgets"
        self.deliver(1, "queued")
        await self.settle()
        self.start(1, 90)
        self.assertEqual(self.sched.status()["latency_windows"]["600"]["count"], 0)

    async def test_waits_recorded_before_a_restart_are_seeded_once(self):
        rows = [
            {"job_id": 1, "class": "small", "t": {"queued": T0, "first_step": T0 + 10}},
            {"job_id": 2, "class": "small", "t": {"queued": T0, "first_step": None}},
            {"job_id": "x", "t": {}},
        ]
        self.sched.seed_starts(rows)
        self.assertEqual(list(self.sched.starts), [1])
        self.deliver(1, "queued")
        self.start(1, 10)
        self.assertEqual(len(self.sched.starts), 1)
        self.clock.advance(60)
        self.assertEqual(self.sched.status()["latency_windows"]["600"]["count"], 1)

    async def test_health_is_the_age_of_the_main_loops_last_pass(self):
        self.clock.advance(100)
        health = self.sched.health()
        self.assertEqual((set(health), health["v"], health["heartbeat_age_s"]), ({"v", "heartbeat_age_s", "starts"}, 1, 100.0))
        stop = asyncio.Event()
        task = asyncio.ensure_future(self.sched.run(stop))
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertEqual(self.sched.health()["heartbeat_age_s"], 0.0)
        self.clock.advance(7)
        self.assertEqual(self.sched.health()["heartbeat_age_s"], 7.0)
        stop.set()
        self.sched.wake.set()
        await task


class StartsTests(SchedulerCase):
    """`starts` in /health and /status.json: the guard's stall rule on exact start times."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.serve()

    def serve(self, **overrides):
        """A scheduler on a host with no room for a VM, and the guard's own watch over its /status.json."""
        self.host.snap["mem_available_gib"] = 1.0
        self.sched = self.make(**overrides)
        self.sched.state_path = self.tmp / "state.json"
        self.sched.reconciled_at = self.clock()  # GitHub's list of jobs is read
        self.guard = route_guard.Config(repo=REPO, app={}, root=self.tmp, status_url="", stall_mode="report",
                                        stall_classes=self.sched.regular)
        self.watch = route_guard.StallWatch("report")

    def bind(self, repository=REPO, kind="small"):
        signals = self.sched.signals(repository)
        signals.runner_events[kind]["job_bound"].append(self.clock())
        signals.last_start[kind] = self.clock()
        self.sched.dirty = True

    def starts(self):
        status = self.sched.status()
        code, body = self.sched.health_response()
        self.assertEqual((code, body["starts"]), (200, status["starts"]))
        body = json.loads(json.dumps(body, allow_nan=False))
        starts, seen = body["starts"], route_guard.offhost_starts(body, self.clock())  # from outside
        self.assertEqual({key: seen[key] for key in starts if key != "guard"},
                         {key: value for key, value in starts.items() if key != "guard"})
        if starts["since_last_start_s"] is None or starts["hold"] is not False:
            self.assertIsNone(starts["no_start_s"])
        else:
            self.assertTrue(0 <= starts["no_start_s"] <= starts["since_last_start_s"], starts)
        return starts

    def offhost_verdict(self):
        """What the check outside the server makes of /health now, with the rule's default limits."""
        seen = route_guard.offhost_starts(json.loads(json.dumps(self.sched.health())), self.clock())
        return route_guard.offhost_stall(seen, 300.0, 420.0, 120.0)[0]

    async def run_for(self, seconds, each=lambda: None):
        """Guard ticks of 15 s. [(time, /health's `stalled`, the guard's verdict)]"""
        seen = []
        for _ in range(int(seconds // 15)):
            self.clock.advance(15)
            each()
            self.sched.step()
            await self.sched.idle()
            view = route_guard.read_starts(json.loads(json.dumps(self.sched.status())), self.guard.stall_classes)
            self.watch.step(self.guard, self.clock(), view)
            seen.append((self.clock(), self.starts()["stalled"], self.watch.verdict))
        return seen

    def guard_state(self, text):
        (self.tmp / "guard").mkdir(exist_ok=True)
        (self.tmp / "guard" / "state.json").write_text(text if isinstance(text, str) else json.dumps(text))
        self.clock.advance(scheduler.GUARD_READ_S)
        self.sched.step()
        return self.starts()["guard"]

    async def test_a_stall_is_seen_within_a_tick_of_the_guard_and_never_while_jobs_start(self):
        self.deliver(1, "queued")
        busy = await self.run_for(1800, self.bind)
        self.assertEqual({stalled for _, stalled, _ in busy}, {False})  # its oldest job waits 30 min; others start
        self.assertEqual((self.starts()["oldest_wait_s"], self.starts()["since_last_start_s"]), (1801.0, 0.0))
        stopped = self.clock()
        self.bind(kind="fast")
        stuck = await self.run_for(600, lambda: self.bind(kind="fast"))  # `fast` is not regular: it hides nothing
        ours = next(at for at, stalled, _ in stuck if stalled)
        guards = next(at for at, _, verdict in stuck if verdict == "stalled")
        self.assertEqual(ours - stopped, 420)
        self.assertLessEqual(abs(guards - ours), 15)
        self.assertEqual(self.starts()["since_last_start_s"], 600.0)
        self.assertEqual({stalled for at, stalled, _ in stuck if at >= ours}, {True})
        self.guard_state({"at": self.clock(), "stall": {"mode": "act", "active": True, "since": ours}})
        seen = route_guard.offhost_starts(json.loads(json.dumps(self.sched.health())), self.clock())  # from outside
        self.assertEqual((seen["stalled"], seen["hold"], seen["guard_mode"], seen["stall_since"]), (True, False, "act", ours))
        self.bind()
        self.assertIs(self.starts()["stalled"], False)

    async def test_nobody_waiting_is_no_stall(self):
        self.assertEqual({stalled for _, stalled, _ in (await self.run_for(900))[28:]}, {False})
        self.assertIsNone(self.starts()["oldest_wait_s"])

    async def test_another_repositorys_starts_count_and_its_waits_do_not(self):
        self.serve(repositories=(REPO, "acme/gadgets"))
        self.deliver(1, "queued")
        seen = await self.run_for(900, lambda: self.bind("acme/gadgets"))
        self.assertEqual({stalled for _, stalled, _ in seen}, {False})
        self.assertGreater(self.starts()["oldest_wait_s"], 300)
        self.assertIs((await self.run_for(420))[-1][1], True)
        self.sched.jobs[1].repository = "acme/gadgets"
        self.sched.reconciled_at = self.clock()
        self.assertEqual((self.starts()["oldest_wait_s"], self.starts()["stalled"]), (None, False))

    async def test_a_restarted_scheduler_knows_nothing_until_420_s_or_a_saved_recent_start(self):
        self.deliver(1, "queued")
        fresh = await self.run_for(600)
        self.assertEqual([stalled for at, stalled, _ in fresh], [None] * 27 + [True] * 13)
        for repositories, ago, just, later in (
            ((REPO,), 100.0, (100.0, False), (520.0, True)),
            ((REPO,), 1000.0, (1000.0, None), (1420.0, True)),
            ((REPO, "acme/gadgets"), 100.0, (100.0, False), (420.0, True)),
            ((REPO, "acme/gadgets"), 1000.0, (None, None), (420.0, True)),  # the other's starts were never saved
        ):
            with self.subTest(repositories=repositories, ago=ago):
                self.serve(repositories=repositories)
                self.bind()
                self.sched.save()
                self.clock.advance(ago)
                self.serve(repositories=repositories)
                await self.sched.adopt()
                self.deliver(1, "queued", created_at=iso(self.clock() - T0))
                await self.sched.idle()
                starts = self.starts()
                self.assertEqual((starts["since_last_start_s"], starts["stalled"]), just)
                self.assertEqual(starts["no_start_s"], None if just[0] is None else 0.0)
                await self.run_for(420)
                starts = self.starts()
                self.assertEqual((starts["since_last_start_s"], starts["stalled"]), later)
                self.assertEqual(starts["no_start_s"], 420.0)  # the time watched

    async def test_a_hold_and_its_grace_are_no_stall_and_the_420_s_begin_when_it_ends(self):
        self.deliver(1, "queued")
        for end, grace in (("released", 210), ("expired", 0)):
            with self.subTest(end):
                maintenance_hold.write(self.tmp, maintenance_hold.Hold("swap", self.clock(), 900.0))
                await self.run_for(885)
                self.assertEqual((self.starts()["stalled"], self.starts()["hold"]), (False, True))
                self.assertGreater(self.starts()["oldest_wait_s"], 300)
                if end == "released":
                    maintenance_hold.path(self.tmp).unlink()
                ended = self.clock() + 15
                seen = []
                for _ in range(40):
                    [(at, stalled, _)] = await self.run_for(15)
                    seen.append((at - ended, stalled, self.starts()["hold"]))
                self.assertEqual(max((at for at, _, hold in seen if hold), default=0), grace)
                self.assertEqual([stalled for _, stalled, _ in seen], [False] * 28 + [True] * 12)

    async def test_the_check_outside_waits_twelve_minutes_after_a_hold(self):
        self.deliver(1, "queued")
        self.guard_state({"at": self.clock(), "stall": {"mode": "act", "active": False, "since": None}})  # its last word
        for end in ("released", "expired"):
            with self.subTest(end):
                maintenance_hold.write(self.tmp, maintenance_hold.Hold("swap", self.clock(), 900.0))
                await self.run_for(885)
                self.assertEqual((self.starts()["no_start_s"], self.offhost_verdict()), (None, "maintenance_hold"))
                if end == "released":
                    maintenance_hold.path(self.tmp).unlink()
                ended, verdicts = self.clock() + 15, {}
                for _ in range(50):
                    await self.run_for(15)
                    after, starts = self.clock() - ended, self.starts()
                    self.assertEqual(starts["no_start_s"], None if starts["hold"] else after)
                    self.assertGreater(starts["since_last_start_s"], 885 + after)
                    verdicts[after] = self.offhost_verdict()
                self.assertEqual((verdicts[405], verdicts[420], verdicts[660]), ("not_stalled", "too_short", "too_short"))
                self.assertEqual(min(after for after, verdict in verdicts.items() if verdict == "stuck"), 720)

    async def test_a_hold_that_ended_while_the_scheduler_was_down_is_no_time_without_a_start(self):
        self.bind()
        self.sched.save()
        self.clock.advance(1000)  # held, stopped and released: the next scheduler cannot know
        self.serve()
        await self.sched.adopt()
        self.deliver(1, "queued", created_at=iso(self.clock() - T0))
        await self.sched.idle()
        self.guard_state({"at": self.clock(), "stall": {"mode": "act", "active": False, "since": None}})
        await self.run_for(705)
        self.assertEqual((self.starts()["since_last_start_s"], self.starts()["no_start_s"]), (1710.0, 710.0))
        self.assertEqual((self.starts()["stalled"], self.offhost_verdict()), (True, "too_short"))
        await self.run_for(15)
        self.assertEqual(self.offhost_verdict(), "stuck")

    async def test_a_hold_that_expired_since_the_last_plan_has_ended(self):
        self.deliver(1, "queued")
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("swap", self.clock(), 900.0))
        await self.run_for(885)
        self.clock.advance(15.5)
        starts = self.sched.health()["starts"]
        self.assertEqual((starts["stalled"], starts["hold"], starts["no_start_s"]), (False, False, 0.5))

    async def test_a_job_that_leaves_the_queue_waits_no_more_before_the_next_view(self):
        self.deliver(1, "queued")
        await self.run_for(400)
        self.deliver(2, "queued", created_at=iso(self.clock() - T0))
        await self.run_for(120)
        self.assertEqual((self.starts()["oldest_wait_s"], self.starts()["stalled"]), (511.0, True))
        self.deliver(1, "completed", conclusion="cancelled")
        starts = self.sched.health()["starts"]
        self.assertEqual((starts["oldest_wait_s"], starts["stalled"]), (120.0, False))

    async def test_a_running_job_seen_again_after_a_restart_is_no_new_start(self):
        self.host.snap["mem_available_gib"] = 200.0
        self.deliver(1, "queued")
        await self.sched.idle()
        self.sched.step()
        await self.sched.idle()
        self.deliver(1, "in_progress", runner_name=self.only_vm().runner_name)
        self.assertEqual(self.starts()["since_last_start_s"], 0.0)
        self.sched.save()
        for _ in range(2):  # the second restart reads what the first one saved
            self.clock.advance(1000)
            self.serve()
            await self.sched.adopt()
            self.deliver(1, "in_progress", runner_name=self.only_vm().runner_name)
            self.assertEqual(self.sched.jobs[1].vm, self.only_vm())
            self.sched.save()
        self.assertEqual((self.starts()["since_last_start_s"], self.starts()["stalled"]), (2000.0, None))

    async def test_nothing_is_known_until_the_vms_are_adopted_and_the_queue_is_read(self):
        self.sched.adoption_pending = True  # as while fcd does not answer adopt()
        self.deliver(1, "queued")
        await self.sched.idle()
        self.clock.advance(900)
        starts = self.starts()
        self.assertEqual((starts["oldest_wait_s"], starts["stalled"], starts["hold"]), (901.0, None, None))
        self.serve()
        self.sched.reconciled_at = None
        self.assertEqual({stalled for _, stalled, _ in await self.run_for(900)}, {None})
        self.deliver(1, "queued", created_at=iso(self.clock() - T0))
        self.assertIs((await self.run_for(330))[-1][1], True)  # a job it heard of waits: that much is known

    async def test_a_list_of_jobs_as_old_as_the_guard_refuses_proves_no_empty_queue(self):
        seen = await self.run_for(1200)  # GitHub stopped answering after the first list
        self.assertEqual([stalled for _, stalled, _ in seen], [None] * 27 + [False] * 33 + [None] * 20)

    async def test_the_time_before_a_slow_adoption_ended_counts_for_nothing(self):
        self.sched.save()
        self.serve()
        answers = [lambda: self.clock.advance(900), lambda: None]

        async def listed():
            answers.pop(0)()
            if answers:
                raise FcdError("unavailable")
            return []

        with patch.object(self.sched.providers["local"], "list", listed):
            await self.sched.adopt()
        self.deliver(1, "queued", created_at=iso(self.clock() - T0))
        await self.sched.idle()
        self.assertEqual([stalled for _, stalled, _ in await self.run_for(435)], [None] * 27 + [True] * 2)

    async def test_a_job_seen_long_after_it_started_started_then(self):
        self.host.snap["mem_available_gib"] = 200.0
        self.deliver(1, "queued")
        await self.sched.idle()
        self.sched.step()
        await self.sched.idle()
        started = iso(self.clock() - T0)
        self.clock.advance(1000)
        self.deliver(1, "in_progress", runner_name=self.only_vm().runner_name, steps=[{"started_at": started}])
        self.assertEqual(self.starts()["since_last_start_s"], 1000.0)

    async def test_the_guards_age_mode_and_switch_come_from_its_state_even_under_a_hold(self):
        none = {"age_s": None, "stall_mode": None, "stall_since": None}
        self.assertEqual(self.starts()["guard"], none)  # it never ran
        now = self.clock()
        stall = {"mode": "act", "active": True, "since": now - 900, "reason": "starts_stalled:small:437s:no_start=432s"}
        self.assertEqual(self.guard_state({"at": now, "stall": stall}), {"age_s": 5.0, "stall_mode": "act", "stall_since": now - 900})
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("swap", self.clock(), 900.0))
        self.clock.advance(3600)  # stale: the age grows, and the last word stands
        self.assertEqual(self.starts()["guard"], {"age_s": 3605.0, "stall_mode": "act", "stall_since": now - 900})
        now = self.clock()
        self.assertEqual(self.guard_state({"at": now, "stall": {**stall, "active": False}})["stall_since"], None)
        self.assertEqual(self.guard_state({"at": now})["stall_mode"], "off")  # it writes no `stall` while off
        for garbled in ("", "{torn", "[]", "null", "{}", '{"at": "now"}', '{"at": NaN}', '{"at": 1' + "0" * 400 + "}",
                        '{"at": true}', json.dumps({"at": now + 1e6}), json.dumps({"at": now, "stall": None}),
                        json.dumps({"at": now, "stall": {"mode": "<b>", "active": True}}), "[" * 100_000):
            with self.subTest(garbled[:40]):
                self.assertEqual(self.guard_state(garbled), none)
        self.assertIsNone(self.guard_state({"at": now, "stall": {**stall, "since": "x"}})["stall_since"])

    async def test_a_failure_is_nulls_and_never_a_failed_answer_or_loop(self):
        unknown = {"oldest_wait_s": None, "since_last_start_s": None, "no_start_s": None, "stalled": None, "hold": None,
                   "guard": {"age_s": None, "stall_mode": None, "stall_since": None}}
        with contextlib.redirect_stderr(io.StringIO()) as logged:
            with patch.object(self.sched, "starts_known", side_effect=RuntimeError("x")):
                self.assertEqual([self.starts(), self.starts()], [unknown, unknown])
            self.clock.advance(3600)
            with patch.object(self.sched, "queue_view", side_effect=RuntimeError("y")):
                self.sched.step()
                self.assertEqual(self.sched.health()["starts"]["stalled"], None)
        self.assertEqual([json.loads(line)["error"] for line in logged.getvalue().splitlines() if "starts_failed" in line],
                         ["RuntimeError('x')", "RuntimeError('y')"])  # each said once

    async def test_health_is_numbers_and_fixed_words_only_and_costs_no_file_or_queue_view(self):
        self.serve(repositories=(REPO, "acme/gadgets"))
        self.deliver(1, "queued", labels=MEDIUM)
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("secret swap", self.clock(), 900.0))
        self.guard_state({"at": self.clock(), "stall": {"mode": "act", "active": True, "since": self.clock() - 1.0, "reason": "medium"}})
        with patch.object(self.sched, "queue_view", side_effect=AssertionError), \
                patch.object(Path, "read_text", side_effect=AssertionError):
            starts = self.sched.health()["starts"]
        self.assertEqual(set(starts), {"oldest_wait_s", "since_last_start_s", "no_start_s", "stalled", "hold", "guard"})
        values = [*starts["guard"].values(), *(value for key, value in starts.items() if key != "guard")]
        self.assertTrue(all(value is None or type(value) in (int, float, bool) or value == "act" for value in values), starts)

    async def test_the_loop_views_the_queue_itself_only_once_nobody_else_does(self):
        with patch.object(self.sched, "queue_view", wraps=self.sched.queue_view) as view:
            for _ in range(8):
                self.clock.advance(15)
                self.sched.status()  # the guard's poll
                self.sched.step()
            self.assertEqual(view.call_count, 0)
            for _ in range(8):
                self.clock.advance(15)
                self.sched.step()
            self.assertEqual(view.call_count, 2)

    def test_the_rule_takes_the_guards_settings_and_a_refused_one_never_stops_the_scheduler(self):
        raw = {"repositories": [REPO], "github_app": {"app_id": 1, "private_key_path": "/k"},
               "webhook": {"secret_path": "/s", "port": 1}}
        path = self.tmp / "config.json"

        def load(**section):
            path.write_text(json.dumps({**raw, "route_guard": section}))
            with contextlib.redirect_stderr(io.StringIO()) as logged:
                return scheduler.load_config(path, env={}, root=self.tmp).stall_rule, logged.getvalue()

        (self.tmp / "guard").mkdir()
        (self.tmp / "guard" / "guard.env").write_text("GUARD_STALL_NO_START_S=600\n")
        rule, logged = load(route_variables=GUARD_ROUTES, stall_wait_s=900)
        self.assertEqual((rule.stall_wait_s, rule.stall_no_start_s, logged), (900.0, 600.0, ""))
        rule, logged = load(route_variables=GUARD_ROUTES, stall_mode="maybe")
        self.assertIsNone(rule)
        self.assertIn("stall_settings_default", logged)
        self.assertEqual(load(), (None, ""))  # no route, so no guard: nothing to say


class TailTests(unittest.TestCase):
    def test_the_last_complete_records_of_a_file_that_is_cut_in_the_middle(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "timelines.jsonl"
            path.write_text("".join(json.dumps({"n": n}) + "\n" for n in range(100)) + '{"torn')
            self.assertEqual([r["n"] for r in scheduler.tail_records(path, 3)], [97, 98, 99])
            small = scheduler.tail_records(path, None, max_bytes=60)
            self.assertTrue(small and all(isinstance(r["n"], int) for r in small))
            self.assertEqual(small[-1]["n"], 99)
            self.assertLess(len(small), 10)  # the cut line is dropped, not parsed
            self.assertEqual(len(scheduler.tail_records(path, None)), 100)
            self.assertEqual(scheduler.tail_records(Path(tmp) / "none.jsonl", 3), [])

class HostTests(unittest.TestCase):
    def test_procfs_and_cgroup_readings(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            root = Path(tmp)
            (root / "proc" / "pressure").mkdir(parents=True)
            (root / "proc" / "4242").mkdir()
            (root / "cg" / "cirunners.slice").mkdir(parents=True)
            (root / "proc" / "meminfo").write_text(
                "MemTotal:       329968364 kB\nMemAvailable:   104857600 kB\n"
            )
            (root / "proc" / "pressure" / "memory").write_text(
                "some avg10=3.25 avg60=0.20 avg300=0.50 total=1\nfull avg10=0.00 avg60=0 avg300=0 total=0\n"
            )
            (root / "proc" / "pressure" / "cpu").write_text(
                "some avg10=41.00 avg60=1 avg300=1 total=1\n"
            )
            for name, value in (
                ("memory.current", "123"), ("memory.high", "max"), ("memory.max", "456"),
            ):  # fmt: skip
                (root / "cg" / "cirunners.slice" / name).write_text(value + "\n")
            (root / "cg" / "cirunners.slice" / "memory.stat").write_text(
                "anon 100\ninactive_file 23\nactive_file 7\n"
            )
            (root / "proc" / "4242" / "status").write_text("Name:\tfirecracker\nVmHWM:\t 2048 kB\nVmRSS:\t 1024 kB\n")
            (root / "proc" / "4242" / "io").write_text("rchar: 9\nwrite_bytes: 8192\ncancelled_write_bytes: 0\n")
            host = scheduler.Host(config("/nowhere"), proc=root / "proc", cgroup=root / "cg")
            snap = host.snapshot()
            self.assertEqual(snap["mem_available_gib"], 100.0)
            self.assertEqual((snap["mem_psi"], snap["cpu_psi"]), (3.25, 41.0))
            self.assertEqual(
                (snap["slice_current"], snap["slice_high"], snap["slice_max"], snap["slice_peak"]),
                (100, None, 456, None),  # memory.current 123 less 23 of idle page cache
            )
            self.assertEqual(host.usage(4242), {"rss_peak": 2048 * 1024, "disk_written": 8192})
            self.assertEqual(host.usage(1), {"rss_peak": None, "disk_written": None})

    def test_dirty_page_cache_stays_in_the_working_set(self):
        # The host keeps VM writes dirty for minutes, and dirty pages cannot be handed back
        # until written: only the clean part of inactive_file is idle cache.
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            root = Path(tmp)
            (root / "cg" / "cirunners.slice").mkdir(parents=True)
            slice_dir = root / "cg" / "cirunners.slice"
            (slice_dir / "memory.current").write_text("1000\n")
            host = scheduler.Host(config("/nowhere"), proc=root / "proc", cgroup=root / "cg")
            for stat, expected in (
                ("inactive_file 400\nfile_dirty 150\nfile_writeback 50\n", 800),
                ("inactive_file 400\nfile_dirty 900\nfile_writeback 0\n", 1000),  # never below current
                ("inactive_file 400\n", 600),  # an older kernel without the fields
                ("anon 1\n", 1000),  # no inactive_file at all: nothing is subtracted
            ):
                (slice_dir / "memory.stat").write_text(stat)
                self.assertEqual(host.working_set(), expected, stat)


LARGE = ["self-hosted", "Linux", "X64", "ci-runners-large"]
FAST_SIZE_ENTRY = {"name": "fast", "size": "fast", "charge_gib": 1, "peak_default_gib": 1.5}


def fast_size_registry():
    """config.json `classes` pointing the fast lane at fcd's 2 vCPU / 2 GiB `fast` size."""
    return ci_classes.parse([{"name": "small"}, {"name": "medium"}, {"name": "large"}, FAST_SIZE_ENTRY])


def restore_report(**states):
    return {"enabled": True, "classes": {size: {"state": state, "error": None} for size, state in states.items()}}


class FastSizeTests(SchedulerCase):
    """The fast class at fcd size `fast`: created at it only once fcd serves it ready to restore; otherwise at small,
    with the reason in status.json, while every other class is admitted as before. The default registry never changes."""

    def fast_sched(self):
        registry = fast_size_registry()
        return self.make(classes=registry, **{**{s: registry.defaults(s) for s in ci_classes.SETTINGS}, "warm": {}})

    async def jobs_of_every_class(self, sched):
        for job_id, labels in ((1, SMALL), (2, MEDIUM), (3, LARGE), (4, FAST)):
            sched.on_webhook("workflow_job", payload(job_id, "queued", labels=labels))
        for _ in range(4):
            await sched.idle()
            sched.step()
        await sched.idle()

    async def test_the_default_registry_creates_fast_at_small_and_reports_no_fallback(self):
        self.assertEqual(ci_classes.DEFAULT.size_of("fast"), "small")
        await self.jobs_of_every_class(self.sched)
        self.assertEqual(sorted(op["class"] for op in self.fcd.ops("create")), ["large", "medium", "small", "small"])
        self.assertEqual(self.sched.status()["size_fallbacks"], {})
        self.assertEqual(self.sched.cfg.charge_gib, {"small": 2, "medium": 4, "large": 8, "fast": 2})

    async def test_the_override_creates_fast_at_size_fast_and_charges_one_gib(self):
        self.fcd.shapes = {**self.fcd.shapes, "fast": {"vcpus": 2, "memory_gib": 2}}
        self.fcd.restore = restore_report(small="ready", medium="ready", large="ready", fast="ready")
        sched = self.fast_sched()
        await sched.sample()  # fcd serves size fast: the configured figures apply
        self.assertEqual((sched.cfg.charge_gib["fast"], sched.cfg.peak_default_gib["fast"]), (1, 1.5))
        self.assertEqual(scheduler.expected_peaks(sched.cfg, {})["class"]["fast"], 1.5)  # max(peak default, charge)
        self.assertEqual(sched.create_size("fast"), "fast")
        sched.on_webhook("workflow_job", payload(1, "queued", labels=FAST))
        for _ in range(4):
            await sched.idle()
            sched.step()
        await sched.idle()
        self.assertEqual(self.fcd.ops("create"), [{"class": "fast"}])
        [vm] = sched.vms
        self.assertEqual(vm.shape, {"vcpus": 2, "memory_gib": 2})
        status = sched.status()
        self.assertEqual(status["size_fallbacks"], {})
        self.assertEqual({c["name"]: (c["size"], c["vcpus"]) for c in status["classes"]}["fast"], ("fast", 2))

    async def test_an_fcd_without_the_fast_size_serves_fast_at_small_and_admits_the_others(self):
        sched = self.fast_sched()  # FakeFcd's shapes have no fast: an fcd that predates the size
        self.assertEqual(sched.status()["size_fallbacks"]["fast"]["reason"], "fcd_not_read_yet")
        await self.jobs_of_every_class(sched)
        self.assertEqual(sorted(op["class"] for op in self.fcd.ops("create")), ["large", "medium", "small", "small"])
        self.assertEqual({vm.kind for vm in sched.vms}, {"small", "medium", "large", "fast"})
        with patch.object(scheduler, "log") as logged:
            await sched.sample()  # fcd's reading: it does not list the size at all
        self.assertEqual(
            sched.status()["size_fallbacks"],
            {"fast": {"configured": "fast", "serving": "small", "reason": "fcd_does_not_know_size"}},
        )
        self.assertIn(
            ("size_fallback", {"kind": "fast", "configured": "fast", "serving": "small", "reason": "fcd_does_not_know_size"}),
            [(c.args[0], c.kwargs) for c in logged.call_args_list],
        )

    async def test_a_fallen_back_class_is_charged_and_expected_at_its_built_in_figures_until_its_size_serves(self):
        # The fast class at small is an 8 GiB small VM: admission charges it 2 GiB and expects 2.0, the default fast entry's
        # figures, not the 1 / 1.5 configured for a 2 GiB fast VM; once fcd serves size fast it is charged 1 and expects 1.5.
        sched = self.fast_sched()
        small = (sched.cfg.charge_gib["small"], sched.cfg.peak_default_gib["small"])
        for reading in ("not read yet", "fcd without fast"):
            with self.subTest(reading):
                if reading != "not read yet":
                    await sched.sample()
                self.assertIn("fast", sched.status()["size_fallbacks"])
                self.assertEqual((sched.cfg.charge_gib["fast"], sched.cfg.peak_default_gib["fast"]), (2, 2.0))
                self.assertEqual(sched.peaks["class"]["fast"], 2.0)
                self.assertEqual(scheduler.admission(sched.cfg, {"mem_available_gib": sched.cfg.mem_reserve_gib + 1.5, "mem_psi": 0, "cpu_psi": 0},
                                                     0, 0, "fast"), "available_memory")  # 1.5 GiB free fits a 1 GiB charge, not 2
        self.fcd.shapes = {**self.fcd.shapes, "fast": {"vcpus": 2, "memory_gib": 2}}
        self.fcd.restore = restore_report(small="ready", medium="ready", large="ready", fast="ready")
        await sched.sample()
        self.assertEqual(sched.status()["size_fallbacks"], {})
        self.assertEqual((sched.cfg.charge_gib["fast"], sched.cfg.peak_default_gib["fast"]), (1, 1.5))
        self.assertEqual(sched.peaks["class"]["fast"], 1.5)
        self.assertEqual((sched.cfg.charge_gib["small"], sched.cfg.peak_default_gib["small"]), small)  # others untouched
        self.fcd.restore = restore_report(small="ready", medium="ready", large="ready", fast="refused")
        await sched.sample()  # the size stops serving: back to the built-in figures
        self.assertEqual((sched.cfg.charge_gib["fast"], sched.peaks["class"]["fast"]), (2, 2.0))

    async def test_a_fast_size_without_a_ready_snapshot_falls_back_until_it_is_ready(self):
        self.fcd.shapes = {**self.fcd.shapes, "fast": {"vcpus": 2, "memory_gib": 2}}
        self.fcd.restore = restore_report(small="ready", medium="ready", large="ready", fast="refused")
        sched = self.fast_sched()
        await sched.sample()
        self.assertEqual(sched.create_size("fast"), "small")
        self.assertEqual(sched.status()["size_fallbacks"]["fast"]["reason"], "size_snapshot_not_ready")
        self.assertEqual(sched.shapes["fast"], {"vcpus": 2, "memory_gib": 8})  # what a fast create gets now: a small VM
        self.fcd.restore = restore_report(small="ready", medium="ready", large="ready", fast="ready")
        await sched.sample()
        self.assertEqual((sched.create_size("fast"), sched.status()["size_fallbacks"]), ("fast", {}))


SPOT_LABELS = ["self-hosted", "Linux", "X64", "spot-pool-x"]  # a plugin provider's class; no deployment's name


class NoFcd:
    """A controller's fcd: no socket. Every call is recorded and fails as a missing socket does."""

    def __init__(self):
        self.calls = []

    async def call(self, op, timeout, **fields):
        self.calls.append(op)
        raise FcdError("unavailable", "no fcd socket")


class SpotMachine(scheduler.capacity.CapacityProvider):
    def __init__(self, name):
        self.name, self.vms, self.made = name, set(), 0

    def supports_tools(self, kind):
        return False

    async def create(self, kind, scratch=None, tools=False):
        self.made += 1
        vm = f"m1-{self.made}"
        self.vms.add(vm)
        return {"vm": vm, "runner_name": scheduler.RUNNER_PREFIX + vm}

    async def assign(self, vm, jit_config):
        return {}

    async def destroy(self, vm):
        self.vms.discard(vm.id)
        return {"vm": vm.id, "gone": True}

    async def list(self):
        return set(self.vms)

    def usage(self, vm):
        return {"rss_peak": None, "disk_written": None}

    def health(self):
        return {"vms": len(self.vms)}


class SpotFleet:
    """The smallest plugin fleet (providers.py's contract): one machine, room for two VMs of each class."""

    def __init__(self, ctx):
        self.ctx, self.planned = ctx, []
        self.machine = ctx.providers[f"{ctx.provider}:m1"] = SpotMachine(f"{ctx.provider}:m1")

    def tick(self, now):
        pass

    def plan(self, wanted, oldest, tools_wanted=None):
        self.planned.append(dict(wanted))
        return [(kind, self.machine.name) for kind, count in wanted.items() for _ in range(min(count, 2))]

    def live(self, kind):
        return True

    def headroom(self, kind, tools=False):
        return 2 - len(self.machine.vms)

    def remaining_headroom(self, kind, reserved, oldest):
        return max(0, self.headroom(kind) - sum(reserved.values()))

    def restore(self, vm):
        self.machine.vms.add(vm.id)

    def health(self):
        return {"healthy": True, "machines": 1}

    def routes(self):
        return {}


class ControllerOnlyTests(SchedulerCase):
    """A registry with no local class (a controller-only host): the scheduler starts, adopts and plans through the
    plugin fleet alone, never asks fcd anything, and /status.json shows no local pool."""

    RAW = {"repositories": [REPO], "github_app": {"app_id": 1, "private_key_path": "/unused"},
           "webhook": {"secret_path": "unused"}, "host": {"mode": "controller"},
           "providers": {"plugins": [{"module": "spot_fleet", "provider": "spot"}]},
           "classes": [{"name": "spot-x", "provider": "spot", "placement_class": "spot-x", "labels": SPOT_LABELS}]}

    def load(self, raw):
        path = self.tmp / "config.json"
        path.write_text(json.dumps(raw))
        module = types.SimpleNamespace(create=SpotFleet)
        return scheduler.load_config(path, env={}, root=self.tmp, importer=lambda name: module)

    def make(self, **overrides):
        self.fcd = NoFcd()
        cfg = self.load(self.RAW)
        for name, value in {"warm": {}, "poll_workflows": [], **overrides}.items():
            setattr(cfg, name, value)
        sched = scheduler.Scheduler(cfg, self.fcd, self.gh, self.host, clock=self.clock, sleep=no_sleep,
                                    blocking=inline, sink=self.rows.append)
        sched.reconcile_at = float("inf")
        sched.resource_reader = types.SimpleNamespace(read=lambda now: {})
        sched.fork_runs = False
        sched.fork_check_at = self.clock() + cfg.host_fork_check_s
        return sched

    async def test_it_starts_adopts_and_plans_with_zero_local_classes_and_never_asks_fcd(self):
        quiet = patch.object(scheduler, "log", lambda *args, **fields: None)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.assertTrue(self.sched.controller)
        self.assertEqual(self.sched.local_classes, ())
        self.assertNotIn("local", self.sched.providers)
        # A restart: a saved row of the fleet comes back, an old local row is dropped, and adoption never waits on fcd.
        self.sched.state_path = self.tmp / "state.json"
        rows = [{"kind": "spot-x", "created_t": self.clock(), "id": "m1-9", "provider": "spot:m1",
                 "runner_name": scheduler.RUNNER_PREFIX + "m1-9", "state": "assigned", "repository": REPO,
                 "assigned_t": self.clock()},
                {"kind": "small", "created_t": self.clock(), "id": "f" * 32, "provider": "local",
                 "runner_name": scheduler.RUNNER_PREFIX + "f" * 32, "state": "assigned", "repository": REPO}]
        self.sched.state_path.write_text(json.dumps({"vms": rows}))
        await asyncio.wait_for(self.sched.adopt(), 5)
        self.assertEqual([vm.id for vm in self.sched.vms], ["m1-9"])
        for job_id in (1, 2):  # the adopted idle runner takes one; the fleet starts a VM for the other
            self.sched.observe({"id": job_id, "run_id": 7, "run_attempt": 1, "labels": SPOT_LABELS, "status": "queued",
                                "queued_at": self.clock(), "head_repo": REPO, "repository": REPO})
        await self.settle()
        self.assertIn({"spot-x": 1}, self.sched.remote.planned)
        self.assertEqual(sorted(vm.provider for vm in self.sched.vms), ["spot:m1", "spot:m1"])
        await self.sched.sample()
        await self.sched.sweep_registrations()
        self.assertEqual(self.fcd.calls, [])
        self.assertEqual(self.sched.counters["sample_failed"], 0)
        status = self.sched.status()
        self.assertEqual(sorted(status["providers"]), ["spot:m1"])
        self.assertEqual(status["fcd"], {})
        self.assertIs(status["remote"]["healthy"], True)

    async def test_a_controller_host_mode_beside_a_local_class_refuses_the_start(self):
        with self.assertRaisesRegex(ValueError, "^controller_mode_local_class: "):
            self.load({**self.RAW, "classes": [{"name": "small"}, *self.RAW["classes"]]})
        with self.assertRaisesRegex(ValueError, "^pool_mode_without_local_class: "):
            self.load({**self.RAW, "host": {"mode": "pool"}})
        self.assertTrue(self.make().controller)  # host.mode unset: the classes alone make it a controller


class ConfigTests(unittest.TestCase):
    def test_env_overrides_the_config_file_which_overrides_the_defaults(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "repositories": [REPO],
                        "github_app": {"app_id": 1, "private_key_path": "/k"},
                        "webhook": {"secret_path": "/s", "port": 9999},
                        "scheduler": {"orphan_s": 10, "warm": {"small": 7}},
                    }
                )
            )
            cfg = scheduler.load_config(
                path, env={"SCHED_WARM": '{"large": 3}', "SCHED_TICK_S": "0.5"}, root=tmp
            )
            self.assertEqual((cfg.port, cfg.orphan_s, cfg.tick_s), (9999, 10.0, 0.5))
            self.assertEqual(cfg.warm, {"small": 7, "medium": 2, "large": 3, "fast": 2})
            self.assertEqual(cfg.reconcile_s, 300.0)
            self.assertEqual(cfg.mem_reserve_gib, 48.0)

    def test_the_growth_reserve_is_tuned_by_environment(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "repositories": [REPO],
                        "github_app": {"app_id": 1, "private_key_path": "/k"},
                        "webhook": {"secret_path": "/s"},
                    }
                )
            )
            cfg = scheduler.load_config(path, env={}, root=tmp)
            self.assertEqual(
                (cfg.peak_quantile, cfg.peak_min_jobs, cfg.peak_job_runs, cfg.growth_margin_gib),
                (90, 20, 50, 12.0),
            )
            self.assertEqual(cfg.peak_default_gib, {"small": 8.0, "medium": 12.0, "large": 20.0, "fast": 2.0})
            env = {
                "SCHED_PEAK_QUANTILE": "75", "SCHED_GROWTH_MARGIN_GIB": "20",
                "SCHED_PEAK_DEFAULT_GIB": '{"medium": 14}',
            }  # fmt: skip
            cfg = scheduler.load_config(path, env=env, root=tmp)
            self.assertEqual((cfg.peak_quantile, cfg.growth_margin_gib), (75, 20.0))
            self.assertEqual(cfg.peak_default_gib, {"small": 8.0, "medium": 14, "large": 20.0, "fast": 2.0})
            with self.assertRaises(ValueError):
                scheduler.load_config(path, env={"SCHED_PEAK_DEFAULT_GIB": '{"huge": 1}'}, root=tmp)

    def test_a_malformed_repository_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"repositories": ["no-slash"]}))
            with self.assertRaises(ValueError):
                scheduler.load_config(path, env={}, root=tmp)

    def test_a_config_without_repositories_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"github_app": {}, "webhook": {"secret_path": "s"}}))
            with self.assertRaisesRegex(ValueError, "missing_repositories"):
                scheduler.load_config(path, env={}, root=tmp)
        self.assertEqual(config("/unused").repositories, ())  # a hand-built Config serves its `repo` alone

    def test_the_slice_and_labels_come_from_the_configured_names_unless_the_scheduler_sets_a_slice(self):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            raw = {"repositories": [REPO], "github_app": {}, "webhook": {"secret_path": "s"}}
            path.write_text(json.dumps(raw))
            cfg = scheduler.load_config(path, env={}, root=tmp)
            self.assertEqual((cfg.slice, cfg.classes.labels("small")[-1]), ("cirunners.slice", "ci-runners-small"))
            # The names a deployment had before they were configurable (ci_names.py).
            path.write_text(json.dumps({**raw, "name_prefix": "codepress"}))
            cfg = scheduler.load_config(path, env={}, root=tmp)
            self.assertEqual((cfg.slice, cfg.classes.labels("small")[-1]), ("codepressci.slice", "codepress-ci-small"))
            path.write_text(json.dumps({**raw, "name_prefix": "codepress", "scheduler": {"slice": "own.slice"}}))
            self.assertEqual(scheduler.load_config(path, env={}, root=tmp).slice, "own.slice")
            self.assertEqual(scheduler.load_config(path, env={"SCHED_SLICE": "env.slice"}, root=tmp).slice, "env.slice")
        self.assertEqual(scheduler.DEFAULT_ROOT, Path(scheduler.ci_names.DEFAULT.root))


class FcdClientTests(unittest.IsolatedAsyncioTestCase):
    async def serve(self, handler):
        directory = tempfile.mkdtemp(prefix="sched-")
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = f"{directory}/fcd.sock"
        server = await asyncio.start_unix_server(handler, path=path)
        self.addAsyncCleanup(self.stop, server)
        return scheduler.FcdClient(path)

    @staticmethod
    async def stop(server):
        server.close()
        await server.wait_closed()

    async def test_replies_errors_and_large_frames(self):
        seen = []

        async def handler(reader, writer):
            request = json.loads(await reader.readline())
            seen.append(request)
            if request["op"] == "metrics":
                reply = {"ok": True, "vms": [{"vm": "x" * 100}] * 2000}  # well past 64 KiB
            elif request["op"] == "create":
                reply = {"ok": False, "error": "capacity", "detail": "full"}
            else:
                reply = {"ok": True, "vm": request["vm"]}
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
            writer.close()

        client = await self.serve(handler)
        self.assertEqual((await client.call("destroy", 5, vm="a"))["vm"], "a")
        self.assertEqual(len((await client.call("metrics", 5))["vms"]), 2000)
        with self.assertRaises(FcdError) as caught:
            await client.call("create", 5, **{"class": "small"})
        self.assertEqual((caught.exception.code, caught.exception.detail), ("capacity", "full"))
        self.assertEqual(seen[0], {"op": "destroy", "vm": "a"})

    async def test_a_daemon_that_is_absent_or_hangs_up_is_unavailable(self):
        async def hang_up(reader, writer):
            await reader.readline()
            writer.close()

        client = await self.serve(hang_up)
        with self.assertRaises(FcdError) as caught:
            await client.call("list", 5)
        self.assertEqual(caught.exception.code, "unavailable")
        with self.assertRaises(FcdError) as caught:
            await scheduler.FcdClient("/nonexistent/fcd.sock").call("list", 5)
        self.assertEqual(caught.exception.code, "unavailable")


class FakeResponse:
    def __init__(self, body):
        self.body = json.dumps(body).encode() if body is not None else b""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        return self.body


class Truncated(FakeResponse):
    """The connection closed 10 bytes into a body that had a Content-Length."""

    def read(self):
        raise http.client.IncompleteRead(self.body[:10], len(self.body) - 10)


class Gzipped(FakeResponse):
    def __init__(self, body, cut=0):
        super().__init__(body)
        self.body = gzip.compress(self.body)[: len(gzip.compress(self.body)) - cut]
        self.headers = {"content-encoding": "gzip"}


class GitHubClientTests(unittest.TestCase):
    def test_the_mint_post_gets_its_own_short_timeout_and_every_other_request_the_default(self):
        timeouts = []

        def opener(request, timeout):
            timeouts.append((request.get_method(), request.full_url.rsplit("/", 1)[1], timeout))
            if request.get_method() == "POST":
                return FakeResponse({"encoded_jit_config": "JIT", "runner": {"id": 5}})
            return FakeResponse({"runners": []} if "runners?" in request.full_url else None)

        github = scheduler.GitHub(config("/nowhere"), opener=opener, now=lambda: 1000.0, sleep=lambda _s: None)
        github.token = types.SimpleNamespace(get=lambda: "token", expires_at=float("inf"))
        github.mint("fc-ci-x", "small", timeout=scheduler.MINT_TIMEOUT_S)
        github.mint("fc-ci-y", "small")
        github.runners()
        github.delete_runner(5)
        github.runners(timeout=3.5)
        self.assertEqual([t for _m, _p, t in timeouts],
                         [scheduler.MINT_TIMEOUT_S, scheduler.REQUEST_TIMEOUT_S, scheduler.REQUEST_TIMEOUT_S,
                          scheduler.REQUEST_TIMEOUT_S, 3.5])

    def test_a_slow_token_refresh_counts_against_the_mints_deadline(self):
        sent, clock = [], [1000.0]

        def opener(request, timeout):
            sent.append(timeout)
            return FakeResponse({"encoded_jit_config": "JIT", "runner": {"id": 5}})

        def slow_token():
            clock[0] += 6.0  # the installation token is refreshed first, slowly
            return "token"

        github = scheduler.GitHub(config("/nowhere"), opener=opener, now=lambda: clock[0], sleep=lambda _s: None)
        github.token = types.SimpleNamespace(get=slow_token, expires_at=float("inf"))
        github.mint("fc-ci-x", "small", timeout=scheduler.MINT_TIMEOUT_S)
        self.assertEqual(sent, [scheduler.MINT_TIMEOUT_S - 6.0])  # what is left after the refresh
        with self.assertRaises(GithubError) as caught:
            github.mint("fc-ci-y", "small", timeout=5.0)  # the refresh alone spends it: nothing is sent
        self.assertIsNone(caught.exception.status)
        self.assertEqual(len(sent), 1)

    def test_a_request_whose_budget_is_spent_is_not_sent_and_a_budgeted_get_is_not_retried(self):
        sent = []
        clock = [1000.0]

        def opener(request, timeout):
            sent.append(timeout)
            clock[0] += timeout
            raise TimeoutError("timed out")

        github = scheduler.GitHub(config("/nowhere", github_attempts=4), opener=opener, now=lambda: clock[0],
                                  sleep=lambda _s: None)
        github.token = types.SimpleNamespace(get=lambda: "token", expires_at=float("inf"))
        with self.assertRaises(GithubError) as caught:
            github.runners(timeout=2.0)
        self.assertIsNone(caught.exception.status)
        self.assertEqual(sent, [2.0])  # one try, inside the budget
        with self.assertRaises(GithubError):
            github.request("GET", "/x", deadline=clock[0] - 1)
        self.assertEqual(sent, [2.0])  # nothing sent past its deadline

    def client(self, answers, **cfg):
        sent, self.sleeps = [], []

        def opener(request, timeout):
            sent.append((request.get_method(), request.full_url.split("api.github.com")[1],
                         json.loads(request.data) if request.data else None))  # fmt: skip
            answer = answers.pop(0)
            if isinstance(answer, int):
                raise urllib.error.HTTPError(request.full_url, answer, "x", {}, io.BytesIO(b"{}"))
            return answer if isinstance(answer, FakeResponse) else FakeResponse(answer)

        github = scheduler.GitHub(config("/nowhere", **cfg), opener=opener, sleep=self.sleeps.append)
        github.token = types.SimpleNamespace(get=lambda: "ghs_SECRET", expires_at=1)
        return github, sent

    def etag_client(self, answers):
        """answers: path (before &page) -> a list of (status, ETag, body) in the order they are served."""
        sent = []

        def opener(request, timeout):
            path = request.full_url.split(f"/repos/{REPO}/actions")[1].split("&per_page")[0]
            sent.append((path, request.get_header("If-none-match")))
            status, etag, body = answers[path].pop(0)
            if status == 304:
                raise urllib.error.HTTPError(request.full_url, 304, "not modified", {}, io.BytesIO(b""))
            response = FakeResponse(body)
            response.headers = {"etag": etag, "x-ratelimit-remaining": "4321"}
            return response

        github = scheduler.GitHub(config("/nowhere"), opener=opener, now=lambda: 100.0)
        github.token = types.SimpleNamespace(get=lambda: "token", expires_at=1)
        return github, sent

    def test_the_active_runs_are_both_lists_and_an_unchanged_one_is_a_304_that_returns_the_remembered_answer(self):
        run7, run8, run9 = {"id": 7}, {"id": 8}, {"id": 9}
        github, sent = self.etag_client({
            "/runs?status=queued": [(200, '"q1"', {"workflow_runs": [run7]}), (304, None, None)],
            "/runs?status=in_progress": [(200, '"p1"', {"workflow_runs": [run8, run7]}), (200, '"p2"', {"workflow_runs": [run8]})],
            "/runs?status=pending": [(200, '"h1"', {"workflow_runs": [run9]}), (304, None, None)],
            "/runs?status=waiting": [(200, '"w1"', {"workflow_runs": []}), (304, None, None)],
        })  # fmt: skip
        self.assertEqual(sorted(r["id"] for r in github.active_runs()), [7, 8, 9])  # a run listed twice once
        self.assertEqual(github.rate_remaining, 4321)
        self.assertEqual(sorted(r["id"] for r in github.active_runs()), [7, 8, 9])
        second = [call for call in sent if call[1]]
        self.assertEqual(sorted(second), [("/runs?status=in_progress", '"p1"'), ("/runs?status=pending", '"h1"'),
                                          ("/runs?status=queued", '"q1"'), ("/runs?status=waiting", '"w1"')])  # fmt: skip

    def test_a_runs_jobs_are_its_latest_attempt_with_the_runs_repository_and_path(self):
        run = {"id": 8, "path": ".github/workflows/ci.yml", "head_repository": {"full_name": REPO}}
        github, sent = self.etag_client({
            "/runs/8/jobs?filter=latest": [(200, '"j1"', {"jobs": [payload(2, "in_progress", run_id=8, runner="fc-ci-x")["workflow_job"]]}), (304, None, None)],
        })  # fmt: skip
        [rec] = github.run_jobs(run)
        self.assertEqual((rec["id"], rec["status"], rec["head_repo"], rec["path"]), (2, "in_progress", REPO, ".github/workflows/ci.yml"))
        self.assertEqual(github.run_jobs(run), [rec])  # unchanged: the 304's remembered body
        self.assertEqual(sent[1], ("/runs/8/jobs?filter=latest", '"j1"'))

    def test_remembered_answers_that_nobody_asks_for_are_dropped(self):
        github, _ = self.etag_client({"/runs/8/jobs?filter=latest": [(200, '"j1"', {"jobs": []})]})
        github.run_jobs({"id": 8})
        github.now = lambda: 100.0 + 301
        github.forget_memo(300)
        self.assertEqual(github.memo, {})

    def test_mint_asks_for_exactly_the_class_labels_and_returns_the_runner_id(self):
        github, sent = self.client(
            [{"encoded_jit_config": "ENC", "runner": {"id": 42}}]
        )
        self.assertEqual(github.mint("fc-ci-abc", "medium"), ("ENC", 42))
        self.assertEqual(
            sent,
            [
                (
                    "POST",
                    f"/repos/{REPO}/actions/runners/generate-jitconfig",
                    {
                        "name": "fc-ci-abc",
                        "runner_group_id": 1,
                        "labels": MEDIUM,
                        "work_folder": "_work",
                    },
                )
            ],
        )

    def test_a_configured_absolute_work_folder_is_what_the_mint_asks_for(self):
        github, sent = self.client([{"encoded_jit_config": "ENC", "runner": {"id": 42}}],
                                   work_folder="/home/runner/_work")
        self.assertEqual(github.mint("fc-ci-abc", "medium"), ("ENC", 42))
        [(_method, path, body)] = sent
        self.assertEqual((path, body["work_folder"]),
                         (f"/repos/{REPO}/actions/runners/generate-jitconfig", "/home/runner/_work"))

    def load_work_folder(self, scheduler_section=None, env=None):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            raw = {"repositories": [REPO], "github_app": {}}
            if scheduler_section is not None:
                raw["scheduler"] = scheduler_section
            path.write_text(json.dumps(raw))
            return scheduler.load_config(path, env=env or {}, root=tmp).work_folder

    def test_a_work_folder_outside_the_rules_is_refused_at_load(self):
        for value in ("../x", "", " ", "work/../../x", "a/..", "/home/../x", ".", "./", "/", " _work", "_work ",
                      "a\nb", None, 3, ["_work"]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^invalid_work_folder:"):
                self.load_work_folder({"work_folder": value})
        with self.assertRaisesRegex(ValueError, "^invalid_work_folder:"):
            self.load_work_folder(env={"SCHED_WORK_FOLDER": "../x"})

    def test_a_fast_runner_is_registered_with_the_fast_label_and_never_the_small_one(self):
        github, sent = self.client([{"encoded_jit_config": "ENC", "runner": {"id": 7}}])
        self.assertEqual(github.mint("fc-ci-abc", "fast"), ("ENC", 7))
        [(_method, _path, body)] = sent
        self.assertEqual(body["labels"], FAST)
        self.assertNotIn("ci-runners-small", body["labels"])

    def test_a_rejected_token_is_replaced_once_and_the_request_retried(self):
        github, sent = self.client([401, {"runners": []}])
        self.assertEqual(github.runners(), [])
        self.assertEqual(len(sent), 2)
        self.assertEqual(github.token.expires_at, 0)

    def test_errors_say_whether_the_request_may_have_succeeded(self):
        for status, ambiguous in ((403, False), (422, False), (502, True)):
            github, _ = self.client([status])
            with self.assertRaises(GithubError) as caught:
                github.mint("n", "small")
            self.assertEqual(caught.exception.ambiguous, ambiguous, status)
        self.assertTrue(GithubError(None, "timed out").ambiguous)

    def test_deleting_a_runner_that_is_already_gone_succeeds(self):
        github, _ = self.client([404])
        github.delete_runner(5)
        github, _ = self.client([422])
        with self.assertRaises(GithubError):
            github.delete_runner(5)

    def test_lists_page_until_a_short_page(self):
        full = [{"n": i} for i in range(100)]
        github, sent = self.client([{"runners": full}, {"runners": [{"n": 100}]}])
        self.assertEqual(len(github.runners()), 101)
        self.assertEqual([path for _m, path, _b in sent if "page=2" in path], sent_paths(sent, 2))

    def test_active_jobs_lists_queued_and_running_runs_and_their_latest_jobs(self):
        run = {"id": 7, "name": "CI", "head_repository": {"full_name": REPO}}
        job = {"id": 1, "run_id": 7, "name": "lint", "labels": SMALL, "status": "queued",
               "created_at": iso(0), "steps": []}  # fmt: skip
        held = {"id": 9, "name": "Delivery", "status": "pending", "head_repository": {"full_name": REPO}}
        held_job = {"id": 2, "run_id": 9, "name": "admit", "labels": SMALL, "status": "pending",
                    "created_at": iso(0), "steps": []}  # fmt: skip
        github, sent = self.client(
            [{"workflow_runs": [run]}, {"workflow_runs": []}, {"workflow_runs": []}, {"workflow_runs": [held]},
             {"jobs": [job]}, {"jobs": [held_job]}]
        )  # fmt: skip
        rec, held_rec = github.active_jobs()
        self.assertEqual((rec["id"], rec["workflow"], rec["head_repo"]), (1, "CI", REPO))
        self.assertEqual((held_rec["id"], held_rec["status"]), (2, "pending"))
        self.assertEqual([path.split("&")[0].rsplit("=", 1)[1] for _m, path, _b in sent[:4]],
                         ["queued", "in_progress", "waiting", "pending"])  # fmt: skip
        self.assertIn("/runs/7/jobs?filter=latest", sent[4][1])
        self.assertIn("/runs/9/jobs?filter=latest", sent[5][1])


    def test_a_queued_job_of_a_completed_run_reads_as_cancelled(self):
        # Once: after a GitHub outage, jobs of completed runs stayed "queued" for hours.
        job = {"id": 1, "run_id": 7, "name": "ci-gate", "labels": SMALL, "status": "queued",
               "created_at": iso(0), "steps": []}  # fmt: skip
        run = {"id": 7, "name": "CI", "status": "completed", "updated_at": iso(60),
               "head_repository": {"full_name": REPO}}  # fmt: skip
        github, _sent = self.client([job, run])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rec = github.job(1)
        self.assertEqual((rec["status"], rec["conclusion"]), ("completed", "cancelled"))
        self.assertIsNotNone(rec["completed_at"])
        self.assertIn('"job_orphaned"', err.getvalue())

    def test_a_queued_job_of_a_running_run_stays_queued(self):
        job = {"id": 1, "run_id": 7, "name": "lint", "labels": SMALL, "status": "queued",
               "created_at": iso(0), "steps": []}  # fmt: skip
        run = {"id": 7, "name": "CI", "status": "in_progress", "head_repository": {"full_name": REPO}}
        github, _sent = self.client([job, run])
        self.assertEqual(github.job(1)["status"], "queued")

    def test_a_running_job_of_a_completed_run_is_left_as_github_says(self):
        job = {"id": 1, "run_id": 7, "name": "lint", "labels": SMALL, "status": "in_progress",
               "created_at": iso(0), "started_at": iso(5), "steps": []}  # fmt: skip
        run = {"id": 7, "name": "CI", "status": "completed", "head_repository": {"full_name": REPO}}
        github, _sent = self.client([job, run])
        self.assertEqual(github.job(1)["status"], "in_progress")

    def test_one_run_whose_job_listing_always_fails_is_skipped_not_the_whole_listing(self):
        # Once: GitHub answered 502 to every read of one Web E2E run's jobs; the whole
        # reconcile failed for good and the route guard sent every class to Blacksmith.
        runs = [{"id": 7, "name": "CI", "head_repository": {"full_name": REPO}},
                {"id": 8, "name": "Web E2E", "head_repository": {"full_name": REPO}}]  # fmt: skip
        job = {"id": 1, "run_id": 7, "name": "lint", "labels": SMALL, "status": "queued",
               "created_at": iso(0), "steps": []}  # fmt: skip
        github, sent = self.client([{"workflow_runs": runs}, {"workflow_runs": []}, *HELD_LISTINGS, {"jobs": [job]}]
                                   + [502] * 4, github_attempts=4)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            [rec] = github.active_jobs()
        self.assertEqual(rec["id"], 1)
        self.assertEqual(github.unreadable_runs, {8})
        self.assertIn('"run_jobs_unreadable"', err.getvalue())
        self.assertEqual(len([p for _m, p, _b in sent if "/runs/8/jobs" in p]), 4)

    def test_every_run_failing_its_job_listing_still_fails_the_listing(self):
        runs = [{"id": 7, "name": "CI", "head_repository": {"full_name": REPO}},
                {"id": 8, "name": "Web E2E", "head_repository": {"full_name": REPO}}]  # fmt: skip
        github, _sent = self.client([{"workflow_runs": runs}, {"workflow_runs": []}, *HELD_LISTINGS] + [502] * 8,
                                    github_attempts=4)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(scheduler.GithubError):
            github.active_jobs()

    def test_a_job_listing_refused_outright_is_not_skipped(self):
        runs = [{"id": 7, "name": "CI", "head_repository": {"full_name": REPO}},
                {"id": 8, "name": "Web E2E", "head_repository": {"full_name": REPO}}]  # fmt: skip
        github, _sent = self.client([{"workflow_runs": runs}, {"workflow_runs": []}, *HELD_LISTINGS, 403])
        with self.assertRaises(scheduler.GithubError):
            github.active_jobs()

    def test_a_body_cut_off_mid_way_is_tried_again_after_a_backoff(self):
        github, sent = self.client([Truncated({"runners": [{"id": 1}]}), {"runners": [{"id": 1}]}])
        self.assertEqual(github.runners(), [{"id": 1}])
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.sleeps, [0.5])

    def test_a_get_that_never_arrives_whole_raises_with_its_path_and_never_the_token(self):
        github, sent = self.client([Truncated({"runners": []})] * 4)
        with self.assertRaises(GithubError) as caught:
            github.runners()
        error = caught.exception
        self.assertTrue(error.ambiguous)
        self.assertEqual(error.path, f"/repos/{REPO}/actions/runners?per_page=100&page=1")
        self.assertIn("IncompleteRead", error.detail)
        self.assertIn(error.path, str(error))
        self.assertNotIn("ghs_SECRET", repr(error) + error.detail)
        self.assertEqual(len(sent), 4)
        self.assertEqual(self.sleeps, [0.5, 1.0, 2.0])

    def test_the_attempts_and_the_first_backoff_are_knobs(self):
        github, sent = self.client([Truncated({})] * 2, github_attempts=2, github_retry_s=7)
        with self.assertRaises(GithubError):
            github.runners()
        self.assertEqual((len(sent), self.sleeps), (2, [7]))

    def test_a_5xx_get_is_retried_but_a_4xx_get_and_a_post_are_not(self):
        github, sent = self.client([502, {"runners": []}])
        self.assertEqual(github.runners(), [])
        self.assertEqual(len(sent), 2)
        github, sent = self.client([403])
        with self.assertRaises(GithubError):
            github.runners()
        self.assertEqual(len(sent), 1)
        github, sent = self.client([Truncated({}), {"encoded_jit_config": "x", "runner": {"id": 1}}])
        with self.assertRaises(GithubError) as caught:
            github.mint("n", "small")  # it may have registered: the caller decides, not a blind resend
        self.assertTrue(caught.exception.ambiguous)
        self.assertEqual((len(sent), self.sleeps), (1, []))

    def test_a_compressed_answer_is_asked_for_and_decoded_and_a_cut_one_is_retried(self):
        seen = []

        def opener(request, timeout):
            seen.append(request.get_header("Accept-encoding"))
            return answers.pop(0)

        answers = [Gzipped({"runners": [{"id": 1}]}, cut=5), Gzipped({"runners": [{"id": 1}]})]
        github = scheduler.GitHub(config("/nowhere"), opener=opener, sleep=lambda _s: None)
        github.token = types.SimpleNamespace(get=lambda: "token", expires_at=1)
        self.assertEqual(github.runners(), [{"id": 1}])  # the first body ends inside the gzip stream
        self.assertEqual(seen, ["gzip", "gzip"])

    def test_the_runs_lists_are_read_runs_per_page_at_a_time_until_a_short_page(self):
        run = lambda n: {"id": n, "head_repository": {"full_name": REPO}}  # noqa: E731
        github, sent = self.client(
            [{"workflow_runs": [run(1), run(2)]}, {"workflow_runs": [run(3)]}, {"workflow_runs": []}, *HELD_LISTINGS,
             {"jobs": []}, {"jobs": []}, {"jobs": []}],
            runs_per_page=2,
        )  # fmt: skip
        self.assertEqual(github.active_jobs(), [])
        paths = [path for _m, path, _b in sent]
        self.assertEqual(paths[:3], [
            f"/repos/{REPO}/actions/runs?status=queued&per_page=2&page=1",
            f"/repos/{REPO}/actions/runs?status=queued&per_page=2&page=2",
            f"/repos/{REPO}/actions/runs?status=in_progress&per_page=2&page=1",
        ])  # fmt: skip
        self.assertEqual(len(paths), 8)  # the held listings, then each run's jobs, once

    def test_the_full_listing_is_conditional_so_a_retry_costs_nothing_for_pages_already_read(self):
        run = {"id": 7, "name": "CI", "head_repository": {"full_name": REPO}}
        job = {"id": 1, "run_id": 7, "name": "lint", "labels": SMALL, "status": "queued",
               "created_at": iso(0), "steps": []}  # fmt: skip
        github, sent = self.etag_client({
            "/runs?status=queued": [(200, '"q"', {"workflow_runs": [run]}), (304, None, None)],
            "/runs?status=in_progress": [(200, '"p"', {"workflow_runs": []}), (304, None, None)],
            "/runs?status=pending": [(200, '"h"', {"workflow_runs": []}), (304, None, None)],
            "/runs?status=waiting": [(200, '"w"', {"workflow_runs": []}), (304, None, None)],
            "/runs/7/jobs?filter=latest": [(200, '"j"', {"jobs": [job]}), (304, None, None)],
        })  # fmt: skip
        first = github.active_jobs()
        second = github.active_jobs()
        self.assertEqual(first, second)
        self.assertEqual([etag for _path, etag in sent], [None] * 5 + ['"q"', '"p"', '"w"', '"h"', '"j"'])


HELD_LISTINGS = [{"workflow_runs": []}, {"workflow_runs": []}]  # status=waiting, status=pending: no held run


def with_scratch(expected, **by_class):
    """`peaks()` as the scheduler holds them with RAM scratch tracked: every class expects 5 GiB unless named."""
    return {**expected, "scratch": {"class": {"small": 5.0, "medium": 5.0, "large": 5.0, "fast": 5.0, **by_class}, "job": {}}}


class ScratchExpectationTests(unittest.TestCase):
    def test_a_scheduler_that_never_sees_scratch_holds_exactly_the_figures_it_always_did(self):
        cfg = config("/nowhere")
        self.assertNotIn("scratch", scheduler.expected_peaks(cfg, {}))
        self.assertEqual(scheduler.scratch_of(scheduler.expected_peaks(cfg, {}), "small"), 0.0)

    def test_expected_scratch_is_the_default_until_a_class_has_the_history(self):
        cfg = config("/nowhere")
        got = scheduler.expected_peaks(cfg, {}, None, {}, {})
        self.assertEqual(got["scratch"], {"class": {"small": 3.0, "medium": 5.0, "large": 8.0, "fast": 1.0}, "job": {}})
        history = {"medium": [float(v) for v in range(1, 20)]}  # 19 runs: not yet
        self.assertEqual(scheduler.expected_peaks(cfg, {}, None, history)["scratch"]["class"]["medium"], 5.0)
        history = {"medium": [float(v) for v in range(1, 21)]}  # 20 runs: p90 is the 18th
        self.assertEqual(scheduler.expected_peaks(cfg, {}, None, history)["scratch"]["class"]["medium"], 18.0)

    def test_a_job_expects_its_own_scratch_and_zero_is_a_real_figure(self):
        cfg = config("/nowhere")
        by_job = {("CI", "js"): [4.0] * 20, ("CI", "lint"): [0.0] * 20, ("CI", "new"): [9.0] * 19}
        got = scheduler.expected_peaks(cfg, {}, None, {}, by_job)
        self.assertEqual(got["scratch"]["job"], {("CI", "js"): 4.0, ("CI", "lint"): 0.0})
        self.assertEqual(scheduler.scratch_of(got, "small", ("CI", "js")), 4.0)
        self.assertEqual(scheduler.scratch_of(got, "small", ("CI", "lint")), 0.0)  # not the class's 3
        self.assertEqual(scheduler.scratch_of(got, "small", ("CI", "new")), 3.0)
        self.assertEqual(scheduler.scratch_of(got, "small", None), 3.0)


class ScratchGrowthTests(unittest.TestCase):
    """The memory a scratch VM holds is the host's, charged to the same slice, and counted with the guest's once."""

    def test_a_vm_with_scratch_owes_what_its_job_is_expected_to_fill_beside_its_rss(self):
        expected = with_scratch(peaks(small=7.0))
        rss = 2 * GIB
        owed = lambda entry: scheduler.growth_owed([entry], expected)  # noqa: E731
        self.assertEqual(owed(("small", None, rss)), 5.0)  # no fourth item: no scratch
        self.assertEqual(owed(("small", None, rss, None)), 5.0)
        self.assertEqual(owed(("small", None, rss, 0)), 5.0 + 5.0)
        self.assertEqual(owed(("small", None, rss, 1 * GIB)), 5.0 + 4.0)
        self.assertEqual(owed(("small", None, rss, 5 * GIB)), 5.0)  # at its expected use: nothing owed
        self.assertEqual(owed(("small", None, rss, 9 * GIB)), 5.0)  # a VM past it gives nothing back
        self.assertEqual(owed(("small", None, None, 0)), 7.0 + 5.0)  # not sampled yet: none reached

    def test_scratch_already_held_is_not_owed_twice(self):
        expected = with_scratch(peaks(small=7.0))
        filling = [("small", None, 7 * GIB, n * GIB) for n in range(0, 6)]
        owed = [scheduler.growth_owed([entry], expected) for entry in filling]
        self.assertEqual(owed, [5.0, 4.0, 3.0, 2.0, 1.0, 0.0])  # each GiB written leaves what is owed once

    def test_scratch_that_is_not_tracked_owes_nothing(self):
        self.assertEqual(scheduler.growth_owed([("small", None, 0, 0)], peaks(small=7.0)), 7.0)


class ScratchPlanTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config("/nowhere")  # margin 12: the ceiling is 268
        self.peaks = with_scratch(peaks(medium=9.0, small=3.0), medium=5.0, small=2.0)
        self.fleet = young("medium", 20, 9)  # grown: they owe nothing

    def snap(self, current):
        return {**FakeHost().snap, "slice_current": current * GIB, "slice_high": 280 * GIB}

    def plan(self, current, wanted, oldest=None, scratch=("small", "medium", "large"), fleet=None):
        flags = []
        creates, refused = scheduler.plan_creates(
            self.cfg, self.snap(current), wanted, oldest or {}, self.fleet if fleet is None else fleet, [],
            self.peaks, scratch, flags,
        )  # fmt: skip
        return creates, refused, flags

    def test_scratch_is_granted_from_what_the_guests_leave_in_the_order_of_the_creates(self):
        # Three mediums are 27 GiB of guest: 235 + 27 = 262 of the ceiling's 268. Scratch is 5 each: the first
        # fits (267), the second (272) and the third do not. All three VMs are made all the same.
        creates, refused, flags = self.plan(235, {"medium": 3})
        self.assertEqual((creates, refused), (["medium"] * 3, []))
        self.assertEqual(flags, [True, False, False])

    def test_a_pass_creates_the_same_vms_with_scratch_as_without(self):
        for current in range(60, 270, 6):
            for wanted in ({"medium": 4}, {"small": 3, "medium": 2}, {"small": 6}):
                with self.subTest(current=current, wanted=wanted):
                    flags = []
                    with_it = scheduler.plan_creates(
                        self.cfg, self.snap(current), wanted, {}, self.fleet, [], self.peaks,
                        ("small", "medium", "large"), flags,
                    )  # fmt: skip
                    without = scheduler.plan_creates(self.cfg, self.snap(current), wanted, {}, self.fleet, [], self.peaks)
                    self.assertEqual(with_it, without)  # scratch is never why a VM waits or is refused
                    self.assertEqual(len(flags), len(with_it[0]))

    def test_scratch_goes_to_the_oldest_jobs_first_and_stops_where_the_room_does(self):
        # Two rounds of small VMs (2 GiB of guest each, 3 of scratch... 2 expected): current 255 -> 4 creates.
        wanted = {"small": 4}
        creates, _, flags = self.plan(250, wanted, scratch=("small",))
        self.assertEqual(creates, ["small"] * 4)
        # 250 + 4 x 3 = 262; scratch 2 each: 264, 266, 268 fit (<= 268), the fourth (270) does not
        self.assertEqual(flags, [True, True, True, False])

    def test_a_class_that_cannot_have_scratch_never_gets_it(self):
        creates, _, flags = self.plan(100, {"small": 2, "medium": 1}, {"medium": 1.0, "small": 2.0}, scratch=("small",))
        self.assertEqual(creates, ["medium", "small", "small"])
        self.assertEqual(flags, [False, True, True])

    def test_without_a_reading_there_is_nothing_to_protect_and_every_create_keeps_scratch(self):
        snap = {**self.snap(100), "slice_current": None}
        flags = []
        creates, _ = scheduler.plan_creates(self.cfg, snap, {"small": 2}, {}, [], [], self.peaks, ("small",), flags)
        self.assertEqual((creates, flags), (["small", "small"], [True, True]))

    def test_a_vm_granted_scratch_holds_its_budget_for_the_next_pass(self):
        # The fleet a pass leaves behind counts what the granted VMs owe: the next create is judged against it.
        creates, _, flags = self.plan(200, {"medium": 1})
        fleet = [*self.fleet, ("medium", None, None, 0 if flags[0] else None)]
        owed = scheduler.growth_owed(fleet, self.peaks)
        self.assertEqual(owed, 9.0 + 5.0)

    def test_nothing_about_scratch_is_asked_when_no_class_has_it(self):
        flags = []
        scheduler.plan_creates(self.cfg, self.snap(100), {"small": 2}, {}, [], [], self.peaks, (), flags)
        self.assertEqual(flags, [False, False])


class ScratchSchedulerTests(SchedulerCase):
    cfg_overrides = {
        "peak_default_gib": {"small": 10.0, "medium": 10.0, "large": 10.0, "fast": 10.0},
        "scratch_default_gib": {"small": 5.0, "medium": 5.0, "large": 5.0, "fast": 5.0},
    }
    ON = {"ready": True, "caps_bytes": {"small": 6 * GIB, "medium": 12 * GIB, "large": 24 * GIB}, "used_bytes": 0,
          "vms": 0, "counters": {"on": 0, "off": {}}}  # fmt: skip

    async def learn(self):
        self.fcd.scratch = dict(self.ON)
        await self.sched.sample()

    async def test_a_server_without_scratch_hints_nothing_reserves_nothing_and_records_nothing_new(self):
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.fcd.ops("create"), [{"class": "small"}])
        self.assertNotIn("scratch", self.sched.growth_view())
        self.assertNotIn("scratch", self.sched.status()["fcd"])
        self.assertEqual(self.sched.scratch_classes, frozenset())
        self.assertEqual(len(self.sched.fleet_now()[0]), 3)

    async def test_fcd_reporting_scratch_makes_its_classes_known_and_its_report_the_pages(self):
        await self.learn()
        # the fast lane's VMs are small-class VMs, so they have the small drive
        self.assertEqual(self.sched.scratch_classes, frozenset({"small", "medium", "large", "fast"}))
        self.fcd.scratch = {**self.ON, "caps_bytes": {"small": 6 * GIB, "medium": 0, "large": 24 * GIB}}
        await self.sched.sample()
        self.assertEqual(self.sched.scratch_classes, frozenset({"small", "large", "fast"}))  # a class of size 0 has none
        self.fcd.scratch = {**self.ON, "ready": False}  # the tmpfs is not there
        await self.sched.sample()
        self.assertEqual(self.sched.scratch_classes, frozenset())

    async def test_a_new_vm_is_reserved_its_scratch_along_with_its_guest(self):
        await self.learn()
        self.deliver(1, "queued")
        await self.settle()
        self.assertEqual(self.fcd.ops("create"), [{"class": "small"}])  # fcd decides for itself
        self.assertEqual(self.sched.growth_view()["owed_gib"], 15.0)  # 10 for the guest, 5 for its scratch
        view = self.sched.growth_view()["scratch"]
        self.assertEqual((view["classes"], view["vms"], view["expected_gib"]["small"]), (["fast", "large", "medium", "small"], 1, 5.0))

    async def test_a_fast_vm_has_the_small_drive_and_is_reserved_its_scratch_too(self):
        await self.learn()
        self.deliver(1, "queued", labels=FAST)
        await self.settle()
        self.assertEqual(self.fcd.ops("create"), [{"class": "small"}])
        self.assertEqual(self.sched.growth_view()["owed_gib"], 15.0)  # 10 for the guest, 5 for its scratch
        self.fcd.scratch = {**self.ON, "caps_bytes": {"small": 0, "medium": 12 * GIB, "large": 24 * GIB}}
        await self.sched.sample()
        self.assertEqual(self.sched.scratch_classes, frozenset({"medium", "large"}))  # no small drive, no fast one

    async def test_a_vm_the_host_cannot_spare_scratch_for_is_created_without_and_fcd_is_told(self):
        await self.learn()
        self.host.snap["slice_current"] = 200 * GIB  # ceiling 228
        self.deliver(1, "queued")
        await self.settle()  # alone: admissible, granted (200 + 15 = 215)
        self.deliver(2, "queued")
        await self.settle()
        # 200 + 15 (the first's) + 10 = 225 fits for the guest; its scratch (230) does not
        self.assertEqual(self.fcd.ops("create"), [{"class": "small"}, {"class": "small", "scratch": False}])
        second = self.sched.vms[1]
        self.assertTrue(second.no_scratch)
        self.assertEqual(self.sched.refusals["slice_growth"], 0)  # and nobody waited for it
        self.assertEqual(self.sched.growth_view()["owed_gib"], 15.0 + 10.0)  # the second owes its guest only

    async def test_the_hint_is_only_sent_to_an_fcd_that_has_scratch(self):
        self.host.snap["slice_current"] = 200 * GIB
        for job in (1, 2):
            self.deliver(job, "queued")
            await self.settle()
        self.assertEqual(self.fcd.ops("create"), [{"class": "small"}, {"class": "small"}])

    async def test_what_fcd_reports_for_a_vm_is_what_it_owes_and_what_it_peaked_at(self):
        await self.learn()
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.fcd.usage[vm.id] = {"rss_bytes": 4 * GIB, "scratch": {"state": "on", "used_bytes": 2 * GIB, "cap_bytes": 6 * GIB}}
        await self.sched.sample()
        self.assertEqual((vm.scratch, vm.peak_scratch), (2 * GIB, 2 * GIB))
        self.assertEqual(self.sched.growth_view()["owed_gib"], (10.0 - 4.0) + (5.0 - 2.0))
        self.fcd.usage[vm.id]["scratch"]["used_bytes"] = 3 * GIB
        await self.sched.sample()
        self.assertEqual((vm.scratch, vm.peak_scratch), (3 * GIB, 3 * GIB))
        self.fcd.usage[vm.id]["scratch"] = {"state": "off:available_memory", "used_bytes": 0, "cap_bytes": 0}
        await self.sched.sample()  # told no: it owes none, but what it held stays its peak
        self.assertEqual((vm.scratch, vm.peak_scratch), (None, 3 * GIB))
        self.assertEqual(self.sched.growth_view()["owed_gib"], 10.0 - 4.0)

    async def test_a_finished_job_records_the_scratch_it_held_and_the_next_estimate_learns_it(self):
        await self.learn()
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.fcd.usage[vm.id] = {"rss_bytes": 3 * GIB, "scratch": {"state": "on", "used_bytes": 2 * GIB, "cap_bytes": 6 * GIB}}
        await self.sched.sample()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success", completed_at=iso(20),
                     steps=[{"started_at": iso(10)}])  # fmt: skip
        await self.settle()
        (row,) = [json.loads(r) for r in self.rows]
        self.assertEqual(row["resources"]["scratch_bytes"], 2 * GIB)
        self.assertEqual(list(self.sched.scratch_samples["small"]), [2.0])
        self.assertEqual(list(self.sched.job_scratch[("CI burst test", "burst-1")]), [2.0])
        [group] = self.sched.status()["resources"]
        self.assertEqual(group["scratch_bytes"]["max"], 2 * GIB)

    async def test_a_job_that_never_had_scratch_records_none(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": iso(10)}])
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success", completed_at=iso(20),
                     steps=[{"started_at": iso(10)}])  # fmt: skip
        await self.settle()
        (row,) = [json.loads(r) for r in self.rows]
        self.assertNotIn("scratch_bytes", row["resources"])
        self.assertNotIn("scratch_bytes", self.sched.status()["resources"][0])
        self.assertEqual(len(self.sched.job_scratch), 0)

    async def test_the_history_before_a_restart_sets_the_expected_scratch(self):
        rows = [
            {"class": "medium", "workflow": "CI", "job_name": "js", "resources": {"peak_rss_bytes": 8 * GIB, "scratch_bytes": 2 * GIB}}
            for _ in range(20)
        ]  # fmt: skip
        self.sched.seed_peaks(rows)
        self.assertEqual(self.sched.peaks["scratch"]["class"]["medium"], 2.0)
        self.assertEqual(self.sched.peaks["scratch"]["class"]["small"], 5.0)  # no history: the default
        self.assertEqual(self.sched.peaks["scratch"]["job"], {("CI", "js"): 2.0})

    async def test_what_a_vm_peaked_at_survives_a_restart_and_an_old_state_file_loads(self):
        vm = scheduler.Vm(kind="small", created_t=1.0, peak_scratch=7)
        self.assertEqual(vm.dump()["peak_scratch"], 7)
        item = {k: v for k, v in vm.dump().items() if k != "peak_scratch"}  # written before scratch existed
        self.assertIsNone(scheduler.Vm(**{k: item[k] for k in scheduler.Vm.PERSISTED if k in item}).peak_scratch)

    async def test_the_guest_peaks_survive_a_restart_and_an_old_state_file_loads(self):
        vm = scheduler.Vm(kind="small", created_t=1.0, guest_anon_peak=5, guest_cache_peak=6, guest_available_min=7)
        dumped = vm.dump()
        self.assertEqual((dumped["guest_anon_peak"], dumped["guest_cache_peak"], dumped["guest_available_min"]), (5, 6, 7))
        old = {k: v for k, v in dumped.items() if not k.startswith("guest_")}  # written before the guest numbers existed
        loaded = scheduler.Vm(**{k: old[k] for k in scheduler.Vm.PERSISTED if k in old})
        self.assertEqual((loaded.guest_anon_peak, loaded.guest_cache_peak, loaded.guest_available_min), (None, None, None))


def sent_paths(sent, page):
    return [path for _m, path, _b in sent if f"page={page}" in path]


AGENT_SLICE = "user.slice/user-1000.slice/user@1000.service/app.slice"


def host_tree(root, mem_available_gib, agent=None):
    """A procfs and cgroup v2 tree under `root` for scheduler.Host. `agent`: (memory.max, memory.current)
    text for the agent ceiling cgroup, or None to leave the cgroup missing."""
    root = Path(root)
    (root / "proc" / "pressure").mkdir(parents=True, exist_ok=True)
    (root / "proc" / "meminfo").write_text(f"MemTotal: 999999999 kB\nMemAvailable: {int(mem_available_gib * (1 << 20))} kB\n")
    for resource in ("memory", "cpu", "io"):
        (root / "proc" / "pressure" / resource).write_text("some avg10=0.00 avg60=0.00\nfull avg10=0.00 avg60=0.00\n")
    ci = root / "cgroup" / "cirunners.slice"
    ci.mkdir(parents=True, exist_ok=True)
    for name, value in (("memory.current", 10 * GIB), ("memory.high", 240 * GIB), ("memory.max", 280 * GIB),
                        ("memory.peak", 0)):
        (ci / name).write_text(f"{value}\n")
    (ci / "memory.stat").write_text("inactive_file 0\n")
    if agent is not None:
        slice_dir = root / "cgroup" / AGENT_SLICE
        slice_dir.mkdir(parents=True, exist_ok=True)
        (slice_dir / "memory.max").write_text(f"{agent[0]}\n")
        (slice_dir / "memory.current").write_text(f"{agent[1]}\n")
    return str(root / "proc"), str(root / "cgroup")


class AgentCeilingTests(unittest.TestCase):
    """#26964: admission reserves what the agents may still claim under their memory ceiling."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=Path(tempfile.gettempdir()))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def snap(self, cfg, mem_available_gib, agent=None):
        proc, cgroup = host_tree(self.tmp, mem_available_gib, agent)
        return scheduler.Host(cfg, proc=proc, cgroup=cgroup).snapshot()

    def test_unset_reads_no_agent_cgroup_and_admits_exactly_as_before(self):
        self.assertIsNone(config(self.tmp).agent_ceiling_cgroup)  # optional: unset by default
        proc, cgroup = host_tree(self.tmp, 50.0, (64 * GIB, 28 * GIB))
        original = scheduler.Host.read
        for unset in (None, ""):  # an empty string is unset too
            with self.subTest(unset=unset):
                cfg = config(self.tmp, agent_ceiling_cgroup=unset)
                reads = []

                def read(path):
                    reads.append(str(path))
                    return original(path)

                with patch.object(scheduler.Host, "read", staticmethod(read)):
                    snap = scheduler.Host(cfg, proc=proc, cgroup=cgroup).snapshot()
                self.assertTrue(reads)
                self.assertFalse([path for path in reads if "user.slice" in path], reads)
                self.assertNotIn("agent_unclaimed_gib", snap)
                self.assertNotIn("agent_ceiling_state", snap)
                self.assertIsNone(scheduler.admission(cfg, snap, 0, 0, "small"))  # 48 reserve + 2 charge fit in 50

    def test_a_ceiling_with_unclaimed_room_reserves_it(self):
        cfg = config(self.tmp, agent_ceiling_cgroup=AGENT_SLICE)
        tight = self.snap(cfg, 50.0, (64 * GIB, 28 * GIB))  # exactly the 48 reserve + 2 small charge
        self.assertAlmostEqual(tight["agent_unclaimed_gib"], 36.0)
        self.assertEqual(tight["agent_ceiling_state"], "limited")
        self.assertEqual(scheduler.admission(cfg, tight, 0, 0, "small"), "agent_ceiling")
        roomy = self.snap(cfg, 90.0, (64 * GIB, 28 * GIB))  # 40 GiB more covers the 36 unclaimed
        self.assertIsNone(scheduler.admission(cfg, roomy, 0, 0, "small"))
        # The existing check still names a shortfall below the floor itself.
        self.assertEqual(scheduler.admission(cfg, {**tight, "mem_available_gib": 49.0}, 0, 0, "small"),
                         "available_memory")
        # Pending boots and the class charge count once, with the allowance on top.
        self.assertEqual(scheduler.admission(cfg, roomy, 5, 0, "small"), "agent_ceiling")  # 90 < 48 + 5 + 2 + 36
        self.assertIsNone(scheduler.admission(cfg, roomy, 4, 0, "small"))
        # Agents above their ceiling (current > max) claim nothing more.
        over = self.snap(cfg, 50.0, (64 * GIB, 70 * GIB))
        self.assertEqual(over["agent_unclaimed_gib"], 0)
        self.assertIsNone(scheduler.admission(cfg, over, 0, 0, "small"))

    def test_an_unlimited_or_unreadable_ceiling_reserves_nothing_and_is_never_unknown_metrics(self):
        cfg = config(self.tmp, agent_ceiling_cgroup=AGENT_SLICE)
        for agent, state in ((None, "unreadable"), (("max", 28 * GIB), "unlimited"), (("64G", 28 * GIB), "unreadable")):
            shutil.rmtree(Path(self.tmp) / "cgroup", ignore_errors=True)
            snap = self.snap(cfg, 50.0, agent)
            self.assertEqual((snap["agent_unclaimed_gib"], snap["agent_ceiling_state"]), (0, state), agent)
            self.assertIsNone(scheduler.admission(cfg, snap, 0, 0, "small"), agent)

    def test_the_reason_is_a_resource_refusal_the_route_guard_counts_as_room(self):
        self.assertIn("agent_ceiling", scheduler.RESOURCE_REFUSALS)
        self.assertIn("agent_ceiling", route_guard.RESOURCE_CAPACITY_REFUSALS)

    def test_it_loads_from_config_json_and_the_environment(self):
        path = Path(self.tmp) / "config.json"
        raw = {"repositories": ["test/repo"], "github_app": {}, "webhook": {"secret_path": "unused"}}
        path.write_text(json.dumps(raw))
        self.assertIsNone(scheduler.load_config(path, env={}, root=self.tmp).agent_ceiling_cgroup)
        self.assertIsNone(scheduler.load_config(path, env={"SCHED_AGENT_CEILING_CGROUP": ""},
                                                root=self.tmp).agent_ceiling_cgroup)
        raw["scheduler"] = {"agent_ceiling_cgroup": ""}
        path.write_text(json.dumps(raw))
        self.assertIsNone(scheduler.load_config(path, env={}, root=self.tmp).agent_ceiling_cgroup)
        raw["scheduler"] = {"agent_ceiling_cgroup": 7}
        path.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):
            scheduler.load_config(path, env={}, root=self.tmp)
        raw["scheduler"] = {"agent_ceiling_cgroup": AGENT_SLICE}
        path.write_text(json.dumps(raw))
        self.assertEqual(scheduler.load_config(path, env={}, root=self.tmp).agent_ceiling_cgroup, AGENT_SLICE)
        env = {"SCHED_AGENT_CEILING_CGROUP": "user.slice"}
        self.assertEqual(scheduler.load_config(path, env=env, root=self.tmp).agent_ceiling_cgroup, "user.slice")

    def test_dynamic_admission_reserves_the_same_allowance(self):
        from dynamic_admission_test import forecast, snapshot, trained

        reserve = dynamic_admission.DEFAULTS["reserve_gib"]
        floor = reserve + 10 + 0.5  # the candidate's p90 memory 8 + scratch 2, and room must stay above 0
        base = trained().decide("medium", forecast(), snapshot(mem_available_gib=floor), [], 30)
        self.assertTrue(base["allowed"], base)
        self.assertNotIn("agent_ceiling_gib", base["headroom"])  # unset: the decision is unchanged
        tight = trained().decide("medium", forecast(), snapshot(mem_available_gib=floor, agent_unclaimed_gib=36.0,
                                                                agent_ceiling_state="limited"), [], 30)
        self.assertEqual((tight["allowed"], tight["signal"]), (False, "agent_ceiling"))
        self.assertEqual(tight["headroom"]["agent_ceiling_gib"], -35.5)
        roomy = trained().decide("medium", forecast(), snapshot(mem_available_gib=floor + 40, agent_unclaimed_gib=36.0,
                                                                agent_ceiling_state="limited"), [], 30)
        self.assertTrue(roomy["allowed"], roomy)
        unlimited = trained().decide("medium", forecast(), snapshot(mem_available_gib=floor, agent_unclaimed_gib=0,
                                                                    agent_ceiling_state="unlimited"), [], 30)
        self.assertTrue(unlimited["allowed"], unlimited)
        # Below the plain reserve the existing signal still comes first.
        short = trained().decide("medium", forecast(), snapshot(mem_available_gib=floor - 1.5, agent_unclaimed_gib=36.0), [], 30)
        self.assertEqual(short["signal"], "available_memory")
        self.assertEqual(short["blocked"], ["available_memory", "agent_ceiling"])


class AgentCeilingSchedulerTests(SchedulerCase):
    """The scheduler with dynamic admission enforced: the allowance holds a create back and shows in status."""

    def prepare(self, mem_available_gib):
        from dynamic_admission_test import SHAPE, snapshot, timeline

        self.sched = self.make(dynamic_classes=["medium"], warm={"medium": 1}, agent_ceiling_cgroup=AGENT_SLICE,
                               mem_reserve_gib=32.0,
                               dynamic_admission={**dynamic_admission.DEFAULTS, "min_samples": 1, "reserve_gib": 32.0})
        self.sched.shapes = {kind: dict(SHAPE) for kind in LINUX}
        for kind in LINUX:
            self.sched.forecasts.note(timeline(**{"class": kind}))
        self.host.snap = {**snapshot(self.clock()), "slice_current": 10 * GIB, "slice_raw_current": 10 * GIB,
                          "mem_available_gib": mem_available_gib, "agent_unclaimed_gib": 36.0,
                          "agent_ceiling_state": "limited"}
        self.sched.resource_reader.read = lambda now: {"cpu_idle_cores": 100, "disk_device": "259:0",
                                                       "disk_write_bps": 100, "resource_error": None}
        for policy in (self.sched.shadow_policy, self.sched.dynamic_policy):
            for at in (self.clock() - 30, self.clock() - 15, self.clock()):
                policy.observe(snapshot(at, disk_write_bps=1000), at)
        self.sched.sample_host(self.clock())
        creates = []
        self.sched.create = lambda kind, scratch=True: creates.append(kind)
        return creates

    async def test_the_allowance_refuses_then_admits_with_dynamic_admission_enforced(self):
        # 32 reserve + the larger of the medium charge (12) and its forecast (8 + 2) = 44.
        creates = self.prepare(44.0)
        self.sched.plan(self.clock())
        self.assertEqual(creates, [])
        self.assertEqual(self.sched.last_decision["refused"], ["agent_ceiling"])
        self.assertEqual(self.sched.last_capacity_refusal[0], "agent_ceiling")
        view = self.sched.status()["admission"]
        self.assertEqual(view["agent_ceiling"], {"cgroup": AGENT_SLICE, "unclaimed_gib": 36.0, "state": "limited"})
        self.assertEqual(view["host"]["agent_unclaimed_gib"], 36.0)
        creates = self.prepare(84.0)
        self.sched.plan(self.clock())
        self.assertEqual(creates, ["medium"])


if __name__ == "__main__":
    unittest.main()
