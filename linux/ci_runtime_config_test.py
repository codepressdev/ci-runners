"""ci_runtime_config.py and its readers: a deployment runs from its own config alone, new keys are checked, refusals
name themselves."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ci_classes  # noqa: E402
import ci_runtime_config as runtime  # noqa: E402
import route_guard  # noqa: E402
import scheduler  # noqa: E402

REPOSITORY = "acme/widgets"
SECOND = "acme/gadgets"
CLASSES = ("small", "medium", "large", "fast")
ROUTES = {
    "RUNNER_LINUX_X64_SMALL": "small", "RUNNER_LINUX_ARM_SMALL": "small",
    "RUNNER_LINUX_X64_MEDIUM": "medium", "RUNNER_LINUX_ARM_MEDIUM": "medium", "RUNNER_BACKEND_SLOW_ARM": "medium",
    "RUNNER_LINUX_X64_LARGE": "large", "RUNNER_LINUX_ARM_LARGE": "large",
    "RUNNER_LINUX_X64_FAST": "fast", "RUNNER_RELEASE_CLI_LINUX_ARM64": "medium",
}
# A full deployment's config: keys the example lacks, a router block with only wait_percentile, and a hand-set
# route_guard.classes of 7 with single variables.
DEPLOYMENT = {
    "v": 1, "repositories": [REPOSITORY], "memory_budget_gib": 464, "router": {"wait_percentile": 0.9},
    "admission": {"dynamic": {"classes": ["small", "medium", "large"]}}, "auto_retire_errors": True,
    "backend": "firecracker", "firecracker": {"image_sha256": "0" * 64}, "github_app": {"app_id": 1, "private_key_path": "/k"},
    "max_errored_slots": 4, "memory_charge_ratio": 0.25, "publish_heartbeat": False, "scheduler": {},
    "webhook": {"secret_path": "/s", "port": 8787},
    "route_guard": {"enabled": True, "route_variables": ROUTES, "classes": [
        "small", "RUNNER_LINUX_X64_MEDIUM", "RUNNER_LINUX_X64_LARGE", "fast", "RUNNER_LINUX_ARM_MEDIUM",
        "RUNNER_BACKEND_SLOW_ARM", "RUNNER_RELEASE_CLI_LINUX_ARM64",
    ]},
}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for module in (scheduler, route_guard):
            patcher = mock.patch.object(module, "log", lambda *args, **fields: None)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, raw, name="config.json"):
        path = self.root / name
        path.write_text(json.dumps(raw))
        return path

    def assert_refused(self, code, call, *args, **kwargs):
        with self.assertRaises(ValueError) as refused:
            call(*args, **kwargs)
        self.assertEqual(getattr(refused.exception, "code", None) or str(refused.exception).split(":")[0], code)
        self.assertTrue(str(refused.exception).startswith(code + ": "), str(refused.exception))
        return refused.exception


class NoDeploymentDefaults(Base):
    """The loader assumes no deployment: no repository, public URL, route variables or remote-host settings."""

    def test_the_module_has_no_deployment_defaults(self):
        for name in ("DEFAULT_REPOSITORY", "DEFAULT_REPOSITORIES", "DEFAULT_PUBLIC_URL", "DEFAULT_ROUTE_VARIABLES",
                     "remote_hosts"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(runtime, name))
        self.assertEqual(scheduler.Config(repo="x/y", app={}, secret_path="s", root=self.root).repositories, ())

    def test_a_config_without_repositories_is_refused_by_name_at_load(self):
        # Negative: a config without `repositories` -> a named error at load, in every reader.
        for raw in ({}, {"repo": REPOSITORY}, {key: value for key, value in DEPLOYMENT.items() if key != "repositories"}):
            with self.subTest(raw=sorted(raw)):
                self.assert_refused("missing_repositories", runtime.repositories, raw)
                path = self.write(raw)
                self.assert_refused("missing_repositories", scheduler.load_config, path, env={}, root=self.root)
                self.assert_refused("missing_repositories", route_guard.load_config, path, env={}, root=self.root)
                self.assert_refused("missing_repositories", runtime.configured_repository, path)

    def test_unset_optional_keys_turn_their_feature_off(self):
        raw = {"repositories": [REPOSITORY]}
        self.assertIsNone(runtime.public_url(raw))
        self.assertEqual(runtime.route_guard(raw), (CLASSES, {}))
        self.assertEqual(runtime.offhost_extra_routes(raw), {})
        self.assertEqual(runtime.plugins(raw), [])
        self.assertEqual(runtime.plugin_providers(raw), frozenset())
        self.assertIsNone(runtime.scorecard_path(raw, self.root))
        self.assertIsNone(runtime.router_audience(raw))

    def test_the_checked_in_configs_load_without_changing(self):
        for name in ("config.json", "ci_classes.live-config.json"):
            if not (HERE / name).exists():
                continue  # the live config is not in the public tree
            with self.subTest(config=name):
                raw = json.loads((HERE / name).read_text())
                before = json.dumps(raw, sort_keys=True)
                self.assertEqual(runtime.repositories(raw), (REPOSITORY,))
                self.assertEqual(runtime.git_mirror(raw), {REPOSITORY: "https://github.com/acme/widgets.git"})
                self.assertEqual(json.dumps(raw, sort_keys=True), before)  # read, never normalized

    def test_the_scheduler_and_the_guard_read_a_full_config_unchanged(self):
        path = self.write(DEPLOYMENT)
        before = path.read_bytes()
        cfg = scheduler.load_config(path, env={}, root=self.root)
        self.assertEqual((cfg.repo, cfg.repositories), (REPOSITORY, (REPOSITORY,)))
        guard = route_guard.load_config(path, env={}, root=self.root)
        self.assertEqual((guard.repo, guard.known_classes, guard.routes), (REPOSITORY, CLASSES, ROUTES))
        self.assertEqual(guard.classes, tuple(DEPLOYMENT["route_guard"]["classes"]))  # the enabled list, unchanged
        self.assertEqual(path.read_bytes(), before)


class RouterIdentity(Base):
    """The /place token audience is the deployment's own, and a repository may pin GitHub's numeric ids."""

    def test_the_audience_has_no_default_and_is_read_from_router_oidc(self):
        self.assertIsNone(runtime.router_audience({}))
        self.assertIsNone(runtime.router_audience(DEPLOYMENT))  # today's configs name none: /place refused until set
        self.assertEqual(runtime.router_audience({"router_oidc": {"audience": "acme-ci"}}), "acme-ci")
        for raw in ({"router_oidc": "acme-ci"}, {"router_oidc": []}):
            with self.subTest(raw=raw):
                self.assert_refused("invalid_router_oidc", runtime.router_audience, raw)
        for audience in ("", " ", "a b", 7, ["acme-ci"], "x" * 257):
            with self.subTest(audience=audience):
                self.assert_refused("invalid_router_audience", runtime.router_audience,
                                    {"router_oidc": {"audience": audience}})

    def test_repository_ids_are_read_from_object_entries_and_strings_have_none(self):
        raw = {"repositories": [
            {"repository": "a/b", "repository_id": 11, "repository_owner_id": 22},
            {"repository": "c/d", "repository_id": 33},
            "e/f",
            {"repository": "g/h", "priority": 1},
        ]}
        self.assertEqual(runtime.repositories(raw), ("a/b", "c/d", "e/f", "g/h"))
        self.assertEqual(runtime.repository_identities(raw), {
            "a/b": {"repository_id": "11", "repository_owner_id": "22"},
            "c/d": {"repository_id": "33", "repository_owner_id": None},
        })
        self.assertEqual(runtime.repository_identities(DEPLOYMENT), {})
        for entry in ({"repository": "a/b", "repository_id": 0}, {"repository": "a/b", "repository_id": "11"},
                      {"repository": "a/b", "repository_id": True}, {"repository": "a/b", "repository_owner_id": 22},
                      {"repository": "a/b", "repository_id": 11, "repository_owner_id": -1}):
            with self.subTest(entry=entry):
                self.assert_refused("invalid_repository_id", runtime.repositories, {"repositories": [entry]})

    def test_the_scheduler_reads_both_and_a_refused_audience_is_unset(self):
        path = self.write({**DEPLOYMENT, "router_oidc": {"audience": "acme-ci"}, "repositories": [
            {"repository": REPOSITORY, "repository_id": 11, "repository_owner_id": 22}]})
        cfg = scheduler.load_config(path, env={}, root=self.root)
        self.assertEqual(cfg.router_audience, "acme-ci")
        self.assertEqual(cfg.repository_identities,
                         {REPOSITORY: {"repository_id": "11", "repository_owner_id": "22"}})
        cfg = scheduler.load_config(self.write({**DEPLOYMENT, "router_oidc": {"audience": "a b"}}), env={}, root=self.root)
        self.assertEqual((cfg.router_audience, cfg.repository_identities), (None, {}))
        self.assertIsNone(scheduler.load_config(self.write(DEPLOYMENT), env={}, root=self.root).router_audience)


class Repositories(Base):
    def test_repositories_and_the_legacy_repo(self):
        self.assertEqual(runtime.repositories({"repositories": ["a/b", "c/d"]}), ("a/b", "c/d"))
        self.assertEqual(runtime.repositories({"repo": "a/b", "repositories": ["a/b", "c/d"]}), ("a/b", "c/d"))
        self.assert_refused("missing_repositories", runtime.repositories, {})
        self.assert_refused("missing_repositories", runtime.repositories, {"repo": "a/b"})
        for raw in ({"repo": "nope", "repositories": ["a/b"]}, {"repositories": []}, {"repositories": "a/b"}, {"repositories": ["a/b", "a/b"]},
                    {"repositories": ["a/b", "x y/z"]}, {"repo": 7, "repositories": ["a/b"]}):
            with self.subTest(raw=raw):
                self.assert_refused("invalid_repository", runtime.repositories, raw)

    def test_a_repo_that_disagrees_with_repositories_is_refused_by_name_and_the_services_do_not_start(self):
        raw = {**DEPLOYMENT, "repo": "a/b", "repositories": ["c/d"]}
        self.assert_refused("repository_conflict", runtime.repositories, raw)
        path = self.write(raw)
        self.assert_refused("repository_conflict", route_guard.load_config, path, env={}, root=self.root)
        # As for an invalid `repo` today: the scheduler refuses to start rather than serve a repository nobody chose.
        self.assert_refused("repository_conflict", scheduler.load_config, path, env={}, root=self.root)

    def test_a_second_repository_reaches_the_scheduler_and_the_guard_owns_the_first(self):
        path = self.write({**DEPLOYMENT, "repositories": [REPOSITORY, SECOND]})
        cfg = scheduler.load_config(path, env={}, root=self.root)
        self.assertEqual((cfg.repo, cfg.repositories), (REPOSITORY, (REPOSITORY, SECOND)))
        self.assertEqual(route_guard.load_config(path, env={}, root=self.root).repo, REPOSITORY)

    def test_a_repository_entry_may_set_its_priority_and_max_vms(self):
        # A config without the fields loads as before and serves the primary first, the rest by age.
        template = SECOND
        plain = {**DEPLOYMENT, "repositories": [REPOSITORY, template]}
        self.assertEqual(runtime.repository_policies(plain), ({REPOSITORY: 1, template: 0}, {}))
        self.assertEqual(runtime.repository_policies(DEPLOYMENT), ({REPOSITORY: 1}, {}))
        entry = {"repository": template, "priority": -10, "max_vms": {"small": 12}, "hosted": False}
        raw = {**DEPLOYMENT, "repositories": [REPOSITORY, entry]}
        self.assertEqual(runtime.repositories(raw), (REPOSITORY, template))
        self.assertEqual(runtime.repository_policies(raw), ({REPOSITORY: 1, template: -10}, {template: {"small": 12}}))
        path = self.write(raw)
        cfg = scheduler.load_config(path, env={}, root=self.root)
        self.assertEqual((cfg.repositories, cfg.repository_priority, cfg.repository_max_vms, cfg.repository_hosted_off),
                         ((REPOSITORY, template), {REPOSITORY: 1, template: -10}, {template: {"small": 12}},
                          (template,)))
        self.assertEqual(runtime.repository_hosted_off(plain), ())
        # `min_vms` is a per-class floor, clamped to max_vms; a config without it has none.
        self.assertEqual((runtime.repository_floors(plain), cfg.repository_min_vms), ({}, {}))
        floored = {**entry, "min_vms": {"small": 2, "medium": 1, "large": 0}}
        floored_raw = {**DEPLOYMENT, "repositories": [REPOSITORY, floored]}
        self.assertEqual(runtime.repository_floors(floored_raw), {template: {"small": 2, "medium": 1}})
        self.assertEqual(runtime.repository_floors({"repositories": [REPOSITORY, {**floored, "max_vms": {"small": 1}}]}),
                         {template: {"small": 1, "medium": 1}})
        self.assertEqual(scheduler.load_config(self.write(floored_raw), env={}, root=self.root).repository_min_vms,
                         {template: {"small": 2, "medium": 1}})
        self.assertEqual(scheduler.load_config(self.write(plain), env={}, root=self.root).repository_hosted_off, ())
        self.assertEqual(route_guard.load_config(path, env={}, root=self.root).repo, REPOSITORY)
        self.assertEqual(runtime.git_mirror(raw), {REPOSITORY: runtime.github_url(REPOSITORY),
                                                   template: runtime.github_url(template)})
        # The primary may set its own; an object entry may be the primary.
        self.assertEqual(runtime.repository_policies({"repositories": [{"repository": "a/b", "priority": -5}, "c/d"]})[0],
                         {"a/b": -5, "c/d": 0})
        for code, bad in (
            ("invalid_repository", {"priority": 1}),
            ("invalid_repository", {"repository": template, "prio": 1}),
            ("invalid_repository_priority", {"repository": template, "priority": "low"}),
            ("invalid_repository_priority", {"repository": template, "priority": True}),
            ("invalid_repository_priority", {"repository": template, "priority": 5000}),
            ("invalid_repository_max_vms", {"repository": template, "max_vms": 3}),
            ("invalid_repository_max_vms", {"repository": template, "max_vms": {"small": 0}}),
            ("invalid_repository_max_vms", {"repository": template, "max_vms": {"Small": 2}}),
            ("invalid_repository_max_vms", {"repository": template, "max_vms": {"small": 1.5}}),
            ("invalid_repository_min_vms", {"repository": template, "min_vms": 2}),
            ("invalid_repository_min_vms", {"repository": template, "min_vms": {"small": -1}}),
            ("invalid_repository_min_vms", {"repository": template, "min_vms": {"small": 1.5}}),
            ("invalid_repository_min_vms", {"repository": template, "min_vms": {"small": True}}),
            ("invalid_repository_min_vms", {"repository": template, "min_vms": {"Small": 2}}),
            ("invalid_repository_hosted", {"repository": template, "hosted": "false"}),
            ("invalid_repository_hosted", {"repository": template, "hosted": 0}),
        ):
            with self.subTest(entry=bad):
                self.assert_refused(code, runtime.repositories, {"repositories": [REPOSITORY, bad]})
                self.assert_refused(code, scheduler.load_config, self.write({**DEPLOYMENT, "repositories": [REPOSITORY, bad]}),
                                    env={}, root=self.root)
        self.assert_refused("invalid_repository", runtime.repositories,
                            {"repositories": [REPOSITORY, {"repository": REPOSITORY}]})  # twice

    def test_configured_repository_for_the_clis(self):
        self.assert_refused("missing_config", runtime.configured_repository, self.root / "missing.json")
        path = self.write({"repositories": ["a/b", "c/d"]})
        self.assertEqual(runtime.configured_repository(path), "a/b")
        self.assertEqual(runtime.configured_repository(env={runtime.CONFIG_ENV: str(path)}), "a/b")
        self.assert_refused("repository_conflict", runtime.configured_repository,
                            self.write({"repo": "x/y", "repositories": ["a/b"]}, "conflict.json"))
        done = subprocess.run([sys.executable, "-I", str(HERE / "ci_runtime_config.py"), "repository", "--config", str(path)],
                              capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout, "a/b\n")


class PriorityRoom(Base):
    """`admission.priority_room`, true by default; false is the rollback. Anything else is refused at load."""

    def test_default_true_false_and_refused_values(self):
        self.assertTrue(runtime.priority_room(DEPLOYMENT))
        self.assertTrue(runtime.priority_room({"admission": {"dynamic": {"classes": ["small"]}}}))
        self.assertFalse(runtime.priority_room({"admission": {"priority_room": False}}))
        for value in ("false", 0, None, [True]):
            with self.subTest(value=value):
                self.assert_refused("invalid_priority_room", runtime.priority_room, {"admission": {"priority_room": value}})
        self.assert_refused("invalid_admission", runtime.priority_room, {"admission": ["priority_room"]})
        self.assertTrue(scheduler.load_config(self.write(DEPLOYMENT), env={}, root=self.root).priority_room)
        off = {**DEPLOYMENT, "admission": {"priority_room": False, "dynamic": {"classes": ["small"]}}}
        cfg = scheduler.load_config(self.write(off), env={"SCHED_PRIORITY_ROOM": "1"}, root=self.root)
        self.assertEqual((cfg.priority_room, cfg.dynamic_classes, cfg.priority_room_max_wait_s), (False, ["small"], 900.0))
        with self.assertRaisesRegex(ValueError, "invalid_priority_room"):
            scheduler.load_config(self.write({**DEPLOYMENT, "admission": {"priority_room": "no"}}), env={}, root=self.root)
        window = scheduler.load_config(self.write(DEPLOYMENT), env={"SCHED_PRIORITY_ROOM_MAX_WAIT_S": "60"}, root=self.root)
        self.assertEqual(window.priority_room_max_wait_s, 60.0)
        with self.assertRaisesRegex(ValueError, "priority_room_max_wait_s"):
            scheduler.load_config(self.write(DEPLOYMENT), env={"SCHED_PRIORITY_ROOM_MAX_WAIT_S": "-1"}, root=self.root)


class RouteGuardKeys(Base):
    def test_explicit_route_variables_and_known_classes_drive_the_guard(self):
        raw = {**DEPLOYMENT, "route_guard": {"enabled": True, "classes": ["RUNNER_X"],
                                              "known_classes": ["small", "medium"], "route_variables": {"RUNNER_X": "small", "RUNNER_Y": "medium"}}}
        guard = route_guard.load_config(self.write(raw), env={}, root=self.root)
        self.assertEqual((guard.known_classes, guard.routes), (("small", "medium"), {"RUNNER_X": "small", "RUNNER_Y": "medium"}))
        self.assertEqual(route_guard.unknown_capacity(guard.known_classes).busy, frozenset({"small", "medium"}))

    def test_a_route_variable_naming_an_unknown_class_is_refused_and_the_guard_does_not_start(self):
        for section, code in (
            ({"route_variables": {"RUNNER_X": "huge"}}, "unknown_route_class"),
            ({"known_classes": ["small"], "route_variables": {"RUNNER_X": "medium"}}, "unknown_route_class"),
            ({"known_classes": ["small", "macos-arm64"]}, "unknown_route_class"),  # not in the class registry
            ({"route_variables": {"runner_x": "small"}}, "invalid_route_variables"),
            ({"route_variables": {}}, "invalid_route_variables"),
            ({"known_classes": []}, "invalid_known_classes"),
            ({"known_classes": ["small", "small"]}, "invalid_known_classes"),
        ):
            with self.subTest(section=section):
                raw = {**DEPLOYMENT, "route_guard": {**DEPLOYMENT["route_guard"], "classes": ["small"], **section}}
                self.assert_refused(code, runtime.route_guard, raw)
                self.assert_refused(code, route_guard.load_config, self.write(raw), env={}, root=self.root)

    def test_a_guard_without_route_variables_owns_no_route_and_does_not_start(self):
        raw = {**DEPLOYMENT, "route_guard": {"enabled": True}}
        self.assertEqual(runtime.route_guard(raw), (CLASSES, {}))
        self.assert_refused("missing_route_variables", route_guard.load_config, self.write(raw), env={}, root=self.root)

    def test_the_enabled_list_may_only_name_known_classes_or_configured_variables(self):
        raw = {**DEPLOYMENT, "route_guard": {"classes": ["medium"], "known_classes": ["small"],
                                              "route_variables": {"RUNNER_X": "small"}}}
        with self.assertRaises(ValueError):
            route_guard.load_config(self.write(raw), env={}, root=self.root)

    def test_the_scheduler_keeps_its_last_good_registry_when_the_guard_keys_and_classes_are_refused(self):
        (self.root / "sched").mkdir()
        ci_classes.write_last_good(self.root / "sched" / ci_classes.LAST_GOOD, ci_classes.DEFAULT)
        raw = {**DEPLOYMENT, "classes": [{"name": "small", "provider": "nowhere"}],
               "route_guard": {"classes": ["small"], "route_variables": {"RUNNER_X": "huge"}}}
        path = self.write(raw)
        cfg = scheduler.load_config(path, env={}, root=self.root)
        self.assertEqual(cfg.classes, ci_classes.DEFAULT)
        self.assertIn("unknown provider", cfg.classes_refused)
        self.assert_refused("unknown_route_class", route_guard.load_config, path, env={}, root=self.root)

    def test_public_url(self):
        self.assertEqual(runtime.public_url({"public_url": "https://ci.example.com/"}), "https://ci.example.com")
        for value in ("ci.example.com", "ftp://x", 7, "https://"):
            with self.subTest(value=value):
                self.assert_refused("invalid_public_url", runtime.public_url, {"public_url": value})
        path = self.write({**DEPLOYMENT, "public_url": "https://ci.example.com"})
        self.assertEqual(route_guard.load_config(path, env={}, root=self.root).public_url, "https://ci.example.com")
        path = self.write({**DEPLOYMENT, "public_url": "https://ci.example.com",
                           "route_guard": {"public_url": "https://guard.example.com/", "route_variables": ROUTES}})
        self.assertEqual(route_guard.load_config(path, env={}, root=self.root).public_url, "https://guard.example.com")

    def test_webhook(self):
        self.assertEqual(runtime.webhook({}), (None, runtime.DEFAULT_LISTENER_PORT))  # unset: polling mode
        self.assertEqual(runtime.webhook({"webhook": None}), (None, 8787))
        self.assertEqual(runtime.webhook({"webhook": {"secret_path": "/s"}}), ("/s", 8787))
        self.assertEqual(runtime.webhook({"webhook": {"secret_path": "/s", "port": 9999}}), ("/s", 9999))
        for value in ({}, {"port": 9999}, {"secret_path": ""}, {"secret_path": 7}, "/s"):
            with self.subTest(value=value):
                self.assert_refused("invalid_webhook", runtime.webhook, {"webhook": value})


class GitMirror(Base):
    def test_git_mirror_defaults_to_each_repository_from_github_and_accepts_its_own_map(self):
        raw = {"repositories": [REPOSITORY, SECOND]}
        self.assertEqual(runtime.git_mirror(raw), {
            REPOSITORY: "https://github.com/acme/widgets.git",
            SECOND: "https://github.com/acme/gadgets.git",
        })
        self.assertEqual(runtime.git_mirror({**raw, "git_mirror": {"repositories": {"a/b": "/srv/b.git"}}}), {"a/b": "/srv/b.git"})
        for section in ({"repositories": []}, {"repositories": {"nope": "u"}}, {"repositories": {"a/b": ""}}, []):
            with self.subTest(section=section):
                self.assert_refused("invalid_git_mirror", runtime.git_mirror, {**raw, "git_mirror": section})

    def test_the_mirror_reads_names_only_and_survives_a_per_repository_key_it_does_not_know(self):
        # A copy of this module from before `min_vms` once refused a newer config and the mirror stayed down. An older
        # module is this one without the key in POLICY_KEYS; `future_key` is one no version knows.
        mirrored = {REPOSITORY: runtime.github_url(REPOSITORY), SECOND: runtime.github_url(SECOND)}
        for label, entry, policy_keys in (
            ("min_vms, to a module from before it", {"repository": SECOND, "min_vms": {"medium": 2}},
             tuple(key for key in runtime.POLICY_KEYS if key != "min_vms")),
            ("future_key", {"repository": SECOND, "priority": -10, "future_key": {"x": 1}}, runtime.POLICY_KEYS),
        ):
            raw = {**DEPLOYMENT, "repositories": [REPOSITORY, entry]}
            with self.subTest(label), mock.patch.object(runtime, "POLICY_KEYS", policy_keys):
                self.assertEqual(runtime.git_mirror(raw, lenient=True), mirrored)
                self.assertEqual(runtime.repositories(raw, lenient=True), (REPOSITORY, SECOND))
                self.assertEqual(runtime.unknown_repository_keys(raw), ["min_vms" if "min_vms" in entry else "future_key"])
                # The readers that apply policy stay strict: the same config is refused by name, as before.
                self.assert_refused("invalid_repository", runtime.git_mirror, raw)
                self.assert_refused("invalid_repository", runtime.repositories, raw)
                self.assert_refused("invalid_repository", scheduler.load_config, self.write(raw), env={}, root=self.root)
                self.assert_refused("invalid_repository", route_guard.load_config, self.write(raw), env={}, root=self.root)
        self.assertEqual(runtime.unknown_repository_keys(DEPLOYMENT), [])
        self.assertEqual(runtime.unknown_repository_keys({"repositories": [REPOSITORY, {"repository": SECOND, "min_vms": {}}]}), [])
        # The package's GitHub ids are keys this version knows: not reported as ignored.
        self.assertEqual(runtime.unknown_repository_keys(
            {"repositories": [{"repository": REPOSITORY, "repository_id": 7, "repository_owner_id": 8}]}), [])

    def test_the_scheduler_compares_the_mirror_copy_in_the_configured_hostcache_directory(self):
        # /status reads the git mirror's ci_runtime_config.py from the deployment's `hostcache_libexec` (ci_names.py).
        self.assertEqual(scheduler.load_config(self.write({**DEPLOYMENT, "name_prefix": "acme"}), env={}, root=self.root)
                         .hostcache_libexec, "/usr/local/libexec/acme-hostcache")
        moved = {**DEPLOYMENT, "names": {"hostcache_libexec": "/opt/acme/hostcache"}}
        self.assertEqual(scheduler.load_config(self.write(moved), env={}, root=self.root).hostcache_libexec, "/opt/acme/hostcache")

    def test_the_mirror_skips_malformed_policy_values_that_the_scheduler_still_refuses_with_its_codes(self):
        # The mirror applies no policy, so it does not judge one: a bad priority must not take guests' checkouts down
        # too. The scheduler, which applies it, refuses the config with its own code and does not start.
        for code, bad in (
            ("invalid_repository_priority", {"repository": SECOND, "priority": "low"}),
            ("invalid_repository_max_vms", {"repository": SECOND, "max_vms": 3}),
            ("invalid_repository_min_vms", {"repository": SECOND, "min_vms": {"small": -1}}),
            ("invalid_repository_hosted", {"repository": SECOND, "hosted": "false"}),
            ("invalid_repository_id", {"repository": SECOND, "repository_id": "seven"}),
        ):
            raw = {**DEPLOYMENT, "repositories": [REPOSITORY, bad]}
            with self.subTest(entry=bad):
                self.assertEqual(runtime.git_mirror(raw, lenient=True),
                                 {REPOSITORY: runtime.github_url(REPOSITORY), SECOND: runtime.github_url(SECOND)})
                self.assert_refused(code, runtime.repositories, raw)
                self.assert_refused(code, scheduler.load_config, self.write(raw), env={}, root=self.root)
        # A name is what the mirror needs: a bad or missing one, or one listed twice, is refused on both paths.
        for raw in ({"repositories": [REPOSITORY, {"priority": 1}]}, {"repositories": [REPOSITORY, {"repository": "x y/z"}]},
                    {"repositories": [REPOSITORY, "nope"]}, {"repositories": [REPOSITORY, {"repository": REPOSITORY}]},
                    {"repositories": []}):
            with self.subTest(raw=raw):
                self.assert_refused("invalid_repository", runtime.git_mirror, raw, lenient=True)
                self.assert_refused("invalid_repository", runtime.git_mirror, raw)
        self.assert_refused("repository_conflict", runtime.git_mirror, {"repo": "a/b", "repositories": [{"repository": "c/d"}]}, lenient=True)
        self.assert_refused("missing_repositories", runtime.git_mirror, {"repo": "a/b"}, lenient=True)



class Extensions(Base):
    def test_plugins_are_read_in_order_and_refused_by_name(self):
        raw = {"providers": {"plugins": [
            {"module": "acme_hosts", "path": "/opt/acme", "provider": "remote", "settings": {"issuer": "https://example.com"}},
            {"module": "pkg.other", "provider": "other"},
        ]}}
        self.assertEqual(runtime.plugins(raw), [
            {"module": "acme_hosts", "path": "/opt/acme", "provider": "remote", "settings": {"issuer": "https://example.com"}},
            {"module": "pkg.other", "path": None, "provider": "other", "settings": {}},
        ])
        self.assertEqual(runtime.plugin_providers(raw), frozenset({"remote", "other"}))
        for providers, code in (
            ([], "invalid_providers"),
            ({"plugins": {}}, "invalid_plugin"),
            ({"plugins": ["acme_hosts"]}, "invalid_plugin"),
            ({"plugins": [{"module": "a-b", "provider": "remote"}]}, "invalid_plugin"),
            ({"plugins": [{"module": "a", "provider": "local"}]}, "invalid_plugin"),
            ({"plugins": [{"module": "a", "provider": "remote", "path": "relative"}]}, "invalid_plugin"),
            ({"plugins": [{"module": "a", "provider": "remote", "settings": []}]}, "invalid_plugin"),
            ({"plugins": [{"module": "a", "provider": "remote", "extra": 1}]}, "invalid_plugin"),
            ({"plugins": [{"module": "a", "provider": "r"}, {"module": "b", "provider": "r"}]}, "invalid_plugin"),
        ):
            with self.subTest(providers=providers):
                self.assert_refused(code, runtime.plugins, {"providers": providers})
                self.assertEqual(runtime.plugin_providers({"providers": providers}), frozenset())

    def test_a_class_may_use_only_local_or_a_plugin_provider(self):
        remote = {"name": "arm", "provider": "remote", "labels": ["self-hosted", "Linux", "ARM64", "acme-arm"]}
        with self.assertRaisesRegex(ValueError, "unknown provider"):
            ci_classes.from_config({"classes": [{"name": "small"}, remote]})
        registry = ci_classes.from_config({"classes": [{"name": "small"}, remote],
                                           "providers": {"plugins": [{"module": "acme_hosts", "provider": "remote"}]}})
        self.assertEqual(registry.providers(), ("local", "remote"))

    def test_scorecard_path(self):
        self.assertIsNone(runtime.scorecard_path({"scorecard": {}}, self.root))
        self.assertEqual(runtime.scorecard_path({"scorecard": {"path": "scorecard/scorecard.json"}}, self.root),
                         self.root / "scorecard" / "scorecard.json")
        self.assertEqual(runtime.scorecard_path({"scorecard": {"path": "/srv/card.json"}}, self.root), Path("/srv/card.json"))
        for section in ([], {"path": ""}, {"path": 7}):
            with self.subTest(section=section):
                self.assert_refused("invalid_scorecard", runtime.scorecard_path, {"scorecard": section}, self.root)

    def test_offhost_extra_routes(self):
        self.assertEqual(runtime.offhost_extra_routes({"route_guard": {"offhost_extra_routes": {"RUNNER_X": "lite"}}}),
                         {"RUNNER_X": "lite"})
        for extra in ([], {"runner_x": "lite"}, {"RUNNER_X": "Lite"}, {"RUNNER_X": 1}):
            with self.subTest(extra=extra):
                self.assert_refused("invalid_route_variables", runtime.offhost_extra_routes,
                                    {"route_guard": {"offhost_extra_routes": extra}})


class HostMode(Base):
    """host.mode: a deployment whose classes all belong to a plugin provider is controller-only, and a host.mode that
    contradicts the classes is refused at load by name, by every loader."""

    PLUGINS = {"providers": {"plugins": [{"module": "spot_fleet", "provider": "spot"}]}}
    SPOT = {"name": "spot-x", "provider": "spot", "labels": ["self-hosted", "Linux", "X64", "spot-pool-x"]}

    def test_the_classes_decide_when_host_mode_is_unset(self):
        self.assertEqual(runtime.host_mode({}), "pool")  # the four local default classes
        self.assertEqual(runtime.host_mode({**self.PLUGINS, "classes": [{"name": "small"}, self.SPOT]}), "pool")
        self.assertEqual(runtime.host_mode({**self.PLUGINS, "classes": [self.SPOT]}), "controller")
        self.assertTrue(runtime.controller_only({**self.PLUGINS, "classes": [self.SPOT]}))
        self.assertEqual(runtime.host_mode({**self.PLUGINS, "classes": [self.SPOT], "host": {"mode": "controller"}}),
                         "controller")
        self.assertEqual(runtime.host_mode({"host": {"mode": "pool"}}), "pool")
        self.assertEqual(runtime.host_mode({"host": {"mode": "controller"}}, local_classes=()), "controller")

    def test_a_contradiction_is_refused_with_its_code(self):
        for raw, code in (({"host": {"mode": "controller"}}, "controller_mode_local_class"),
                          ({**self.PLUGINS, "host": {"mode": "controller"}, "classes": [{"name": "small"}, self.SPOT]},
                           "controller_mode_local_class"),
                          ({**self.PLUGINS, "host": {"mode": "pool"}, "classes": [self.SPOT]},
                           "pool_mode_without_local_class"),
                          ({"host": {"mode": "edge"}}, "invalid_host_mode")):
            with self.subTest(code=code):
                self.assert_refused(code, runtime.host_mode, raw)

    def test_every_loader_refuses_a_controller_mode_beside_a_local_class(self):
        raw = {"repositories": [REPOSITORY], "github_app": {"app_id": 1, "private_key_path": "/k"},
               "webhook": {"secret_path": "/s"}, "route_guard": {"route_variables": {"RUNNER_X": "small"}},
               "host": {"mode": "controller"}}
        path = self.write(raw)
        self.assert_refused("controller_mode_local_class", scheduler.load_config, path, env={}, root=self.root)
        self.assert_refused("controller_mode_local_class", route_guard.load_config, path, env={}, root=self.root)

    def test_host_settings_accept_the_key_and_ignore_it(self):
        import host_settings

        self.assertEqual(host_settings.settings({"host": {"mode": "controller"}}), host_settings.settings({}))


class GuestAgent(unittest.TestCase):
    def test_the_guest_agent_has_no_repository_of_its_own(self):
        # A mirror without a list is taken to serve the repository the runner was minted for, which its JIT config
        # names (firecracker_guest_agent_test checks that).
        import firecracker_guest_agent
        self.assertFalse(hasattr(firecracker_guest_agent, "LEGACY_MIRROR_REPOSITORIES"))
        self.assertEqual(firecracker_guest_agent.mirror_repositories.__defaults__[-1], ())


if __name__ == "__main__":
    unittest.main()
