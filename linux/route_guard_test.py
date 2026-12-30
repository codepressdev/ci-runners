import asyncio
import base64
import contextlib
import dataclasses
import datetime
import functools
import io
import json
import math
import os
from pathlib import Path
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse

import ci_classes
import ci_names
import dynamic_admission
import github_app
import maintenance_hold
import route_guard
import scheduler
import stall_replay

# The test deployment: nine routes, an off-host extra route and a public URL, as an off-host copy of config.json
# would hold them. The guard has no built-in routes; every test takes them from here.
FIXTURE_CONFIG = Path(__file__).with_name("route_guard.test-config.json")
FIXTURE = json.loads(FIXTURE_CONFIG.read_text())
ROUTES = FIXTURE["route_guard"]["route_variables"]
EXTRA_ROUTES = FIXTURE["route_guard"]["offhost_extra_routes"]
LABEL_PREFIX = ci_names.DEFAULT.label_prefix  # the fixture sets no name_prefix
SMALL = '["self-hosted","Linux","X64","ci-runners-small"]'
FAST = '["self-hosted","Linux","X64","ci-runners-fast"]'
MEDIUM = '["self-hosted","Linux","X64","ci-runners-medium"]'
ALL_ROUTES = sorted(ROUTES)
SMALL_ROUTES = ["RUNNER_LINUX_ARM_SMALL", "RUNNER_LINUX_X64_SMALL"]
MEDIUM_ROUTES = ["RUNNER_BACKEND_SLOW_ARM", "RUNNER_LINUX_ARM_MEDIUM", "RUNNER_LINUX_X64_MEDIUM",
                 "RUNNER_RELEASE_CLI_LINUX_ARM64"]
FAST_ROUTES = ["RUNNER_LINUX_X64_FAST"]
T0 = 1_800_000_000.0


def runner_health_windows(window_s=300, **counts):
    return {
        str(window_s): {
            kind: {"runner_never_online": counts.get(kind, (0, 0))[0], "job_bound": counts.get(kind, (0, 0))[1]}
            for kind in route_guard.CLASSES
        }
    }


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class Response:
    def __init__(self, body=b""):
        self.body = body
        self.status = 200

    def read(self, _n=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class FakeGithub:
    """GitHub's repository-variables API, as the opener the guard is given."""

    def __init__(self, variables=None, filler=0):
        self.vars = {f"OTHER_{i:03d}": "x" for i in range(filler)}
        self.vars.update(variables or {})
        self.requests = []  # variables endpoints only
        self.app_calls = []  # (method, path, body, Authorization): installation and token calls
        self.variable_auth = []  # the Authorization of each variables request
        self.events = []  # every call and, when a test taps stdout, every print, in order
        self.revoked = []  # tokens revoked through DELETE /installation/token
        self.down = False  # no answer at all
        self.forbidden = False  # the App lacks Variables: write
        self.lost_writes = set()  # acknowledged, never applied
        self.accept_keys = {"actions_variables"}  # permission names the installation will mint; None: any
        self.token_permissions = None  # override what a minted token says it can do
        self.token_repositories = None  # likewise for the repositories it covers

    def writes(self):
        return [r for r in self.requests if r[0] in ("POST", "PATCH", "DELETE")]

    def sets(self):
        return [r for r in self.requests if r[0] in ("POST", "PATCH")]

    @staticmethod
    def error(code, message="nope"):
        return urllib.error.HTTPError(
            "https://api.github.com", code, message, {}, io.BytesIO(json.dumps({"message": message}).encode())
        )

    def __call__(self, request, timeout=30):
        method, path = request.get_method(), request.full_url.split("api.github.com")[1]
        body = json.loads(request.data) if request.data else None
        auth = request.get_header("Authorization")
        self.events.append(("github", method, path.split("?")[0]))
        if self.down:
            raise urllib.error.URLError("unreachable")
        if path == "/repos/o/r/installation" and method == "GET":
            self.app_calls.append((method, path, body, auth))
            return Response(json.dumps({"id": 7}).encode())
        if path == "/app/installations/7/access_tokens" and method == "POST":
            self.app_calls.append((method, path, body, auth))
            key = next(iter(body.get("permissions") or {}), None)
            if self.accept_keys is not None and key not in self.accept_keys:
                raise self.error(422, "The permissions requested are not granted to this installation.")
            return Response(
                json.dumps(
                    {
                        "token": "ghs_scoped",
                        "permissions": self.token_permissions or {"metadata": "read", key: "write"},
                        "repositories": self.token_repositories or [{"name": "r"}],
                    }
                ).encode()
            )
        if path == "/installation/token" and method == "DELETE":
            self.app_calls.append((method, path, body, auth))
            self.revoked.append(auth)
            return Response()
        self.variable_auth.append(auth)
        self.requests.append((method, path.split("?")[0].split("/actions/variables")[-1] or "/", body and body["value"]))
        if self.forbidden:
            raise self.error(403, "Resource not accessible by integration")
        base = "/repos/o/r/actions/variables"
        if method == "GET" and path.startswith(base + "?"):
            page = int(urllib.parse.parse_qs(path.split("?")[1])["page"][0])
            names = sorted(self.vars)
            chunk = names[(page - 1) * 30 : page * 30]
            return Response(
                json.dumps(
                    {
                        "total_count": len(names),
                        "variables": [{"name": n, "value": self.vars[n]} for n in chunk],
                    }
                ).encode()
            )
        name = path[len(base) + 1 :] if path.startswith(base + "/") else None
        if method == "GET" and name:
            if name not in self.vars:
                raise self.error(404, "Not Found")
            return Response(json.dumps({"name": name, "value": self.vars[name]}).encode())
        if method == "POST" and path == base:
            if body["name"] in self.vars:
                raise self.error(409, "Already exists")
            if body["name"] not in self.lost_writes:
                self.vars[body["name"]] = body["value"]
            return Response()
        if method == "PATCH" and name:
            if name not in self.vars:
                raise self.error(404, "Not Found")
            if name not in self.lost_writes:
                self.vars[name] = body["value"]
            return Response()
        if method == "DELETE" and name:
            if name not in self.vars:
                raise self.error(404, "Not Found")
            if name not in self.lost_writes:
                del self.vars[name]
            return Response()
        raise AssertionError((method, path))


class Token:
    def get(self):
        return "token"


class GuardCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="guard-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patch = mock.patch.object(route_guard, "log")
        self.log = patch.start()
        self.addCleanup(patch.stop)
        self.clock = Clock()
        self.gh = FakeGithub()
        self.fcd = None  # a reason, or None for healthy
        self.scheduler_down = False
        self.tunnel_down = False  # the public /health, as the off-host guard sees it
        self.unserved = {}
        self.p95 = None
        self.samples = 10  # jobs that started in the scheduler's 10 minute window
        self.runner_health_windows = None  # an older scheduler omits runner health entirely
        self.admission = False  # whether the status carries the admission block (an older scheduler's does not)
        self.refusing = None  # a reason: the scheduler refuses a VM on every pass, so its latest refusal is now
        self.refusal = None  # (reason, when) of the latest refusal it reports
        self.held = {}  # class -> seconds the scheduler still holds it off after a failure
        self.last_reconcile_age = 10
        self.by_class = None  # the scheduler's latency_windows_by_class (an older scheduler has none)
        self.root_free = 695 * route_guard.GB  # root's free bytes (None: unreadable)
        self.states = []  # every tick's state, kept in memory: a file per tick is slow
        self.guard = self.make()

    def make(self, **overrides):
        cfg = route_guard.Config(
            repo="o/r",
            app={},
            root=self.tmp,
            status_url="http://127.0.0.1:1/status.json",
            enabled=True,
            **{"classes": ("small",), "routes": dict(ROUTES), **overrides},
        )
        guard = route_guard.Guard(
            cfg,
            route_guard.Variables("o/r", Token(), self.gh, routes=cfg.routes),
            clock=self.clock,
            scheduler_probe=self.probe_scheduler,
            fcd_probe=lambda: self.fcd,
            public_probe=lambda: (True, "unreachable:530") if self.tunnel_down else (False, "heartbeat_age=1s"),
            root_free_probe=lambda: self.root_free,
        )
        guard.save_state = self.states.append
        return guard

    def probe_scheduler(self):
        if self.scheduler_down:
            return None, "scheduler_unreachable"
        now = self.clock()
        status = {
            "now": now,
            "uptime_s": 5000.0,
            "reconcile": {"last_at": now - self.last_reconcile_age, "interval_s": 300.0},
            "queue": {
                kind: {"oldest_unserved_s": self.unserved.get(kind)} for kind in route_guard.CLASSES
            },
            "latency_windows": {
                "600": {"count": self.samples if self.p95 else 0, "p50": 1.0, "p95": self.p95, "max": self.p95}
            },
        }
        if self.runner_health_windows is not None:
            status["runner_health_windows"] = self.runner_health_windows
        if self.by_class is not None:
            status["latency_windows_by_class"] = self.by_class
        if self.admission:
            if self.refusing:
                self.refusal = (self.refusing, now - 1)
            status["admission"] = {
                "last_refusal": list(self.refusal) if self.refusal else None,
                "refusals": {},
                "blocked_until": {k: now + self.held[k] if k in self.held else 0.0 for k in route_guard.CLASSES},
                "no_create_until": dict.fromkeys(route_guard.CLASSES, 0.0),
            }
        return status, None

    def tick(self, seconds=15):
        self.clock.advance(seconds)
        self.guard.tick()

    def run_for(self, seconds, step=15):
        for _ in range(int(seconds // step)):
            self.tick(step)

    def routes_on(self):
        return sorted(name for name, value in self.gh.vars.items() if name in ROUTES and value)

    def flips(self):
        path = self.tmp / "guard" / "flips.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def state(self):
        return self.states[-1]

    def arm(self):
        """Healthy long enough for the configured routes to come on."""
        self.tick(0)  # the first healthy observation opens the window
        self.run_for(self.guard.cfg.restore_after_s)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)


class DisabledTests(GuardCase):
    def test_a_disabled_guard_never_contacts_github_and_never_writes(self):
        self.guard.cfg.enabled = False
        self.fcd = "fcd_unreachable"
        self.run_for(3600)
        self.assertEqual(self.gh.requests, [])
        self.assertFalse(self.state()["enabled"])
        self.assertEqual(self.flips(), [])


class RestoreTests(GuardCase):
    def test_routes_come_on_only_after_ten_unbroken_healthy_minutes(self):
        self.tick(0)
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.gh.sets(), [])
        self.tick()  # 600 s since the first healthy tick
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual(self.gh.vars["RUNNER_LINUX_X64_SMALL"], SMALL)
        [flip] = self.flips()
        self.assertEqual((flip["direction"], flip["ok"]), ("on", True))
        self.assertEqual(sorted(flip["changed"]), SMALL_ROUTES)

    def test_only_the_configured_classes_come_on_and_medium_includes_the_slow_backend(self):
        self.guard = self.make()
        self.guard.cfg.classes = ("medium",)
        self.tick(0)
        self.run_for(600)
        self.assertEqual(self.routes_on(), MEDIUM_ROUTES)
        self.assertEqual(set(self.gh.vars.values()), {MEDIUM})

    def test_a_single_route_variable_comes_on_without_the_rest_of_its_class(self):
        self.guard = self.make()
        self.guard.cfg.classes = ("small", "RUNNER_LINUX_ARM_MEDIUM", "RUNNER_BACKEND_SLOW_ARM")
        self.tick(0)
        self.run_for(600)
        self.assertEqual(
            self.routes_on(),
            sorted(SMALL_ROUTES + ["RUNNER_BACKEND_SLOW_ARM", "RUNNER_LINUX_ARM_MEDIUM"]),
        )
        self.assertNotIn("RUNNER_LINUX_X64_MEDIUM", self.routes_on())  # the rest of medium stays on Blacksmith
        self.assertEqual(self.gh.vars["RUNNER_LINUX_ARM_MEDIUM"], MEDIUM)  # a variable routes to its own class

    def test_one_unhealthy_blip_restarts_the_ten_minutes(self):
        self.tick(0)
        self.run_for(450)
        self.fcd = "fcd_degraded"
        self.tick()  # shorter than the 60 s it takes to flip, but not healthy
        self.fcd = None
        self.tick()  # healthy again: the window opens here
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])
        self.run_for(15)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)

    def test_enabled_with_no_classes_keeps_every_route_unset(self):
        self.guard = self.make()
        self.guard.cfg.classes = ()
        self.run_for(1200)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.gh.sets(), [])


SPOT = "spot-x"  # a plugin provider's class; deliberately no deployment's name
SPOT_LABELS = ["self-hosted", "Linux", "X64", "spot-pool-x"]
SPOT_VALUE = '["self-hosted","Linux","X64","spot-pool-x"]'
SPOT_ROUTES = {"RUNNER_LINUX_X64_SMALL": SPOT, "RUNNER_LINUX_ARM_SMALL": SPOT}


class ControllerOnlyTests(GuardCase):
    """A controller-only host (no local class): fcd is never read; the plugin fleet's health, from the scheduler's
    /status.json `remote`, stands in for it. Every other rule is the pool host's."""

    def setUp(self):
        self.fleet = {"healthy": True}  # the scheduler's `remote` (the fleet's health()); None: no remote at all
        self.fcd_reads = 0
        super().setUp()

    def make(self, **overrides):
        guard = super().make(**{"controller": True, "classes": (SPOT,), "known_classes": (SPOT,),
                                "routes": dict(SPOT_ROUTES), "labels": {SPOT: SPOT_LABELS}, **overrides})
        guard.fcd_probe = self.read_fcd
        return guard

    def read_fcd(self):
        self.fcd_reads += 1
        return "fcd_unreachable"  # there is none on a controller

    def probe_scheduler(self):
        status, reason = super().probe_scheduler()
        if status is not None:
            status["queue"][SPOT] = {"oldest_unserved_s": self.unserved.get(SPOT)}
            if self.runner_health_windows is not None:
                for window in status["runner_health_windows"].values():
                    window[SPOT] = {"runner_never_online": 0, "job_bound": 0}
            if self.fleet is not None:
                status["remote"] = {**self.fleet, "classes": {SPOT: {"live": True, "headroom": 2}}}
        return status, reason

    def arm(self):
        self.tick(0)
        self.run_for(self.guard.cfg.restore_after_s)
        self.assertEqual(self.routes_on(), sorted(SPOT_ROUTES))

    def test_it_stays_healthy_with_no_fcd_and_sets_the_class_labels(self):
        self.arm()
        self.run_for(3600)
        self.assertEqual(self.fcd_reads, 0)
        self.assertEqual(self.routes_on(), sorted(SPOT_ROUTES))
        self.assertEqual({self.gh.vars[name] for name in SPOT_ROUTES}, {SPOT_VALUE})
        self.assertTrue(self.state()["healthy"])
        self.assertEqual(len(self.flips()), 1)

    def test_an_unhealthy_fleet_unsets_every_route_after_unhealthy_s_and_not_before(self):
        self.arm()
        self.fleet = {"healthy": False, "reason": "no_spot_capacity"}
        self.run_for(45)
        self.assertEqual(self.routes_on(), sorted(SPOT_ROUTES))  # within the 60 s of doubt
        self.fleet = {"healthy": True}
        self.run_for(120)
        self.assertEqual(self.routes_on(), sorted(SPOT_ROUTES))  # a blip changes nothing
        self.fleet = {"healthy": False, "reason": "no_spot_capacity"}
        started = self.clock()
        while self.routes_on() and self.clock() - started < 120:
            self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertGreaterEqual(self.clock() - started, self.guard.cfg.unhealthy_s)
        self.assertEqual(self.flips()[-1]["direction"], "off")
        self.assertIn("plugin_fleet_unhealthy:no_spot_capacity", self.flips()[-1]["reasons"])
        self.fleet = {"healthy": True}
        self.tick(0)
        self.run_for(600)
        self.assertEqual(self.routes_on(), sorted(SPOT_ROUTES))
        self.assertEqual(self.fcd_reads, 0)

    def test_a_fleet_that_cannot_say_it_is_healthy_counts_as_unhealthy(self):
        for fleet, reason in ((None, "plugin_fleet_missing"), ({}, "plugin_fleet_health_invalid"),
                              ({"healthy": "yes"}, "plugin_fleet_health_invalid"),
                              ({"healthy": False}, "plugin_fleet_unhealthy")):
            with self.subTest(fleet=fleet):
                self.fleet = fleet
                self.assertEqual(self.guard.observe(), ([reason], []))

    def test_the_other_rules_are_unchanged(self):
        self.arm()
        self.unserved = {SPOT: 91.0}
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertIn(f"queued_unserved:{SPOT}:91s", self.flips()[-1]["reasons"])

    def test_load_config_reads_controller_mode_and_plugin_labels(self):
        base = {**FIXTURE, "providers": {"plugins": [{"module": "spot_fleet", "provider": "spot"}]},
                "classes": [{"name": SPOT, "provider": "spot", "placement_class": SPOT, "labels": SPOT_LABELS}],
                "route_guard": {"known_classes": [SPOT], "route_variables": SPOT_ROUTES}}
        for host in ({}, {"host": {"mode": "controller"}}):
            with self.subTest(host=host):
                path = self.tmp / "config.json"
                path.write_text(json.dumps({**base, **host}))
                cfg = route_guard.load_config(path, env={}, root=self.tmp)
                self.assertTrue(cfg.controller)
                self.assertEqual(cfg.labels, {SPOT: SPOT_LABELS})
        path = self.tmp / "config.json"
        path.write_text(json.dumps(FIXTURE))
        cfg = route_guard.load_config(path, env={}, root=self.tmp)
        self.assertFalse(cfg.controller)
        self.assertEqual(cfg.labels, {})
        path.write_text(json.dumps({**FIXTURE, "host": {"mode": "controller"}}))
        with self.assertRaisesRegex(ValueError, "^controller_mode_local_class: "):
            route_guard.load_config(path, env={}, root=self.tmp)

    def test_a_pool_host_with_a_plugin_class_keeps_the_route_values_of_main(self):
        """A pool host (a local class beside a plugin class, as on the live server) sets every route, the plugin
        class's included, to the label set it set before controller-only mode: never the plugin's registry labels."""
        routes = {"RUNNER_LINUX_X64_SMALL": "small", **SPOT_ROUTES}
        raw = {**FIXTURE, "providers": {"plugins": [{"module": "spot_fleet", "provider": "spot"}]},
               "classes": [{"name": "small"},
                           {"name": SPOT, "provider": "spot", "placement_class": SPOT, "labels": SPOT_LABELS}],
               "route_guard": {"classes": ["small", SPOT], "known_classes": ["small", SPOT], "route_variables": routes}}
        for host in ({}, {"host": {"mode": "pool"}}):
            with self.subTest(host=host):
                path = self.tmp / "config.json"
                path.write_text(json.dumps({**raw, **host}))
                cfg = route_guard.load_config(path, env={}, root=self.tmp)
                self.assertFalse(cfg.controller)
                self.assertEqual(cfg.labels, {})
                want = route_guard.wanted("on", cfg.classes, cfg.routes, cfg.names.label_prefix, cfg.labels)
                prefix = cfg.names.label_prefix
                # main's route value: route_value(kind, label_prefix), the local label set of the class's name
                main = {name: json.dumps(ci_classes.linux_labels(kind, prefix), separators=(",", ":"))
                        for name, kind in routes.items()}
                self.assertEqual(want, main)
                self.assertNotEqual(want["RUNNER_LINUX_ARM_SMALL"], SPOT_VALUE)  # the registry labels differ


class FullPluginClassTests(GuardCase):
    """A controller-only host whose plugin class is at a limit of its fleet (status `remote.classes.<c>.full_age_s`)."""

    OTHER = "spot-y"

    def setUp(self):
        self.fleet = {"healthy": True}
        self.rows = {kind: {"live": True, "headroom": 0, "full_age_s": None} for kind in (SPOT, self.OTHER)}
        self.bound = {SPOT: 4, self.OTHER: 4}  # jobs bound in the never-online window
        self.never_online = {}  # class -> its runners that never came online in that window
        self.held_classes = {}  # class -> the scheduler's runner_failure_hold
        self.waits = {}  # class -> (count, p90) in the latency window
        super().setUp()

    def make(self, **overrides):
        kinds = (SPOT, self.OTHER)
        return super().make(**{"controller": True, "classes": kinds, "known_classes": kinds,
                               "routes": {"RUNNER_LINUX_X64_SMALL": SPOT, "RUNNER_LINUX_X64_MEDIUM": self.OTHER},
                               "labels": {kind: [kind] for kind in kinds}, **overrides})

    def probe_scheduler(self):
        status, reason = super().probe_scheduler()
        kinds = tuple(self.rows)
        status["queue"] = {kind: {"oldest_unserved_s": self.unserved.get(kind)} for kind in kinds}
        status["runner_health_windows"] = {
            "300": {kind: {"runner_never_online": self.never_online.get(kind, 0),
                           "job_bound": self.bound[kind]} for kind in kinds}}
        status["latency_windows_by_class"] = {"600": {
            kind: dict(zip(("count", "p90"), self.waits.get(kind, (0, None)))) for kind in kinds}}
        status["admission"] = {  # a controller's admission never refuses: it has no local class
            "last_refusal": None, "last_capacity_refusal": None, "failure_streak": {},
            "blocked_until": dict.fromkeys(kinds, 0.0), "no_create_until": dict.fromkeys(kinds, 0.0),
            "runner_failure_hold": {kind: self.held_classes.get(kind, False) for kind in kinds}}
        status["remote"] = {**self.fleet, "classes": {kind: dict(row) for kind, row in self.rows.items()}}
        return status, reason

    def arm(self):
        self.tick(0)
        self.run_for(self.guard.cfg.restore_after_s)
        self.assertOn()

    def assertOn(self):
        self.assertEqual(self.routes_on(), ["RUNNER_LINUX_X64_MEDIUM", "RUNNER_LINUX_X64_SMALL"])

    def fill(self, age=0.0, wait=780.0):
        self.rows[SPOT]["full_age_s"] = age
        self.unserved = {SPOT: wait}

    def test_a_full_class_that_still_binds_jobs_keeps_every_route(self):
        self.arm()
        self.fill()
        self.run_for(3600)
        self.assertOn()
        self.assertEqual(self.state()["full"], {SPOT: f"queued_unserved:{SPOT}:780s:class_full"})
        self.assertEqual(self.state()["reasons"], [])
        self.assertEqual(len(self.flips()), 1)

    def test_a_machine_leaving_or_the_last_one_booting_is_no_gap_but_a_longer_one_is(self):
        self.arm()
        self.fill(age=120.0)  # capacity_restore_s
        self.tick()
        self.assertOn()
        self.fill(age=121.0)
        self.tick()
        self.assertEqual(self.routes_on(), [])

    def test_some_machines_that_never_come_online_leave_a_binding_class_full_until_the_scheduler_holds_it(self):
        self.arm()
        self.fill()
        self.never_online = {SPOT: 6}  # as on a full local host: the others still take jobs
        self.tick()
        self.assertOn()
        self.held_classes = {SPOT: True}  # never_online_threshold of them in a row
        self.tick()
        self.assertEqual(self.routes_on(), [])

    def test_a_restarted_guard_judges_a_full_class_the_same(self):
        self.arm()
        self.fill()
        self.guard = self.make()  # no state file: nothing remembered
        self.tick()
        self.assertEqual((self.state()["reasons"], list(self.state()["full"])), ([], [SPOT]))

    def test_a_slow_p95_the_full_class_caused_keeps_every_route_and_outlasts_the_backlog(self):
        self.arm()
        self.fill()
        self.p95, self.waits = 780.0, {SPOT: (8, 780.0), self.OTHER: (2, 5.0)}
        self.tick()
        self.assertOn()
        self.unserved, self.bound[SPOT] = {}, 0  # drained; its slow starts stay in the window
        self.rows[SPOT]["full_age_s"] = 600.0 + 780.0
        self.tick()
        self.assertOn()
        self.assertEqual(self.state()["capacity"], ["slow_start:p95=780.0s:n=10"])
        self.rows[SPOT]["full_age_s"] += 1
        self.tick()
        self.assertEqual(self.routes_on(), [])

    def test_what_is_not_a_full_class_unsets_every_route(self):
        cases = {
            "no job bound in the never-online window": lambda: self.bound.update({SPOT: 0}),
            "launch backoff": lambda: self.rows[SPOT].update(live=False),
            "held for failures": lambda: self.held_classes.update({SPOT: True}),
            "never full: no headroom alone": lambda: self.rows[SPOT].update(full_age_s=None),
            "an unreadable age": lambda: self.rows[SPOT].update(full_age_s=True),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.setUp()
                self.arm()
                self.fill()
                self.tick()
                self.assertOn()
                change()
                self.tick()
                self.assertEqual(self.routes_on(), [])
                self.assertEqual(self.flips()[-1]["reasons"], [f"queued_unserved:{SPOT}:780s"])

    def fail_launch(self, count=1, since_s=0.0, **failures):
        """The full class's row as the fleet reports it in the backoff after `count` failed launches."""
        self.rows[SPOT].update(live=False, launch_failures={
            "count": count, "since": None if since_s is None else self.clock() - since_s, "backing_off": True, **failures})

    def test_a_brief_launch_failure_leaves_a_full_class_full(self):
        self.arm()
        self.fill()
        self.p95, self.waits = 780.0, {SPOT: (8, 780.0)}
        self.tick()
        self.fail_launch()
        for age in (15.0, 30.0, 45.0, 60.0):  # launch_backoff_s: nothing waits for room meanwhile
            self.rows[SPOT]["full_age_s"] = age
            self.tick()
            self.assertOn()
            self.assertEqual(self.state()["reasons"], [])
        self.rows[SPOT].update(live=True, full_age_s=0.0, launch_failures={
            "count": 0, "since": None, "backing_off": False})  # AWS answers again
        self.run_for(600)
        self.assertOn()
        self.assertEqual(len(self.flips()), 1)

    def test_a_launch_backoff_is_judged_by_the_class_own_failures(self):
        cases = {
            "two in a row": (lambda: self.fail_launch(2, 119.0), True),
            "no start time": (lambda: self.fail_launch(1, None), True),
            "three in a row": (lambda: self.fail_launch(3), False),
            "failing for failure_hold_s": (lambda: self.fail_launch(1, 120.0), False),
            "a capacity miss": (lambda: self.fail_launch(1, backing_off=False), False),
            "an unreadable count": (lambda: self.fail_launch(None), False),
            "an unreadable entry": (lambda: self.rows[SPOT].update(live=False, launch_failures=[1]), False),
            "not full lately": (lambda: (self.fail_launch(), self.rows[SPOT].update(full_age_s=121.0)), False),
            "never full": (lambda: (self.fail_launch(), self.rows[SPOT].update(full_age_s=None)), False),
            "no job bound": (lambda: (self.fail_launch(), self.bound.update({SPOT: 0})), False),
            "held for failures": (lambda: (self.fail_launch(), self.held_classes.update({SPOT: True})), False),
            "an unhealthy fleet": (lambda: (self.fail_launch(), self.fleet.update(healthy=False)), False),
        }
        for name, (change, full) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.arm()
                self.fill()
                change()
                self.tick(0)
                if full:
                    self.assertOn()
                else:
                    self.assertEqual(self.routes_on(), [])
                    self.assertIn(f"queued_unserved:{SPOT}:780s", self.flips()[-1]["reasons"])

    def test_a_slow_p95_is_read_the_same_way_in_a_launch_backoff(self):
        for count, reasons in ((1, []), (3, ["slow_start:p95=780.0s:n=10"])):
            with self.subTest(count=count):
                self.fill()
                self.unserved, self.p95, self.waits = {}, 780.0, {SPOT: (8, 780.0)}
                self.fail_launch(count)
                self.assertEqual(route_guard.judge(self.guard.cfg, self.probe_scheduler()[0], {})[1], reasons)

    def share(self, *kinds):
        for kind in kinds:
            self.rows[kind].update(full_age_s=0.0, shared_limit=[SPOT, self.OTHER])

    def test_a_pool_full_of_another_classs_long_jobs_keeps_every_route(self):
        self.arm()
        self.fill()
        self.share(SPOT)
        self.bound[SPOT] = 0  # it has bound nothing for the whole window; the class that fills the pool has
        self.run_for(600)
        self.assertOn()
        self.assertEqual(self.state()["full"], {SPOT: f"queued_unserved:{SPOT}:780s:class_full"})
        del self.rows[SPOT]["shared_limit"]  # full by its own max_instances: only its own jobs count
        self.tick()
        self.assertEqual(self.routes_on(), [])

    def test_a_full_pool_no_class_binds_a_job_in_unsets_every_route(self):
        self.arm()
        self.fill()
        self.share(SPOT, self.OTHER)
        self.bound = {SPOT: 0, self.OTHER: 0}
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"], [f"queued_unserved:{SPOT}:780s"])

    def test_runners_that_never_come_online_unset_every_route_whatever_shares_the_pool(self):
        self.arm()
        self.fill()
        self.share(SPOT)
        self.bound[SPOT] = 0
        self.tick()
        self.assertOn()
        self.never_online[SPOT] = self.guard.cfg.never_online_min_samples
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"],
                         [f"runners_never_online:{SPOT}:n={self.guard.cfg.never_online_min_samples}"])

    def test_an_unhealthy_fleet_unsets_every_route_while_a_class_is_full(self):
        for reason in ("launch_failures", "capacity_miss", "aws_api_error"):
            for waiting in (True, False):  # at once with a job waiting; after unhealthy_s without one
                with self.subTest(reason=reason, waiting=waiting):
                    self.setUp()
                    self.arm()
                    self.fill()
                    self.tick()
                    self.assertOn()
                    self.unserved = self.unserved if waiting else {}
                    self.fleet = {"healthy": False, "reason": reason}
                    for row in self.rows.values():
                        row["live"] = False  # as the provider's live() answers then
                    self.run_for(15 if waiting else 75)
                    self.assertEqual(self.routes_on(), [])
                    self.assertIn(f"plugin_fleet_unhealthy:{reason}", self.flips()[-1]["reasons"])

    def test_a_full_class_does_not_excuse_another_class(self):
        cases = {
            "its job waits": (lambda: self.unserved.update({self.OTHER: 91.0}), f"queued_unserved:{self.OTHER}:91s"),
            "its starts are slow": (lambda: self.waits.update({self.OTHER: (3, 45.0)}), "slow_start:p95=780.0s:n=10"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.arm()
                self.fill()
                self.p95, self.waits = 780.0, {SPOT: (7, 780.0), self.OTHER: (3, 5.0)}
                self.tick()
                self.assertOn()
                change()
                self.tick()
                self.assertEqual(self.routes_on(), [])
                self.assertEqual(self.flips()[-1]["reasons"], [reason])

    def test_a_slow_p95_with_nothing_waiting_needs_a_healthy_class_that_explains_it(self):
        reason = "slow_start:p95=780.0s:n=10"
        cases = {
            "the full class": (lambda: None, True),
            "held for failures": (lambda: self.held_classes.update({SPOT: True}), False),
            "launch backoff": (lambda: self.rows[SPOT].update(live=False), False),
            "no class started slowly": (lambda: self.waits.update({SPOT: (8, 5.0)}), False),
            "too few starts to say": (lambda: self.waits.update({SPOT: (2, 780.0)}), False),
        }
        for name, (change, capacity) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.fill()
                self.unserved, self.p95, self.waits = {}, 780.0, {SPOT: (8, 780.0)}
                change()
                explained = {}
                result = route_guard.judge(self.guard.cfg, self.probe_scheduler()[0], explained)
                self.assertEqual((result, explained["slow"]), (([], []), reason) if capacity else (([], [reason]), None))

    def test_a_status_without_the_field_and_a_pool_host_are_judged_as_before(self):
        self.fill()
        self.p95, self.waits = 780.0, {SPOT: (8, 780.0)}
        health = ([], [f"queued_unserved:{SPOT}:780s", "slow_start:p95=780.0s:n=10"])
        status, _ = self.probe_scheduler()
        self.assertEqual(route_guard.judge(self.guard.cfg, status, {}), ([], []))
        self.assertEqual(route_guard.judge(self.guard.cfg, status), health)  # capacity not asked for
        self.assertEqual(route_guard.judge(self.make(controller=False).cfg, status, {}), health)
        for row in status["remote"]["classes"].values():
            del row["full_age_s"]
        self.assertEqual(route_guard.judge(self.guard.cfg, status, {}), health)
        # The older rules still decide there: a class already known full excuses the p95.
        self.assertEqual(route_guard.judge(self.guard.cfg, status, {}, full={SPOT: "x"}), ([], health[1][:1]))


class FlipOffTests(GuardCase):
    def test_a_stopped_fcd_unsets_every_route_within_two_minutes_and_returns_after_ten_healthy(self):
        self.arm()
        self.gh.vars.update({name: SMALL for name in ALL_ROUTES})  # as if every route were on
        self.guard.settled = None  # the guard did not set these
        self.fcd = "fcd_unreachable"
        started = self.clock()
        while self.routes_on() and self.clock() - started < 120:
            self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertLessEqual(self.clock() - started, 120)
        self.assertGreaterEqual(self.clock() - started, 60)  # not before the 60 s of doubt
        self.assertEqual(self.flips()[-1]["direction"], "off")
        self.assertIn("fcd_unreachable", self.flips()[-1]["reasons"])
        self.fcd = None
        restarted = self.clock()
        self.tick(0)  # healthy again: the window opens here
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertGreaterEqual(self.clock() - restarted, 600)

    def test_a_service_blip_shorter_than_sixty_seconds_changes_nothing(self):
        self.arm()
        self.fcd = "fcd_unreachable"
        self.run_for(45)
        self.fcd = None
        self.run_for(300)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual(len(self.flips()), 1)

    def test_a_down_scheduler_counts_the_same_as_a_down_fcd(self):
        self.arm()
        self.scheduler_down = True
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])
        self.assertIn("scheduler_unreachable", self.flips()[-1]["reasons"])

    def test_a_stale_reconcile_is_an_unhealthy_scheduler(self):
        self.arm()
        self.last_reconcile_age = 901
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])
        self.assertIn("scheduler_reconcile_stale", self.flips()[-1]["reasons"])

    def test_a_job_unserved_for_more_than_ninety_seconds_flips_at_once(self):
        self.arm()
        self.unserved = {"medium": 90.0}
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)  # 90 s is not over 90 s
        self.unserved = {"medium": 91.0}
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertTrue(self.flips()[-1]["reasons"][0].startswith("queued_unserved:medium"))

    def test_a_slow_p95_flips_at_once(self):
        self.arm()
        self.p95 = 30.0
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.p95 = 41.0
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertTrue(self.flips()[-1]["reasons"][0].startswith("slow_start:p95=41.0s"))

    def test_a_slow_p95_needs_at_least_ten_samples_in_the_window(self):
        self.arm()
        self.p95 = 120.0
        self.samples = 9
        self.run_for(300)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)  # two slow jobs are not a trend
        self.assertEqual(self.state()["reasons"], [])
        self.samples = 10
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertIn("n=10", self.flips()[-1]["reasons"][0])

    def test_slow_starts_keep_the_routes_off_until_they_age_out_and_ten_minutes_pass(self):
        self.arm()
        self.p95 = 41.0
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.run_for(300)
        self.p95 = None  # the scheduler's 10-minute window no longer holds them
        self.tick(0)  # healthy again: the window opens here
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)

    def test_a_status_the_guard_cannot_read_is_an_unhealthy_scheduler(self):
        self.arm()
        self.guard.scheduler_probe = lambda: ({"now": T0}, None)  # an older scheduler
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])
        self.assertIn("scheduler_status_invalid", self.flips()[-1]["reasons"])

    def test_a_probe_that_raises_is_an_unhealthy_server_not_a_dead_guard(self):
        self.arm()

        def explode():
            raise RuntimeError("boom")

        self.guard.fcd_probe = explode
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])
        self.assertIn("guard_error:RuntimeError", self.flips()[-1]["reasons"])


class RootFreeTests(GuardCase):
    """A full root once kept the scheduler down: low free space is named early, and only a nearly full root moves CI."""

    def test_above_the_threshold_no_warning_and_below_it_a_named_one_that_never_unsets_a_route(self):
        self.arm()
        self.assertEqual(self.state()["warnings"], [])
        self.root_free = 476 * route_guard.GB  # under the 476.5 GB default: the refresh floor + 50 GB
        self.run_for(3600)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual(self.state()["warnings"], ["root_free_low:476.0GB:warn=476.5GB"])
        self.assertEqual(self.state()["reasons"], [])
        self.assertTrue(self.state()["healthy"])
        self.assertEqual([f["direction"] for f in self.flips()], ["on"])
        self.root_free = 5.5 * route_guard.GB  # low, not critical: still a warning only
        self.run_for(3600)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual(self.state()["warnings"], ["root_free_low:5.5GB:warn=476.5GB"])
        self.assertEqual([f["direction"] for f in self.flips()], ["on"])
        self.root_free = 477 * route_guard.GB
        self.tick()
        self.assertEqual(self.state()["warnings"], [])
        levels = [c.kwargs["level"] for c in self.log.call_args_list if c.args == ("root_free",)]
        self.assertEqual(levels, ["ok", "low", "ok"])  # once per change, not per tick

    def test_below_five_gb_the_routes_go_off_after_the_unhealthy_wait_and_return_after_a_healthy_window(self):
        self.arm()
        self.root_free = 4 * route_guard.GB
        self.run_for(60)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)  # a dip shorter than unhealthy_s is waited out like a down scheduler
        self.assertEqual(self.state()["reasons"], ["root_free_critical:4.0GB:min=5GB"])
        self.tick()  # 60 s since the first critical reading
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"], ["root_free_critical:4.0GB:min=5GB"])
        self.root_free = 6 * route_guard.GB
        self.run_for(600)  # the first healthy reading opens the ten minutes
        self.assertEqual(self.routes_on(), [])
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual(self.state()["warnings"], ["root_free_low:6.0GB:warn=476.5GB"])

    def test_a_single_tick_below_five_gb_moves_no_route(self):
        self.arm()
        self.root_free = 3 * route_guard.GB
        self.tick()
        self.root_free = 600 * route_guard.GB
        self.run_for(3600)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual([f["direction"] for f in self.flips()], ["on"])

    def test_an_unreadable_disk_is_a_warning_and_never_moves_ci(self):
        self.arm()
        for probe in (lambda: None, mock.Mock(side_effect=OSError("gone"))):
            self.guard.root_free_probe = probe
            self.run_for(900)
            self.assertEqual(self.routes_on(), SMALL_ROUTES)
            self.assertEqual(self.state()["warnings"], ["root_free_unreadable"])
            self.assertEqual(self.state()["reasons"], [])


class MaintenanceHoldTests(GuardCase):
    """#28008: a planned window holds CI on the server instead of sending it to Blacksmith."""

    def hold(self, max_s=1800.0, reason="imgswap", started_at=None):
        started = self.clock() if started_at is None else started_at
        maintenance_hold.write(self.tmp, maintenance_hold.Hold(reason, started, max_s))

    def logged(self, event):
        return [c.kwargs for c in self.log.call_args_list if c.args and c.args[0] == event]

    def test_a_stopped_scheduler_for_fifteen_minutes_keeps_every_route_and_logs_the_hold(self):
        self.guard.cfg.classes = tuple(route_guard.CLASSES)  # all nine routes on
        self.arm_all()
        self.hold()
        self.scheduler_down = True
        self.tunnel_down = True  # the scheduler serves the public /health too
        self.run_for(900)
        self.assertEqual(self.routes_on(), sorted(ROUTES))
        state = self.state()
        self.assertEqual(state["desired"], "on")
        self.assertEqual(state["maintenance_hold"]["status"], "active")
        self.assertEqual(state["maintenance_hold"]["reason"], "imgswap")
        self.assertIn("scheduler_unreachable", state["maintenance_hold"]["suppressed"])
        self.assertIn("scheduler_unreachable", state["reasons"])  # the view stays honest
        self.assertEqual([f["direction"] for f in self.flips()][-1], "maintenance_hold")
        self.assertEqual(self.flips()[-1]["reasons"], ["maintenance_hold:imgswap"])
        [suppressed] = self.logged("maintenance_hold")[1:]  # the start, then the one kept "off"
        self.assertIn("scheduler_unreachable", suppressed["suppressed"])

    def arm_all(self):
        self.tick(0)
        self.run_for(self.guard.cfg.restore_after_s)
        self.assertEqual(self.routes_on(), sorted(ROUTES))

    def test_every_reason_a_drain_causes_is_held(self):
        cases = {
            "queued_unserved": lambda: self.unserved.update(small=900.0),
            "fcd_down": lambda: setattr(self, "fcd", "fcd_unreachable"),
            "slow_start": lambda: setattr(self, "p95", 300.0),
            "never_online": lambda: setattr(self, "runner_health_windows", {"300": {
                k: {"runner_never_online": 9, "job_bound": 0} for k in route_guard.CLASSES}}),
        }
        for name, sick in cases.items():
            with self.subTest(name):
                self.setUp()
                self.arm()
                self.hold()
                sick()
                self.run_for(600)
                self.assertEqual(self.routes_on(), SMALL_ROUTES)
                self.assertTrue(self.state()["maintenance_hold"]["suppressed"])

    def test_an_expired_hold_lets_the_same_conditions_turn_the_routes_off_within_one_tick(self):
        self.arm()
        self.hold(max_s=900.0)
        self.scheduler_down = True
        expires = self.clock() + 900.0
        while self.clock() + 15 < expires:
            self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.tick()  # the first tick at or past expiry
        self.assertGreaterEqual(self.clock(), expires)
        self.assertEqual(self.routes_on(), [])
        directions = [f["direction"] for f in self.flips()]
        self.assertEqual(directions[-2:], ["maintenance_hold_expired", "off"])
        self.assertIn("scheduler_unreachable", self.flips()[-1]["reasons"])
        self.assertEqual(len(self.logged("maintenance_hold_expired")), 1)
        self.assertEqual(self.state()["maintenance_hold"]["status"], "expired")

    def test_a_missing_corrupt_or_over_ceiling_hold_never_suppresses_an_off(self):
        files = {
            "missing": None,
            "corrupt": "{not json",
            "not_an_object": "[]",
            "over_ceiling": json.dumps({"reason": "imgswap", "started_at": T0, "max_s": 3601}),
            "no_reason": json.dumps({"reason": "", "started_at": T0, "max_s": 600}),
            "started_in_future": json.dumps({"reason": "imgswap", "started_at": T0 + 86400, "max_s": 600}),
        }
        for name, text in files.items():
            with self.subTest(name):
                self.setUp()
                self.arm()
                if text is not None:
                    path = maintenance_hold.path(self.tmp)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text)
                self.unserved = {"small": 120.0}
                self.tick()
                self.assertEqual(self.routes_on(), [])
                self.assertEqual(self.flips()[-1]["direction"], "off")
                hold = self.state()["maintenance_hold"]
                self.assertEqual(hold and hold["status"], None if text is None else "invalid")

    def test_a_hold_puts_routes_that_are_off_back_on_at_once(self):
        self.arm()
        self.fcd = "fcd_unreachable"
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])
        self.hold()
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        on = self.flips()[-1]
        self.assertEqual((on["direction"], on["ok"], on["reasons"]), ("on", True, ["maintenance_hold:imgswap"]))

    def test_a_guard_restarted_during_a_hold_reads_it_on_its_first_tick(self):
        self.arm()
        self.hold()
        self.scheduler_down = True
        self.guard = self.make()  # a restart: nothing remembered but the files
        self.run_for(300)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual(self.state()["desired"], "on")

    def test_release_returns_to_normal_failover_and_is_recorded(self):
        self.arm()
        self.hold()
        self.scheduler_down = True
        self.run_for(300)
        maintenance_hold.path(self.tmp).unlink()
        self.tick()
        self.assertEqual(self.routes_on(), [])  # down well over 60 s: off on the first tick without the hold
        self.assertEqual([f["direction"] for f in self.flips()][-2:], ["maintenance_hold_released", "off"])
        self.assertIsNone(self.state()["maintenance_hold"])

    def release_with_backlog(self, age=450.0):
        """A hold of `age` seconds under which a small job queued and waited; then it is released."""
        self.arm()
        self.hold()
        self.unserved = {"small": age}
        self.p95 = 300.0
        self.run_for(age)
        maintenance_hold.path(self.tmp).unlink()

    def test_the_backlog_a_released_hold_leaves_keeps_the_routes_while_the_server_drains_it(self):
        self.release_with_backlog()
        self.tick()  # 2026-12-10 01:05:53Z: 16 s after the release, queued_unserved:small:450s turned routes off
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertIn("queued_unserved:small:450s:hold_backlog", self.state()["capacity"])
        self.unserved = {}  # the scheduler starts VMs for the backlog
        self.run_for(600)  # its long waits stay in the slow_start window
        self.p95 = None
        self.run_for(600)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual([f["direction"] for f in self.flips()][-1], "maintenance_hold_released")

    def test_a_backlog_still_unserved_after_the_grace_turns_the_routes_off(self):
        self.release_with_backlog()
        self.tick()  # the guard sees the release on its next tick and counts the grace from there
        released = self.guard.released_at
        self.assertEqual(released, self.clock())
        self.unserved = {"small": self.unserved["small"] + 15}
        grace = self.guard.cfg.queued_unserved_s + self.guard.cfg.capacity_restore_s
        while self.clock() + 15 - released <= grace:
            self.tick()
            self.unserved = {"small": self.unserved["small"] + 15}
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertTrue(any(r.startswith("queued_unserved:small:") for r in self.flips()[-1]["reasons"]))

    def test_a_job_queued_after_the_release_is_judged_as_without_a_hold(self):
        self.release_with_backlog()
        self.p95 = None
        self.unserved = {}
        self.run_for(120)
        self.unserved = {"small": 100.0}  # queued after the release, unserved past 90 s
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"], ["queued_unserved:small:100s"])

    def test_an_expired_hold_leaves_its_backlog_no_grace(self):
        self.arm()
        self.hold(max_s=600.0)
        self.unserved = {"small": 600.0}
        self.run_for(600)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual([f["direction"] for f in self.flips()][-2:], ["maintenance_hold_expired", "off"])


class NeverOnlineTests(GuardCase):
    def test_repeated_never_online_runners_flip_off_at_once_and_restore_after_a_healthy_window(self):
        self.guard.cfg.restore_after_s = 30.0
        self.arm()
        self.runner_health_windows = runner_health_windows(small=(6, 0))
        self.tick(0)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.state()["desired"], "off")
        self.assertEqual(self.state()["reasons"], ["runners_never_online:small:n=6"])
        self.assertEqual(self.flips()[-1]["reasons"], ["runners_never_online:small:n=6"])
        self.run_for(30)
        self.assertEqual(self.routes_on(), [])
        self.assertIsNone(self.state()["healthy_since"])
        self.runner_health_windows = runner_health_windows()  # the scheduler's window has cleared
        self.tick(0)
        self.tick(29)
        self.assertEqual(self.routes_on(), [])
        self.tick(1)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)

    def test_one_never_online_runner_followed_by_a_bound_job_keeps_routes_healthy(self):
        self.arm()
        self.runner_health_windows = runner_health_windows(small=(1, 0))
        self.tick()
        self.runner_health_windows = runner_health_windows(small=(1, 1))
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual(self.state()["reasons"], [])
        self.assertEqual(self.state()["desired"], "on")


class TunnelTests(GuardCase):
    """The tunnel carries the webhooks, and the off-host guard watches it: a dead tunnel
    on a healthy host must turn the routes off here too, or the two guards would undo
    each other every few minutes."""

    def test_a_dead_tunnel_on_a_healthy_host_turns_routes_off_once_and_they_stay_off(self):
        self.arm()
        sets = len(self.gh.sets())
        self.tunnel_down = True
        self.run_for(45)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)  # 60 s of doubt first
        self.run_for(30)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"], ["tunnel_unhealthy:unreachable:530"])
        self.run_for(3 * 3600)  # three hours of tunnel outage, scheduler and fcd fine
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(len(self.gh.sets()), sets)  # never set again
        self.assertEqual([f["direction"] for f in self.flips()], ["on", "off"])

    def test_no_flap_when_the_off_host_guard_unsets_first(self):
        self.arm()
        self.tunnel_down = True
        self.run_for(30)  # the server guard has not decided yet
        for name in SMALL_ROUTES:
            del self.gh.vars[name]  # the off-host guard, after its two stale runs
        sets = len(self.gh.sets())
        self.run_for(3600)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(len(self.gh.sets()), sets)
        self.assertEqual([f["direction"] for f in self.flips()], ["on", "off"])
        self.assertTrue(self.flips()[-1]["reasons"][0].startswith(("external_change", "tunnel_unhealthy")))

    def test_routes_return_only_after_the_tunnel_has_been_healthy_for_ten_minutes(self):
        self.arm()
        self.tunnel_down = True
        self.run_for(900)
        self.assertEqual(self.routes_on(), [])
        self.tunnel_down = False
        self.tick(0)  # recovered: the window opens here
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual([f["direction"] for f in self.flips()], ["on", "off", "on"])

    def test_a_stale_public_heartbeat_counts_like_an_unreachable_tunnel(self):
        self.arm()
        self.guard.public_probe = lambda: (True, "heartbeat_age=400s")
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"], ["tunnel_unhealthy:heartbeat_age=400s"])

    def test_without_a_public_url_the_public_health_is_not_probed_and_the_routes_come_on(self):
        # Negative: no public_url in the config is "not probed", never a probe of some other deployment's URL.
        self.guard.cfg.public_url = None
        self.guard.public_probe = route_guard.Guard(self.guard.cfg, self.guard.variables).public_probe
        with mock.patch.object(route_guard, "fetch") as fetch:
            self.arm()
            self.assertEqual(self.guard.public_probe(), (False, "not_probed"))
        fetch.assert_not_called()


class FailSafeTests(GuardCase):
    def test_a_guard_that_cannot_reach_github_never_turns_routes_on(self):
        self.gh.down = True
        self.run_for(1800)  # 30 healthy minutes
        self.assertEqual(self.gh.sets(), [])
        self.assertEqual(self.gh.writes(), [])
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.state()["permission"], "error")
        self.assertTrue(self.state()["pending"])
        self.assertEqual([f["ok"] for f in self.flips()], [False])  # said once, not 120 times

    def test_the_routes_come_on_once_github_answers_again(self):
        self.gh.down = True
        self.run_for(900)
        self.gh.down = False
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual([f["ok"] for f in self.flips()], [False, True])

    def test_a_missing_permission_is_reported_and_nothing_is_written(self):
        self.gh.forbidden = True
        self.run_for(1200)
        self.assertEqual(self.gh.writes(), [])
        state = self.state()
        self.assertEqual(state["permission"], "forbidden")
        self.assertIn("Resource not accessible", state["error"])

    def test_a_credential_that_cannot_be_read_counts_as_github_unreachable(self):
        class Broken:
            def get(self):
                raise OSError("token file gone")

        self.guard.variables.credential = Broken()
        self.run_for(1200)
        self.assertEqual(self.gh.requests, [])
        self.assertEqual(self.state()["permission"], "error")
        self.assertEqual(self.routes_on(), [])

    def test_off_still_goes_through_when_github_comes_back_after_an_outage(self):
        self.arm()
        self.fcd = "fcd_unreachable"
        self.gh.down = True
        self.run_for(300)  # decided at 60 s, but GitHub never answered
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.gh.down = False
        self.tick()
        self.assertEqual(self.routes_on(), [])

    def test_a_write_github_acknowledges_but_does_not_apply_is_not_a_completed_flip(self):
        self.gh.lost_writes = {"RUNNER_LINUX_X64_SMALL"}
        self.tick(0)
        self.run_for(600)
        self.assertEqual(self.routes_on(), ["RUNNER_LINUX_ARM_SMALL"])
        self.assertIn("RUNNER_LINUX_X64_SMALL: readback None", self.state()["error"])
        self.assertEqual([f["ok"] for f in self.flips()], [False])
        self.gh.lost_writes = set()
        self.tick()  # retried, then confirmed
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertEqual([f["ok"] for f in self.flips()], [False, True])


class ReleaseCliRouteTests(GuardCase):
    NAME = "RUNNER_RELEASE_CLI_LINUX_ARM64"

    def test_a_set_release_cli_route_is_unset_when_unhealthy_and_restored_exactly_when_healthy(self):
        for classes in (("small", "medium"), ("small", self.NAME)):
            with self.subTest(classes=classes):
                self.gh = FakeGithub({self.NAME: MEDIUM})  # set by hand before the guard knew it
                self.guard = self.make(classes=classes)
                self.tick(0)
                self.assertEqual(self.gh.writes(), [])  # a starting guard only looks
                self.fcd = "fcd_unreachable"
                self.run_for(120)
                self.assertNotIn(self.NAME, self.gh.vars)
                self.assertIn(self.NAME, self.flips()[-1]["changed"])
                self.fcd = None
                self.tick(0)
                self.run_for(600)
                self.assertEqual(self.gh.vars[self.NAME], MEDIUM)

    def test_a_config_that_does_not_name_the_route_moves_it_to_hosted_once_healthy(self):
        # A guard brings only its configured routes to the server, so a classes list without
        # `medium` or this name sends the release CLI back to hosted ubuntu-24.04-arm.
        self.gh = FakeGithub({self.NAME: MEDIUM})
        self.guard = self.make(classes=("small", "RUNNER_LINUX_X64_MEDIUM"))
        self.tick(0)
        self.run_for(585)
        self.assertEqual(self.gh.vars[self.NAME], MEDIUM)  # untouched before the first decision
        self.tick()
        self.assertNotIn(self.NAME, self.gh.vars)


class IdempotenceTests(GuardCase):
    def test_a_settled_guard_reads_but_does_not_write(self):
        self.arm()
        before = len(self.gh.writes())
        self.run_for(300)
        self.assertEqual(len(self.gh.writes()), before)
        self.assertEqual(len(self.flips()), 1)

    def test_a_route_set_by_hand_while_off_is_unset_again(self):
        self.fcd = "fcd_unreachable"
        self.run_for(75)
        self.gh.vars["RUNNER_LINUX_X64_LARGE"] = MEDIUM
        self.tick()
        self.assertEqual(self.routes_on(), [])

    def test_routes_beyond_the_first_page_of_variables_are_found(self):
        self.gh = FakeGithub({name: SMALL for name in ALL_ROUTES}, filler=70)
        self.guard = self.make()
        self.fcd = "fcd_unreachable"
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(sum(1 for n in self.gh.vars if n.startswith("OTHER_")), 70)  # untouched

    def test_other_variables_are_never_written(self):
        self.gh = FakeGithub({"RUNNER_CI_CONTROL_ARM64": "[]"}, filler=3)
        self.guard = self.make()
        self.arm()
        self.fcd = "fcd_unreachable"
        self.run_for(75)
        self.assertEqual(self.gh.vars["RUNNER_CI_CONTROL_ARM64"], "[]")
        self.assertTrue(all(w[1].lstrip("/") in ROUTES or w[1] == "/" for w in self.gh.writes()))


class ExternalChangeTests(GuardCase):
    def test_routes_unset_by_someone_else_are_left_off_until_ten_healthy_minutes_pass(self):
        self.arm()
        del self.gh.vars["RUNNER_LINUX_X64_SMALL"]  # the off-host guard, or a person
        sets = len(self.gh.sets())
        self.tick()
        self.assertEqual(len(self.gh.sets()), sets)  # not fought
        self.assertEqual(self.routes_on(), [])  # the other one is unset too: off means all
        self.assertEqual(self.flips()[-1]["reasons"], ["external_change:RUNNER_LINUX_X64_SMALL"])
        self.run_for(570)
        self.assertEqual(self.routes_on(), [])
        self.run_for(30)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)

    def test_a_changed_class_list_is_a_config_change_not_an_external_one(self):
        self.arm()
        self.guard.cfg.classes = ("small", "large")
        self.tick()
        self.assertEqual(
            self.routes_on(),
            sorted(SMALL_ROUTES + ["RUNNER_LINUX_ARM_LARGE", "RUNNER_LINUX_X64_LARGE"]),
        )
        self.assertEqual([f["direction"] for f in self.flips()], ["on"])


class CapacityCase(GuardCase):
    """Small and medium are on the server and its scheduler reports admission."""

    def setUp(self):
        super().setUp()
        self.guard.cfg.classes = ("small", "medium")
        self.admission = True

    def arm_both(self):
        self.tick(0)
        self.run_for(self.guard.cfg.restore_after_s)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def fill(self, kind="medium", age=120.0, reason="slice_growth"):
        """The server has no room: a job of `kind` has waited, and every pass refuses its VM."""
        self.unserved = {kind: age}
        self.refusing = reason

    def drain(self):
        """Room again: no job waits and nothing is refused any more (the last refusal stays on record)."""
        self.unserved, self.refusing = {}, None

    def capacity_flips(self):
        return [f for f in self.flips() if f.get("classes")]

    def fresh(self):
        self.gh = FakeGithub()
        shutil.rmtree(self.tmp / "guard", ignore_errors=True)
        self.states.clear()
        self.drain()
        self.refusal, self.held, self.p95, self.fcd = None, {}, None, None
        self.guard = self.make()
        self.guard.cfg.classes = ("small", "medium")


class FullClassTests(CapacityCase):
    def test_a_full_medium_class_keeps_every_route(self):
        self.arm_both()
        healthy_since = self.state()["healthy_since"]
        writes = len(self.gh.writes())
        self.fill("medium", 91.0)
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(len(self.gh.writes()), writes)
        self.assertEqual(self.capacity_flips(), [])
        state = self.state()
        self.assertEqual(state["full"], {"medium": "queued_unserved:medium:91s"})
        self.assertEqual((state["desired"], state["healthy"], state["reasons"]), ("on", True, []))
        self.assertEqual(state["healthy_since"], healthy_since)

    def test_a_class_is_full_only_over_the_threshold(self):
        self.arm_both()
        self.fill("medium", 90.0)
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))  # 90 s is not over 90 s
        self.assertEqual(self.state()["full"], {})

    def test_a_refusal_alone_marks_no_class_full(self):
        self.arm_both()
        self.refusing = "slice_growth"  # the scheduler is refusing, but no job has waited
        self.unserved = {"medium": 60.0, "small": 10.0}  # waiting, not for long
        self.run_for(120)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(self.capacity_flips(), [])

    def test_only_the_class_with_the_waiting_job_is_full(self):
        self.arm_both()
        self.fill("small", 100.0)
        self.unserved["medium"] = 20.0
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(list(self.state()["full"]), ["small"])

    def test_a_class_that_is_not_on_the_server_is_not_reported_full(self):
        self.arm_both()
        self.fill("large", 200.0)
        self.run_for(60)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual((self.state()["full"], self.state()["reasons"]), ({}, []))
        self.assertEqual(self.capacity_flips(), [])

    def test_a_full_class_keeps_its_single_configured_route(self):
        self.guard.cfg.classes = ("small", "RUNNER_LINUX_ARM_MEDIUM")
        self.tick(0)
        self.run_for(600)
        expected = sorted(SMALL_ROUTES + ["RUNNER_LINUX_ARM_MEDIUM"])
        self.assertEqual(self.routes_on(), expected)
        self.fill("medium", 100.0)
        self.tick()
        self.assertEqual(self.routes_on(), expected)
        self.assertEqual(list(self.state()["full"]), ["medium"])
        self.assertEqual(self.capacity_flips(), [])

    def test_every_resource_refusal_is_room_and_nothing_else_is(self):
        for reason, is_room in (
            ("slice_growth", True), ("slice_high", True), ("available_memory", True),
            ("memory_pressure", True), ("cpu_pressure", True),
            ("slice_max", True), ("cpu_idle", True), ("cpu_vcpu_cap", True), ("io_pressure", True), ("disk_write", True),
            ("memory_start_budget", True), ("settle", True),
            ("starting_limit", False), ("unknown_metrics", False), ("stale_metrics", False),
            ("unknown_forecast", False), ("disk_capacity_unknown", False), ("dynamic_error", False),
            ("something_new", False),
        ):  # fmt: skip
            with self.subTest(reason):
                self.fresh()
                self.arm_both()
                self.fill("medium", 100.0, reason)
                self.tick()
                if is_room:
                    self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
                    expected = "queued_unserved:medium:100s"
                    if reason in route_guard.DYNAMIC_CAPACITY_REFUSALS:
                        expected += f":{reason}"
                    self.assertEqual(self.state()["full"], {"medium": expected})
                    self.assertEqual(self.state()["capacity"], [expected])
                    self.assertEqual(self.capacity_flips(), [])
                else:
                    self.assertEqual(self.routes_on(), [])
                    self.assertEqual(self.state()["full"], {})
                    self.assertTrue(self.flips()[-1]["reasons"][0].startswith("queued_unserved:medium"))


class FullBacklogTests(GuardCase):
    """A full class keeps its routes and its jobs wait on the server.
    The status is the live scheduler's, with `last_capacity_refusal` kept apart from pacing."""

    def setUp(self):
        super().setUp()
        self.guard.cfg.classes = ("small", "medium")
        self.admission = True
        self.capacity_refusal = None

    def probe_scheduler(self):
        status, reason = super().probe_scheduler()
        if status is not None and "admission" in status:
            if self.refusing in set(route_guard.CAPACITY_REFUSALS) - {"settle"}:
                self.capacity_refusal = (self.refusing, self.clock() - 1)
            status["admission"]["last_capacity_refusal"] = self.capacity_refusal
        return status, reason

    def arm_both(self):
        self.tick(0)
        self.run_for(self.guard.cfg.restore_after_s)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def test_leftover_capacity_spill_true_warns_and_never_unsets_a_full_class(self):
        path = self.tmp / "config.json"
        path.write_text(json.dumps({
            "repositories": ["o/r"], "github_app": {},
            "route_guard": {"enabled": True, "classes": ["small", "medium"], "capacity_spill": True,
                            "route_variables": ROUTES},
        }))
        self.guard.cfg = route_guard.load_config(path, env={}, root=self.tmp)
        self.log.assert_called_once_with(
            "warning", message="route_guard.capacity_spill is retired and ignored; full classes keep their routes"
        )
        self.arm_both()
        writes = len(self.gh.writes())
        self.unserved, self.refusing = {"medium": 3600.0}, "memory_start_budget"
        self.tick()
        self.run_for(3600)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(self.state()["full"], {"medium": "queued_unserved:medium:3600s:memory_start_budget"})
        self.assertEqual(len(self.gh.writes()), writes)
        self.assertEqual(self.capacity_flips(), [])

    def test_a_full_class_keeps_every_route_for_as_long_as_its_queue_waits(self):
        self.arm_both()
        healthy_since = self.state()["healthy_since"]
        writes = len(self.gh.writes())
        self.unserved, self.refusing = {"medium": 95.0}, "disk_write"
        self.tick()
        self.assertEqual(self.state()["full"], {"medium": "queued_unserved:medium:95s:disk_write"})
        self.refusing = "settle"  # later passes only pace starts: the resource refusal ages out
        for age in range(110, 3600, 15):  # an hour of backlog never changes routing
            self.unserved = {"medium": float(age)}
            self.tick()
        state = self.state()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(len(self.gh.writes()), writes)  # nothing was unset, nothing set again
        self.assertEqual((state["desired"], state["reasons"]), ("on", []))
        self.assertEqual(list(state["full"]), ["medium"])
        self.assertEqual(state["healthy_since"], healthy_since)  # being full is not ill health
        self.assertEqual(self.capacity_flips(), [])
        self.unserved = {}
        self.run_for(self.guard.cfg.capacity_restore_s - 15)
        self.assertEqual(list(self.state()["full"]), ["medium"])  # one empty view is not a drain
        self.tick()
        self.assertEqual(self.state()["full"], {})  # known only until the queue has stayed drained

    def capacity_flips(self):
        return [f for f in self.flips() if f.get("classes")]

    def test_a_dead_fcd_still_unsets_every_route_while_a_class_is_full(self):
        self.arm_both()
        self.unserved, self.refusing = {"medium": 95.0}, "available_memory"
        self.tick()
        self.fcd = "fcd_unreachable"
        self.run_for(45)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.run_for(30)
        self.assertEqual(self.routes_on(), [])  # the failover to Blacksmith is unchanged
        self.assertEqual(self.flips()[-1]["reasons"], ["fcd_unreachable"])
        self.assertEqual(list(self.state()["full"]), ["medium"])  # still waiting for room, not the cause

    def test_a_waiting_job_with_no_refusal_for_room_is_still_ill_health(self):
        self.arm_both()
        self.unserved = {"medium": 95.0}
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"], ["queued_unserved:medium:95s"])

    def paced_backlog_then_restart(self, gap, unserved_after=None):
        """Medium is full on a disk_write refusal, later passes only pace, and the guard process is replaced
        `gap` seconds after its last tick, with the backlog still waiting and its refusal long past."""
        del self.guard.save_state  # the real writer: a restart reads state.json
        self.arm_both()
        self.unserved, self.refusing = {"medium": 95.0}, "disk_write"
        self.tick()
        self.refusing = "settle"
        self.unserved = {"medium": 230.0}
        self.run_for(135)
        self.assertEqual(list(self.guard.full), ["medium"])
        writes = len(self.gh.writes())
        if unserved_after is not None:
            self.unserved = unserved_after
        self.clock.advance(gap)
        self.guard = self.make(classes=("small", "medium"))
        del self.guard.save_state
        self.tick()
        return writes

    def saved_state(self):
        return json.loads((self.tmp / "guard" / "state.json").read_text())

    def test_a_restarted_guard_still_knows_a_backlog_it_saw_moments_before(self):
        writes = self.paced_backlog_then_restart(gap=30)
        state = self.saved_state()
        self.assertEqual((state["reasons"], list(state["full"])), ([], ["medium"]))
        self.assertEqual(len(self.gh.writes()), writes)  # nothing unset
        self.assertEqual([f for f in self.flips() if f["direction"] == "off"], [])

    def test_a_reloaded_backlog_that_never_comes_back_is_forgotten_after_the_quiet_window(self):
        self.paced_backlog_then_restart(gap=30, unserved_after={})  # drained while the guard was down
        self.run_for(self.guard.cfg.capacity_restore_s - 30)
        self.assertEqual(list(self.saved_state()["full"]), ["medium"])
        self.tick()
        self.assertEqual(self.saved_state()["full"], {})

    def test_a_restart_long_after_the_last_state_trusts_none_of_it(self):
        self.paced_backlog_then_restart(gap=self.guard.cfg.capacity_restore_s + 15)
        self.assertEqual(self.saved_state()["reasons"], ["queued_unserved:medium:230s"])
        self.assertEqual(self.routes_on(), [])  # a stale backlog is health, as before the restart rule

    def test_a_backlog_known_before_the_guard_was_disabled_explains_nothing_after(self):
        self.arm_both()
        self.unserved, self.refusing = {"medium": 95.0}, "disk_write"
        self.tick()
        self.guard.cfg.enabled = False
        self.tick()
        self.assertEqual(self.state()["full"], {})
        self.guard.cfg.enabled = True
        self.refusing = "starting_limit"  # not room: VMs slow to boot
        self.unserved = {"medium": 200.0}
        self.tick()
        self.assertEqual(self.state()["reasons"], ["queued_unserved:medium:200s"])
        self.assertEqual(self.routes_on(), [])

    def test_a_backlog_that_vanishes_for_one_view_is_still_capacity_when_it_returns(self):
        """A scheduler restart answers with an empty queue until its first reconcile, then the same jobs return."""
        self.arm_both()
        self.unserved, self.refusing = {"medium": 95.0}, "disk_write"
        self.tick()
        self.refusing, self.unserved = "settle", {"medium": 230.0}
        self.run_for(135)  # the resource refusal is now long past; only pacing since
        writes = len(self.gh.writes())
        self.unserved = {}
        self.tick()
        self.unserved = {"medium": 260.0}
        self.tick()
        self.assertEqual((self.state()["reasons"], list(self.state()["full"])), ([], ["medium"]))
        self.assertEqual(len(self.gh.writes()), writes)

    def test_a_state_file_that_cannot_be_trusted_restores_no_backlog(self):
        path = self.tmp / "guard" / "state.json"
        path.parent.mkdir()
        now = self.clock()
        good = {"at": now - 10, "full": {"medium": "queued_unserved:medium:95s:disk_write"}}
        for state in ({**good, "at": now + 5}, {**good, "at": True}, {**good, "at": "now"},
                      {**good, "full": {"medium": 7}}, {**good, "full": ["medium"]}, {"full": good["full"]}):
            with self.subTest(state=state):
                path.write_text(json.dumps(state))
                self.assertEqual(self.make(classes=("small", "medium")).full, {})
        path.write_text(json.dumps(good))
        self.assertEqual(self.make(classes=("small",)).full, {})  # a class no longer on the server
        self.assertEqual(list(self.make(classes=("small", "medium")).full), ["medium"])

    def test_a_class_taken_off_the_server_is_not_full(self):
        self.arm_both()
        self.unserved, self.refusing = {"medium": 95.0}, "disk_write"
        self.tick()
        self.guard.cfg.classes = ("small",)
        self.tick()
        self.assertEqual(self.state()["full"], {})


class FastLaneTests(CapacityCase):
    """The fast lane's route belongs to the guard like the others: `fast` is a class, health unsets it
    with the rest, and a full lane keeps its route."""

    def setUp(self):
        super().setUp()
        self.guard.cfg.classes = ("small", "fast")

    def arm_fast(self):
        self.tick(0)
        self.run_for(self.guard.cfg.restore_after_s)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + FAST_ROUTES))

    def test_the_fast_route_comes_on_only_when_fast_is_a_configured_class_and_holds_the_fast_labels(self):
        self.guard.cfg.classes = ("small",)
        self.tick(0)
        self.run_for(600)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)  # off until the Orchestrator adds `fast`
        self.guard.cfg.classes = ("small", "fast")
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + FAST_ROUTES))
        self.assertEqual(self.gh.vars["RUNNER_LINUX_X64_FAST"], FAST)
        self.assertEqual(self.gh.vars["RUNNER_LINUX_X64_SMALL"], SMALL)  # and small keeps its own

    def test_removing_fast_from_the_classes_unsets_only_its_route(self):
        self.arm_fast()
        self.guard.cfg.classes = ("small",)  # the rollback
        self.tick()
        self.assertEqual(self.routes_on(), SMALL_ROUTES)

    def test_a_full_fast_lane_keeps_its_route_through_the_quiet_window(self):
        self.arm_fast()
        self.fill("fast", 100.0)
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + FAST_ROUTES))
        self.assertEqual(self.state()["full"], {"fast": "queued_unserved:fast:100s"})
        self.assertEqual(self.capacity_flips(), [])
        self.drain()
        self.run_for(105)
        self.assertEqual(list(self.state()["full"]), ["fast"])
        self.tick()
        self.assertEqual(self.state()["full"], {})
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + FAST_ROUTES))


class NotCapacityTests(CapacityCase):
    """What is not provably a full server unsets every route and waits ten healthy minutes, as before."""

    def assert_all_off_then_ten_minutes(self):
        self.arm_both()
        self.unserved = {"medium": 120.0}
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.state()["full"], {})
        self.assertEqual(self.flips()[-1]["direction"], "off")
        self.assertTrue(self.flips()[-1]["reasons"][0].startswith("queued_unserved:medium"))
        self.assertNotIn("classes", self.flips()[-1])  # every route, not a class
        self.drain()
        self.refusal = None
        self.tick(0)  # healthy again: the window opens here
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def test_a_status_without_the_admission_fields_behaves_exactly_as_today(self):
        self.admission = False
        self.assert_all_off_then_ten_minutes()

    def test_an_admission_block_missing_a_field_or_malformed_is_unknown_capacity(self):
        original = self.probe_scheduler
        breakages = {
            "no last_refusal": lambda a: a.pop("last_refusal"),
            "no blocked_until": lambda a: a.pop("blocked_until"),
            "no no_create_until": lambda a: a.pop("no_create_until"),
            "last_refusal a string": lambda a: a.update(last_refusal="slice_growth"),
            "last_refusal with no time": lambda a: a.update(last_refusal=["slice_growth"]),
            "blocked_until missing a class": lambda a: a["blocked_until"].pop("large"),
            "blocked_until not numbers": lambda a: a.update(blocked_until=dict.fromkeys(route_guard.CLASSES, "soon")),
        }  # fmt: skip
        for name, break_it in breakages.items():
            with self.subTest(name):
                self.fresh()
                self.refusing = "slice_growth"

                def probe(break_it=break_it):
                    status, reason = original()
                    break_it(status["admission"])
                    return status, reason

                self.guard.scheduler_probe = probe
                self.assert_all_off_then_ten_minutes()

    def test_a_scheduler_that_never_refused_has_no_full_class(self):
        self.refusal = None
        self.assert_all_off_then_ten_minutes()

    def test_a_refusal_older_than_two_ticks_is_not_a_full_class(self):
        self.arm_both()
        self.refusal = ("slice_growth", self.clock() - 31)
        self.unserved = {"medium": 120.0}
        self.tick(0)
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.state()["full"], {})

    def test_a_refusal_two_ticks_old_still_counts(self):
        self.arm_both()
        self.refusal = ("slice_growth", self.clock() - 30)
        self.unserved = {"medium": 120.0}
        self.tick(0)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def test_a_class_the_scheduler_holds_off_after_failures_is_unhealthy_not_full(self):
        self.held = {"medium": 20.0}  # blocked_until: serve, mint or assign failed
        self.refusing = "slice_growth"
        self.assert_all_off_then_ten_minutes()


class CapacitySignalTests(CapacityCase):
    """New scheduler status keeps resource refusals separate from pacing."""

    def setUp(self):
        super().setUp()
        self.capacity_refusal = None

    def probe_scheduler(self):
        status, reason = super().probe_scheduler()
        if status is not None and "admission" in status:
            if self.refusing in set(route_guard.CAPACITY_REFUSALS) - {"settle"}:
                self.capacity_refusal = (self.refusing, self.clock() - 1)
            status["admission"]["last_capacity_refusal"] = self.capacity_refusal
        return status, reason

    def test_1328_settle_cannot_mask_disk_write_60_seconds_ago_at_p95_770(self):
        self.arm_both()
        self.capacity_refusal = ("disk_write", self.clock() - 60)
        self.refusing, self.p95, self.samples = "settle", 770.0, 76
        self.tick(0)
        self.assertEqual(self.guard.desired, "on")
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(self.state()["reasons"], [])
        self.assertEqual(self.state()["capacity"], ["slow_start:p95=770.0s:n=76"])

    def test_recent_resource_refusal_masked_by_settle_marks_only_waiting_class_full(self):
        self.arm_both()
        self.capacity_refusal = ("disk_write", self.clock() - 1)
        self.refusing, self.unserved = "settle", {"medium": 100.0}
        self.tick(0)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(self.guard.full, {"medium": "queued_unserved:medium:100s:disk_write"})

    def test_high_p95_without_capacity_in_wait_span_still_unsets_all_routes(self):
        for age in (None, 1371, 3 * 3600):  # 600-second window + p95 770
            with self.subTest(capacity_age=age):
                self.fresh()
                self.arm_both()
                self.capacity_refusal = ("disk_write", self.clock() - age) if age is not None else None
                self.refusing, self.p95, self.samples = "settle", 770.0, 76
                self.tick(0)
                self.assertEqual(self.routes_on(), [])
                self.assertEqual(self.state()["reasons"], ["slow_start:p95=770.0s:n=76"])
                self.assertNotIn("classes", self.flips()[-1])

    def test_1530_drained_classes_and_605_second_old_refusal_explain_p95_1031(self):
        self.clock.t = 1793372400.0  # October 30, 15:00 UTC
        self.guard.cfg.classes = ("small", "medium", "large")
        self.tick(0)
        self.run_for(600)
        self.clock.t = 1793373300.0  # 15:15: all three classes wait for room
        self.refusing = "slice_high"
        self.unserved = dict.fromkeys(self.guard.cfg.classes, 120.0)
        self.tick(0)
        self.assertEqual(set(self.guard.full), {"small", "medium", "large"})
        self.refusing, self.unserved = None, {}
        self.capacity_refusal = ("slice_high", 1793373598.73)
        self.clock.t = 1793373720.0  # 15:22: all drained
        self.tick(0)
        self.assertEqual(self.guard.full, {})
        since = self.guard.healthy_since
        self.clock.t = 1793374203.73  # 15:30:03, refusal now 605 seconds old
        self.p95, self.samples = 1031.0, 20
        self.tick(0)
        self.assertEqual(self.guard.desired, "on")
        want = route_guard.wanted("on", self.guard.cfg.classes, ROUTES, LABEL_PREFIX)
        self.assertEqual(self.routes_on(), sorted(n for n, v in want.items() if v))
        self.assertEqual(self.state()["reasons"], [])
        self.assertEqual(self.state()["capacity"], ["slow_start:p95=1031.0s:n=20"])
        self.assertEqual(self.guard.healthy_since, since)
        self.assertEqual(len([f for f in self.flips() if not f.get("classes")]), 1)  # arming only

    def test_resource_refusal_wait_span_includes_boundary_but_not_settle(self):
        for resource, age, capacity in (("slice_high", 1631, True), ("disk_write", 1631.01, False),
                                        ("settle", 1, False)):
            with self.subTest(resource=resource, age=age):
                self.fresh()
                self.arm_both()
                self.capacity_refusal = (resource, self.clock() - age)
                self.p95, self.samples = 1031.0, 20
                self.tick(0)
                self.assertEqual(self.guard.desired, "on" if capacity else "off")

    def test_full_observation_explains_wait_span_after_restart_then_expires(self):
        self.arm_both()
        self.fill("medium", 100.0, "disk_write")
        self.tick()
        self.refusing, self.unserved = None, {}
        self.run_for(120)
        self.assertEqual(self.guard.full, {})
        ended = self.guard.last_full_at
        del self.guard.save_state  # exercise the production atomic writer and startup reader
        self.guard.write_state(self.clock(), [])
        self.capacity_refusal = None  # the full-class observation alone must explain the waits
        self.guard = self.make(classes=("small", "medium"))
        self.assertEqual(self.guard.last_full_at, ended)
        self.p95, self.samples = 1031.0, 20
        self.tick(0)
        self.run_for(600)  # the normal healthy-start observation period still applies
        self.assertEqual(self.guard.desired, "on")
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.tick(ended + 600 + 1031 - self.clock())  # exactly latency_window_s + p95 after full
        self.assertEqual(self.guard.desired, "on")
        self.tick(0.01)
        self.assertEqual(self.routes_on(), [])

    def test_upgrade_keeps_the_previous_guards_capacity_wait_history(self):
        self.arm_both()
        at = self.clock()
        self.guard.directory.mkdir(parents=True, exist_ok=True)
        (self.guard.directory / "state.json").write_text(json.dumps({"last_spill_at": at}))
        self.guard = self.make(classes=("small", "medium"))
        self.assertEqual(self.guard.last_full_at, at)
        self.capacity_refusal = None
        self.p95, self.samples = 1031.0, 20
        self.tick(0)
        self.run_for(600)
        self.assertEqual(self.guard.desired, "on")
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(self.state()["last_full_at"], at)
        self.assertNotIn("last_spill_at", self.state())

    def test_active_full_observation_survives_restart_after_refusal_ages_out(self):
        self.arm_both()
        self.fill("medium", 100.0, "disk_write")
        self.tick()
        self.refusing, self.unserved = None, {"medium": 30.0}
        self.run_for(1800)
        del self.guard.save_state
        self.guard.write_state(self.clock(), [])
        self.guard = self.make()
        self.unserved, self.p95 = {}, 41.0
        self.tick(0)
        self.assertEqual(self.state()["reasons"], [])
        self.assertEqual(self.state()["capacity"], ["slow_start:p95=41.0s:n=10"])

    def test_resource_backlog_stays_full_until_queue_drain_despite_settle(self):
        for reason in ("disk_write", "slice_high", "io_pressure", "available_memory", "memory_pressure", "memory_start_budget"):
            with self.subTest(reason=reason):
                self.fresh()
                self.arm_both()
                self.fill("medium", 100.0, reason)
                self.tick()
                self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
                self.refusing = "settle"
                self.run_for(360)  # the refusal is old; the same queue still waits
                self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
                self.assertEqual(set(self.guard.full), {"medium"})
                self.assertEqual(self.state()["reasons"], [])
                self.unserved = {}
                self.run_for(105)
                self.assertEqual(set(self.guard.full), {"medium"})
                self.tick()
                self.assertEqual(self.guard.full, {})
                self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def test_failure_hold_still_turns_resource_backlog_into_health_failure(self):
        self.arm_both()
        self.fill("medium", 100.0, "disk_write")
        self.tick()
        self.refusing, self.held = "settle", {"medium": 20.0}
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertNotIn("classes", self.flips()[-1])


class LegacyBootGraceTests(CapacityCase):
    def fill_and_hold(self, seconds):
        self.arm_both()
        self.fill("medium", 100.0)
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.run_for(seconds)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))  # still full; its routes stay set

    def test_a_job_whose_vm_is_still_booting_after_admission_stops_refusing_is_not_unhealthy(self):
        self.fill_and_hold(360)
        self.refusing = None  # the last job was granted a VM: admission has nothing left to refuse
        self.unserved = {"medium": 180.0}  # but the status counts it until its runner is online
        self.run_for(105)  # 30 s past the two-tick window, inside capacity_restore_s
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual((self.state()["reasons"], self.state()["full"].keys()), ([], {"medium"}))
        self.assertEqual([f for f in self.flips() if f["direction"] == "off" and not f.get("classes")], [])
        self.unserved = {}  # its runner came online
        self.run_for(105)
        self.assertEqual(list(self.state()["full"]), ["medium"])  # not yet the full drain window
        self.tick()
        self.assertEqual(self.state()["full"], {})
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def test_a_vm_that_never_comes_up_is_unhealthy_once_the_restore_window_has_passed(self):
        self.fill_and_hold(360)
        self.refusing = None
        self.unserved = {"medium": 180.0}  # still unserved long after admission stopped refusing
        self.run_for(105)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.run_for(30)  # 135 s since the last refusal, past capacity_restore_s
        self.assertEqual(self.routes_on(), [])  # every route: this is a boot that does not finish
        flip = self.flips()[-1]
        self.assertEqual(flip["direction"], "off")
        self.assertNotIn("classes", flip)
        self.assertTrue(flip["reasons"][0].startswith("queued_unserved:medium"))


class HealthWinsTests(CapacityCase):
    def test_fcd_down_for_sixty_seconds_unsets_every_route_even_when_a_class_was_full(self):
        self.arm_both()
        self.fill("medium", 100.0)
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.drain()  # capacity is fine from here on
        self.fcd = "fcd_unreachable"
        started = self.clock()
        while self.routes_on() and self.clock() - started < 120:
            self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertGreaterEqual(self.clock() - started, 60)  # not before the 60 s of doubt
        flip = self.flips()[-1]
        self.assertEqual(flip["direction"], "off")
        self.assertIn("fcd_unreachable", flip["reasons"])
        self.assertNotIn("classes", flip)
        self.assertEqual(self.state()["full"], {})
        self.fcd = None
        restarted = self.clock()
        self.tick(0)  # healthy again: the window opens here
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])  # the capacity is free, the health is not yet proven
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertGreaterEqual(self.clock() - restarted, 600)

    def test_a_down_tunnel_or_scheduler_is_health_whatever_the_capacity(self):
        for broken in ("tunnel_down", "scheduler_down"):
            with self.subTest(broken):
                self.fresh()
                self.arm_both()
                setattr(self, broken, True)
                self.run_for(75)
                self.assertEqual(self.routes_on(), [])
                self.assertEqual(self.state()["full"], {})
                setattr(self, broken, False)

    def test_a_route_changed_by_someone_else_while_a_class_is_full_is_the_external_change(self):
        self.arm_both()
        self.fill("medium", 100.0)
        self.tick()
        self.drain()
        del self.gh.vars["RUNNER_LINUX_X64_SMALL"]
        self.tick()
        self.assertEqual(self.routes_on(), [])
        self.assertEqual(self.flips()[-1]["reasons"], ["external_change:RUNNER_LINUX_X64_SMALL"])
        self.assertEqual(self.state()["full"], {})


class SlowStartTests(CapacityCase):
    """Jobs that waited for room on a full server start late; that is capacity, not slow boots."""

    def test_a_slow_start_during_a_capacity_refusal_keeps_every_route(self):
        self.arm_both()
        self.refusing = "slice_growth"
        self.p95 = 41.0
        self.run_for(300)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        state = self.state()
        self.assertEqual((state["healthy"], state["reasons"]), (True, []))
        self.assertEqual(state["capacity"], ["slow_start:p95=41.0s:n=10"])
        self.assertEqual(self.capacity_flips(), [])
        self.assertEqual(len(self.flips()), 1)  # only the arming

    def test_a_slow_start_beside_a_full_class_keeps_every_route(self):
        self.arm_both()
        self.fill("medium", 100.0)
        self.p95 = 41.0
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(list(self.state()["full"]), ["medium"])
        self.assertEqual(self.state()["reasons"], [])

    def test_a_slow_start_does_not_restart_the_healthy_clock(self):
        self.arm_both()
        since = self.state()["healthy_since"]
        self.refusing, self.p95 = "memory_pressure", 90.0
        self.run_for(120)
        self.assertEqual(self.state()["healthy_since"], since)

    def test_a_slow_start_is_capacity_for_as_long_as_a_class_is_full(self):
        self.arm_both()
        self.fill("medium", 100.0)
        self.tick()
        self.refusing, self.unserved = None, {"medium": 30.0}  # the last jobs wait, no longer refused
        self.p95 = 41.0
        self.run_for(1200)  # the refusal is long past the window; the class is still full
        self.assertGreater(self.clock() - self.refusal[1], self.guard.cfg.latency_window_s)
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))
        self.assertEqual(self.state()["reasons"], [])
        self.p95, self.unserved = None, {}  # the slow starts age out of the window and the queue is empty
        self.run_for(120)  # back after the room
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def assert_slow_start_unsets_every_route(self):
        self.arm_both()
        self.p95 = 41.0
        self.tick()
        self.assertEqual(self.routes_on(), [])
        flip = self.flips()[-1]
        self.assertEqual(flip["direction"], "off")
        self.assertTrue(flip["reasons"][0].startswith("slow_start:p95=41.0s"))
        self.assertNotIn("classes", flip)
        self.p95 = None
        self.tick(0)
        self.run_for(585)
        self.assertEqual(self.routes_on(), [])
        self.tick()
        self.assertEqual(self.routes_on(), sorted(SMALL_ROUTES + MEDIUM_ROUTES))

    def test_a_slow_start_with_no_refusal_still_unsets_every_route(self):
        self.refusal = None
        self.assert_slow_start_unsets_every_route()

    def test_a_slow_start_after_the_refusal_left_the_window_still_unsets_every_route(self):
        self.refusal = ("slice_growth", self.clock() - 100000)
        self.assert_slow_start_unsets_every_route()

    def test_a_slow_start_beside_a_refusal_that_is_not_about_room_still_unsets_every_route(self):
        for reason in ("starting_limit", "unknown_metrics"):
            with self.subTest(reason):
                self.fresh()
                self.refusing = reason
                self.assert_slow_start_unsets_every_route()
                self.refusing = None


class StateFileTests(GuardCase):
    def test_old_missing_or_malformed_state_supplies_no_full_history(self):
        path = self.tmp / "guard" / "state.json"
        path.parent.mkdir()
        for value in ({}, [], None, {"last_full_at": "yesterday"}, {"last_full_at": True},
                      {"last_full_at": float("nan")}, {"last_full_at": float("inf")},
                      {"last_full_at": self.clock() + 1}):
            with self.subTest(value=value):
                path.write_text(json.dumps(value))
                self.assertIsNone(self.make().last_full_at)
        path.write_text("incomplete JSON")
        self.assertIsNone(self.make().last_full_at)
        path.unlink()
        self.assertIsNone(self.make().last_full_at)

    def test_the_state_file_is_written_atomically_where_the_status_page_reads_it(self):
        guard = self.make()
        del guard.save_state  # the real writer
        guard.tick()
        path = self.tmp / "guard" / "state.json"
        self.assertEqual(json.loads(path.read_text()), self.states_after(guard))
        self.assertFalse((self.tmp / "guard" / "state.json.tmp").exists())
        self.assertEqual(oct(path.parent.stat().st_mode & 0o777), "0o700")

    def states_after(self, guard):
        captured = []
        guard.save_state = captured.append
        guard.write_state(self.clock(), [])
        return captured[-1]

    def test_the_state_file_says_what_the_status_page_needs(self):
        self.arm()
        state = self.state()
        self.assertEqual((state["desired"], state["healthy"], state["permission"]), ("on", True, "ok"))
        self.assertEqual(state["classes"], ["small"])
        self.assertEqual(sorted(state["routes"]), ALL_ROUTES)
        self.fcd = "fcd_degraded"
        self.tick()
        state = self.state()
        self.assertEqual((state["healthy"], state["reasons"]), (False, ["fcd_degraded"]))


class JudgeTests(unittest.TestCase):
    def cfg(self):
        return route_guard.Config(repo="o/r", app={}, root=Path("/nowhere"), status_url="x")

    def status(self, **over):
        status = {
            "now": 1000.0,
            "uptime_s": 50.0,
            "reconcile": {"last_at": 990.0},
            "queue": {k: {"oldest_unserved_s": None} for k in route_guard.CLASSES},
            "latency_windows": {"600": {"count": 0, "p95": None}},
        }
        status.update(over)
        return status

    def test_a_scheduler_that_has_never_reconciled_is_judged_by_its_uptime(self):
        cfg = self.cfg()
        young = self.status(reconcile={"last_at": None}, uptime_s=100.0)
        self.assertEqual(route_guard.judge(cfg, young), ([], []))
        old = self.status(reconcile={"last_at": None}, uptime_s=901.0)
        self.assertEqual(route_guard.judge(cfg, old), (["scheduler_reconcile_stale"], []))

    def test_a_slow_p95_counts_only_with_enough_samples(self):
        cfg = self.cfg()
        for count, expected in ((9, []), (10, ["slow_start:p95=31.0s:n=10"]), (70, ["slow_start:p95=31.0s:n=70"])):
            status = self.status(latency_windows={"600": {"count": count, "p95": 31.0}})
            self.assertEqual(route_guard.judge(cfg, status), ([], expected), count)
        status = self.status(latency_windows={"600": {"count": 40, "p95": 30.0}})
        self.assertEqual(route_guard.judge(cfg, status), ([], []))  # exactly 30 is fine

    def test_a_slow_p95_needs_three_slow_jobs_among_the_longest_waits(self):
        # Once: 15 starts, one cold start of 87 s and the rest 1-16 s. Below 20 starts a
        # nearest-rank p95 is the slowest job alone, so that one job turned every route off.
        cfg = self.cfg()
        for longest, expected in (
            ([13.0, 14.0, 16.0, 16.0, 87.0], []),
            ([14.0, 16.0, 16.0, 45.0, 87.0], []),
            ([16.0, 16.0, 31.0, 45.0, 87.0], ["slow_start:p95=87.0s:n=15"]),
            ([31.0, 40.0, 45.0, 60.0, 87.0], ["slow_start:p95=87.0s:n=15"]),
        ):
            with self.subTest(longest=longest):
                window = {"count": 15, "p95": 87.0, "max": 87.0, "longest": longest}
                status = self.status(latency_windows={"600": window})
                self.assertEqual(route_guard.judge(cfg, status), ([], expected))
        # A scheduler that predates `longest` keeps the p95-only rule.
        status = self.status(latency_windows={"600": {"count": 15, "p95": 87.0, "max": 87.0}})
        self.assertEqual(route_guard.judge(cfg, status), ([], ["slow_start:p95=87.0s:n=15"]))
        # Fewer starts than latency_min_slow need every one of them slow.
        small = route_guard.Config(repo="o/r", app={}, root=Path("/nowhere"), status_url="x", latency_min_samples=2)
        for longest, expected in (([5.0, 40.0], []), ([35.0, 40.0], ["slow_start:p95=40.0s:n=2"])):
            status = self.status(latency_windows={"600": {"count": 2, "p95": 40.0, "longest": longest}})
            self.assertEqual(route_guard.judge(small, status), ([], expected))
        status = self.status(latency_windows={"600": {"count": 15, "p95": 87.0, "longest": 87.0}})
        self.assertEqual(route_guard.judge(cfg, status), (["scheduler_status_invalid"], []))

    def test_never_online_health_needs_the_threshold_and_no_bound_job_in_the_same_class(self):
        cfg = self.cfg()
        for failed, bound, expected in (
            (1, 0, []),
            (1, 1, []),
            (5, 0, []),
            (6, 0, ["runners_never_online:small:n=6"]),
            (6, 1, []),
            (7, 0, ["runners_never_online:small:n=7"]),
        ):
            with self.subTest(failed=failed, bound=bound):
                status = self.status(runner_health_windows=runner_health_windows(small=(failed, bound)))
                self.assertEqual(route_guard.judge(cfg, status), ([], expected))

    def test_never_online_health_is_isolated_by_class_and_window(self):
        cfg = self.cfg()
        for kind in route_guard.CLASSES:
            with self.subTest(kind=kind):
                counts = {k: (0, 1) for k in route_guard.CLASSES}
                counts[kind] = (6, 0)
                status = self.status(runner_health_windows=runner_health_windows(**counts))
                self.assertEqual(route_guard.judge(cfg, status), ([], [f"runners_never_online:{kind}:n=6"]))
        windows = runner_health_windows(small=(6, 0)) | runner_health_windows(window_s=600, small=(1, 1))
        cfg.never_online_window_s = 600
        self.assertEqual(route_guard.judge(cfg, self.status(runner_health_windows=windows)), ([], []))
        cfg.never_online_min_samples = 1
        windows["600"]["small"]["job_bound"] = 0
        self.assertEqual(
            route_guard.judge(cfg, self.status(runner_health_windows=windows)),
            ([], ["runners_never_online:small:n=1"]),
        )

    def test_an_older_scheduler_without_runner_health_windows_remains_healthy(self):
        self.assertEqual(route_guard.judge(self.cfg(), self.status()), ([], []))

    def test_capacity_cannot_suppress_never_online_health(self):
        cfg = self.cfg()
        waiting = {k: {"oldest_unserved_s": 120.0 if k == "small" else None} for k in route_guard.CLASSES}
        status = self.status(
            queue=waiting,
            latency_windows={"600": {"count": 40, "p95": 55.0}},
            runner_health_windows=runner_health_windows(small=(6, 0)),
            **self.room(),
        )
        explained = {}
        self.assertEqual(
            route_guard.judge(cfg, status, explained, full=("small",)),
            ([], ["runners_never_online:small:n=6"]),
        )
        self.assertEqual(explained["blocked"], {"small": "queued_unserved:small:120s"})
        self.assertEqual(explained["slow"], "slow_start:p95=55.0s:n=40")

    def test_a_window_the_scheduler_does_not_serve_is_an_unreadable_status(self):
        cfg = self.cfg()
        cfg.latency_window_s = 300
        self.assertEqual(route_guard.judge(cfg, self.status()), (["scheduler_status_invalid"], []))

    def room(self, reason="slice_growth", age=1.0, **over):
        admission = {
            "last_refusal": [reason, 1000.0 - age],
            "refusals": {reason: 5},
            "blocked_until": dict.fromkeys(route_guard.CLASSES, 0.0),
            "no_create_until": dict.fromkeys(route_guard.CLASSES, 0.0),
        }
        admission.update(over)
        return {"admission": admission}

    def test_a_waiting_class_is_capacity_only_when_asked_and_only_with_a_refusal_for_room(self):
        cfg = self.cfg()
        waiting = {k: {"oldest_unserved_s": 120.0 if k == "medium" else None} for k in route_guard.CLASSES}
        full = self.status(queue=waiting, **self.room())
        self.assertEqual(route_guard.judge(cfg, full), ([], ["queued_unserved:medium:120s"]))  # not asked
        explained = {}
        self.assertEqual(route_guard.judge(cfg, full, explained), ([], []))
        self.assertEqual(explained, {"blocked": {"medium": "queued_unserved:medium:120s"}, "paced": {}, "slow": None})
        for name, status in {
            "no admission block": self.status(queue=waiting),
            "never refused": self.status(queue=waiting, admission={
                "last_refusal": None, "blocked_until": dict.fromkeys(route_guard.CLASSES, 0.0),
                "no_create_until": dict.fromkeys(route_guard.CLASSES, 0.0)}),
            "an old refusal": self.status(queue=waiting, **self.room(age=31.0)),
            "a refusal for something else": self.status(queue=waiting, **self.room("starting_limit")),
            "medium held off": self.status(queue=waiting, **self.room(blocked_until={**dict.fromkeys(route_guard.CLASSES, 0.0), "medium": 1001.0})),
            "medium cannot create": self.status(queue=waiting, **self.room(no_create_until={**dict.fromkeys(route_guard.CLASSES, 0.0), "medium": 1001.0})),
        }.items():  # fmt: skip
            with self.subTest(name):
                explained = {}
                self.assertEqual(route_guard.judge(cfg, status, explained), ([], ["queued_unserved:medium:120s"]))
                self.assertEqual(explained["blocked"], {})

    def test_a_full_class_keeps_a_booting_jobs_wait_as_capacity_until_the_restore_window_ends(self):
        cfg = self.cfg()
        waiting = {k: {"oldest_unserved_s": 120.0 if k == "medium" else None} for k in route_guard.CLASSES}
        reason = "queued_unserved:medium:120s"
        for age, full, capacity in (
            (31.0, (), False),  # no known backlog: the refusal must be recent
            (31.0, ("small",), False),  # another full class changes nothing for medium
            (31.0, ("medium",), True),
            (120.0, ("medium",), True),  # capacity_restore_s
            (121.0, ("medium",), False),  # the boot outlasted it: health again
        ):
            with self.subTest(age=age, full=full):
                explained = {}
                status = self.status(queue=waiting, **self.room(age=age))
                self.assertEqual(
                    route_guard.judge(cfg, status, explained, full), ([], []) if capacity else ([], [reason])
                )
                self.assertEqual(list(explained["blocked"]), ["medium"] if capacity else [])

    def test_a_hold_on_another_class_does_not_make_this_one_unhealthy(self):
        cfg = self.cfg()
        waiting = {k: {"oldest_unserved_s": 120.0 if k == "medium" else None} for k in route_guard.CLASSES}
        held = {**dict.fromkeys(route_guard.CLASSES, 0.0), "small": 1001.0}
        explained = {}
        status = self.status(queue=waiting, **self.room(blocked_until=held))
        self.assertEqual(route_guard.judge(cfg, status, explained), ([], []))
        self.assertEqual(list(explained["blocked"]), ["medium"])

    def test_a_slow_p95_is_capacity_with_a_recent_refusal_for_room_or_a_full_class(self):
        cfg = self.cfg()
        slow = {"latency_windows": {"600": {"count": 40, "p95": 55.0}}}
        reason = "slow_start:p95=55.0s:n=40"
        for name, status, full, capacity in (
            ("refused within the window", self.status(**slow, **self.room(age=600.0)), (), True),
            ("refused before the window", self.status(**slow, **self.room(age=601.0)), (), False),
            ("not about room", self.status(**slow, **self.room("starting_limit")), (), False),
            ("no admission block", self.status(**slow), (), False),
            ("a class is full", self.status(**slow, **self.room(age=5000.0)), ("medium",), True),
            ("a class is full but the block is gone", self.status(**slow), ("medium",), True),
        ):
            with self.subTest(name):
                explained = {}
                result = route_guard.judge(cfg, status, explained, full)
                self.assertEqual(result, ([], []) if capacity else ([], [reason]))
                self.assertEqual(explained["slow"], reason if capacity else None)
        self.assertEqual(route_guard.judge(cfg, self.status(**slow, **self.room())), ([], [reason]))  # not asked

    def test_status_without_last_capacity_refusal_keeps_existing_decisions(self):
        cfg = self.cfg()
        for reason, age, expected_capacity in (
            ("disk_write", 60, True), ("settle", 1, True),
            ("starting_limit", 1, False), ("disk_write", 601, False),
        ):
            with self.subTest(reason=reason, age=age):
                status = self.status(latency_windows={"600": {"count": 76, "p95": 770.0}},
                                     **self.room(reason, age))
                self.assertNotIn("last_capacity_refusal", status["admission"])
                explained = {}
                slow = "slow_start:p95=770.0s:n=76"
                self.assertEqual(route_guard.judge(cfg, status, explained, last_full_at=status["now"]),
                                 ([], []) if expected_capacity else ([], [slow]))
                capacity = route_guard.read_capacity(status, explained)
                self.assertEqual(capacity.slow, slow if expected_capacity else None)

    def test_malformed_capacity_refusal_does_not_fall_back_to_overall_refusal(self):
        for refusal in ("disk_write", ["disk_write"], ["disk_write", "bad time"]):
            with self.subTest(refusal=refusal):
                status = self.status(**self.room(last_capacity_refusal=refusal))
                self.assertIsNone(route_guard.admission_view(status))

    def test_new_failure_hold_does_not_change_legacy_status_decisions(self):
        status = self.status(**self.room(runner_failure_hold={"medium": True}))
        self.assertNotIn("last_capacity_refusal", status["admission"])
        self.assertEqual(route_guard.admission_view(status), ("slice_growth", 1.0, frozenset()))

    def test_an_unreadable_status_explains_nothing(self):
        explained = {}
        self.assertEqual(route_guard.judge(self.cfg(), {"now": 1.0}, explained), (["scheduler_status_invalid"], []))
        self.assertEqual(explained, {})  # so the guard treats the room as unknown and returns nothing

    def test_the_real_scheduler_status_is_one_the_guard_reads(self):
        async def build():
            clock = Clock()
            sched = scheduler.Scheduler(
                scheduler.Config(
                    repo="o/r", app={}, secret_path="x", root=Path("/nowhere"), warm={}
                ),
                None, None, None, clock=clock,
            )  # fmt: skip
            sched.reconciled_at = clock() - 5
            sched.jobs[1] = scheduler.Job(
                id=1, kind="small", seen_at=clock(), queued_at=clock() - 200, trusted=True
            )
            return sched.status(), clock()

        status, now = asyncio.run(build())
        service, immediate = route_guard.judge(self.cfg(), status)
        self.assertEqual(service, [])
        self.assertEqual(immediate, ["queued_unserved:small:200s"])
        starts = route_guard.read_starts(status, REGULAR)
        self.assertEqual((starts.waits["small"], starts.total, starts.bound_600), (200.0, 0, 0))


class ConfigTests(unittest.TestCase):
    def write(self, tmp, **section):
        path = Path(tmp) / "config.json"
        path.write_text(
            json.dumps(
                {
                    "repositories": ["o/r"],
                    "github_app": {"app_id": 1, "private_key_path": "/k"},
                    "webhook": {"secret_path": "/s", "port": 9999},
                    "route_guard": {"route_variables": ROUTES, **section},
                }
            )
        )
        return path

    def test_defaults_are_disabled_and_the_issues_thresholds(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            cfg = route_guard.load_config(self.write(tmp), env={}, root=tmp)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.classes, ())
        self.assertEqual(
            (cfg.unhealthy_s, cfg.restore_after_s, cfg.latency_window_s),
            (60.0, 600.0, 600),
        )
        self.assertEqual((cfg.latency_p95_max_s, cfg.queued_unserved_s), (30.0, 90.0))
        self.assertEqual(cfg.latency_min_samples, 10)
        self.assertEqual((cfg.never_online_window_s, cfg.never_online_min_samples), (300, 6))
        self.assertEqual(cfg.status_url, "http://127.0.0.1:9999/status.json")
        self.assertIsNone(cfg.public_url)  # no default: the public /health is not probed
        self.assertEqual((cfg.routes, cfg.names), (ROUTES, ci_names.DEFAULT))

    def test_a_window_the_scheduler_does_not_publish_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            for knob, value in (("never_online_window_s", 120), ("latency_window_s", 300)):
                with self.assertRaisesRegex(ValueError, knob):
                    route_guard.load_config(self.write(tmp, **{knob: value}), env={}, root=tmp)
            with self.assertRaisesRegex(ValueError, "never_online_window_s"):
                route_guard.load_config(self.write(tmp), env={"GUARD_NEVER_ONLINE_WINDOW_S": "450"}, root=tmp)
        self.assertEqual(route_guard.PUBLISHED_WINDOWS_S["latency_window_s"], scheduler.LATENCY_WINDOWS_S)
        self.assertEqual(route_guard.PUBLISHED_WINDOWS_S["never_online_window_s"], scheduler.RUNNER_HEALTH_WINDOWS_S)

    def test_the_slow_job_count_is_a_knob_bounded_by_the_waits_the_scheduler_lists(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            self.assertEqual(route_guard.load_config(self.write(tmp), env={}, root=tmp).latency_min_slow, 3)
            cfg = route_guard.load_config(self.write(tmp), env={"GUARD_LATENCY_MIN_SLOW": "1"}, root=tmp)
            self.assertEqual(cfg.latency_min_slow, 1)
            for value in (0, 6):
                with self.assertRaisesRegex(ValueError, "latency_min_slow"):
                    route_guard.load_config(self.write(tmp, latency_min_slow=value), env={}, root=tmp)
        self.assertEqual(route_guard.LONGEST_PUBLISHED, scheduler.LONGEST_WAITS)

    def test_only_a_boolean_true_arms_it(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            for value in ("true", 1, "yes", None):
                cfg = route_guard.load_config(self.write(tmp, enabled=value), env={}, root=tmp)
                self.assertFalse(cfg.enabled, value)
            cfg = route_guard.load_config(self.write(tmp, enabled=True, classes=["small"]), env={}, root=tmp)
            self.assertTrue(cfg.enabled)

    def test_env_overrides_the_file_for_operational_knobs_only(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            path = self.write(tmp, restore_after_s=300, enabled=False)
            cfg = route_guard.load_config(
                path, env={"GUARD_RESTORE_AFTER_S": "120", "GUARD_ENABLED": "true"}, root=tmp
            )
        self.assertEqual(cfg.restore_after_s, 120.0)
        self.assertFalse(cfg.enabled)  # arming is the config file's decision alone

    def test_the_stall_check_is_off_by_default_and_an_unknown_mode_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            cfg = route_guard.load_config(self.write(tmp), env={"GUARD_STALL_MODE": "act"}, root=tmp)
            self.assertEqual(cfg.stall_mode, "off")  # the config file alone decides, so "off" there is always enough
            self.assertEqual((cfg.stall_wait_s, cfg.stall_no_start_s, cfg.stall_restore_wait_s, cfg.stall_restore_cap_s,
                              cfg.stall_repeat_s), (300, 420, 480, 3600, 7200))
            self.assertEqual(cfg.stall_classes, REGULAR)  # of the default ones, those the config knows; never fast
            for section, refused in (
                ({"stall_mode": "on"}, "stall_mode"), ({"stall_mode": None}, "stall_mode"), ({"stall_mode": False}, "stall_mode"),
                ({"stall_classes": ["huge"]}, "stall_classes"), ({"stall_classes": []}, "stall_classes"),
                ({"stall_classes": "small"}, "stall_classes"), ({"stall_no_start_s": 299}, "stall_no_start_s"),
                ({"stall_wait_s": -1}, "stall_wait_s"),
                ({"stall_mode": "act", "known_classes": ["fast"], "route_variables": {"RUNNER_LINUX_X64_FAST": "fast"}},
                 "stall_classes"),
            ):
                with self.subTest(section), self.assertRaisesRegex(ValueError, refused):
                    route_guard.load_config(self.write(tmp, **section), env={}, root=tmp)
            env = {"GUARD_STALL_NO_START_S": "600", "GUARD_STALL_CLASSES": "small, large"}
            cfg = route_guard.load_config(self.write(tmp, stall_mode="report"), env=env, root=tmp)
            self.assertEqual((cfg.stall_mode, cfg.stall_no_start_s, cfg.stall_classes), ("report", 600.0, ("small", "large")))

    def test_recovered_pressure_is_what_the_scheduler_calls_recovered(self):
        self.assertEqual({name: default for name, default in route_guard.PRESSURE_RECOVER.values()},
                         {name: dynamic_admission.DEFAULTS[name] for name, _ in route_guard.PRESSURE_RECOVER.values()})
        self.assertEqual(route_guard.STALL_WINDOW_S, min(scheduler.RUNNER_HEALTH_WINDOWS_S))
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            path = self.write(tmp)
            path.write_text(json.dumps({**json.loads(path.read_text()), "scheduler": {"dynamic_admission": {"io_full_recover": 3}}}))
            cfg = route_guard.load_config(path, env={"GUARD_PRESSURE_PATH": tmp}, root=tmp)
            self.assertEqual(cfg.pressure_recover["io_full"], 3.0)
            for resource in ("memory", "cpu", "io"):
                self.assertIsNone(route_guard.probe_pressure(cfg))  # until all three are there
                (Path(tmp) / resource).write_text("some avg10=2.50 avg60=0 avg300=0 total=1\nfull avg10=3.00 avg60=0 avg300=0 total=1\n")
            found = route_guard.probe_pressure(cfg)
            self.assertEqual(found, {"memory_some": 2.5, "cpu_some": 2.5, "io_full": 3.0})
            self.assertFalse(route_guard.calm(found, cfg.pressure_recover))  # at the level is not under it
            self.assertTrue(route_guard.calm({**found, "io_full": 2.9}, cfg.pressure_recover))

    def test_unknown_classes_and_repositories_are_refused(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            with self.assertRaises(ValueError):
                route_guard.load_config(self.write(tmp, classes=["huge"]), env={}, root=tmp)
            with self.assertRaises(ValueError):  # a variable name that is not one of the routes
                route_guard.load_config(self.write(tmp, classes=["RUNNER_LINUX_X64_HUGE"]), env={}, root=tmp)
            cfg = route_guard.load_config(self.write(tmp, classes=["small", "RUNNER_LINUX_ARM_MEDIUM"]), env={}, root=tmp)
            self.assertEqual(cfg.classes, ("small", "RUNNER_LINUX_ARM_MEDIUM"))
            for classes in (["small", "fast"], ["RUNNER_LINUX_X64_FAST"]):
                self.assertEqual(
                    route_guard.load_config(self.write(tmp, classes=classes), env={}, root=tmp).classes, tuple(classes)
                )
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"repo": "no-slash"}))
            with self.assertRaises(ValueError):
                route_guard.load_config(bad, env={}, root=tmp)

    def test_a_config_without_route_variables_is_refused_by_name(self):
        # Negative: the guard owns no route it was not given, so it refuses to start without them.
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"repositories": ["o/r"], "github_app": {}, "route_guard": {"enabled": True}}))
            with self.assertRaises(route_guard.ci_runtime_config.RuntimeConfigError) as refused:
                route_guard.load_config(path, env={}, root=tmp)
        self.assertEqual(refused.exception.code, "missing_route_variables")

    def test_the_route_values_use_the_configured_label_prefix(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            default = route_guard.load_config(self.write(tmp, classes=["small"]), env={}, root=tmp)
            path = Path(tmp) / "codepress.json"
            path.write_text(json.dumps({**json.loads(self.write(tmp, classes=["small"]).read_text()),
                                        "name_prefix": "codepress"}))
            codepress = route_guard.load_config(path, env={}, root=tmp)
        for cfg, label, agent in ((default, "ci-runners-small", "ci-runners-route-guard"),
                                  (codepress, "codepress-ci-small", "codepress-ci-route-guard")):
            with self.subTest(label=label):
                want = route_guard.wanted("on", cfg.classes, cfg.routes, cfg.names.label_prefix)
                value = json.dumps(["self-hosted", "Linux", "X64", label], separators=(",", ":"))
                self.assertEqual(want, {name: value if kind == "small" else None for name, kind in ROUTES.items()})
                self.assertEqual(cfg.names.user_agent, agent)


class ValueTests(unittest.TestCase):
    def test_server_values_are_the_compact_class_arrays(self):
        self.assertEqual(route_guard.route_value("small", LABEL_PREFIX), SMALL)
        self.assertEqual(route_guard.route_value("medium", LABEL_PREFIX), MEDIUM)
        self.assertEqual(route_guard.route_value("large", LABEL_PREFIX),
                         '["self-hosted","Linux","X64","ci-runners-large"]')
        self.assertEqual(route_guard.route_value("fast", LABEL_PREFIX), FAST)
        codepress = ci_names.derive("codepress").label_prefix
        self.assertEqual(route_guard.route_value("small", codepress),
                         '["self-hosted","Linux","X64","codepress-ci-small"]')

    def test_the_module_has_no_built_in_routes_or_public_url(self):
        for name in ("ROUTES", "PUBLIC_URL", "OFFHOST_EXTRA_ROUTES"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(route_guard, name))
        cfg = route_guard.Config(repo="o/r", app={}, root=Path("/nowhere"), status_url="x")
        self.assertEqual((cfg.routes, cfg.public_url), ({}, None))
        self.assertEqual(route_guard.Variables("o/r", Token()).routes, {})


    def test_release_cli_route_is_guarded_and_restored_to_its_current_value(self):
        name = "RUNNER_RELEASE_CLI_LINUX_ARM64"
        # The medium label set, as every other medium route.
        for classes in (("medium",), (name,), ("small", name)):
            with self.subTest(classes=classes):
                self.assertIsNone(route_guard.wanted("off", classes, ROUTES, LABEL_PREFIX)[name])
                self.assertEqual(route_guard.wanted("on", classes, ROUTES, LABEL_PREFIX)[name], MEDIUM)
        # Listing the other medium routes one by one does not bring this one along.
        self.assertIsNone(route_guard.wanted("on", ("RUNNER_LINUX_X64_MEDIUM", "RUNNER_LINUX_ARM_MEDIUM"),
                                             ROUTES, LABEL_PREFIX)[name])


class ProbeTests(unittest.TestCase):
    def serve_unix(self, handler):
        directory = tempfile.mkdtemp(prefix="guard-")
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = os.path.join(directory, "fcd.sock")

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.rfile.readline()
                self.wfile.write(handler())

        server = socketserver.ThreadingUnixStreamServer(path, Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return route_guard.Config(
            repo="o/r", app={}, root=Path(directory), status_url="x", socket=path, probe_timeout_s=2.0
        )

    def test_fcd_health_over_its_real_socket_protocol(self):
        cases = [
            (b'{"ok":true,"status":"ok"}\n', None),
            (b'{"ok":true,"status":"degraded"}\n', "fcd_degraded"),
            (b'{"ok":false,"error":"forbidden"}\n', "fcd_error"),
            (b"not json\n", "fcd_unreachable"),
            (b"", "fcd_unreachable"),
        ]
        for reply, expected in cases:
            cfg = self.serve_unix(lambda reply=reply: reply)
            self.assertEqual(route_guard.probe_fcd(cfg), expected, reply)

    def test_a_missing_socket_is_unreachable(self):
        cfg = route_guard.Config(
            repo="o/r", app={}, root=Path("/nowhere"), status_url="x", socket="/nonexistent/fcd.sock"
        )
        self.assertEqual(route_guard.probe_fcd(cfg), "fcd_unreachable")

    def test_status_json_over_the_real_listener(self):
        server = github_app.serve(
            github_app.WebhookJobs("o/r"), b"s", port=0, status=lambda: {"v": 1, "now": 1.0}
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        cfg = route_guard.Config(
            repo="o/r", app={}, root=Path("/nowhere"),
            status_url=f"http://127.0.0.1:{server.server_address[1]}/status.json",
        )  # fmt: skip
        self.assertEqual(route_guard.probe_scheduler(cfg), ({"v": 1, "now": 1.0}, None))
        cfg.status_url = f"http://127.0.0.1:{server.server_address[1]}/nothing"
        self.assertEqual(route_guard.probe_scheduler(cfg), (None, "scheduler_unreachable"))


class OffHostTests(unittest.TestCase):
    """The hosted-runner half: it can only unset."""

    BASE = "https://ci-hooks.example"

    def opener(self, routes):
        """`routes` maps a path to (status, body); anything else is unreachable."""
        calls = []

        def open_(request, timeout=0):
            url = request.full_url
            calls.append(url)
            path = url[len(self.BASE) :]
            if path not in routes:
                raise urllib.error.URLError("unreachable")
            status, body = routes[path]
            if status != 200:
                raise urllib.error.HTTPError(url, status, "x", {}, io.BytesIO(b""))
            return Response(body)

        open_.calls = calls
        return open_

    def probe(self, routes, max_age=120.0):
        opener = self.opener(routes)
        sleeps = []
        result = route_guard.offhost_probe(
            self.BASE, max_age, opener=opener, sleep=sleeps.append
        )
        return result, opener.calls, sleeps

    @staticmethod
    def health(age):
        return (200, json.dumps({"v": 1, "heartbeat_age_s": age}).encode())

    def test_a_fresh_heartbeat_is_healthy_and_a_stale_one_is_not(self):
        (stale, reason), _, _ = self.probe({"/health": self.health(3.2)})
        self.assertEqual((stale, reason), (False, "heartbeat_age=3s"))
        (stale, _), _, _ = self.probe({"/health": self.health(120)})
        self.assertFalse(stale)  # exactly the limit is still fresh
        (stale, reason), _, _ = self.probe({"/health": self.health(121)})
        self.assertEqual((stale, reason), (True, "heartbeat_age=121s"))

    def test_whether_jobs_start_changes_no_verdict(self):
        unknown = {"oldest_wait_s": None, "since_last_start_s": None, "stalled": None, "hold": None,
                   "guard": {"age_s": None, "stall_mode": None, "stall_since": None}}
        stuck = {"oldest_wait_s": 9000.0, "since_last_start_s": 8000.0, "stalled": True, "hold": False,
                 "guard": {"age_s": 5000.0, "stall_mode": "act", "stall_since": 1_800_000_000.0}}
        for age in (3.2, 120, 121):
            before, _, _ = self.probe({"/health": self.health(age)})
            for starts in (unknown, stuck, None, "garbled"):
                body = json.dumps({"v": 1, "heartbeat_age_s": age, "starts": starts}).encode()
                self.assertEqual(self.probe({"/health": (200, body)})[0], before, (age, starts))

    def test_an_unreachable_server_is_tried_twice_and_then_stale(self):
        (stale, reason), calls, sleeps = self.probe({})
        self.assertEqual((stale, reason), (True, "unreachable:None"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [10])

    def test_a_tunnel_error_page_is_stale(self):
        (stale, reason), _, _ = self.probe({"/health": (530, b"")})
        self.assertEqual((stale, reason), (True, "unreachable:530"))

    def test_a_blip_that_clears_on_the_retry_is_healthy(self):
        answers = iter([None, self.health(1)])

        def open_(request, timeout=0):
            answer = next(answers)
            if answer is None:
                raise urllib.error.URLError("blip")
            return Response(answer[1])

        stale, _ = route_guard.offhost_probe(self.BASE, 120, opener=open_, sleep=lambda _s: None)
        self.assertFalse(stale)

    def test_without_the_health_route_the_tunnel_liveness_must_answer(self):
        (stale, reason), calls, _ = self.probe({"/health": (404, b""), "/healthz": (200, b"")})
        self.assertEqual((stale, reason), (False, "healthz_only"))
        (stale, _), _, _ = self.probe({"/health": (404, b""), "/healthz": (404, b"")})
        self.assertTrue(stale)

    def test_a_health_body_that_is_not_a_heartbeat_is_stale(self):
        for body in (b"not json", b"{}", b'{"heartbeat_age_s": null}', b'{"heartbeat_age_s": true}',
                     b'{"heartbeat_age_s": "3"}', b'{"heartbeat_age_s": NaN}'):  # fmt: skip
            (stale, reason), _, _ = self.probe({"/health": (200, body)})
            self.assertEqual((stale, reason), (True, "health_invalid"), body)

    def runs(self, *conclusions):
        return Response(
            json.dumps(
                {"workflow_runs": [{"id": 100 + i, "conclusion": c} for i, c in enumerate(conclusions)]}
            ).encode()
        )

    def test_the_previous_runs_verdict_is_the_first_strike(self):
        env = {"GH_TOKEN": "t", "GITHUB_RUN_ID": "999"}
        with mock.patch.dict(os.environ, env):
            for conclusions, expected in (
                (("failure", "success"), True),
                (("success", "failure"), False),
                (("cancelled", "skipped", "failure"), True),  # those say nothing
                (("cancelled",), None),
                ((), None),
            ):
                result = route_guard.previous_run_failed(
                    "o/r", "ci-route-guard.yml", opener=lambda r, timeout=0, c=conclusions: self.runs(*c)
                )
                self.assertEqual(result, expected, conclusions)
            self.assertIsNone(
                route_guard.previous_run_failed(
                    "o/r", "w.yml", opener=lambda r, timeout=0: (_ for _ in ()).throw(OSError("x"))
                )
            )

    def test_the_current_run_is_not_its_own_previous_run(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t", "GITHUB_RUN_ID": "100"}):
            result = route_guard.previous_run_failed(
                "o/r", "w.yml", opener=lambda r, timeout=0: self.runs("failure", "success")
            )
        self.assertFalse(result)  # run 100 is skipped; run 101 succeeded

    def command(self, stale, previous, tmp):
        output = Path(tmp) / "out"
        env = {"GITHUB_OUTPUT": str(output), "GH_TOKEN": "t"}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(route_guard, "offhost_probe", return_value=(stale, "why")),
            mock.patch.object(route_guard, "previous_run_failed", return_value=previous),
            mock.patch.object(route_guard, "log"),
        ):
            code = route_guard.main(["offhost-probe", "--config", str(FIXTURE_CONFIG)])
        return code, output.read_text().split()

    @staticmethod
    def config(tmp, **changes):
        """A copy of the fixture config with `changes` (a None value removes the key; route_guard replaces it)."""
        raw = {**json.loads(FIXTURE_CONFIG.read_text()), **changes}
        path = Path(tmp) / "config.json"
        path.write_text(json.dumps({key: value for key, value in raw.items() if value is not None}))
        return str(path)

    def run_main(self, argv, opener, tmp, env=None, jwt=None):
        """route_guard.main(argv) with GITHUB_OUTPUT in `tmp`: (exit status, the JSON lines on stderr, the outputs
        written, or None when the file was never written)."""
        output = Path(tmp) / "out"
        err = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(output), "GH_TOKEN": "t", **self.ENV, **(env or {})}),
            contextlib.redirect_stderr(err),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = route_guard.main(argv, opener=opener, jwt=jwt or (lambda app_id, path: "jwt-of-the-app"))
        events = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
        return code, events, output.read_text().split() if output.exists() else None

    @staticmethod
    def never(request, timeout=0):
        raise AssertionError(f"no request expected, got {getattr(request, 'full_url', request)}")

    def test_without_a_config_neither_command_reports_stale_nor_unsets_anything(self):
        # Negative: no --config is a named refusal with exit 2, never a probe of some built-in URL or an unset of
        # some built-in routes.
        for command in ("offhost-probe", "offhost-unset"):
            with self.subTest(command=command), tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
                gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
                opener = mock.Mock(side_effect=gh)
                code, events, outputs = self.run_main([command], opener, tmp)
                self.assertEqual(code, route_guard.OFFHOST_REFUSED)
                self.assertEqual(code, 2)
                self.assertEqual([(e["event"], e["code"]) for e in events],
                                 [(f"{command.replace('-', '_')}_refused", "missing_config")])
                self.assertIsNone(outputs)  # no stale=, no confirmed=
                opener.assert_not_called()
                self.assertEqual(gh.vars, {name: SMALL for name in ALL_ROUTES})

    def test_a_config_file_that_is_not_there_is_missing_config(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            absent = str(Path(tmp) / "absent.json")
            for command in ("offhost-probe", "offhost-unset"):
                with self.subTest(command=command):
                    code, events, outputs = self.run_main([command, "--config", absent], self.never, tmp)
                    self.assertEqual((code, events[-1]["code"], outputs), (2, "missing_config", None))

    def test_a_config_without_what_a_command_needs_is_refused_by_name(self):
        # Negative: each command names the key it lacks, writes no output and makes no request.
        cases = (
            ("offhost-probe", {"public_url": None}, "missing_public_url"),
            ("offhost-probe", {"repositories": None}, "missing_repositories"),
            ("offhost-unset", {"route_guard": {}}, "missing_route_variables"),
            ("offhost-unset", {"route_guard": None}, "missing_route_variables"),
            ("offhost-unset", {"repositories": None}, "missing_repositories"),
        )
        for command, changes, code_name in cases:
            with (self.subTest(command=command, changes=changes),
                  tempfile.TemporaryDirectory(prefix="guard-test-") as tmp):
                gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
                opener = mock.Mock(side_effect=gh)
                code, events, outputs = self.run_main([command, "--config", self.config(tmp, **changes)], opener, tmp)
                self.assertEqual((code, events[-1]["code"], outputs), (2, code_name, None))
                opener.assert_not_called()
                self.assertEqual(gh.events, [])

    def test_with_a_config_the_probe_reads_the_configs_public_url(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            opener = self.opener({"/health": self.health(2)})
            agents = []
            spy = lambda request, timeout=0: (agents.append(request.get_header("User-agent")), opener(request))[1]
            code, events, outputs = self.run_main(["offhost-probe", "--config", str(FIXTURE_CONFIG)], spy, tmp)
        self.assertEqual((code, outputs), (0, ["stale=false", "confirmed=false"]))
        self.assertEqual(opener.calls, [FIXTURE["public_url"] + "/health"])
        self.assertEqual(agents, [ci_names.DEFAULT.user_agent])
        self.assertEqual(events[-1]["event"], "offhost_probe")

    def test_the_url_and_repository_flags_override_the_config(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            seen = []
            with mock.patch.object(route_guard, "offhost_probe", return_value=(True, "why")), \
                    mock.patch.object(route_guard, "previous_run_failed",
                                      side_effect=lambda repo, *_a: seen.append(repo) or True):
                code, _, outputs = self.run_main(
                    ["offhost-probe", "--config", self.config(tmp, public_url=None, repositories=None),
                     "--url", "https://other.example", "--repo", "acme/widgets"], self.never, tmp)
                self.assertEqual(route_guard.offhost_probe.call_args.args[0], "https://other.example")
        self.assertEqual((code, outputs, seen), (1, ["stale=true", "confirmed=true"], ["acme/widgets"]))

    def test_two_stale_runs_in_a_row_confirm_and_one_does_not(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            self.assertEqual(self.command(False, None, tmp), (0, ["stale=false", "confirmed=false"]))
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            self.assertEqual(self.command(True, None, tmp), (1, ["stale=true", "confirmed=false"]))
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            self.assertEqual(self.command(True, False, tmp), (1, ["stale=true", "confirmed=false"]))
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            self.assertEqual(self.command(True, True, tmp), (1, ["stale=true", "confirmed=true"]))
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            self.assertEqual(self.command(False, True, tmp), (0, ["stale=false", "confirmed=false"]))

    ENV = {"CI_APP_ID": "12345", "CI_APP_PRIVATE_KEY": "-----BEGIN RSA PRIVATE KEY-----\nkey\n-----END RSA PRIVATE KEY-----\n"}

    def unset(self, gh, env=None, jwt=None, config=FIXTURE_CONFIG):
        class Tap(io.StringIO):
            def write(inner, text):  # noqa: N805 - a print lands in the same order as the calls
                gh.events.append(("stdout", text))
                return super().write(text)

        out = Tap()
        with (
            mock.patch.dict(os.environ, {**self.ENV, **(env or {})}, clear=False),
            mock.patch.object(route_guard, "log"),
            contextlib.redirect_stdout(out),
        ):
            self.stdout = out
            return route_guard.main(["offhost-unset", "--config", str(config)], opener=gh,
                                    jwt=jwt or (lambda app_id, path: "jwt-of-the-app"))

    def test_the_off_host_guard_unsets_every_route_and_never_sets_one(self):
        gh = FakeGithub({name: SMALL for name in ALL_ROUTES}, filler=40)
        self.assertEqual(self.unset(gh), 0)
        self.assertEqual([n for n in gh.vars if n in ROUTES], [])
        self.assertEqual(gh.sets(), [])
        self.assertEqual(len([w for w in gh.writes() if w[0] == "DELETE"]), len(ALL_ROUTES))
        self.assertEqual(self.unset(gh), 0)  # idempotent: the second run has nothing to do
        self.assertEqual(len(gh.writes()), len(ALL_ROUTES))

    def test_the_off_host_guard_unsets_exactly_the_configs_routes_and_extra_routes(self):
        unrelated = {"RUNNER_UNRELATED": SMALL, "OTHER": "x"}
        gh = FakeGithub({**{name: SMALL for name in [*ALL_ROUTES, *EXTRA_ROUTES]}, **unrelated})
        self.assertEqual(self.unset(gh), 0)
        self.assertEqual(gh.vars, unrelated)
        self.assertEqual(sorted(w[1].lstrip("/") for w in gh.writes()), sorted([*ROUTES, *EXTRA_ROUTES]))
        self.assertEqual(gh.sets(), [])
        # Another config's routes are the only ones another run unsets.
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            config = self.config(tmp, route_guard={"route_variables": {"RUNNER_X": "small"}})
            gh = FakeGithub({"RUNNER_X": SMALL, **{name: SMALL for name in ALL_ROUTES}})
            self.assertEqual(self.unset(gh, config=config), 0)
        self.assertEqual(gh.vars, {name: SMALL for name in ALL_ROUTES})
        self.assertEqual(gh.writes(), [("DELETE", "/RUNNER_X", None)])

    def test_the_off_host_guard_also_unsets_the_medium_lite_route_an_operator_configured(self):
        # medium-lite is configured on the server, outside the route variables: the off-host copy of the config names
        # it in offhost_extra_routes, so a dead server still loses it and its jobs do not sit queued on a label nobody
        # serves. Unset, nothing is written for it.
        lite = "RUNNER_LINUX_X64_MEDIUM_LITE"
        gh = FakeGithub({**{name: SMALL for name in ALL_ROUTES},
                         lite: '["self-hosted","Linux","X64","ci-runners-medium-lite"]'})
        self.assertEqual(self.unset(gh), 0)
        self.assertNotIn(lite, gh.vars)
        self.assertEqual(gh.sets(), [])
        gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
        self.assertEqual(self.unset(gh), 0)
        self.assertFalse(any(lite in str(write) for write in gh.writes()))

    def test_the_token_is_masked_before_anything_uses_it_and_only_it_touches_the_variables(self):
        gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
        self.assertEqual(self.unset(gh), 0)
        events = gh.events
        mask = events.index(("stdout", "::add-mask::ghs_scoped"))
        first_variable_call = next(i for i, e in enumerate(events) if e[0] == "github" and "/actions/variables" in e[2])
        self.assertLess(mask, first_variable_call)
        self.assertEqual(set(gh.variable_auth), {"Bearer ghs_scoped"})  # never the App's own JWT
        self.assertNotIn("jwt-of-the-app", "".join(str(e) for e in events if e[0] == "stdout"))

    def test_without_the_apps_id_or_key_nothing_is_called(self):
        for missing in ("CI_APP_ID", "CI_APP_PRIVATE_KEY"):
            gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
            self.assertEqual(self.unset(gh, env={missing: ""}), 1, missing)
            self.assertEqual((gh.events, gh.requests), ([], []))

    def test_no_token_means_no_variable_is_touched(self):
        gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
        gh.accept_keys = set()  # the App was not granted Variables: write
        self.assertEqual(self.unset(gh), 1)
        self.assertEqual(gh.requests, [])
        self.assertEqual(len([n for n in gh.vars if n in ROUTES]), len(ALL_ROUTES))  # untouched
        self.assertNotIn("::add-mask::", self.stdout.getvalue())

    def test_a_signing_failure_is_reported_by_type_and_never_leaks_the_key(self):
        def jwt(app_id, path):
            raise RuntimeError(Path(path).read_text())  # an error carrying the key text

        gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
        logged = []
        with mock.patch.dict(os.environ, self.ENV), mock.patch.object(route_guard, "log", lambda *a, **k: logged.append((a, k))):
            code = route_guard.main(["offhost-unset", "--config", str(FIXTURE_CONFIG)], opener=gh, jwt=jwt)
        self.assertEqual(code, 1)
        self.assertNotIn("BEGIN RSA", json.dumps(logged))
        self.assertIn("RuntimeError", json.dumps(logged))
        self.assertEqual(gh.requests, [])

    def test_the_off_host_guard_reports_a_permission_it_does_not_have(self):
        gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
        gh.forbidden = True
        self.assertEqual(self.unset(gh), 1)
        self.assertEqual(gh.writes(), [])

    def test_a_delete_that_does_not_take_fails_the_job(self):
        gh = FakeGithub({name: SMALL for name in ALL_ROUTES})
        gh.lost_writes = {"RUNNER_LINUX_X64_SMALL"}
        self.assertEqual(self.unset(gh), 1)
        self.assertEqual(gh.sets(), [])


class FakeIssues:
    """GitHub's issues of one repository, and the workflow's earlier runs, as an opener. `page` is the /health body."""

    def __init__(self):
        self.page, self.issues, self.calls = None, [], []
        self.now = T0
        self.fail = lambda method, path: False
        self.runs, self.searches = [], 0  # the workflow's runs, oldest first (`run`), and the requests for them

    def run(self, at, routes, probe="success", unset="skipped", ended=None, conclusion="success"):
        """A run created at `at` that found the routes "set" or "unset"."""
        self.runs.append({"created_at": self.iso(at), "conclusion": conclusion, "display_title": f"guard, routes {routes}",
                          "jobs": [{"name": name, "conclusion": did, "completed_at": self.iso(ended or at)}
                                   for name, did in (("probe", probe), ("unset", unset))]})

    def add(self, body, login="github-actions[bot]", state="open", **fields):
        issue = {"number": len(self.issues) + 1, "user": {"login": login}, "state": state, "title": "t", "body": body,
                 "closed_at": None, **fields}
        self.issues.append(issue)
        return issue

    def open(self):
        return [issue for issue in self.issues if issue["state"] == "open"]

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def iso(self, at=None):
        return datetime.datetime.fromtimestamp(self.now if at is None else at, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def __call__(self, request, timeout=30):
        url, method = request.full_url, request.get_method()
        if url.endswith("/health"):
            if self.page is None:
                raise urllib.error.URLError("unreachable")
            return Response(self.page if isinstance(self.page, bytes) else json.dumps(self.page).encode())
        if "/actions/workflows/" in url:
            self.searches += 1
            size = int(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["per_page"][0])
            runs = [{"id": number, **run} for number, run in enumerate(self.runs)][::-1]
            return Response(json.dumps({"workflow_runs": runs[:size]}).encode())
        if "/actions/runs/" in url:
            self.searches += 1
            return Response(json.dumps(self.runs[int(url.split("/runs/")[1].split("/")[0])]).encode())
        path = url.split("api.github.com")[1]
        body = json.loads(request.data) if request.data else None
        self.calls.append((method, path, body))
        if self.fail(method, path):
            raise FakeGithub.error(502)
        if method == "GET" and path.startswith("/repos/o/r/issues?"):
            query = {key: value[0] for key, value in urllib.parse.parse_qs(path.split("?")[1]).items()}
            assert query["creator"] == "github-actions[bot]", query  # the value the real API takes, encoded
            found = [issue for issue in self.issues if issue["state"] == query["state"]]  # everyone's: the reader checks
            first = (int(query["page"]) - 1) * int(query["per_page"])
            return Response(json.dumps(found[first:first + int(query["per_page"])]).encode())
        if method == "POST" and path == "/repos/o/r/issues":
            return Response(json.dumps(self.add(body["body"], title=body["title"])).encode())
        if method == "PATCH":
            issue = self.issues[int(path.rsplit("/", 1)[1]) - 1]
            issue.update(body)
            if body.get("state") == "closed":
                issue["closed_at"] = self.iso()
            return Response(json.dumps(issue).encode())
        raise AssertionError((method, path))


class OffHostCase(unittest.TestCase):
    """The off-host side of a server that is alive but starts no jobs: offhost-probe, then offhost-alert with what it
    said, as the workflow runs them."""

    ON = "\n".join([SMALL, "", MEDIUM])
    OFF = " \n \n"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="guard-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.gh = FakeIssues()
        self.mode, self.rule, self.routes = "act", {}, self.ON
        self.gh.run(T0 - 300, "set")

    @staticmethod
    def health(wait=600.0, idle=720.0, stalled=True, hold=False, age=121.0, mode="act", since=None, beat=3.0, **able):
        return {"v": 1, "heartbeat_age_s": beat, "starts": {
            "oldest_wait_s": wait, "since_last_start_s": idle, "no_start_s": idle, **able, "stalled": stalled, "hold": hold,
            "guard": {"age_s": age, "stall_mode": mode, "stall_since": since}}}

    def config(self):
        raw = json.loads(FIXTURE_CONFIG.read_text())
        raw["route_guard"].update({"offhost_stall_mode": self.mode, **self.rule})
        path = self.tmp / "config.json"
        path.write_text(json.dumps(raw))
        return str(path)

    def command(self, *argv, **env):
        """(exit status, log events, stdout, step outputs, job summary) of one command, on a UTC machine."""
        output, summary = self.tmp / "out", self.tmp / "summary"
        for path in (output, summary):
            path.unlink(missing_ok=True)
        err, out = io.StringIO(), io.StringIO()
        env = {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary), "GH_TOKEN": "t", "TZ": "UTC", **env}
        with (mock.patch.dict(os.environ, env), mock.patch.object(route_guard.time, "time", lambda: self.gh.now),
              contextlib.redirect_stderr(err), contextlib.redirect_stdout(out)):
            code = route_guard.main([*argv, "--config", self.config()], opener=self.gh)
        events = [json.loads(line) for line in err.getvalue().splitlines()]
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
        return code, events, out.getvalue(), outputs, summary.read_text() if summary.exists() else ""

    def probe(self, page):
        self.gh.page = page
        quick = functools.partial(route_guard.offhost_probe, sleep=lambda _s: None)
        with mock.patch.object(route_guard, "offhost_probe", quick):
            return self.command("offhost-probe", ROUTES=self.routes)

    def tick(self, page, at=None):
        """One run of the workflow. What its issue step did (None: skipped)."""
        self.gh.now = self.gh.now if at is None else at
        code, _, _, outputs, summary = self.probe(page)
        confirmed = outputs["confirmed"] == "true"
        self.gh.run(self.gh.now, "set" if self.routes.strip() else "unset", "failure" if code else "success",
                    "success" if confirmed else "skipped")
        if outputs["confirmed"] == "true":
            self.routes = self.OFF  # the unset job
        self.summary = summary
        if code != 0 or outputs["confirmed"] == "true":
            return None
        code, events, stdout, _, summary = self.command("offhost-alert", "--guide", "https://guide.example/x",
                                                        STARTS=outputs.get("starts", ""))
        self.assertEqual(code, 0)
        self.summary, self.stdout, self.events = self.summary + summary, stdout, events
        return events[-1].get("did", events[-1]["event"])

    def assert_verdict(self, page, confirmed, code=0):
        got, events, _, outputs, summary = self.probe(page)
        self.assertEqual((got, outputs["confirmed"], outputs["stale"]),
                         (code, str(confirmed).lower(), str(bool(code)).lower()), page)
        return events, summary


class OffHostStallTests(OffHostCase):
    """A server whose guard is down too, and the issue about routes that a stall switch took off."""

    def test_alive_stuck_and_no_guard_unsets_the_routes_without_failing_the_run(self):
        events, summary = self.assert_verdict(self.health(), True)
        self.assertEqual([e["verdict"] for e in events if e["event"] == "offhost_stall"], ["stuck"])
        self.assertIn("New runs are being sent to Blacksmith", summary)
        self.routes = self.OFF  # the next run has nothing left to unset, so its issue step can run
        self.assert_verdict(self.health(), False)
        self.routes = self.ON
        env = {name: value for name, value in os.environ.items() if name != "ROUTES"}
        self.gh.page = self.health()
        with mock.patch.dict(os.environ, env, clear=True):  # not told: unset
            self.assertEqual(self.command("offhost-probe")[3]["confirmed"], "true")

    def test_report_changes_nothing_and_says_what_act_would_do(self):
        self.mode = "report"
        _, summary = self.assert_verdict(self.health(), False)
        self.assertIn("it would have sent new runs to Blacksmith", summary)
        self.assertIn("::notice::", self.probe(self.health())[2])
        self.assertEqual(self.gh.calls, [])

    def test_each_condition_alone_keeps_the_routes(self):
        for change in (dict(age=120.0), dict(age=8.0), dict(age=None), dict(mode="report"), dict(mode="off"),
                       dict(mode=None), dict(stalled=False), dict(stalled=None), dict(hold=True), dict(hold=None),
                       dict(wait=599.9), dict(idle=719.9), dict(wait=None), dict(idle=None),
                       dict(idle=9000.0, no_start_s=719.9), dict(no_start_s=None), dict(idle=None, no_start_s=9000.0)):
            with self.subTest(change):
                _, summary = self.assert_verdict(self.health(**change), False)
                self.assertEqual(summary, "")

    def test_the_limits_are_the_rules_settings(self):
        self.rule = {"stall_wait_s": 400, "stall_no_start_s": 500}
        self.assert_verdict(self.health(wait=700, idle=799), False)
        self.assert_verdict(self.health(wait=699, idle=800), False)
        self.assert_verdict(self.health(wait=700, idle=800), True)

    def test_a_short_stall_that_ends_never_unsets(self):
        for idle in range(0, 700, 20):  # stalled from 420 s; 700 s is under 5 minutes of it
            self.assert_verdict(self.health(wait=idle, idle=idle, stalled=idle >= 420), False)
        self.assert_verdict(self.health(wait=700.0, idle=2.0, stalled=False), False)

    def test_after_a_hold_the_proof_counts_from_its_end_and_the_words_from_the_last_start(self):
        for minutes, confirmed in ((7, False), (11, False), (12, True)):
            page = self.health(wait=4000.0, idle=4000.0, age=4000.0, no_start_s=60.0 * minutes)
            _, summary = self.assert_verdict(page, confirmed)
        self.assertIn("no regular job has started for 1 hour 6 minutes", summary)

    def test_a_page_without_no_start_s_never_unsets_and_the_other_rules_still_work(self):
        def old(page):  # from a scheduler older than the field
            del page["starts"]["no_start_s"]
            return page

        events, summary = self.assert_verdict(old(self.health(wait=9000.0, idle=9000.0, age=9000.0)), False)
        self.assertEqual(([e["verdict"] for e in events if e["event"] == "offhost_stall"], summary), (["unknown"], ""))
        self.assert_verdict(old(self.health(beat=121.0)), False, code=1)
        page, at = self.stall(15)
        self.assertEqual(self.tick(old(page), at), "opened")
        page, at = self.recovered(60)
        self.assertEqual(self.tick(old(page), at), "closed")

    def test_an_older_or_malformed_page_gives_todays_answer(self):
        good = self.health()
        broken = [{"v": 1, "heartbeat_age_s": 3.0}, {**good, "starts": None}, {**good, "starts": "garbled"},
                  {**good, "starts": [1]}, {**good, "starts": {**good["starts"], "guard": None}}]
        for name in ("oldest_wait_s", "since_last_start_s", "no_start_s"):
            for value in ("900", True, -1, 10**400, 1e300, float("nan"), float("inf"), [], {}):
                broken.append({**good, "starts": {**good["starts"], name: value}})
        for name, values in (("stalled", (1, "true")), ("hold", (0, "false"))):
            broken += [{**good, "starts": {**good["starts"], name: value}} for value in values]
        for name, values in (("age_s", (True, "9", float("inf"))), ("stall_mode", ("ACT", 1, ["act"], "@someone")),
                             ("stall_since", ("now", 0, T0 + 121, 1e300))):
            broken += [{**good, "starts": {**good["starts"], "guard": {**good["starts"]["guard"], name: value}}}
                       for value in values]
        for name in good["starts"].keys() - {"no_start_s"}:
            broken.append({**good, "starts": {k: v for k, v in good["starts"].items() if k != name}})
        for page in broken:
            _, events, _, outputs, summary = self.probe(page)
            self.assertEqual((outputs, summary), ({"stale": "false", "confirmed": "false"}, ""), page)
            self.assertEqual([e["event"] for e in events], ["offhost_probe"])

    def test_a_dead_server_keeps_its_own_rule_whatever_the_page_says(self):
        for page in (self.health(beat=121.0), None, b"not json"):
            _, events, _, outputs, summary = self.probe(page)
            self.assertEqual((outputs, summary), ({"stale": "true", "confirmed": "false"}, ""))

    def test_an_unusable_mode_is_off_and_logged_and_the_heartbeat_rule_still_runs(self):
        for mode, rule in (("ACT", {}), (None, {}), (["act"], {}), ("act", {"stall_no_start_s": 299}),
                           ("act", {"stall_wait_s": "x"})):
            self.mode, self.rule = mode, rule
            events, _ = self.assert_verdict(self.health(), False)
            self.assertEqual(events[0]["event"], "offhost_stall_mode_invalid")
            self.assert_verdict(self.health(beat=500), False, code=1)
        self.mode, self.rule = "off", {}
        self.assertEqual(self.probe(self.health())[3], {"stale": "false", "confirmed": "false"})

    def test_an_error_in_the_stall_check_leaves_todays_answer(self):
        for name in ("offhost_starts", "offhost_stall", "offhost_stall_rule"):
            with mock.patch.object(route_guard, name, side_effect=RuntimeError("bug")):
                events, _ = self.assert_verdict(self.health(), False)
                self.assertIn("offhost_stall_failed", [e["event"] for e in events])
        with mock.patch.object(route_guard, "offhost_note", side_effect=OSError("full")):
            self.assert_verdict(self.health(), True)  # and a summary that cannot be written stops no unset

    def test_the_guard_on_the_server_gets_the_same_answer_whatever_starts_says(self):
        cfg = route_guard.Config(repo="o/r", app={}, root=self.tmp, status_url="", public_url="https://ci-hooks.example")
        guard = route_guard.Guard(cfg, None)
        for beat in (3.0, 120, 121):
            answers = set()
            for page in ({"v": 1, "heartbeat_age_s": beat}, self.health(beat=beat), self.health(beat=beat, since=T0),
                         {"heartbeat_age_s": beat, "starts": "garbled"}):
                body = json.dumps(page).encode()
                with mock.patch.object(route_guard, "fetch", return_value=(200, body)):
                    answers.add(guard.probe_public())
            self.assertEqual(answers, {(beat > 120, f"heartbeat_age={beat:.0f}s")})

    # --- the issue

    def stall(self, minutes, **change):
        """The page `minutes` after the server's guard, alive, moved the routes."""
        self.routes = self.OFF
        at = T0 + 60 * minutes
        since_start = 430.0 + 60 * minutes
        page = {"wait": since_start - 60, "idle": since_start, "age": 8.0, "since": T0, **change}
        return self.health(**page), at

    def recovered(self, minutes):
        self.routes = self.ON
        return self.health(wait=None, idle=5.0, stalled=False, age=8.0), T0 + 60 * minutes

    def test_one_issue_from_fifteen_minutes_until_the_routes_are_back(self):
        self.mode = "report"  # the server's guard is what acts here, and it is alive
        self.assertEqual(self.tick(*self.stall(5)), "too_early")
        self.assertEqual(self.tick(*self.stall(14.9)), "too_early")
        self.assertEqual(self.gh.writes(), [])
        self.assertEqual(self.tick(*self.stall(15)), "opened")
        [issue] = self.gh.issues
        # T0 is 2027-01-15 08:00 UTC: the routes moved at midnight Pacific, 430 s after the last start.
        self.assertIn("Jobs stopped starting: about Jan 14, 2027, 11:52 PM PST", issue["body"])
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", issue["body"])
        self.assertIn("Longest wait for a machine: 21 minutes", issue["body"])
        self.assertIn("Time since a regular job last started: 22 minutes", issue["body"])
        self.assertIn("(https://guide.example/x)", issue["body"])
        did = [self.tick(*self.stall(minutes)) for minutes in (20, 25, 30, 35, 40, 44.9)]
        self.assertEqual(did, ["open"] * 6)
        self.assertEqual(self.tick(*self.stall(45)), "updated")
        # Jobs start again, the routes are still off: the same issue, with its first start time.
        page, at = self.stall(75, stalled=False, idle=4.0, wait=None)
        self.assertEqual(self.tick(page, at), "updated")
        self.assertIn("about Jan 14, 2027, 11:52 PM PST", issue["body"])
        self.assertIn("no longer looks stuck", issue["body"])
        # The switch has ended, but this run was created before the routes came back.
        page, at = self.recovered(80)
        self.routes = self.OFF
        self.assertEqual(self.tick(page, at), "open")
        self.assertEqual(self.tick(*self.recovered(85)), "closed")
        self.assertEqual((len(self.gh.issues), self.gh.open()), (1, []))
        self.assertIn("This is over.", issue["body"])
        self.assertNotIn("has to be started", issue["body"])
        self.assertIn("about Jan 14, 2027, 11:52 PM PST", issue["body"])
        self.assertEqual(self.tick(*self.recovered(90)), "nothing")
        self.assertEqual([call[0] for call in self.gh.writes()], ["POST", "PATCH", "PATCH", "PATCH"])
        self.gh.now = T0 + 6 * 3600  # another stall is another issue
        self.assertEqual(self.tick(self.stall(20, since=self.gh.now - 1200)[0]), "opened")

    def test_the_time_of_the_switch_stays_when_the_guard_no_longer_tells_it(self):
        self.assertEqual(self.tick(*self.stall(20)), "opened")
        self.assertEqual(self.tick(*self.stall(50, mode="off", since=None)), "updated")  # the routes stayed off
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", self.gh.issues[0]["body"])

    def test_this_checks_own_switch_opens_the_issue_after_fifteen_minutes(self):
        did = []
        for minutes in range(0, 40, 5):
            page = self.health(wait=600.0 + 60 * minutes, idle=720.0 + 60 * minutes, age=121.0 + 60 * minutes)
            did.append(self.tick(page, T0 + 60 * minutes))
        self.assertEqual(did, [None, "too_early", "too_early", "opened", "open", "open", "open", "open"])
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", self.gh.issues[0]["body"])
        self.assertIn("Jobs stopped starting: about Jan 14, 2027, 11:48 PM PST", self.gh.issues[0]["body"])
        self.assertEqual(self.tick(self.health(wait=None, idle=3.0, stalled=False, age=5000.0), T0 + 2700), "updated")
        self.assertEqual(len(self.gh.open()), 1)  # recovered, but the routes wait for the server's guard
        self.assertEqual(self.tick(*self.recovered(60)), "closed")

    def test_the_fifteen_minutes_count_from_the_run_that_unset_the_routes(self):
        # The stall is old when the first run sees it (a skipped schedule, or the setting only now "act").
        def old(minutes):
            return self.health(wait=3000.0 + 60 * minutes, idle=3000.0 + 60 * minutes, age=3000.0 + 60 * minutes)

        did = [self.tick(old(minutes), T0 + 60 * minutes) for minutes in (0, 5, 10, 14.9, 15)]
        self.assertEqual(did, [None, "too_early", "too_early", "too_early", "opened"])
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", self.gh.issues[0]["body"])
        # A person closes it, and the oldest waiting job is cancelled: still the same stall, so no second issue.
        self.gh.issues[0].update(state="closed", closed_at=self.gh.iso())
        self.assertEqual(self.tick(self.health(wait=1500.0, idle=5000.0, age=5000.0), T0 + 1800), "closed_by_hand")

    def test_the_issue_opens_after_this_checks_own_unset_whether_or_not_the_server_still_looks_stuck(self):
        down = "until someone starts the guard again"

        def after(minutes, **page):  # `minutes` after the unset, the server's guard still down
            page = {"wait": None, "idle": 720.0 + 60 * minutes, "stalled": False, "age": 200.0 + 60 * minutes, **page}
            return self.health(**page), T0 + 60 * minutes

        cancelled = {}  # the stuck runs are cancelled right after the unset: nothing waits
        starts = {"wait": 1500.0, "idle": 60.0}  # one job starts every 20 minutes
        for case, pages, opens in (
            ("cancelled", [after(m, **cancelled) for m in (5, 14.9, 15, 20)], [*["too_early"] * 2, "opened", "open"]),
            ("one start", [after(m, **starts) for m in (5, 14.9, 15, 20)], [*["too_early"] * 2, "opened", "open"]),
            ("a hold", [after(5), after(16, hold=True), after(25, hold=None), after(30)],
             ["too_early", "nothing", "nothing", "opened"]),
            ("not known", [after(16, stalled=None), after(20)], ["nothing", "opened"]),
        ):
            with self.subTest(case):
                self.gh.issues.clear()
                self.gh.runs.clear()
                self.routes = self.ON
                self.assertIsNone(self.tick(self.health(), T0))
                self.assertEqual([self.tick(*page) for page in pages], opens)
                [issue] = self.gh.issues
                self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", issue["body"])
                self.assertIn("no longer looks stuck", issue["body"])
                self.assertIn(down, issue["body"])
        # Its guard is started again, sees the server healthy and turns the routes on.
        self.assertEqual(self.tick(*after(50, age=8.0)), "updated")
        self.assertIn("sends new runs back", issue["body"])
        self.assertNotIn(down, issue["body"])
        self.assertEqual(self.tick(*self.recovered(60)), "closed")

    def test_no_text_promises_that_runs_return_while_the_servers_guard_is_down(self):
        for stalled in (True, False, None):
            for age, down in ((121.0, True), (120.0, False), (None, False)):
                idle = 3.0 if stalled is False else 720.0
                starts = route_guard.offhost_starts(self.health(stalled=stalled, age=age, idle=idle), T0)
                body = route_guard.offhost_alert_body(starts, T0 - 900, T0, 120)
                self.assertEqual("stay on Blacksmith until someone starts the guard again" in body, down)
                self.assertEqual("sends new runs back to it once" in body, stalled is False and not down)
                self.assertNotIn("until the server works again", body)

    def test_routes_that_no_stall_switch_took_off_get_no_issue(self):
        self.routes = self.OFF
        dead = self.health(wait=9000.0, idle=9000.0, age=6000.0)  # this check would act, but the routes were off already
        old = self.health(wait=9000.0, idle=9000.0, age=6000.0, since=T0 - 6100)  # and the dead guard's was long before
        an_hour_ago = T0 - 3600
        for case, runs in {
            "by hand, after this check's own for an earlier stall": [
                (an_hour_ago - 900, "set", {"unset": "success"}), (an_hour_ago, "set", {})],
            "the heartbeat rule": [(an_hour_ago, "set", {"probe": "failure", "unset": "success"})],
            "an unset that failed": [(an_hour_ago, "set", {"unset": "failure"})],
            "a run from before the titles": [(an_hour_ago, "?", {"unset": "success"})],
            "longer ago than the runs go back": [(an_hour_ago, "set", {"unset": "success"}),
                                                *[(an_hour_ago + 30 * n, "unset", {}) for n in range(1, 100)]],
        }.items():
            for page in (dead, old):
                self.gh.runs, self.gh.searches = [], 0
                for at, routes, jobs in runs:
                    self.gh.run(at, routes, **jobs)
                with self.subTest(case):
                    self.assertEqual(self.tick(page), "not_a_stall_switch")
                    self.assertLessEqual(self.gh.searches, 3)
        # The heartbeat rule's again, with a guard that was still there after the routes were last seen set.
        self.gh.runs = []
        self.gh.run(an_hour_ago, "set", probe="failure", unset="success")
        self.assertEqual(self.tick(self.health(age=1800.0, since=T0 - 2000)), "not_a_stall_switch")
        self.assertEqual(self.gh.writes(), [])

    def test_routes_that_are_not_known_get_no_issue(self):
        page = {**route_guard.offhost_starts(self.stall(20)[0], T0 + 1200)}
        _, events, *_ = self.command("offhost-alert", STARTS=json.dumps({**page, "routes": None}))
        self.assertEqual((events[-1]["did"], self.gh.calls), ("nothing", []))
        # A run created after this one found them set again: they are not off, so nobody took them off.
        api = route_guard.Variables("o/r", route_guard.StaticCredential("t"), self.gh)
        self.assertIsNone(route_guard.offhost_last_set(api, "o/r", "w.yml"))

    def test_an_unset_by_the_run_before_the_last_that_saw_the_routes_set_counts(self):
        # Runs do not overlap, but the next one is created, and titled, while this one still works.
        self.routes = self.OFF
        self.gh.runs.clear()
        self.gh.run(T0 - 1200, "set", unset="success", ended=T0 - 1000)
        self.gh.run(T0 - 1100, "set", conclusion="cancelled")
        self.gh.run(T0 - 1050, "set")
        self.assertEqual(self.tick(self.health(wait=9000.0, idle=9000.0, age=9000.0)), "opened")
        self.assertIn("New runs moved to Blacksmith: about Jan 14, 2027, 11:43 PM PST", self.gh.issues[0]["body"])

    def test_a_dead_guards_old_switch_is_over_once_the_routes_were_set_again(self):
        self.assertEqual(self.tick(*self.stall(5, age=100.0)), "too_early")
        # The server is repaired and the routes set by hand, the guard still down; hours later they are off again.
        page = self.health(wait=None, idle=3.0, stalled=False, age=500.0, since=T0)
        self.routes = self.ON
        self.assertEqual(self.tick(page, T0 + 600), "nothing")
        self.routes = self.OFF
        page = self.health(wait=None, idle=3.0, stalled=False, age=17900.0, since=T0)
        self.assertEqual(self.tick(page, T0 + 18000), "not_a_stall_switch")
        # And stuck again, this check acts: its own switch counts, not the dead guard's old one.
        for start in (18300, 90000):  # the second time no job has started since the first
            self.routes = self.ON
            did = [self.tick(self.health(wait=700.0 + 60 * minutes, idle=800.0 + 60 * minutes, age=start + 60.0 * minutes,
                                         since=T0), T0 + start + 60 * minutes) for minutes in (0, 5, 10, 15)]
            self.assertEqual(did, [None, "too_early", "too_early", "opened"])
            self.gh.issues[-1].update(state="closed", closed_at=self.gh.iso())
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 5:05 AM PST", self.gh.issues[0]["body"])

    def test_a_dead_guards_old_switch_does_not_keep_the_issue_open_once_ci_is_back(self):
        # The guard moved the routes and died. The server is repaired and the routes are set by hand.
        for self.mode in ("report", "act"):
            for seen in (self.gh.issues, self.gh.calls, self.gh.runs):
                seen.clear()
            self.gh.run(T0 - 300, "set")
            self.assertEqual(self.tick(*self.stall(20, age=900.0)), "opened")
            [issue] = self.gh.issues
            self.routes = self.ON
            repaired = {"wait": None, "idle": 3.0, "since": T0}
            for change, did in (({"stalled": False, "age": 8.0}, "updated"),  # the routes changed
                                ({"stalled": False, "age": 120.0}, "open"), ({"stalled": False, "age": None}, "open"),
                                ({"stalled": None, "age": 900.0}, "nothing"), ({"stalled": True, "age": 900.0}, "open"),
                                ({"stalled": False, "age": 900.0, "hold": True}, "nothing")):
                self.assertEqual((self.tick(self.health(**{**repaired, **change})), issue["state"]), (did, "open"), change)
            did = [self.tick(self.health(**repaired, stalled=False, age=age)) for age in (900.0, 1200.0)]
            self.assertEqual((did, issue["state"]), (["closed", "nothing"], "closed"))
            self.assertIn("This is over.", issue["body"])
            self.assertIn("The server's own guard is not running and has to be started.", issue["body"])
            self.assertEqual([call[0] for call in self.gh.writes()], ["POST", "PATCH", "PATCH"])

    def test_a_restart_or_a_single_start_after_the_switch_changes_nothing_about_it(self):
        def switched(own):
            if own:
                self.assertIsNone(self.tick(self.health(wait=3000.0, idle=3000.0, age=3000.0), T0))
                return {"age": 5000.0}
            self.routes = self.OFF
            return {"age": 1700.0, "since": T0}  # the guard died five minutes after it moved the routes

        for own, stopped in ((True, "11:48"), (False, "11:53")):
            for self.mode in ("act",) if own else ("act", "report"):
                self.gh.issues.clear()
                self.gh.run(T0 - 300, "set")
                self.routes = self.ON
                guard = switched(own)
                page = self.health(wait=5000.0, idle=1700.0, **guard)  # counted from after the switch
                self.assertEqual(self.tick(page, T0 + 2000), "opened")
                self.assertIn(f"Jobs stopped starting: about Jan 14, 2027, {stopped} PM PST", self.gh.issues[0]["body"])
                self.assertIn("moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", self.gh.issues[0]["body"])
                self.assertNotIn("no run moved", self.summary)
                # It is kept fresh, and once a person closed it another start does not open a second one.
                guard["age"] += 1800
                self.assertEqual(self.tick(self.health(wait=None, idle=3.0, stalled=False, **guard), T0 + 3800), "updated")
                self.assertIn(f"{stopped} PM PST", self.gh.issues[0]["body"])
                self.gh.issues[0].update(state="closed", closed_at=self.gh.iso())
                guard["age"] += 1800
                self.assertEqual(self.tick(self.health(wait=8000.0, idle=1800.0, **guard), T0 + 5600), "closed_by_hand")

    def test_a_later_stall_gets_its_own_times_in_the_open_issue(self):
        self.assertEqual(self.tick(*self.stall(15)), "opened")
        # The first stall ended and the guard switched again, with no run between the two.
        self.assertEqual(self.tick(self.health(age=8.0, idle=1130.0, since=T0 + 3000), T0 + 3700), "updated")
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:50 AM PST", self.gh.issues[0]["body"])
        self.assertIn("Jobs stopped starting: about Jan 15, 2027, 12:42 AM PST", self.gh.issues[0]["body"])
        self.assertEqual(len(self.gh.issues), 1)
        # The guard dies, a person sets the routes, and this check takes them off for a third one that soon ends.
        self.routes = self.ON
        self.assertIsNone(self.tick(self.health(wait=800.0, idle=900.0, age=6000.0, since=T0 + 3000), T0 + 10800))
        page = self.health(wait=None, idle=3.0, stalled=False, age=6600.0, since=T0 + 3000)
        self.assertEqual(self.tick(page, T0 + 11400), "updated")
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 3:00 AM PST", self.gh.issues[0]["body"])

    def test_routes_set_by_hand_during_the_guards_stall_count_from_when_they_were_off_again(self):
        self.assertEqual(self.tick(*self.stall(10)), "too_early")
        page, at = self.stall(20)
        self.routes = self.ON
        self.gh.fail = lambda method, path: True  # a run without its issue
        self.assertEqual(self.tick(page, at), "offhost_alert_failed")
        self.gh.fail = lambda method, path: False
        did = [self.tick(*self.stall(minutes)) for minutes in (30, 44.9, 45)]
        self.assertEqual(did, ["too_early", "too_early", "opened"])
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:30 AM PST", self.gh.issues[0]["body"])

    def test_a_guard_that_comes_back_does_not_restart_the_fifteen_minutes(self):
        self.assertIsNone(self.tick(self.health(wait=3000.0, idle=3000.0, age=3000.0), T0))
        page = self.health(wait=3900.0, idle=3900.0, age=8.0, since=T0 + 600)
        self.assertEqual(self.tick(page, T0 + 900), "opened")
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", self.gh.issues[0]["body"])

    def test_an_issue_the_workflow_closed_does_not_stop_the_next_stalls(self):
        self.assertEqual(self.tick(*self.stall(15)), "opened")
        page, at = self.recovered(60)
        self.assertEqual(self.tick(page, at), "closed")
        self.routes = self.OFF  # the switch came right after that run read the page
        page = self.health(wait=1300.0, idle=1505.0, age=8.0, since=at)
        self.assertEqual(self.tick(page, at + 1500), "opened")

    def test_a_guard_that_died_after_the_switch_still_gets_its_issue(self):
        # Nobody puts the routes back while it is down, so also when jobs start again.
        for change in ({}, {"stalled": False, "wait": None, "idle": 3.0}):
            self.gh.issues.clear()
            self.assertEqual(self.tick(*self.stall(20, age=900.0, **change)), "opened")

    def test_an_issue_opened_after_jobs_started_again_dates_the_stop_from_the_switch(self):
        self.assertEqual(self.tick(*self.stall(20, stalled=False, wait=None, idle=4.0)), "opened")
        self.assertIn("Jobs stopped starting: about Jan 14, 2027, 11:53 PM PST", self.gh.issues[0]["body"])

    def test_no_second_issue_while_one_is_open_or_the_lookup_is_uncertain(self):
        self.assertEqual(self.tick(*self.stall(15)), "opened")
        self.assertEqual(self.tick(*self.stall(15.1)), "open")
        self.assertEqual(len(self.gh.issues), 1)
        self.gh.issues.clear()
        self.gh.fail = lambda method, path: "state=open" in path
        self.assertEqual(self.tick(*self.stall(20)), "offhost_alert_failed")
        self.gh.fail = lambda method, path: "state=closed" in path
        self.assertEqual(self.tick(*self.stall(25)), "offhost_alert_failed")
        self.gh.fail = lambda method, path: False
        del self.gh.runs[0]["created_at"]
        self.assertEqual(self.tick(*self.stall(25)), "offhost_alert_failed")
        self.gh.runs[0]["created_at"] = self.gh.iso(T0 - 300)
        for _ in range(1000):
            self.gh.add("another workflow's")
        self.assertEqual(self.tick(*self.stall(30)), "offhost_alert_failed")  # too many to be sure
        self.gh.issues.pop()
        self.assertEqual(self.tick(*self.stall(35)), "opened")

    def test_only_this_workflows_marked_issue_is_its_own(self):
        mark = route_guard.OFFHOST_ALERT_MARK + " -->"
        self.gh.add("a nightly failure", title=route_guard.OFFHOST_ALERT_TITLE)
        self.gh.add(mark, login="someone")
        self.gh.add(mark, pull_request={})
        self.gh.add(None)
        self.assertEqual(self.tick(*self.stall(20)), "opened")
        self.assertEqual(self.tick(*self.recovered(60)), "closed")
        self.assertEqual([issue["state"] for issue in self.gh.issues], ["open"] * 4 + ["closed"])

    def test_an_issue_a_person_closed_is_not_opened_again_for_the_same_stall(self):
        self.assertEqual(self.tick(*self.stall(15)), "opened")
        self.gh.issues[0].update(state="closed", closed_at=self.gh.iso())
        self.assertEqual(self.tick(*self.stall(20)), "closed_by_hand")
        self.assertEqual(len(self.gh.issues), 1)

    def test_a_broken_marker_in_the_issue_is_repaired_or_closed(self):
        issue = self.gh.add(route_guard.OFFHOST_ALERT_MARK + " stopped=9 moved=x")
        self.assertEqual(self.tick(*self.stall(20)), "updated")
        self.assertIn("New runs moved to Blacksmith: about Jan 15, 2027, 12:00 AM PST", issue["body"])
        self.assertEqual(self.tick(*self.stall(25)), "open")
        issue["body"] = route_guard.OFFHOST_ALERT_MARK
        self.assertEqual(self.tick(*self.recovered(60)), "closed")
        self.assertNotIn("Jobs stopped starting", issue["body"])

    def test_nothing_real_or_nothing_known_opens_and_closes_nothing(self):
        def quiet(page, at, routes=None, did="nothing"):
            self.routes = self.routes if routes is None else routes
            self.gh.calls.clear()
            self.assertEqual(self.tick(page, at), did)
            self.assertLessEqual(len(self.gh.calls), 1)  # whether an issue is open, as on every healthy run
            self.assertEqual(self.gh.writes(), [])

        # The guard's switch, on paper, after jobs started again: no run moved, so there is nothing to tell.
        started = {"stalled": False, "wait": None, "idle": 3.0}
        page, at = self.stall(20, mode="report", **started)
        quiet(page, at, self.ON, "reported")
        self.assertIn("no issue is open", self.summary)
        for change in ({"age": 900.0, "stalled": None}, {"age": 900.0}, {"since": at - 899}):
            quiet(self.stall(20, mode="report", **{**started, **change})[0], at, self.ON)
            self.assertEqual(self.summary, "")
        for mode in ("report", "act"):
            self.mode = mode
            quiet(*self.stall(20, hold=True))
            quiet(*self.stall(20, hold=None))
            quiet(self.stall(20, hold=True)[0], at, self.ON)
            quiet(self.stall(20, hold=None)[0], at, self.ON)
            quiet(self.health(wait=None, idle=5, stalled=False, age=8.0, hold=True), at, self.ON)
            quiet(self.health(wait=None, idle=5, stalled=False, hold=None, mode=None, age=None), at, self.ON)
            quiet(self.health(wait=None, idle=5, stalled=False, mode=None, age=None), at, self.ON)  # no guard state
            quiet(self.health(wait=None, idle=None, stalled=None, age=8.0), at, self.ON)
            quiet({"v": 1, "heartbeat_age_s": 3.0}, at, self.ON)
        self.assertIsNone(self.tick(None, at))  # unreadable: the step does not run
        self.mode = "off"
        for routes in (self.ON, self.OFF):
            quiet(self.stall(20)[0], at, routes)
            self.assertEqual(self.gh.calls, [])

    def test_a_failed_write_changes_no_result_and_is_tried_again(self):
        self.gh.fail = lambda method, path: method == "POST"
        self.assertEqual(self.tick(*self.stall(20)), "offhost_alert_failed")
        self.assertIn("::warning::", self.stdout)
        page = self.health(wait=2000.0, idle=2000.0, age=2000.0)
        self.routes = self.ON
        self.assert_verdict(page, True)  # the unset does not depend on it
        self.gh.fail = lambda method, path: False
        self.assertEqual(self.tick(*self.stall(25)), "opened")

    def test_the_issue_mentions_nobody_and_copies_no_text(self):
        for over in (False, True):
            for stalled in (True, False, None):
                page = self.health(stalled=stalled)
                starts = {**route_guard.offhost_starts({**page, "stall": "@team"}, T0), "routes": "unset"}
                body = route_guard.offhost_alert_body(starts, T0 - 900, T0, 120, "https://g.example", "https://s.example", over)
                self.assertNotIn("@", body + route_guard.OFFHOST_ALERT_TITLE)
        code, events, *_ = self.command("offhost-alert", "--guide", "https://x.example/@team", STARTS=json.dumps(
            {**route_guard.offhost_starts(self.stall(20)[0], T0 + 1200), "routes": "unset"}))
        self.assertEqual((code, events[-1]["error"], self.gh.writes()), (0, "ValueError", []))

    def test_times_are_pacific_in_summer_and_winter_and_durations_are_words(self):
        for at, text in ((1_800_000_000, "Jan 15, 2027, 12:00 AM PST"), (1_783_000_000, "Jul 2, 2026, 6:46 AM PDT")):
            self.assertEqual(route_guard.pacific(at), text)
        for seconds, text in ((59, "under a minute"), (60, "1 minute"), (3600, "1 hour"), (3900, "1 hour 5 minutes"),
                              (7320.9, "2 hours 2 minutes")):
            self.assertEqual(route_guard.spell(seconds), text)


class OffHostWaitingTests(OffHostCase):
    """The issue about a stall while new runs still go to the server, with both settings in "report" as shipped."""

    def setUp(self):
        super().setUp()
        self.mode = "report"

    def stuck(self, minutes, guard="report", **change):
        """(the page, the time) `minutes` after the last start. The guard's switch, on paper, came at 7 minutes."""
        page = {"wait": 60.0 * minutes - 30, "idle": 60.0 * minutes, "stalled": minutes >= 7, "age": 8.0, "mode": guard,
                "since": T0 + 420 if guard == "report" and minutes >= 7 else None, **change}
        return self.health(**page), T0 + 60 * minutes

    def working(self, minutes, **change):
        return self.health(**{"wait": None, "idle": 5.0, "stalled": False, "age": 8.0, "mode": "report", **change}), T0 + 60 * minutes

    def did(self, *pages):
        return [self.tick(*page) for page in pages]

    def assert_text(self, *words, no=()):
        [issue] = self.gh.open()
        for word in words:
            self.assertIn(word, issue["body"])
        for word in no:
            self.assertNotIn(word, issue["body"])
        return issue

    def test_one_issue_from_fifteen_minutes_until_jobs_start_again(self):
        for guard in ("report", "off", "act", None):  # whatever the server's guard is set to, or wrote
            with self.subTest(guard):
                self.gh.issues.clear()
                self.gh.calls.clear()
                self.assertEqual(self.did(*(self.stuck(m, guard) for m in (5, 10, 14, 14.9))), ["nothing"] * 4)
                self.assertEqual(self.gh.writes(), [])
                self.assertEqual(self.did(*(self.stuck(m, guard) for m in (15, 20, 25, 44.9, 45, 50))),
                                 ["opened", "open", "open", "open", "updated", "open"])
                issue = self.assert_text("Jobs stopped starting: about Jan 15, 2027, 12:00 AM PST",
                                         "Longest wait for a machine: 44 minutes", "Checked: Jan 15, 2027, 12:45 AM PST")
                self.assertEqual(self.did(self.working(54, mode=None, age=None)), ["open"])  # no guard state: not known
                self.assertEqual(self.did(self.working(55), self.working(60)), ["closed", "nothing"])
                self.assertEqual((len(self.gh.issues), issue["state"]), (1, "closed"))
                self.assertIn("**This is over.** The CI server is starting jobs again.", issue["body"])
                self.assertNotIn("Blacksmith", issue["body"])  # no run ever went there
                self.assertEqual([call[0] for call in self.gh.writes()], ["POST", "PATCH", "PATCH"])
                self.assertEqual(self.routes, self.ON)

    def test_the_text_puts_the_repair_first_and_says_what_blacksmith_costs(self):
        self.did(self.stuck(15))
        issue = self.gh.issues[0]
        self.assertEqual(issue["title"], "The CI server has stopped starting jobs")
        order = ["Jobs stopped starting", "Longest wait", "Checked:", "stays in the server's queue until the server is repaired",
                 "re-running does not reliably help", "Check that the server's owner knows", "https://guide.example/x",
                 "cost nothing", "Blacksmith", "paid by the minute: about 1,000 to 2,500 job-minutes",
                 "not switched on automatically", "/status)"]
        places = [issue["body"].index(words) for words in order]
        self.assertEqual(places, sorted(places))
        self.assertNotIn("@", issue["title"] + issue["body"])

    def test_the_guards_own_stall_counts_when_a_single_job_started_during_it(self):
        def lone(minutes, **change):  # a job started 8 minutes ago
            return self.stuck(minutes, idle=480.0, **{"since": T0, **change})

        old = lone(15)
        del old[0]["starts"]["no_start_s"]  # and on a page from an older scheduler
        for page, did in ((lone(14.9), "nothing"), (lone(15), "opened"), (old, "opened"),
                          (lone(15, age=121.0), "nothing"), (lone(15, age=None), "nothing"),  # a dead guard's says nothing
                          (lone(15, since=None), "nothing"), (lone(15, stalled=None), "reported")):
            self.gh.issues.clear()
            self.assertEqual(self.did(page), [did])
            if did != "opened":
                self.assertEqual(self.gh.issues, [])
            else:  # 7 minutes before the guard's switch, not at the lone start
                self.assert_text("Jobs stopped starting: about Jan 14, 2027, 11:53 PM PST")

    def test_an_older_page_opens_nothing_without_the_guards_word(self):
        page, at = self.stuck(60, "off")
        del page["starts"]["no_start_s"]
        self.assertEqual(self.did((page, at), ({"v": 1, "heartbeat_age_s": 3.0}, at)), ["nothing"] * 2)
        self.assertEqual(self.gh.writes(), [])

    def test_what_is_no_stall_opens_nothing(self):
        for change in (dict(stalled=False, idle=20.0, since=None),  # full, and starting jobs
                       dict(stalled=None), dict(stalled=None, wait=None, idle=None, since=None), dict(hold=True, stalled=False),
                       dict(hold=None, stalled=None, age=None, mode=None)):
            for minutes in (20, 300):
                self.did(self.stuck(minutes, **change))
        self.mode = "off"
        self.assertEqual(self.did(self.stuck(60)), ["nothing"])
        self.assertEqual(self.gh.writes(), [])

    def held(self, minutes, ended=None, **change):
        """A stall from T0 under a hold, or `minutes` with the hold ended at `ended`, as the scheduler tells it."""
        after = None if ended is None else 60.0 * (minutes - ended)
        return self.stuck(minutes, hold=after is None or after <= 210, stalled=after is not None and after >= 420,
                          no_start_s=None if after is None or after <= 210 else after, **change)

    def test_a_hold_during_a_stall_neither_closes_the_issue_nor_opens_a_second(self):
        for guard in ("report", "off"):  # "off": there is no `stall_since` to keep it open
            self.gh.issues.clear()
            self.gh.calls.clear()
            did = self.did(self.stuck(15, guard), self.held(20, guard=guard), self.held(50, guard=guard),
                           *(self.held(m, 50, guard=guard) for m in (53, 54, 56, 58, 63, 66, 90)))
            self.assertEqual(did, ["opened", *["nothing"] * 3, "updated", *["open"] * 4, "updated"])
            self.assertEqual((len(self.gh.issues), len(self.gh.open())), (1, 1))
            self.assert_text("Jobs stopped starting: about Jan 15, 2027, 12:00 AM PST", "still not starting jobs")
            self.assertEqual(self.did(self.working(95)), ["closed"])

    def test_the_text_right_after_a_hold_does_not_say_the_server_recovered(self):
        self.did(self.stuck(15), self.held(54, 50))
        self.assert_text("It is not known yet whether the server starts jobs again", no=["no longer looks stuck"])

    def test_a_stall_that_starts_during_a_hold_counts_from_its_end(self):
        did = self.did(self.held(30), *(self.held(m, 50, since=None) for m in (54, 58, 64.9, 65)))
        self.assertEqual(did, [*["nothing"] * 4, "opened"])

    def test_an_empty_queue_closes_the_issue_without_saying_that_jobs_start(self):
        self.did(self.stuck(15))
        self.assertEqual(self.did(self.working(30, wait=None, idle=1800.0)), ["closed"])
        self.assertIn("No job has waited more than 5 minutes for the CI server.", self.gh.issues[0]["body"])
        self.assertNotIn("starting jobs again", self.gh.issues[0]["body"])

    def test_the_issue_stays_while_the_guard_that_runs_says_the_stall_is_not_over(self):
        self.did(self.stuck(15))
        self.assertEqual(self.did(self.working(20, since=T0 + 420), self.working(30, since=T0 + 420, age=121.0)), ["open", "closed"])

    def test_the_guard_dies_or_restarts_during_the_stall(self):
        did = self.did(self.stuck(15), self.stuck(20, age=300.0), self.stuck(25, since=None), self.stuck(30, age=None, guard=None),
                       self.stuck(45, age=1800.0), self.stuck(75, since=T0 + 420))
        self.assertEqual(did, ["opened", "open", "open", "open", "updated", "updated"])
        self.assert_text("Jobs stopped starting: about Jan 15, 2027, 12:00 AM PST")
        self.assertEqual(len(self.gh.issues), 1)

    def test_a_restarted_scheduler_does_not_move_the_start_of_the_stall(self):
        self.did(self.stuck(15))
        self.assertEqual(self.did(self.stuck(45, "off", idle=600.0)), ["updated"])  # it only knows its own 10 minutes
        self.assert_text("Jobs stopped starting: about Jan 15, 2027, 12:00 AM PST")

    def test_a_later_stall_that_no_run_saw_begin_gets_its_own_time(self):
        self.did(self.stuck(15))  # GitHub then skips every run for hours, the recovery included
        later = {"idle": 1800.0, "since": T0 + 600 * 60 - 1380}
        self.assertEqual(self.did(self.stuck(599, stalled=None, **later)), ["nothing"])  # a restarted scheduler
        self.assertEqual(self.did(self.stuck(600, **later)), ["updated"])
        self.assert_text("Jobs stopped starting: about Jan 15, 2027, 9:30 AM PST")

    def test_skipped_runs_change_no_time(self):
        self.assertEqual(self.did(self.stuck(5), self.stuck(95)), ["nothing", "opened"])
        self.assert_text("Jobs stopped starting: about Jan 15, 2027, 12:00 AM PST")

    def test_the_issue_follows_the_routes_on_the_next_run(self):
        waits, moved = "New CI runs still go to it.", "New CI runs now go to Blacksmith, a paid hosted service."
        self.did(self.stuck(15))
        self.assert_text(waits, no=[moved])
        for minutes, self.routes, says, title in (
            (20, self.OFF, moved, "The CI server has stopped starting jobs, and new CI runs go to Blacksmith"),
            (25, self.ON, waits, "The CI server has stopped starting jobs"),
            (30, self.OFF, moved, "The CI server has stopped starting jobs, and new CI runs go to Blacksmith"),
        ):  # a person did, or another rule: nobody knows when
            self.assertEqual(self.did(self.stuck(minutes)), ["updated"])
            issue = self.assert_text(says, "Jobs stopped starting: about Jan 15, 2027, 12:00 AM PST",
                                     no=[waits if says == moved else moved, "New runs moved to Blacksmith"])
            self.assertEqual(issue["title"], title)
        self.assertEqual(self.did(self.stuck(35), self.stuck(60)), ["open", "updated"])
        self.assert_text(moved, no=["New runs moved to Blacksmith"])
        # Jobs start while the routes are off: open until new runs are back.
        self.assertEqual(self.did(self.working(65)), ["open"])
        self.routes = self.ON
        self.assertEqual(self.did(self.working(70)), ["closed"])
        self.assertIn("new CI runs use it again", self.gh.issues[0]["body"])
        self.assertEqual(self.gh.issues[0]["title"], "The CI server has stopped starting jobs")  # not that runs go elsewhere
        self.assertEqual(len(self.gh.issues), 1)

    def test_the_heartbeat_rules_unset_is_told_without_a_time(self):
        self.did(self.stuck(15))
        self.assertIsNone(self.tick(self.health(beat=500), T0 + 1200))
        self.gh.runs[-1]["jobs"][1]["conclusion"] = "success"  # its unset job
        self.routes = self.OFF
        self.assertEqual(self.did(self.stuck(25)), ["updated"])
        self.assert_text("New CI runs now go to Blacksmith", no=["New runs moved to Blacksmith"])

    def test_a_stall_switch_during_the_issue_gives_todays_text_and_its_time(self):
        self.did(self.stuck(15, "off"))
        self.mode = "act"  # and the server's guard, set to act, is dead
        page, at = self.stuck(20, "act", age=900.0, since=None)
        self.assertIsNone(self.tick(page, at))  # unset
        self.assertEqual(self.did(self.stuck(25, "act", age=1200.0, since=None)), ["updated"])
        issue = self.assert_text("So new CI runs go to Blacksmith", "New runs moved to Blacksmith: about Jan 15, 2027, 12:20 AM PST",
                                 "Jobs stopped starting: about Jan 15, 2027, 12:00 AM PST")
        self.assertEqual(issue["title"], route_guard.OFFHOST_ALERT_TITLE)
        self.assertEqual(self.did(self.stuck(30, "act", age=1500.0, since=None)), ["open"])
        # A person sets the routes, and another unsets them: the switch's time is not this move's.
        self.mode = "report"
        for self.routes, title in ((self.ON, route_guard.OFFHOST_ALERT_TITLE_WAITING),
                                   (self.OFF, route_guard.OFFHOST_ALERT_TITLE_MOVED)):
            self.assertEqual(self.did(self.stuck(35, "act", age=1800.0, since=None)), ["updated"])
            self.assertEqual(self.assert_text(no=["New runs moved to Blacksmith"])["title"], title)

    def test_a_switchs_time_is_dropped_when_no_run_could_write_that_the_routes_were_back(self):
        self.mode = "act"
        dead = {"age": 1800.0, "since": None}
        self.assertIsNone(self.tick(*self.stuck(20, "act", **dead)))  # unset
        self.assertEqual(self.did(self.stuck(35, "act", **dead)), ["opened"])
        self.assertEqual(self.did(self.stuck(65, "act", **dead)), ["updated"])  # still the switch's
        self.assert_text("New runs moved to Blacksmith: about Jan 15, 2027, 12:20 AM PST")
        self.mode, self.routes = "report", self.ON
        self.gh.fail = lambda method, path: method == "PATCH"
        self.assertEqual(self.did(self.stuck(70, "act", **dead)), ["offhost_alert_failed"])
        self.gh.fail = lambda method, path: False
        self.routes = self.OFF  # by a person
        self.assertEqual(self.did(self.stuck(95, "act", **dead)), ["updated"])
        issue = self.assert_text("New CI runs now go to Blacksmith", no=["New runs moved to Blacksmith"])
        self.assertEqual(issue["title"], route_guard.OFFHOST_ALERT_TITLE_MOVED)

    def test_a_hold_only_corrects_where_new_runs_go(self):
        self.did(self.stuck(15))
        self.routes = self.OFF
        self.assertEqual(self.did(self.held(20), self.held(55)), ["updated", "nothing"])
        self.assert_text("New CI runs now go to Blacksmith", "Planned maintenance", no=["no longer looks stuck"])

    def test_closed_by_a_person_it_stays_closed_for_that_stall_only(self):
        self.did(self.stuck(15))
        self.gh.now = T0 + 1000
        self.gh.issues[0].update(state="closed", closed_at=self.gh.iso())
        self.assertEqual(self.did(self.stuck(20), self.stuck(300), self.held(330), self.held(350, 330)),
                         [*["closed_by_hand"] * 2, "nothing", "closed_by_hand"])
        # A single start does not make it another stall while the server's guard says it is the same.
        self.assertEqual(self.did(self.stuck(400, idle=1200.0)), ["closed_by_hand"])
        self.assertEqual(self.did(self.working(410)), ["nothing"])
        self.assertEqual(self.did(self.stuck(430, idle=900.0, since=T0 + 430 * 60 - 480)), ["opened"])
        self.assertEqual(len(self.gh.issues), 2)

    def test_an_issue_it_closed_itself_does_not_stop_the_next(self):
        self.did(self.stuck(15), self.working(20))
        self.assertEqual(self.did(self.stuck(40, idle=1500.0, since=T0 + 1320)), ["opened"])  # stopped before that close

    def test_a_list_that_cannot_be_read_or_a_failed_write_opens_no_second_issue(self):
        for failing in ("state=open", "state=closed", "POST"):
            self.gh.fail = lambda method, path: failing in method + path
            self.assertEqual(self.did(self.stuck(15)), ["offhost_alert_failed"])
            self.assertEqual(self.gh.issues, [])
        self.gh.fail = lambda method, path: False
        self.assertEqual(self.did(self.stuck(20)), ["opened"])
        self.gh.fail = lambda method, path: method == "PATCH" or "state=open" in path
        self.assertEqual(self.did(self.stuck(60)), ["offhost_alert_failed"])
        self.gh.fail = lambda method, path: method == "PATCH"
        self.assertEqual(self.did(self.stuck(65), self.working(70)), ["offhost_alert_failed"] * 2)
        self.gh.fail = lambda method, path: False
        self.assertEqual(self.did(self.working(75)), ["closed"])
        self.assertEqual(len(self.gh.issues), 1)

    def test_a_healthy_run_makes_one_request(self):
        self.did(self.working(5))
        self.assertEqual((len(self.gh.calls), self.gh.searches), (1, 0))

    # --- the saved history

    def replay(self, window, guard, first=0.0):
        """What each run's step did over a saved window: (time, did). Runs come every 5 minutes, and at every tick
        that looks stalled in a window that must open nothing. The page is the one the scheduler would have served."""
        cfg = stall_replay.config([stall_replay.POOL])
        grace = cfg.queued_unserved_s + cfg.capacity_restore_s
        switches = [(at, back or math.inf) for at, back, _ in stall_replay.cycles(
            stall_replay.replay(cfg, window.views(), window.holds))]
        found, due = [], window.t0 + first
        for at, wait, idle in window.ticks:
            hold = stall_replay.held(window.holds, at, grace) is not None
            ended = max((hold_.end for hold_ in window.holds if hold_.end <= at), default=-math.inf)
            able = None if idle is None else min(idle, at - ended)
            stalled = not hold and able is not None and route_guard.starts_stalled({"pool": wait}, able) is not None
            if at < due and not (stalled and window.name.startswith(("peak", "hold"))):
                continue
            due = max(due, at + 300)
            since = next((on for on, back in switches if on <= at < back), None)
            state = {"report": {"age": 8.0, "since": since}, "off": {"age": 8.0},
                     "report, dead": {"age": at - window.t0 + 200.0}}[guard]
            found.append((at, self.tick(self.health(wait=wait, idle=idle, no_start_s=None if hold else able, stalled=stalled,
                                                    hold=hold, mode=guard.split(",")[0], **state), at)))
        self.assertEqual(self.routes, self.ON)
        return found

    def test_the_dec_23_stall_opens_one_issue_within_25_minutes_and_closes_it_once(self):
        for guard, first in (("report", 0), ("report", 90), ("report", 240), ("off", 150), ("report, dead", 60)):
            with self.subTest(guard=guard, first=first):
                self.gh.issues.clear()
                [outage] = stall_replay.pool_histories(STALL_HISTORY)[:1]
                stopped = next(at - idle for at, wait, idle in outage.ticks
                               if route_guard.starts_stalled({"pool": wait}, idle))
                again = next(at - idle for at, wait, idle in outage.ticks if at > stopped + 3600 and idle is not None and idle < 420)
                did = self.replay(outage, guard, first)
                after = outage.ticks[-1][0] + 300  # the first run after the saved window, which ends at 8:49
                did += [(after, self.tick(self.working(0)[0], after))]
                did = [(at, what) for at, what in did if what not in ("nothing", "open", "updated")]
                self.assertEqual([what for _, what in did if what != "reported"], ["opened", "closed"], did)
                self.assertTrue(900 <= did[0][0] - stopped <= 1500, did[0][0] - stopped)
                closed = did[-1][0]
                self.assertTrue(again <= closed <= again + 1200, closed - again)
                self.assertEqual((pst(stopped), pst(again)), ("Dec 23 03:05", "Dec 23 08:35"))
                self.assertEqual(len(self.gh.issues), 1)

    def test_the_saved_evening_peaks_and_holds_open_nothing(self):
        windows = [window for window in stall_replay.pool_histories(STALL_HISTORY) if not window.name.startswith("outage")]
        self.assertGreater(len(windows), 10)
        for window in windows:
            for guard in ("report", "off"):
                with self.subTest(window.name, guard=guard):
                    self.assertEqual({what for _, what in self.replay(window, guard)}, {"nothing"})
        self.assertEqual(self.gh.writes(), [])


class ScopedTokenTests(unittest.TestCase):
    """The off-host token must carry the repository-variables permission and nothing
    else: `actions/create-github-app-token` has no input for it, and a request without
    a permission gives the token everything the App has, administration included."""

    def mint(self, gh, **kwargs):
        with mock.patch.dict(os.environ, {}, clear=False):
            return route_guard.mint_variables_token(
                "12345", OffHostTests.ENV["CI_APP_PRIVATE_KEY"], "o/r", gh,
                kwargs.pop("jwt", lambda app_id, path: "jwt-of-the-app"), **kwargs
            )  # fmt: skip

    def test_one_repository_one_permission_asked_for_with_the_apps_jwt(self):
        gh = FakeGithub()
        self.assertEqual(self.mint(gh), "ghs_scoped")
        lookup, mint = gh.app_calls
        self.assertEqual((lookup[0], lookup[1], lookup[3]), ("GET", "/repos/o/r/installation", "Bearer jwt-of-the-app"))
        self.assertEqual((mint[0], mint[1], mint[3]), ("POST", "/app/installations/7/access_tokens", "Bearer jwt-of-the-app"))
        self.assertEqual(mint[2], {"repositories": ["r"], "permissions": {"actions_variables": "write"}})
        self.assertEqual(gh.requests, [])  # nothing touched a variable

    def test_no_request_ever_leaves_the_permissions_out_or_names_more_than_one(self):
        gh = FakeGithub()
        gh.accept_keys = set()  # nothing is accepted: every name is tried
        with self.assertRaises(route_guard.GithubError):
            self.mint(gh)
        posts = [call[2] for call in gh.app_calls if call[0] == "POST"]
        self.assertEqual([list(p["permissions"]) for p in posts], [["actions_variables"], ["variables"]])
        for body in posts:
            self.assertEqual(list(body), ["repositories", "permissions"])
            self.assertEqual(list(body["permissions"].values()), ["write"])
            self.assertEqual(body["repositories"], ["r"])

    def test_the_fallback_name_is_used_when_the_first_is_refused(self):
        gh = FakeGithub()
        gh.accept_keys = {"variables"}
        self.assertEqual(self.mint(gh), "ghs_scoped")
        self.assertEqual([c[2]["permissions"] for c in gh.app_calls if c[0] == "POST"],
                         [{"actions_variables": "write"}, {"variables": "write"}])  # fmt: skip

    def test_an_installation_without_the_permission_gets_no_token(self):
        gh = FakeGithub()
        gh.accept_keys = set()
        with self.assertRaises(route_guard.GithubError) as caught:
            self.mint(gh)
        self.assertEqual(caught.exception.status, 422)
        self.assertEqual(gh.revoked, [])

    def test_a_token_that_can_do_more_than_variables_is_revoked_and_refused(self):
        for permissions in (
            {"metadata": "read", "actions_variables": "write", "administration": "write"},
            {"metadata": "read", "administration": "write"},
            {"metadata": "read", "actions_variables": "read"},
            {"metadata": "read"},
        ):
            gh = FakeGithub()
            gh.token_permissions = permissions
            with self.assertRaises(route_guard.GithubError):
                self.mint(gh)
            self.assertEqual(gh.revoked, ["Bearer ghs_scoped"], permissions)

    def test_a_token_for_other_repositories_is_revoked_and_refused(self):
        for repositories in ([{"name": "r"}, {"name": "other"}], [{"name": "other"}]):
            gh = FakeGithub()
            gh.token_repositories = repositories
            with self.assertRaises(route_guard.GithubError):
                self.mint(gh)
            self.assertEqual(gh.revoked, ["Bearer ghs_scoped"])

    def test_a_real_key_is_signed_by_the_real_openssl_through_the_temporary_file(self):
        with tempfile.TemporaryDirectory(prefix="guard-test-") as tmp:
            key_path = Path(tmp) / "app.pem"
            subprocess.run(["openssl", "genrsa", "-out", str(key_path), "2048"], check=True, capture_output=True)
            gh = FakeGithub()
            token = route_guard.mint_variables_token("12345", key_path.read_text(), "o/r", gh)
        self.assertEqual(token, "ghs_scoped")
        header, claims, signature = gh.app_calls[0][3].removeprefix("Bearer ").split(".")
        self.assertEqual(json.loads(base64.urlsafe_b64decode(claims + "==="))["iss"], "12345")
        self.assertTrue(signature)  # the real app_jwt signed it

    def test_the_key_is_a_private_temporary_file_that_is_gone_afterwards(self):
        seen = {}

        def jwt(app_id, path):
            seen["mode"] = os.stat(path).st_mode & 0o777
            seen["text"] = Path(path).read_text()
            seen["path"] = path
            return "jwt"

        self.mint(FakeGithub(), jwt=jwt)
        self.assertEqual(seen["mode"], 0o600)
        self.assertEqual(seen["text"], OffHostTests.ENV["CI_APP_PRIVATE_KEY"])
        self.assertFalse(os.path.exists(seen["path"]))

        def failing(app_id, path):
            seen["path"] = path
            raise RuntimeError("openssl failed")

        with self.assertRaises(RuntimeError):
            self.mint(FakeGithub(), jwt=failing)
        self.assertFalse(os.path.exists(seen["path"]))  # not left behind on failure either


REGULAR = ("small", "medium", "large")  # the default stall classes this test's config knows
CALM = {"memory_some": 1.0, "cpu_some": 5.0, "io_full": 0.5}
STRAINED = {**CALM, "io_full": 22.0}


class StallCase(GuardCase):
    """A server that is up and healthy by every other rule: a job that waits, waits for room."""

    mode = "act"

    def setUp(self):
        self.bound = dict.fromkeys((*REGULAR, "fast"), 3)  # jobs bound in 300 s
        self.stopped_at = {}  # class -> when it started its last job: its window empties 300 s later
        self.waiting_since = {}  # class -> when its oldest job queued
        self.uptime = 90_000.0
        self.pressure = CALM
        self.others = {}  # another served repository -> its jobs bound per class in 300 s
        self.drop_field = None  # applied to each status
        super().setUp()
        self.admission = True

    def make(self, **overrides):
        guard = super().make(**{"stall_mode": self.mode, "stall_classes": REGULAR, **overrides})
        guard.pressure_probe = lambda: self.pressure
        return guard

    def probe_scheduler(self):
        now = self.clock()
        self.unserved = {kind: now - at for kind, at in self.waiting_since.items()}
        self.refusing = "io_pressure" if self.unserved else None
        bound = {kind: 0 if kind in self.stopped_at and now - self.stopped_at[kind] > 300 else count
                 for kind, count in self.bound.items()}
        self.runner_health_windows = {**runner_health_windows(300, **{k: (0, n) for k, n in bound.items()}),
                                      **runner_health_windows(600, **{k: (0, n) for k, n in self.bound.items()})}
        status, reason = super().probe_scheduler()
        if status is not None:
            status["uptime_s"] = self.uptime
            if self.others:
                status["repositories"] = {name: {"runner_health_windows": {
                    **runner_health_windows(300, **{k: (0, n) for k, n in counts.items()}),
                    **runner_health_windows(600, **{k: (0, n) for k, n in counts.items()}),
                }} for name, counts in self.others.items()}
            if self.drop_field:
                self.drop_field(status)
        return status, reason

    def stop_starting(self, *kinds, wait=True):
        for kind in kinds or REGULAR:
            self.stopped_at[kind] = self.clock()
            if wait:
                self.waiting_since[kind] = self.clock()

    def recover(self):
        self.stopped_at, self.waiting_since = {}, {}

    def until(self, routes, most=4 * 3600):
        """Seconds until the guard's decision is `routes`."""
        start = self.clock()
        while self.guard.desired != routes:
            self.assertLess(self.clock() - start, most)
            self.tick()
        return self.clock() - start

    def report(self, *events):
        path = self.tmp / "guard" / "stall-report.jsonl"
        lines = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [line for line in lines if not events or line["event"] in events]


class StallActTests(StallCase):
    def test_a_stall_unsets_every_route_with_its_numbers_and_they_return_after_ten_healthy_minutes(self):
        self.arm()
        self.stop_starting()
        self.assertLessEqual(self.until("off"), 450)  # 420 s without a start, plus a tick to see it
        self.assertEqual(self.routes_on(), [])
        flip = self.flips()[-1]
        self.assertRegex(flip["reasons"][0], r"^starts_stalled:small:4\d\ds:no_start=4\d\ds$")
        state = self.state()
        self.assertEqual((state["desired"], state["healthy"], state["reasons"]), ("off", False, flip["reasons"]))
        self.assertEqual((state["stall"]["active"], state["stall"]["since"]), (True, flip["t"]))
        self.run_for(5 * 3600)  # it stays stuck for hours, "full" and healthy by every other rule
        self.assertEqual((self.routes_on(), len(self.flips())), ([], 2))
        self.recover()
        self.assertEqual(self.until("on"), 615)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        [switched, returned] = self.report("switch", "return")
        self.assertEqual((switched["reason"], switched["bound_300"]), (flip["reasons"][0], 0))
        self.assertGreaterEqual(switched["no_start_s"], 420)
        self.assertEqual((returned["since"], returned["pressure"]), (switched["t"], CALM))

    def test_a_second_stall_within_two_hours_waits_twenty_minutes_then_forty_and_never_longer(self):
        self.arm()
        for window in (600, 1200, 2400, 2400):
            self.stop_starting()
            self.until("off")
            self.recover()
            self.assertEqual(self.until("on"), window + 15)
        self.run_for(7200)
        self.stop_starting()
        self.until("off")
        self.recover()
        self.assertEqual(self.until("on"), 615)

    def test_an_emptied_queue_returns_only_once_the_pressure_has_been_low_for_the_whole_window(self):
        self.arm()
        self.stop_starting()
        self.pressure = STRAINED
        self.until("off")
        self.waiting_since = {}  # every waiting run is cancelled; the server is as stuck as before
        self.run_for(6 * 3600)
        self.assertEqual(self.routes_on(), [])
        self.pressure = CALM
        self.run_for(300)
        self.pressure = STRAINED
        self.tick()
        self.pressure = CALM
        self.assertEqual(self.until("on"), 615)

    def test_unreadable_pressure_is_a_warning_and_never_a_way_back(self):
        self.arm()
        self.stop_starting()
        self.until("off")
        self.waiting_since, self.pressure = {}, None
        self.run_for(3 * 3600)
        self.assertEqual(self.routes_on(), [])
        self.assertIn("stall_pressure_unreadable", self.state()["warnings"])
        self.waiting_since = {"small": self.clock()}  # a job waits, and jobs start: that proves the server works
        self.stopped_at = {}
        self.assertLess(self.until("on"), 700)

    def test_an_old_backlog_returns_once_under_eight_minutes_or_after_an_hour_of_starts(self):
        self.arm()
        self.stop_starting()
        self.until("off")
        self.run_for(1800)
        self.stopped_at = {}  # jobs start again; medium's oldest still waits
        self.waiting_since = {"medium": self.waiting_since["medium"]}
        self.assertAlmostEqual(self.until("on"), 3600, delta=15)
        self.stop_starting()
        self.until("off")
        self.run_for(1800)
        self.stopped_at = {}
        self.run_for(1800)
        self.assertEqual(self.guard.desired, "off")
        self.stop_starting(wait=False)  # the starts stop again, so the hour starts over
        self.run_for(1200)
        self.stopped_at = {}
        self.run_for(1800)
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("short", self.clock(), 120.0))
        self.run_for(120)  # too short to empty the window of starts, and the hour starts over all the same
        self.assertAlmostEqual(self.until("on"), 3600, delta=15)

    def test_another_rules_ill_health_restarts_the_healthy_window(self):
        self.arm()
        self.stop_starting()
        self.until("off")
        self.recover()
        self.run_for(500)
        self.fcd = "fcd_degraded"
        self.tick()
        self.assertEqual(self.state()["reasons"][1:], ["fcd_degraded"])
        self.fcd = None
        self.assertEqual(self.until("on"), 615)

    def test_a_hold_never_ends_a_stall_and_never_starts_one(self):
        """Every other switch is undone by a hold at once; this one is not: the hold would send CI to a stuck server."""
        self.arm()
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("patch", self.clock(), 1800.0))
        self.stop_starting()
        self.run_for(1200)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        maintenance_hold.path(self.tmp).unlink()
        self.run_for(405)  # the released hold's grace, and the watch that began with the release
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertLessEqual(self.until("off"), 45)
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("repair", self.clock(), 1800.0))
        self.run_for(900)
        self.assertEqual((self.routes_on(), self.state()["maintenance_hold"]["status"]), ([], "active"))
        self.recover()
        maintenance_hold.path(self.tmp).unlink()
        self.assertEqual(self.until("on"), 615)

    def test_time_under_a_hold_proves_no_recovery(self):
        """The scheduler starts no VM under a hold, so a stuck server with an empty queue looks idle and calm."""
        for before in (0, 450):  # the hold begins with the stall, or with most of the healthy window behind it
            for ends in ("released", "expired"):
                with self.subTest(before=before, ends=ends):
                    self.clock.advance(7200)  # so that this stall is not a repeat, with a healthy window twice as long
                    self.guard = self.make()
                    self.arm()
                    self.stop_starting()
                    self.until("off")
                    self.waiting_since = {}
                    self.run_for(before)
                    maintenance_hold.write(self.tmp, maintenance_hold.Hold("repair", self.clock(), 1800.0))
                    self.run_for(1785)
                    stall = self.state()["stall"]
                    self.assertEqual((self.routes_on(), stall["healthy_since"], stall["return_at"]), ([], None, None))
                    watch = self.guard.stall
                    self.assertEqual((watch.good_since, watch.calm_since, watch.starting_since), (None, None, None))
                    if ends == "released":
                        maintenance_hold.path(self.tmp).unlink()
                    self.run_for(600)
                    self.assertEqual(self.routes_on(), [])
                    self.assertLessEqual(self.until("on"), 30)
                    maintenance_hold.path(self.tmp).unlink(missing_ok=True)
                    self.recover()

    def test_a_healthy_server_that_started_nothing_under_a_hold_is_not_stalled_when_the_hold_ends(self):
        """The scheduler starts no VM under a hold, so jobs pile up and the window of starts is empty when it ends."""
        for ends in ("expired", "released"):
            with self.subTest(ends):
                self.recover()
                self.arm()
                flips = len(self.report("switch"))
                maintenance_hold.write(self.tmp, maintenance_hold.Hold("swap", self.clock(), 1800.0))
                self.stop_starting()
                self.run_for(1785)
                if ends == "released":
                    maintenance_hold.path(self.tmp).unlink()
                self.run_for(390)  # the first VMs are slow to come up
                self.assertEqual(self.routes_on(), SMALL_ROUTES)
                self.stopped_at = {}  # jobs start; the oldest of the backlog still waits
                self.run_for(600)
                self.assertEqual((self.routes_on(), len(self.report("switch"))), (SMALL_ROUTES, flips))
                maintenance_hold.path(self.tmp).unlink(missing_ok=True)

    def test_a_short_hold_the_scheduler_was_silent_through_starts_the_watch_again_too(self):
        self.arm()
        self.stop_starting()
        self.run_for(30)
        maintenance_hold.write(self.tmp, maintenance_hold.Hold("restart", self.clock(), 1800.0))
        self.scheduler_down = True
        self.run_for(240)
        self.scheduler_down = False
        maintenance_hold.path(self.tmp).unlink()
        self.run_for(405)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        self.assertLessEqual(self.until("off"), 45)

    def test_a_guard_killed_while_it_unsets_the_routes_still_knows_the_stall(self):
        self.arm()
        self.stop_starting()
        self.guard.converge = mock.Mock(wraps=self.guard.converge)

        def killed(now):
            if self.guard.desired == "off":
                raise KeyboardInterrupt  # no handler in the guard sees this, as with a kill

        self.guard.converge.side_effect = killed
        with self.assertRaises(KeyboardInterrupt):
            self.run_for(900)
        (self.tmp / "guard" / "state.json").write_text(json.dumps(self.state()))
        self.guard = self.make()
        self.guard.restore_stall()
        self.waiting_since, self.pressure = {}, STRAINED  # the waiting runs are cancelled
        self.run_for(3600)
        self.assertEqual((self.guard.desired, self.routes_on()), ("off", []))

    def test_a_restarted_guard_keeps_the_routes_off_and_a_check_writes_nothing(self):
        self.arm()
        self.stop_starting()
        self.until("off")
        (self.tmp / "guard" / "state.json").write_text(json.dumps(self.state()))
        self.gh.vars["RUNNER_LINUX_X64_SMALL"] = SMALL  # set by hand while the guard was down
        self.guard = self.make()
        before = len(self.gh.writes())
        self.guard.observe()
        self.guard.converge(self.clock())  # what `check` does
        self.assertEqual(len(self.gh.writes()), before)
        self.guard = self.make()
        self.guard.restore_stall()
        self.run_for(3600)
        self.assertEqual((self.routes_on(), self.state()["desired"]), ([], "off"))
        self.assertEqual(len(self.report("switch")), 1)
        self.recover()
        self.assertEqual(self.until("on"), 615)

    def test_the_mode_set_to_off_mid_stall_leaves_the_return_to_the_ordinary_rule(self):
        self.arm()
        self.stop_starting()
        self.until("off")
        self.run_for(3600)
        self.guard.cfg = dataclasses.replace(self.guard.cfg, stall_mode="off")
        self.assertEqual(self.until("on"), 615)  # 600 healthy seconds from the change, though the server is still stuck
        self.assertNotIn("stall", self.state())
        self.run_for(3600)
        self.assertEqual(self.routes_on(), SMALL_ROUTES)
        [dropped] = self.report("dropped")
        self.assertEqual(dropped["to_mode"], "off")

    def test_a_guard_with_no_decision_yet_still_turns_the_routes_off(self):
        self.gh.vars.update({name: SMALL for name in SMALL_ROUTES})
        self.stop_starting()
        self.assertLessEqual(self.until("off"), 450)
        self.assertEqual(self.routes_on(), [])


class StallVerdictTests(StallCase):
    """When there is a stall, and when nothing can be said. In "report", where the would-switch shows it."""

    mode = "report"

    def stalls_after(self, most=3600):
        start = self.clock()
        while not self.report("would_switch"):
            if self.clock() - start >= most:
                return None
            self.tick()
        return self.clock() - start

    def test_one_start_every_five_minutes_is_a_busy_server_however_long_jobs_wait(self):
        self.arm()
        self.stop_starting()
        for _ in range(12):
            self.run_for(300)
            self.stopped_at["small"] = self.clock()  # one small job starts
        self.assertGreaterEqual(self.state()["stall"]["waits"]["small"], 1800)
        self.assertEqual(self.report("would_switch"), [])

    def test_fast_jobs_that_keep_starting_do_not_hide_a_stall(self):
        self.arm()
        self.stop_starting()  # the regular classes; `fast` goes on
        self.assertLessEqual(self.stalls_after(), 450)
        self.assertEqual(self.guard.starts[0].bound, dict.fromkeys(REGULAR, 0))

    def test_a_server_busy_with_another_repositorys_jobs_is_not_stuck(self):
        self.arm()
        self.others = {"o/idle": {}, "o/busy": {"medium": 2}}
        self.stop_starting()  # none of the primary's
        self.run_for(1800)
        stall = self.state()["stall"]
        self.assertGreater(stall["waits"]["small"], 1700)
        self.assertEqual((stall["verdict"], stall["bound"]), ("ok", {"small": 0, "medium": 2, "large": 0}))
        self.assertEqual(self.report("would_switch"), [])
        self.assertEqual({record["class"] for record in self.report("class_stuck")}, {"small", "large"})
        self.others = {"o/idle": {}, "o/busy": {"fast": 5}}  # now every repository's regular jobs have stopped
        self.assertLessEqual(self.stalls_after(), 135)  # its window was empty 300 s after its last start
        self.others["o/busy"] = {"small": 1}
        self.tick()
        self.assertIsNone(self.guard.stall.idle_s(self.clock()))

    def test_a_restarted_scheduler_gives_no_verdict_before_420_seconds(self):
        self.arm()
        self.stop_starting()
        self.run_for(405)
        began, self.uptime = self.clock(), 0.0
        while not self.report("would_switch"):
            self.tick()
            self.uptime = self.clock() - began
        self.assertAlmostEqual(self.clock() - began, 420, delta=30)
        self.assertIn("scheduler_started", {line["why"] for line in self.report("inputs")})

    def test_a_restarted_guard_gives_no_verdict_before_it_has_watched_for_420_seconds(self):
        self.stop_starting()
        self.clock.advance(3600)
        self.assertAlmostEqual(self.stalls_after(), 420, delta=30)

    def test_a_missing_or_malformed_field_starts_the_watch_again(self):
        def drop(*path, value=None):
            def apply(status):
                node = status
                for key in path[:-1]:
                    node = node[key]
                if value is None:
                    del node[path[-1]]
                else:
                    node[path[-1]] = value
            return apply

        window = ("runner_health_windows", "300", "medium", "job_bound")
        for name, damage in {
            "no uptime": drop("uptime_s"), "no windows": drop("runner_health_windows"), "no count": drop(*window),
            "a count of true": drop(*window, value=True), "a negative count": drop(*window, value=-1),
            "a text wait": drop("queue", "small", "oldest_unserved_s", value="500"),
            "no wait": drop("queue", "small", "oldest_unserved_s"),
            "more in 300 s than in 600 s": drop(*window, value=9),
            "repositories not an object": drop("repositories", value=[]),
            "a repository with no windows": drop("repositories", "o/other", value={}),
            "a repository's negative count": drop("repositories", "o/other", *window, value=-1),
            "a repository's missing class": drop("repositories", "o/other", *window[:-1]),
        }.items():
            with self.subTest(name):
                shutil.rmtree(self.tmp / "guard", ignore_errors=True)
                self.recover()
                self.others = {"o/other": {}}
                self.guard = self.make()
                self.run_for(450)
                self.stop_starting()
                self.run_for(405)
                self.drop_field = damage
                self.tick()
                self.assertEqual(self.state()["stall"]["why"], "status_invalid")
                self.drop_field = None
                self.assertAlmostEqual(self.stalls_after(), 420, delta=30)

    def test_a_scheduler_that_does_not_answer_for_a_moment_keeps_the_watch_and_a_long_silence_does_not(self):
        self.arm()
        self.stop_starting()
        self.run_for(330)
        self.scheduler_down = True
        self.tick()
        self.assertEqual(self.state()["stall"]["verdict"], "unknown")
        self.scheduler_down = False
        self.assertLessEqual(self.stalls_after(), 105)  # as if it had answered
        self.guard = self.make()
        shutil.rmtree(self.tmp / "guard")
        self.run_for(300)
        self.scheduler_down = True
        self.run_for(330)
        self.scheduler_down = False
        self.assertAlmostEqual(self.stalls_after(), 420, delta=30)

    def test_one_stuck_class_is_one_record_that_names_it_and_moves_nothing(self):
        self.arm()
        self.stop_starting("medium")
        self.run_for(3600)
        [stuck] = self.report("class_stuck", "class_stuck_end")
        self.assertEqual((stuck["class"], stuck["end"], stuck["verdict"]), ("medium", None, "ok"))
        self.assertGreater(stuck["waits"]["medium"], 300)
        self.assertEqual(self.state()["stall"]["stuck"], {"medium": stuck["start"]})
        self.recover()
        self.tick()
        ended = self.report("class_stuck_end")[0]
        self.assertEqual((ended["class"], ended["start"], ended["end"]), ("medium", stuck["start"], self.clock()))
        self.assertEqual((self.report("would_switch"), len(self.flips())), ([], 1))


class StallReportTests(StallCase):
    mode = "report"

    def scenario(self, mode):
        """An hour's stall and the recovery: (states, GitHub requests, flips), and the report's records apart."""
        self.mode, self.clock.t, self.gh, self.states = mode, T0, FakeGithub(), []
        shutil.rmtree(self.tmp / "guard", ignore_errors=True)
        self.recover()
        self.guard = self.make()
        self.arm()
        self.stop_starting()
        self.run_for(3600)
        self.recover()
        self.run_for(1200)
        return self.states, self.gh.requests, self.flips()

    def test_off_and_report_leave_every_decision_state_field_and_write_as_they_were(self):
        def unread():
            raise AssertionError("the pressure is read with the mode off")

        make = self.make
        self.make = lambda: setattr(guard := make(), "pressure_probe", unread) or guard
        states, requests, flips = self.scenario("off")
        self.assertEqual(self.report(), [])
        self.assertEqual(set(states[-1]), {
            "v", "at", "enabled", "classes", "desired", "healthy", "reasons", "warnings", "full", "last_full_at",
            "capacity", "capacity_restore_s", "queue_wait", "healthy_since", "restore_at", "permission", "routes",
            "pending", "error", "maintenance_hold"})
        self.assertEqual([flip["direction"] for flip in flips], ["on"])
        self.assertTrue(all(state["healthy"] for state in states))  # stuck for an hour, and healthy: the outage
        self.make = make
        reported, also_requests, also_flips = self.scenario("report")
        self.assertTrue(all(state.pop("stall") for state in reported))
        self.assertEqual((reported, also_requests, also_flips), (states, requests, flips))
        self.pressure = None  # not readable: also nothing but the stall block says so
        unreadable, *_ = self.scenario("report")
        self.assertTrue(all(state.pop("stall")["pressure"] is None for state in unreadable))
        self.assertEqual(unreadable, states)

    def test_the_report_has_one_would_switch_one_would_return_and_its_inputs_every_five_minutes(self):
        self.scenario("report")
        [switched, returned] = self.report("would_switch", "would_return")
        self.assertEqual((switched["event"], returned["event"]), ("would_switch", "would_return"))
        self.assertAlmostEqual(returned["t"] - switched["t"], 3600 - 420 + 600, delta=30)
        stall = self.state()["stall"]
        self.assertEqual((stall["last_switch"], stall["last_return"], stall["active"]), (switched, returned, False))
        times = [line["t"] for line in self.report("inputs")]
        self.assertLessEqual(max(b - a for a, b in zip(times, times[1:])), 300)
        logged = [call.kwargs["stall_event"] for call in self.log.call_args_list if call.args[0] == "stall"]
        self.assertEqual(logged, ["would_switch", "would_return"])

    def test_the_report_file_is_bounded_and_keeps_its_newest_lines(self):
        with mock.patch.object(route_guard, "STALL_REPORT_MAX_BYTES", 4000):
            for n in range(100):
                self.guard.record_stall({"event": "inputs", "n": n, "pad": "x" * 80})
        path = self.tmp / "guard" / "stall-report.jsonl"
        self.assertLess(path.stat().st_size, 4000)
        kept = [line["n"] for line in self.report()]
        self.assertEqual(kept, list(range(kept[0], 100)))

    def test_a_fault_in_the_stall_check_stops_no_other_rule(self):
        self.arm()
        self.guard.stall.step = mock.Mock(side_effect=RuntimeError("bug"))
        self.fcd = "fcd_unreachable"
        self.run_for(75)
        self.assertEqual(self.routes_on(), [])


STALL_HISTORY = Path(__file__).with_name("route_guard.stall-history.json")
PST = datetime.timezone(datetime.timedelta(hours=-8))


def pst(at):
    return datetime.datetime.fromtimestamp(at, PST).strftime("%b %d %H:%M")


class StallReplayTests(unittest.TestCase):
    """Saved windows of a real pool: one outage, three evening peaks and every maintenance hold, as the guard sees them."""

    def windows(self, prefix):
        found = [window for window in stall_replay.pool_histories(STALL_HISTORY) if window.name.startswith(prefix)]
        self.assertTrue(found)
        return found

    def cycles(self, window, **kwargs):
        cfg = stall_replay.config([stall_replay.POOL])
        return stall_replay.cycles(stall_replay.replay(cfg, window.views(), window.holds, **kwargs))

    def test_the_outage_switches_at_0313_and_returns_at_0845_once(self):
        [outage] = self.windows("outage")
        [(switched, returned, _reason)] = self.cycles(outage)
        self.assertEqual((pst(switched), pst(returned)), ("Dec 23 03:13", "Dec 23 08:45"))
        exact = next(at for at, wait, idle in outage.ticks if route_guard.starts_stalled({"pool": wait}, idle))
        self.assertLessEqual(switched - exact, 30)  # what seeing starts only in 300 s windows costs

    def test_an_outage_that_never_ends_keeps_the_routes_off_with_its_queue_or_without(self):
        cut = datetime.datetime(2026, 12, 23, 8, 0, tzinfo=PST).timestamp()
        for drained in (False, True):
            with self.subTest(drained=drained):
                [outage] = self.windows("outage")
                outage.never_recovers(cut, 48 * 3600, 15, drained)
                strained = self.cycles(outage, pressure=lambda at: STRAINED if at >= cut else CALM)
                self.assertEqual([(pst(at), back) for at, back, _ in strained], [("Dec 23 03:13", None)])
                if drained:  # the pressure is what holds them: with it low, an empty queue passes for health
                    self.assertIsNotNone(self.cycles(outage)[0][1])

    def test_evening_peaks_and_maintenance_holds_switch_nothing(self):
        self.assertEqual(len(self.windows("peak")), 3)
        for window in self.windows("peak") + self.windows("hold"):
            with self.subTest(window.name):
                self.assertEqual(self.cycles(window), [])
        self.assertEqual(sum(len(window.holds) for window in self.windows("hold")), 18)

    def test_the_rule_needs_both_a_long_wait_and_no_start(self):
        for waits, idle, expected in (
            ({"small": 301.0, "medium": None}, 420.0, ("small", 301.0)), ({"small": 300.0}, 9000.0, None),
            ({"small": 9000.0}, 419.0, None), ({"small": 9000.0}, None, None), ({"small": None}, 9000.0, None),
            ({"small": 301.0, "medium": 900.0}, 420.0, ("medium", 900.0)), ({}, 9000.0, None),
        ):
            self.assertEqual(route_guard.starts_stalled(waits, idle), expected, (waits, idle))


class StallJobHistoryTests(StallCase):
    """The per-class replay, and the guard's own report compared with it, on a made-up job history."""

    mode = "report"

    def history(self):
        """Six hours: small and medium each start a job a minute, medium stops for the second hour, both for the fourth.
        In the fifth and sixth another repository's jobs start alone for 20 minutes."""
        rows = []
        for minute in range(360):
            for kind in ("small", "medium"):
                stopped = 180 <= minute < 240 or (kind == "medium" and 60 <= minute < 120)
                queued = T0 + minute * 60
                start = (T0 + (240 if minute >= 180 else 120) * 60 if stopped else queued) + 5
                rows.append({"job_id": len(rows), "class": kind, "t": {"queued": queued, "first_step": start, "done": start + 60}})
        for minute in range(290, 310):
            for row in rows:
                if row["t"]["queued"] == T0 + minute * 60:
                    row["t"].update(first_step=T0 + 310 * 60 + 5, done=T0 + 311 * 60)
            rows.append({"job_id": -10 - minute, "class": "small", "repository": "o/other", "t": {
                "queued": T0 + (minute - 60) * 60, "first_step": T0 + minute * 60, "done": T0 + (minute + 1) * 60}})
        rows.append({"job_id": -2, "class": "medium", "t": {"queued": None, "first_step": None, "done": None}})
        return rows

    def live(self, rows, classes=REGULAR):
        """The report the guard writes while it watches those jobs."""
        jobs = stall_replay.JobHistory(rows, classes)

        def damage(status):
            view = jobs.view(self.clock())
            for kind in classes:
                status["queue"][kind]["oldest_unserved_s"] = view.waits[kind]
                for window in status["runner_health_windows"].values():
                    window[kind]["job_bound"] = view.bound[kind]

        self.drop_field = damage
        self.run_for(360 * 60)
        return self.report(), jobs

    def test_the_replay_and_the_live_report_agree_and_one_altered_input_is_printed(self):
        records, jobs = self.live(self.history())
        self.assertLess(jobs.view(T0 + 280 * 60).waits["small"] or 0, 60)  # the other repository's has waited 50 minutes
        cfg = stall_replay.config(REGULAR)
        replayed = stall_replay.replay(cfg, jobs.views())
        # Medium alone in the second hour, and again while only the other repository's small jobs start.
        self.assertEqual([r["class"] for r in replayed if r["event"] == "class_stuck"], ["medium", "medium"])
        self.assertEqual(len(stall_replay.cycles(replayed)), 1)
        problems, checked = stall_replay.disagreements(cfg, records, jobs)
        self.assertEqual(problems, [])
        self.assertGreater(checked, 70)

        ours = stall_replay.JobHistory([row for row in self.history() if "repository" not in row], REGULAR)
        self.assertEqual(len(stall_replay.cycles(stall_replay.replay(cfg, ours.views()))), 2)  # without its starts

        [index] = [n for n, record in enumerate(records) if record["event"] == "inputs"
                   and record["verdict"] == "stalled" and record["no_start_s"] > 1800][:1]
        records[index] = {**records[index], "waits": dict.fromkeys(REGULAR, 10.0)}
        self.settings()
        code, out = self.compare(records)
        self.assertEqual(code, 1)
        self.assertIn("verdict on its own numbers: live stalled, replay ok", out)
        self.assertIn("oldest wait, medium: live 10.0, replay", out)

    def settings(self, env="", **section):
        """The server's config.json and guard.env, where the guard reads them."""
        (self.tmp / "guard").mkdir(exist_ok=True)
        (self.tmp / "guard" / "guard.env").write_text(env)
        (self.tmp / "config.json").write_text(json.dumps({
            "repositories": ["o/r"], "github_app": {"app_id": 1, "private_key_path": "/k"},
            "webhook": {"secret_path": "/s", "port": 9999}, "route_guard": {"route_variables": ROUTES, **section}}))

    def compare(self, records, *options):
        report, timelines = self.tmp / "guard" / "stall-report.jsonl", self.tmp / "timelines.jsonl"
        for path, lines in ((report, records), (timelines, self.history())):
            path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = stall_replay.main(["compare", str(report), str(timelines), *options])
        return code, out.getvalue()

    def test_compare_replays_with_the_servers_own_settings_and_the_reports_classes(self):
        tuned = {"stall_wait_s": 900, "stall_no_start_s": 1200}
        self.guard = self.make(**tuned, stall_classes=("medium", "fast"), restore_after_s=900)
        self.guard.cfg = dataclasses.replace(self.guard.cfg, stall_repeat_s=60.0)
        records, _jobs = self.live(self.history(), ("medium", "fast"))
        self.assertTrue([record for record in records if record["event"] == "would_switch"])
        self.settings("# tuned\nGUARD_STALL_NO_START_S=1200\nGUARD_STALL_REPEAT_S='60'\n", stall_wait_s=900,
                      restore_after_s=900)
        code, out = self.compare(records)  # config.json and guard.env are found beside the report
        self.assertEqual((code, "classes medium, fast" in out), (0, True), out)
        self.settings()  # the defaults would not agree
        self.assertEqual(self.compare(records)[0], 1)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (self.tmp / "config.json").rename(elsewhere / "config.json")
        code, out = self.compare(records)
        self.assertEqual((code, "--config" in out), (2, True))  # never the defaults unasked
        self.assertEqual(self.compare(records, "--config", str(elsewhere / "config.json"))[0], 1)

    def test_compare_begins_where_the_reports_classes_last_changed(self):
        records, _jobs = self.live(self.history())
        self.settings()
        older = [{**record, "t": record["t"] - 86400, "waits": {"huge": 9.0}, "bound": {"huge": 0}} for record in records[:3]]
        code, out = self.compare(older + records)
        self.assertEqual((code, "3 earlier report lines are left out" in out), (0, True), out)

    def test_the_replay_takes_the_pressure_levels_and_overrides_of_a_config(self):
        self.settings("GUARD_STALL_CLASSES=small,large\n", stall_mode="act")
        path = self.tmp / "config.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "scheduler": {"dynamic_admission": {"io_full_recover": 3}}}))
        cfg, overridden = stall_replay.server_config(path)
        self.assertTrue(overridden)
        self.assertEqual((cfg.stall_mode, cfg.stall_classes, cfg.pressure_recover["io_full"]), ("report", ("small", "large"), 3.0))
        timelines = self.tmp / "timelines.jsonl"
        timelines.write_text("".join(json.dumps(row) + "\n" for row in self.history()))
        for options, classes in ((["--config", str(path)], "small, large"), ([], ", ".join(route_guard.STALL_CLASSES))):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(stall_replay.main(["jobs", str(timelines), *options]), 0)
            self.assertIn(f"classes {classes}\n", out.getvalue())

    def test_the_settings_line_names_the_overrides_file_or_says_there_is_none(self):
        records, _jobs = self.live(self.history())
        self.settings()
        config, env = self.tmp.resolve() / "config.json", self.tmp.resolve() / "guard" / "guard.env"
        self.assertIn(f"settings: {config} and {env}; classes", self.compare(records)[1])
        env.unlink()
        self.assertIn(f"settings: {config} ({env} not found); classes", self.compare(records)[1])

    def test_a_config_it_cannot_use_is_one_line_and_exit_2_never_a_disagreement(self):
        records, _jobs = self.live(self.history())
        self.settings()
        path = self.tmp / "config.json"
        good = json.loads(path.read_text())
        for text, said in ((None, "No such file"), ("{torn", "JSON"), ("[]", ""),
                           (json.dumps({**good, "route_guard": {}}), "route_variables"),
                           (json.dumps({k: v for k, v in good.items() if k != "github_app"}), "no 'github_app' in it")):
            with self.subTest(text and text[:20]):
                path.unlink(missing_ok=True)
                if text is not None:
                    path.write_text(text)
                for code, out in (self.compare(records, "--config", str(path)), self.jobs("--config", str(path))):
                    self.assertEqual((code, len(out.splitlines())), (2, 1), out)
                    self.assertTrue(out.startswith(f"cannot use {path}: ") and said in out, out)

    def jobs(self, *options):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = stall_replay.main(["jobs", str(self.tmp / "timelines.jsonl"), *options])
        return code, out.getvalue()

    def test_a_switch_only_one_side_has_is_a_disagreement(self):
        records, jobs = self.live(self.history())
        cfg = stall_replay.config(REGULAR)
        missing = [record for record in records if record["event"] != "would_switch"]
        self.assertEqual([(p["what"], p["live"]) for p in stall_replay.disagreements(cfg, missing, jobs)[0]],
                         [("switch", "no")])

    def test_holds_are_read_from_the_flips(self):
        path = self.tmp / "flips.jsonl"
        path.write_text("".join(json.dumps({"t": at, "direction": event}) + "\n" for at, event in (
            (10, "maintenance_hold"), (20, "maintenance_hold_released"), (300, "off"),
            (400, "maintenance_hold"), (500, "maintenance_hold_expired"))))
        holds = stall_replay.read_holds(path)
        self.assertEqual([stall_replay.held(holds, at, 210) for at in (15, 230, 231, 450, 501)],
                         ["maintenance_hold", "hold_grace", None, "maintenance_hold", None])

    def test_a_hold_logged_again_by_a_restarted_guard_keeps_its_first_start(self):
        logged = [(datetime.datetime(2026, 12, 17, 3, *at, tzinfo=PST).timestamp(), event) for at, event in (
            ((25, 27), "maintenance_hold"), ((38, 0), "maintenance_hold"), ((38, 33), "maintenance_hold_released"))]
        path = self.tmp / "flips.jsonl"
        path.write_text("".join(json.dumps({"t": at, "direction": event}) + "\n" for at, event in logged))
        [hold] = stall_replay.read_holds(path)
        self.assertEqual((hold.start, hold.end), (logged[0][0], logged[2][0]))


STUCK_JOB_STATUS = Path(__file__).with_name("route_guard.stuck-job-status.json")


class StuckJobTests(unittest.TestCase):
    """One medium job GitHub never handed to a runner, during settle pacing
    after the image refresh, turned every route off while medium served p90 2-3 s."""

    def cfg(self):
        return route_guard.Config(repo="o/r", app={}, root=Path("/nowhere"), status_url="x")

    def incident(self):
        """The live status shape, at the values of the 06:34:51 flip."""
        return json.loads(STUCK_JOB_STATUS.read_text())

    def judged(self, status):
        explained = {}
        verdict = route_guard.judge(self.cfg(), status, explained, {}, None)
        return verdict, explained

    def no_settle(self, status, age=None):
        """Admission's latest refusal is a settle older than the grace, or (age None) a resource one."""
        now = status["now"]
        if age is None:
            status["admission"]["last_refusal"] = list(status["admission"]["last_capacity_refusal"])
        else:
            status["admission"]["last_refusal"] = ["settle", now - age]
        return status

    def nothing_bound(self, status, kind="medium"):
        for window in status["runner_health_windows"].values():
            window[kind]["job_bound"] = 0
        return status

    def test_the_incident_status_trips_nothing_and_says_why(self):
        status = self.incident()
        (service, immediate), explained = self.judged(status)
        self.assertEqual((service, immediate), ([], []))
        self.assertEqual(explained["paced"], {"medium": "queued_unserved:medium:172s:settle"})
        self.assertEqual(explained["blocked"], {})  # pacing does not make the class full
        # Without the settle refusal, the class still served its other jobs promptly.
        (service, immediate), explained = self.judged(self.no_settle(self.incident()))
        self.assertEqual((service, immediate), ([], []))
        self.assertEqual(explained["paced"], {"medium": "queued_unserved:medium:172s:stranded"})

    def test_the_guard_keeps_the_routes_on_through_the_incident(self):
        clock, gh = Clock(), FakeGithub()
        healthy = self.incident()
        healthy["queue"]["medium"].update(unserved=0, oldest_unserved_s=None)
        current = {"status": healthy}

        def probe():
            return {**current["status"], "now": clock(), "reconcile": {"last_at": clock() - 10}}, None

        tmp = Path(tempfile.mkdtemp(prefix="guard-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cfg = route_guard.Config(repo="o/r", app={}, root=tmp, status_url="x", enabled=True, classes=("medium",),
                                 routes=dict(ROUTES))
        states = []
        guard = route_guard.Guard(cfg, route_guard.Variables("o/r", Token(), gh, routes=cfg.routes), clock=clock,
                                  scheduler_probe=probe, fcd_probe=lambda: None,
                                  public_probe=lambda: (False, "heartbeat_age=1s"))
        guard.save_state = states.append
        with mock.patch.object(route_guard, "log"):
            for _ in range(int(cfg.restore_after_s // 15) + 1):
                clock.advance(15)
                guard.tick()
            on = sorted(n for n, v in gh.vars.items() if n in ROUTES and v)
            self.assertEqual(on, MEDIUM_ROUTES)
            stuck = self.no_settle(self.incident())  # the settle grace runs out; the job stays stranded
            current["status"] = stuck
            for _ in range(40):  # ten minutes: the job sat until its run was cancelled at 06:53
                clock.advance(15)
                guard.tick()
        self.assertEqual(sorted(n for n, v in gh.vars.items() if n in ROUTES and v), MEDIUM_ROUTES)
        self.assertEqual((states[-1]["healthy"], states[-1]["full"]), (True, {}))
        self.assertEqual(states[-1]["capacity"], ["queued_unserved:medium:172s:stranded"])

    def test_a_class_that_binds_nothing_still_trips_without_a_refusal(self):
        status = self.nothing_bound(self.no_settle(self.incident()))
        status["admission"]["last_capacity_refusal"] = None
        status["admission"]["last_refusal"] = None
        (service, immediate), explained = self.judged(status)
        self.assertEqual(immediate, ["queued_unserved:medium:172s"])
        self.assertEqual(explained["paced"], {})

    def test_two_unserved_jobs_with_nothing_bound_trip_after_the_settle_grace(self):
        status = self.nothing_bound(self.no_settle(self.incident(), age=121.0))
        status["queue"]["medium"].update(queued=2, unserved=2)
        (service, immediate), explained = self.judged(status)
        self.assertEqual(immediate, ["queued_unserved:medium:172s"])
        # Inside the grace the same backlog is pacing.
        status["admission"]["last_refusal"] = ["settle", status["now"] - 120.0]
        self.assertEqual(self.judged(status)[0], ([], []))

    def test_settle_explains_a_wait_only_up_to_the_grace_past_the_threshold(self):
        status = self.nothing_bound(self.incident())
        for age, expected in ((210.0, []), (211.0, ["queued_unserved:medium:211s"])):
            with self.subTest(age=age):
                status["queue"]["medium"]["oldest_unserved_s"] = age
                self.assertEqual(self.judged(status)[0], ([], expected))

    def test_settle_explains_a_deep_burst_past_the_grace_while_the_class_binds(self):
        # 2026-12-21 20:52:46 UTC: a small burst paced by settle flipped every route at 214 s while small kept
        # starting jobs. Past the grace, pacing still explains the wait while the class binds jobs to runners.
        status = self.incident()
        status["queue"]["medium"].update(queued=40, unserved=40, oldest_unserved_s=214.0)
        status["latency_windows_by_class"]["600"]["medium"].update(p90=121.0)  # not stranded: a slow burst
        (service, immediate), explained = self.judged(status)
        self.assertEqual((service, immediate), ([], []))
        self.assertEqual(explained["paced"], {"medium": "queued_unserved:medium:214s:settle"})
        # A class that stopped binding is not pacing, and a settle older than the restore window explains nothing.
        self.assertEqual(self.judged(self.nothing_bound(status))[0], ([], ["queued_unserved:medium:214s"]))
        status = self.incident()
        status["queue"]["medium"].update(queued=40, unserved=40, oldest_unserved_s=214.0)
        status["latency_windows_by_class"]["600"]["medium"].update(p90=121.0)
        self.assertEqual(self.judged(self.no_settle(status, age=121.0))[0], ([], ["queued_unserved:medium:214s"]))

    def test_settle_counts_only_on_a_status_that_keeps_capacity_refusals_apart(self):
        # An older scheduler's last_refusal was its only refusal: today's 30 s window applies to settle there.
        status = self.nothing_bound(self.incident())
        del status["admission"]["last_capacity_refusal"]
        self.assertEqual(self.judged(status)[0], ([], ["queued_unserved:medium:172s"]))

    def test_a_stranded_job_needs_prompt_starts_and_more_binds_than_waiting_jobs(self):
        for name, change in {
            "slow p90": lambda s: s["latency_windows_by_class"]["600"]["medium"].update(p90=31.0),
            "no starts": lambda s: s["latency_windows_by_class"]["600"]["medium"].update(count=0, p90=None),
            "as many waiting as bound": lambda s: s["queue"]["medium"].update(
                unserved=s["runner_health_windows"]["300"]["medium"]["job_bound"]),
            "held for failures": lambda s: s["admission"]["runner_failure_hold"].update(medium=True),
            "older scheduler, no per-class waits": lambda s: s.pop("latency_windows_by_class"),
            "older scheduler, no runner health": lambda s: s.pop("runner_health_windows"),
            "older scheduler, no unserved count": lambda s: s["queue"]["medium"].pop("unserved"),
        }.items():
            with self.subTest(name):
                status = self.no_settle(self.incident())
                change(status)
                self.assertEqual(self.judged(status)[0], ([], ["queued_unserved:medium:172s"]))
        # Only the bound count of the never-online window counts, not a longer one.
        status = self.no_settle(self.incident())
        status["runner_health_windows"]["300"]["medium"]["job_bound"] = 1
        self.assertEqual(self.judged(status)[0], ([], ["queued_unserved:medium:172s"]))

    def test_without_the_capacity_argument_every_wait_is_health(self):
        self.assertEqual(route_guard.judge(self.cfg(), self.incident()), ([], ["queued_unserved:medium:172s"]))


if __name__ == "__main__":
    unittest.main()


MINT_FAILURE_STATUS = Path(__file__).with_name("route_guard.mint-failure-status.json")
SMALL_ON = ["RUNNER_LINUX_ARM_SMALL", "RUNNER_LINUX_X64_SMALL"]


class TransientMintFailureTests(unittest.TestCase):
    """Twice in one evening: one GitHub error minting a small runner put a 30 s backoff on a small class
    that admission was refusing for available_memory, so the guard saw it held, not full, and turned every route
    off for at least ten minutes. A backoff now holds a class only once its failures are sustained."""

    def cfg(self, **over):
        return route_guard.Config(repo="o/r", app={}, root=Path("/nowhere"), status_url="x", **over)

    def incident(self, moment):
        return json.loads(MINT_FAILURE_STATUS.read_text())[moment]

    def judged(self, status, **over):
        explained = {}
        verdict = route_guard.judge(self.cfg(**over), status, explained, {}, None)
        return verdict, explained

    @staticmethod
    def streak(status, count, since_ago=0.0, kind="small"):
        status["admission"]["failure_streak"][kind] = {"count": count, "since": status["now"] - since_ago}
        return status

    @staticmethod
    def legacy(status):
        """The status the installed scheduler serves: no failure_streak."""
        del status["admission"]["failure_streak"]
        return status

    def test_one_mint_failure_during_the_backlog_leaves_small_full(self):
        for moment, age in (("2026-12-02T21:01:42Z", 113), ("2026-12-02T21:24:47Z", 223)):
            with self.subTest(moment=moment):
                status = self.incident(moment)
                self.assertGreater(status["admission"]["blocked_until"]["small"], status["now"])  # the backoff
                (service, immediate), explained = self.judged(status)
                self.assertEqual((service, immediate), ([], []))
                self.assertEqual(explained["blocked"], {"small": f"queued_unserved:small:{age}s:available_memory"})
                self.assertEqual(route_guard.admission_view(status)[2], frozenset())

    def test_the_installed_scheduler_status_flips_exactly_as_it_did_that_night(self):
        # The guard's journal: decision off, reasons ["queued_unserved:small:113s"], then ["queued_unserved:small:223s"].
        for moment, age in (("2026-12-02T21:01:42Z", 113), ("2026-12-02T21:24:47Z", 223)):
            with self.subTest(moment=moment):
                status = self.legacy(self.incident(moment))
                self.assertEqual(route_guard.admission_view(status)[2], frozenset({"small"}))
                (service, immediate), explained = self.judged(status)
                self.assertEqual((service, immediate), ([], [f"queued_unserved:small:{age}s"]))
                self.assertNotIn("small", explained["blocked"])
                # Whatever the thresholds, a status without the field keeps today's rule.
                self.assertEqual(self.judged(status, failure_hold_streak=99, failure_hold_s=1e9)[0],
                                 ([], [f"queued_unserved:small:{age}s"]))

    def test_sustained_failures_still_hold_the_class_and_turn_the_routes_off(self):
        for name, count, since_ago in (("three in a row", 3, 5.0), ("seven in a row", 7, 60.0),
                                       ("two over two minutes", 2, 120.0)):
            with self.subTest(name):
                status = self.streak(self.incident("2026-12-02T21:01:42Z"), count, since_ago)
                self.assertEqual(route_guard.admission_view(status)[2], frozenset({"small"}))
                (service, immediate), explained = self.judged(status)
                self.assertEqual(immediate, ["queued_unserved:small:113s"])
                self.assertNotIn("small", explained["blocked"])
        # Two failures 119 s apart are not yet sustained.
        status = self.streak(self.incident("2026-12-02T21:01:42Z"), 2, 119.0)
        self.assertEqual(self.judged(status)[0], ([], []))

    def test_a_streak_without_a_backoff_holds_nothing(self):
        status = self.streak(self.incident("2026-12-02T21:01:42Z"), 9, 600.0)
        status["admission"]["blocked_until"]["small"] = status["now"] - 1.0  # the backoff has run out
        self.assertEqual(route_guard.admission_view(status)[2], frozenset())
        self.assertEqual(self.judged(status)[0], ([], []))

    def test_a_no_create_backoff_follows_the_same_rule(self):
        status = self.incident("2026-12-02T21:01:42Z")
        status["admission"]["blocked_until"]["small"] = 0.0
        status["admission"]["no_create_until"]["small"] = status["now"] + 2.0
        self.assertEqual(route_guard.admission_view(status)[2], frozenset())
        self.assertEqual(route_guard.admission_view(self.streak(status, 3))[2], frozenset({"small"}))

    def test_an_unreadable_streak_entry_counts_the_backoff_as_a_hold(self):
        for entry in (None, {}, {"count": "x", "since": None}, {"count": 1, "since": "x"}):
            with self.subTest(entry=entry):
                status = self.incident("2026-12-02T21:01:42Z")
                status["admission"]["failure_streak"]["small"] = entry
                self.assertEqual(route_guard.admission_view(status)[2], frozenset({"small"}))
        status = self.incident("2026-12-02T21:01:42Z")
        del status["admission"]["failure_streak"]["small"]
        self.assertEqual(route_guard.admission_view(status)[2], frozenset({"small"}))

    def test_a_failure_with_an_empty_queue_flips_nothing_either_way(self):
        for status in (self.incident("2026-12-02T21:01:42Z"),
                       self.streak(self.incident("2026-12-02T21:01:42Z"), 5, 300.0),
                       self.legacy(self.incident("2026-12-02T21:01:42Z"))):
            for queue in status["queue"].values():
                queue.update(queued=0, unserved=0, oldest_unserved_s=None, oldest_s=None)
            status["latency_windows"]["600"]["longest"] = [1.0] * 5  # nothing waited either
            self.assertEqual(self.judged(status)[0], ([], []))

    def guard(self, clock, gh, current, tmp):
        def probe():
            # The incident status, moved to the guard's clock.
            status = json.loads(json.dumps(current["status"]))
            shift = clock() - status["now"]
            admission = status["admission"]
            status["now"] += shift
            status["reconcile"]["last_at"] += shift
            for key in ("last_refusal", "last_capacity_refusal"):
                admission[key][1] += shift
            for key in ("blocked_until", "no_create_until"):
                admission[key] = {k: v + shift if v else v for k, v in admission[key].items()}
            for entry in (admission.get("failure_streak") or {}).values():
                if entry["since"] is not None:
                    entry["since"] += shift
            return status, None

        cfg = route_guard.Config(repo="o/r", app={}, root=tmp, status_url="x", enabled=True, classes=("small",),
                                 routes=dict(ROUTES))
        states = []
        guard = route_guard.Guard(cfg, route_guard.Variables("o/r", Token(), gh, routes=cfg.routes), clock=clock,
                                  scheduler_probe=probe, fcd_probe=lambda: None,
                                  public_probe=lambda: (False, "heartbeat_age=1s"))
        guard.save_state = states.append
        return guard, states

    def replay(self, moment, edit=lambda status: status, restart=False):
        """Arm the small routes on a drained queue, then serve the incident status for two minutes."""
        clock, gh = Clock(), FakeGithub()
        tmp = Path(tempfile.mkdtemp(prefix="guard-test-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        drained = self.incident(moment)
        for queue in drained["queue"].values():
            queue.update(queued=0, unserved=0, oldest_unserved_s=None)
        drained["admission"]["blocked_until"]["small"] = 0.0
        drained["admission"].get("failure_streak", {}).pop("small", None)
        drained["latency_windows"]["600"].update(p95=1.0, longest=[1.0] * 5)
        current = {"status": drained}
        guard, states = self.guard(clock, gh, current, tmp)
        with mock.patch.object(route_guard, "log"):
            for _ in range(int(guard.cfg.restore_after_s // 15) + 1):
                clock.advance(15)
                guard.tick()
            self.assertEqual(sorted(n for n, v in gh.vars.items() if n in ROUTES and v), SMALL_ON)
            current["status"] = edit(self.incident(moment))
            for i in range(8):
                if restart and i == 4:  # a guard restarted in the middle of the hold
                    guard, states = self.guard(clock, gh, current, tmp)
                clock.advance(15)
                guard.tick()
        return sorted(n for n, v in gh.vars.items() if n in ROUTES and v), states[-1]

    def test_the_guard_keeps_the_routes_on_through_both_flips(self):
        for moment in ("2026-12-02T21:01:42Z", "2026-12-02T21:24:47Z"):
            for restart in (False, True):
                with self.subTest(moment=moment, restart=restart):
                    on, state = self.replay(moment, restart=restart)
                    self.assertEqual(on, SMALL_ON)
                    self.assertEqual((state["healthy"], state["reasons"]), (True, []))
                    self.assertIn("small", state["full"])

    def test_the_guard_turns_the_routes_off_for_a_sustained_failure_or_an_installed_scheduler(self):
        for name, edit in (("three in a row", lambda status: self.streak(status, 3)),
                           ("installed scheduler", self.legacy)):
            for restart in (False, True):
                with self.subTest(name, restart=restart):
                    on, state = self.replay("2026-12-02T21:01:42Z", edit, restart)
                    self.assertEqual(on, [])
                    self.assertFalse(state["healthy"])
                    self.assertTrue(state["reasons"][0].startswith("queued_unserved:small:"))
