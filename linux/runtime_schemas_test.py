"""The files the runtime writes match their published schemas (../schemas): status.json, timelines.jsonl and the route
guard's state.json and flips.jsonl, all checked with this package's own validator (json_schema.py).

Three kinds of check:

- every schema loads (json_schema refuses a keyword it does not know, so no rule is silently skipped);
- documents the package's own writers produce validate (a scheduler and a route guard driven as their tests drive
  them), and documents that break the contract are refused, naming the field;
- the recorded documents a reader of these files was built against validate. They live in the live tree this package
  was copied from (<repository>/scripts/ci-linux-server/ci_reporter_fixtures), which is read as data only, never
  imported or run. Where the live tree is absent (a public copy of the package), those tests are skipped.
"""

import copy
import gzip
import json
from pathlib import Path
import unittest

import json_schema
import maintenance_hold
import route_guard_test
import scheduler_test
import status_page

HERE = Path(__file__).resolve().parent
SCHEMAS = HERE.parent / "schemas"
FIXTURES = HERE.parents[2] / "scripts" / "ci-linux-server" / "ci_reporter_fixtures"
NAMES = ("status", "timelines", "guard-state", "guard-flips")


def schema(name):
    return json.loads((SCHEMAS / f"{name}.v1.schema.json").read_text())


def part(name, definition):
    """A schema for one of `name`'s $defs on its own (status.json's `admission`, say)."""
    return {"$ref": f"#/$defs/{definition}", "$defs": schema(name)["$defs"]}


def wire(document):
    """A document as a reader gets it: through JSON (tuples become lists)."""
    return json.loads(json.dumps(document))


class SchemaCase(unittest.TestCase):
    def assertValid(self, name_or_schema, document, where=""):
        loaded = schema(name_or_schema) if isinstance(name_or_schema, str) else name_or_schema
        found = json_schema.errors(loaded, document)
        self.assertEqual(json_schema.format_errors(found, where), [])

    def assertRefused(self, name, document, path):
        """`document` is refused, and the refusal names `path`."""
        found = json_schema.errors(schema(name), document)
        self.assertIn(path, [p for p, _message in found], found)


# ------------------------------------------------------------------ the schema files


class SchemaFileTests(SchemaCase):
    def test_every_schema_loads_with_only_keywords_the_validator_knows(self):
        for name in NAMES:
            with self.subTest(name):
                loaded = schema(name)
                json_schema.Validator(loaded)  # raises SchemaError on an unsupported keyword or a bad $ref
                self.assertEqual(loaded["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertTrue(loaded["$id"].endswith(f"/{name}.v1.schema.json"))

    def test_status_recent_rows_are_the_timelines_rows(self):
        # status.json `recent` holds the same rows timelines.jsonl gets: one definition, kept in both files.
        status, timelines = schema("status")["$defs"], schema("timelines")["$defs"]
        for definition in timelines:
            with self.subTest(definition):
                self.assertEqual(status[definition], timelines[definition])
        self.assertEqual(schema("timelines")["$ref"], "#/$defs/timeline_row")


# ------------------------------------------------------------------ the package's own writers


class SchedulerDocumentTests(scheduler_test.SchedulerCase, SchemaCase):
    async def test_a_fresh_schedulers_status_validates(self):
        self.assertValid("status", wire(self.sched.status()))

    async def test_a_served_jobs_timeline_row_and_the_status_after_it_validate(self):
        self.deliver(1, "queued")
        await self.settle()
        vm = self.only_vm()
        self.deliver(1, "in_progress", runner=vm.runner_name, steps=[{"started_at": scheduler_test.iso(10)}])
        self.fcd.usage[vm.id] = {"rss_bytes": 2 << 30, "cpu_usec": 1_000_000,
                                 "guest": {"anon_bytes": 1 << 30, "cache_bytes": 1 << 29, "available_bytes": 1 << 31}}
        await self.sched.sample()
        self.deliver(1, "completed", runner=vm.runner_name, conclusion="success",
                     completed_at=scheduler_test.iso(20), steps=[{"started_at": scheduler_test.iso(10)}])
        await self.settle()
        (row,) = [json.loads(line) for line in self.rows]
        self.assertIn("resources", row)
        self.assertValid("timelines", row)
        # A planning pass under dynamic admission, so the status carries its round and a per-class decision too.
        self.sched.cfg.dynamic_classes = ["small"]
        self.sched.dynamic_policy.cfg["max_active_vcpus"] = 176
        self.sched.jobs[2] = scheduler_test.scheduler.Job(2, "small", self.clock(), queued_at=self.clock(), trusted=True)
        self.sched.plan(self.clock())
        status = wire(self.sched.status())
        self.assertEqual(len(status["recent"]), 1)
        self.assertIn("small", status["admission"]["decision"]["dynamic"]["per_class"])
        self.assertEqual(status["admission"]["dynamic"]["max_active_vcpus"], 176)
        self.assertIn("pool_speed", status)
        self.assertIsInstance(status["pool_speed"]["degraded"], bool)
        self.assertValid("status", status)
        self.assertValid(part("status", "admission"), status["admission"])
        self.assertValid(part("status", "pool_speed"), status["pool_speed"])

    async def test_the_served_status_with_its_hostcache_section_validates(self):
        # /status.json is scheduler.listener_status: the scheduler's view plus status_page.read_hostcache.
        view = wire(self.sched.status())
        failed = {"units": {"gitmirror": "failed", "actions_cache": "active", "cacheproxy": "active", "turbo": "active"},
                  "config": "same"}
        for hostcache in (failed, {"units": {name: "not_installed" for name in status_page.HOSTCACHE_UNITS}, "config": None},
                          {**failed, "config": "differs"}):
            with self.subTest(hostcache=hostcache):
                served = wire(scheduler_test.scheduler.listener_status(view, lambda: hostcache))
                self.assertEqual(served["hostcache"], hostcache)
                self.assertValid("status", served)
        # The section is allow-listed: a unit or a state off its lists is refused.
        for units in ({**failed["units"], "evil": "active"}, {**failed["units"], "turbo": "maintenance"}):
            with self.subTest(units=units):
                found = json_schema.errors(schema("status"), {**view, "hostcache": {"units": units, "config": None}})
                self.assertTrue(found and all(path.startswith("hostcache.units") for path, _message in found), found)
        self.assertRefused("status", {**view, "hostcache": {**failed, "config": "maybe"}}, "hostcache.config")

    async def test_the_status_of_two_repositories_under_a_maintenance_hold_validates(self):
        self.sched = self.make(repositories=(scheduler_test.REPO, "acme/gadgets"))
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("imgswap", self.clock(), 1800.0))
        self.deliver(1, "queued")
        await self.settle()
        status = wire(self.sched.status())
        self.assertEqual(list(status["repositories"]), ["acme/gadgets"])
        self.assertEqual(status["maintenance_hold"]["reason"], "imgswap")
        self.assertIn("maintenance_hold", status["admission"]["decision"])
        self.assertValid("status", status)


class GuardDocumentTests(route_guard_test.GuardCase, SchemaCase):
    def setUp(self):
        super().setUp()
        self.admission = True
        self.by_class = {"600": {"small": {"count": 1, "p50": 2.0, "p90": 2.0, "max": 2.0}}}

    def check(self):
        for index, state in enumerate(self.states):
            self.assertValid("guard-state", wire(state), f"state {index}")
        flips = self.flips()
        for index, flip in enumerate(flips):
            self.assertValid("guard-flips", flip, f"flip {index}")
        return flips

    def test_states_and_flips_through_a_flip_on_a_hold_and_its_expiry_validate(self):
        self.arm()
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("imgswap", self.clock(), 900.0))
        self.scheduler_down = True
        self.run_for(960)  # through the hold to its expiry, which lets the routes go off
        directions = [flip["direction"] for flip in self.check()]
        self.assertEqual(directions, ["on", "maintenance_hold", "maintenance_hold_expired", "off"])
        self.assertTrue(any((state["maintenance_hold"] or {}).get("suppressed") for state in self.states))

    def test_a_flip_whose_write_failed_validates(self):
        self.gh.down = True
        self.run_for(900)
        self.assertEqual([flip["ok"] for flip in self.check()], [False])


class StallDocumentTests(route_guard_test.StallCase, SchemaCase):
    def test_states_through_a_stall_a_stuck_class_and_unreadable_pressure_validate(self):
        self.arm()
        self.stop_starting("medium")
        self.run_for(900)
        self.stop_starting("small", "large")
        self.until("off")
        self.recover()
        self.pressure = None
        self.scheduler_down = True
        self.tick()
        self.scheduler_down, self.pressure = False, route_guard_test.CALM
        self.until("on")
        stalls = [state["stall"] for state in self.states]
        self.assertTrue(any(stall["stuck"] for stall in stalls) and any(stall["active"] for stall in stalls))
        for index, state in enumerate(self.states):
            self.assertValid("guard-state", wire(state), f"state {index}")


# ------------------------------------------------------------------ refusals


def status_document():
    """A small valid status.json with documentation values."""
    queue_row = {"queued": 1, "oldest_s": 4.0, "idle_runners": 0, "unserved": 1, "oldest_unserved_s": 4.0,
                 "oldest_never_online_s": None}
    waits = {"predicted": {"n": 0, "p50": None, "p90": None}, "actual": {"n": 0, "p50": None, "p90": None}}
    return {
        "v": 1,
        "now": 1_800_000_000.0,
        "jobs": {"queued": {"small": 1}, "in_progress": {}},
        "vms": {"small.creating": 1},
        "idle_runners": {"small": 0},
        "queue": {"small": queue_row},
        "router": {"window_s": 3600, "classes": {"small": {"decisions": {"server": 1, "hosted": 0},
                                                          "waits": {"server": waits, "hosted": waits}}},
                   "hosted_today": {"utc_date": "2027-01-15", "jobs": 0, "cap": None}, "hosted_observed_at": None,
                   "server_timeline_records": 0},
        "admission": {"host": {}, "last_refusal": ["available_memory", 1_799_999_990.0], "decision": {}},
        "fcd": {},
        "classes": [{"name": "small", "labels": ["self-hosted", "Linux", "X64", "ci-runners-small"], "provider": "local",
                     "placement_class": "small", "size": "small", "vcpus": 2, "charge_gib": 2, "peak_default_gib": 8.0,
                     "scratch_default_gib": 3.0, "warm": 1}],
        "providers": {"local": {"classes": ["small"], "last_error": None}},
        "recent": [timeline_row()],
    }


def timeline_row():
    return {"v": 1, "job_id": 11, "run_id": 7, "run_attempt": 1, "workflow": "CI", "job_name": "test", "class": "small",
            "conclusion": "success", "vm": "vm-1", "runner": "ci-runners-vm-1", "origin": "created",
            "t": {"queued": 1_799_999_900.0, "seen": 1_799_999_901.0, "vm_ready": 1_799_999_930.0,
                  "runner_online": 1_799_999_932.0, "first_step": 1_799_999_935, "done": 1_799_999_990}}


def guard_state():
    return {"v": 1, "at": 1_800_000_000.0, "enabled": True, "classes": ["small"], "desired": "on", "healthy": True,
            "reasons": [], "full": {}, "capacity": [], "healthy_since": 1_799_999_000.0, "restore_at": None,
            "permission": "ok", "routes": {"RUNNER_SMALL": '["self-hosted","Linux","X64","ci-runners-small"]'}}


def guard_flip():
    return {"t": 1_800_000_000.0, "direction": "off", "reasons": ["fcd_unreachable"], "ok": True,
            "changed": {"RUNNER_SMALL": ['["self-hosted","Linux","X64","ci-runners-small"]', None]}}


class RefusalTests(SchemaCase):
    def test_the_synthetic_documents_are_valid(self):
        self.assertValid("status", status_document())
        self.assertValid("timelines", timeline_row())
        self.assertValid("guard-state", guard_state())
        self.assertValid("guard-flips", guard_flip())

    def test_a_version_2_document_is_refused(self):
        for name, document, path in (("status", status_document(), "v"), ("timelines", timeline_row(), "v"),
                                     ("guard-state", guard_state(), "v")):
            with self.subTest(name):
                self.assertRefused(name, {**document, "v": 2}, path)
        refused = json_schema.errors(schema("status"), {**status_document(), "recent": [{**timeline_row(), "v": 2}]})
        self.assertIn(("recent[0].v", "must be 1, not 2"), refused)

    def test_a_missing_required_field_is_refused_by_its_path(self):
        cases = (
            ("status", status_document(), ("queue",), "queue"),
            ("status", status_document(), ("admission", "host"), "admission.host"),
            ("status", status_document(), ("router", "hosted_today", "cap"), "router.hosted_today.cap"),
            ("timelines", timeline_row(), ("t", "first_step"), "t.first_step"),
            ("guard-state", guard_state(), ("routes",), "routes"),
            ("guard-flips", guard_flip(), ("changed",), "changed"),
        )
        for name, document, keys, path in cases:
            with self.subTest(path):
                document = copy.deepcopy(document)
                holder = document
                for key in keys[:-1]:
                    holder = holder[key]
                del holder[keys[-1]]
                found = json_schema.errors(schema(name), document)
                self.assertIn((path, "is required"), found)

    def test_a_wrong_type_is_refused_by_its_path(self):
        status = status_document()
        status["queue"]["small"]["queued"] = "1"
        self.assertRefused("status", status, "queue.small.queued")
        status = status_document()
        status["admission"]["decision"] = {"dynamic": {"mode": "enforced", "classes": [], "at": 1.0, "selected": [],
                                                       "per_class": {"small": {"allowed": "no", "signal": "settle"}}}}
        self.assertRefused("status", status, "admission.decision.dynamic.per_class.small.allowed")
        self.assertRefused("timelines", {**timeline_row(), "job_id": "11"}, "job_id")
        self.assertRefused("guard-state", {**guard_state(), "healthy": "yes"}, "healthy")
        self.assertRefused("guard-flips", {**guard_flip(), "t": "now"}, "t")
        pool_speed = {
            "degraded": False, "slowdown_ratio": 1.05, "busy_cores_5m": 54.2, "cpu_cores": 192,
            "active_vcpus": 78, "cpu_psi": 0.12, "basis": "busy_cores_5m", "window_s": 300, "sample_age_s": 6.4,
        }
        self.assertValid("status", {**status_document(), "pool_speed": pool_speed})
        self.assertRefused("status", {**status_document(), "pool_speed": {**pool_speed, "degraded": "no"}},
                           "pool_speed.degraded")
        self.assertRefused("status", {**status_document(), "pool_speed": {**pool_speed, "window_s": 0}},
                           "pool_speed.window_s")
        missing_basis = {k: v for k, v in pool_speed.items() if k != "basis"}
        self.assertRefused("status", {**status_document(), "pool_speed": missing_basis}, "pool_speed.basis")

    def test_a_flip_names_a_known_direction_and_a_failed_one_says_why(self):
        self.assertRefused("guard-flips", {**guard_flip(), "direction": "sideways"}, "direction")
        self.assertRefused("guard-flips", {**guard_flip(), "ok": False}, "error")
        self.assertValid("guard-flips", {**guard_flip(), "ok": False, "error": "HTTP 403"})
        hold = {**guard_flip(), "direction": "maintenance_hold", "changed": {}}
        self.assertRefused("guard-flips", hold, "expires_at")
        self.assertValid("guard-flips", {**hold, "expires_at": 1_800_000_900.0})

    def test_an_optional_field_a_newer_writer_adds_keeps_v1(self):
        self.assertValid("status", {**status_document(), "something_new": {"x": 1}})
        self.assertValid("timelines", {**timeline_row(), "something_new": 1})
        self.assertValid("guard-state", {**guard_state(), "something_new": None})


# ------------------------------------------------------------------ the recorded documents


@unittest.skipUnless(FIXTURES.is_dir(), f"the live CI runner tree is not here ({FIXTURES}): no recorded documents")
class ReporterFixtureTests(SchemaCase):
    """The documents captured from a running server (trimmed) that the closed reporter's tests read."""

    def read(self, name):
        return json.loads((FIXTURES / name).read_text())

    def test_status_json_validates(self):
        self.assertValid("status", self.read("status.json"), "status.json")

    def test_the_admission_sections_validate(self):
        # They are status.json's `admission` less `host`, which their reader takes from status.json.
        status = self.read("status.json")
        for name in ("status-admission.json", "status-admission-settle.json"):
            with self.subTest(name):
                admission = {"host": status["admission"]["host"], **self.read(name)}
                self.assertValid(part("status", "admission"), admission, name)
                self.assertValid("status", {**status, "admission": admission}, name)

    def test_every_timelines_row_validates(self):
        validator = json_schema.Validator(schema("timelines"))
        with gzip.open(FIXTURES / "timelines.jsonl.gz", "rt") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
        self.assertTrue(rows)
        for number, row in enumerate(rows, 1):
            self.assertEqual(json_schema.format_errors(validator.errors(row), f"timelines.jsonl:{number}"), [])

    def test_the_guard_state_validates(self):
        self.assertValid("guard-state", self.read("guard-state.json"), "guard-state.json")

    def test_every_guard_flip_validates(self):
        lines = (FIXTURES / "guard-flips.jsonl").read_text().splitlines()
        self.assertTrue(lines)
        for number, line in enumerate(lines, 1):
            self.assertValid("guard-flips", json.loads(line), f"guard-flips.jsonl:{number}")


if __name__ == "__main__":
    unittest.main()
