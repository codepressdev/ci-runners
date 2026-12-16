"""The class registry and how the scheduler's config loads it."""

import contextlib
import copy
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

import ci_classes
import scheduler

LINUX = scheduler.ci_classes.DEFAULT.names  # the classes of the default registry
import status_page

# A production server's config.json (secrets and ports replaced with placeholders). It has no `classes`. It holds our
# own values, so the public tree leaves it out: there the registry tests build on the package's config.example.json
# with the default names and dynamic admission on, as the live config has them, and the test of the live overrides
# skips.
LIVE_PATH = Path(__file__).with_name("ci_classes.live-config.json")
LIVE_CONFIG = json.loads(LIVE_PATH.read_text()) if LIVE_PATH.exists() else None
EXAMPLE_CONFIG = json.loads((Path(__file__).parent.parent / "config.example.json").read_text())
BASE_CONFIG = LIVE_CONFIG or {
    **{key: value for key, value in EXAMPLE_CONFIG.items() if key not in ("$schema", "name_prefix", "names")},
    "admission": {"dynamic": {"classes": ["small", "medium", "large"]}},
    "scheduler": {**EXAMPLE_CONFIG["scheduler"],
                  "dynamic_admission": {"settle_s": 3.0, "max_creates_per_round": 4, "slice_high_basis": "raw"}}}

# The default registry, written out literally.
TODAY = {
    "names": ("small", "medium", "large", "fast"),
    "labels": {kind: ["self-hosted", "Linux", "X64", f"ci-runners-{kind}"] for kind in ("small", "medium", "large", "fast")},
    "sizes": {"small": "small", "medium": "medium", "large": "large", "fast": "small"},
    "placement": ("small", "medium", "large"),
    "charge_gib": {"small": 2, "medium": 4, "large": 8, "fast": 2},
    "peak_default_gib": {"small": 8.0, "medium": 12.0, "large": 20.0, "fast": 2.0},
    "scratch_default_gib": {"small": 3.0, "medium": 5.0, "large": 8.0, "fast": 1.0},
    "warm": {"small": 4, "medium": 2, "large": 1, "fast": 2},
}

XLARGE = {"name": "xlarge", "labels": ["self-hosted", "Linux", "X64", "ci-runners-xlarge"], "size": "large",
          "placement_class": "xlarge", "charge_gib": 8, "peak_default_gib": 24.0, "scratch_default_gib": 8.0}


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="classes-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "sched").mkdir()

    def load(self, raw):
        path = self.root / "config.json"
        path.write_text(json.dumps(raw))
        return scheduler.load_config(path, env={}, root=self.root)


ARM = {"name": "arm", "provider": "hosts", "placement_class": "arm", "labels": ["self-hosted", "Linux", "ARM64", "acme-arm"],
       "tools_label": "acme-arm-tools"}
MAC = {"name": "mac", "provider": "hosts", "placement_class": "mac", "labels": ["self-hosted", "macOS", "ARM64", "acme-mac"]}
HOSTS = {"hosts"}  # a plugin's provider name


class DefaultRegistryTests(Case):
    def test_spill_is_optional_and_goes_from_a_placed_local_class_to_a_plugin_class(self):
        entries = [{"name": "small", "spill": "arm"}, {"name": "large", "spill": "arm"}, ARM, MAC]
        self.assertEqual(ci_classes.parse(entries, HOSTS).spills(), {"small": "arm", "large": "arm"})
        self.assertEqual(ci_classes.DEFAULT.spills(), {})
        for entry in ({"name": "fast", "spill": "arm"},  # not placed as itself (routes with small)
                      {"name": "small", "spill": "large"},  # a local target
                      {"name": "small", "spill": "nowhere"},
                      {**ARM, "spill": "mac"},  # from a plugin class
                      {"name": "small", "spill": []}):
            others = [item for item in entries if item["name"] != entry["name"]]
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "spill needs"):
                ci_classes.parse([*others, entry], HOSTS)

    def test_a_plugin_class_names_its_labels_and_needs_no_admission_figures(self):
        registry = ci_classes.parse([{"name": "small"}, ARM, MAC], HOSTS)
        self.assertEqual(registry.providers(), ("local", "hosts"))
        self.assertEqual(registry.of_provider("hosts"), ("arm", "mac"))
        self.assertEqual((registry.by_name["arm"].charge_gib, registry.by_name["arm"].peak_default_gib), (0, 0.0))
        self.assertEqual(registry.tools_label_of("arm"), "acme-arm-tools")
        self.assertIsNone(registry.tools_label_of("mac"))
        self.assertEqual(registry.class_of(["self-hosted", "Linux", "ARM64", "acme-arm"]), "arm")
        self.assertEqual(registry.class_of(["acme-arm-tools", "self-hosted", "Linux", "ARM64", "acme-arm"]), "arm")
        self.assertIsNone(registry.class_of(["acme-arm-tools", "self-hosted", "macOS", "ARM64", "acme-mac"]))
        self.assertEqual(ci_classes.read_last_good(self.write_last_good(registry), HOSTS), registry)
        for bad, words in (
            ({**ARM, "labels": ["self-hosted", "ci-runners-arm"]}, "may not use ci-runners-"),
            ({**ARM, "labels": ["self-hosted", "macbook-vm"]}, "may not use"),
            ({**ARM, "tools_label": "acme-arm"}, "tools_label"),
            ({**ARM, "tools_label": ""}, "tools_label"),
            ({"name": "medium", "tools_label": "x"}, "tools_label"),  # a local class has no tools runners
            ({k: v for k, v in ARM.items() if k != "labels"}, "missing"),
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, words):
                ci_classes.parse([{"name": "small"}, bad], HOSTS)
        with self.assertRaisesRegex(ValueError, "unknown provider 'hosts'"):
            ci_classes.parse([{"name": "small"}, ARM])  # no plugin names the provider

    def write_last_good(self, registry):
        path = self.root / "sched" / ci_classes.LAST_GOOD
        ci_classes.write_last_good(path, registry)
        return path

    def test_the_label_prefix_comes_from_the_configs_names(self):
        self.assertEqual(ci_classes.DEFAULT.labels("small"), ["self-hosted", "Linux", "X64", "ci-runners-small"])
        registry = ci_classes.from_config({"name_prefix": "acme"})
        self.assertEqual(registry.labels("small"), ["self-hosted", "Linux", "X64", "acme-ci-small"])
        self.assertEqual(registry.label_prefix, "acme-ci")
        self.assertEqual(ci_classes.from_config({"names": {"label_prefix": "gpu"}, "classes": [{"name": "medium"}, {"name": "medium-lite"}]})
                         .labels("medium-lite"), ["self-hosted", "Linux", "X64", "gpu-medium-lite"])
        with self.assertRaisesRegex(ValueError, "invalid_name_prefix"):
            ci_classes.from_config({"name_prefix": "Bad Prefix"})
        # A registry saved before the label prefix was: read with the default prefix.
        path = self.root / "sched" / ci_classes.LAST_GOOD
        path.write_text(json.dumps(ci_classes.DEFAULT.dump()))
        self.assertEqual(ci_classes.read_last_good(path), ci_classes.DEFAULT)

    def test_loaded_config_remembers_its_path_without_an_environment_override(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(BASE_CONFIG))
        cfg = scheduler.load_config(path, env={"SCHED_CONFIG_PATH": "other"}, root=self.root)
        self.assertEqual(cfg.config_path, path)

    def assert_today(self, cfg):
        registry = cfg.classes
        self.assertEqual(registry, ci_classes.DEFAULT)
        self.assertEqual(registry.names, TODAY["names"])
        self.assertEqual({kind: registry.labels(kind) for kind in registry.names}, TODAY["labels"])
        self.assertEqual({kind: registry.size_of(kind) for kind in registry.names}, TODAY["sizes"])
        self.assertEqual(registry.placement_classes, TODAY["placement"])
        self.assertEqual({kind: registry.provider_of(kind) for kind in registry.names}, dict.fromkeys(TODAY["names"], "local"))
        for setting in ci_classes.SETTINGS:
            self.assertEqual(getattr(cfg, setting), TODAY[setting], setting)

    def test_dump_reports_served_vcpus_only_for_the_classes_named(self):
        registry = ci_classes.DEFAULT
        self.assertEqual(registry.dump({}), registry.dump())
        medium = {c["name"]: c for c in registry.dump({"medium": 6})}
        self.assertEqual((medium["medium"]["vcpus"], medium["small"]["vcpus"], medium["large"]["vcpus"]), (6, 2, 8))
        self.assertEqual({k: v for k, v in medium["medium"].items() if k != "vcpus"},
                         {k: v for k, v in registry.dump()[1].items() if k != "vcpus"})

    def test_a_config_without_classes_loads_the_four_default_classes_and_labels(self):
        self.assertNotIn("classes", BASE_CONFIG)
        cfg = self.load(BASE_CONFIG)
        self.assert_today(cfg)
        self.assertEqual(cfg.dynamic_classes, ["small", "medium", "large"])
        self.assertEqual(cfg.dynamic_admission["max_creates_per_round"], 4)
        # The module helpers and a Config built in code agree with the loaded one.
        self.assert_today(scheduler.Config(repo="o/r", app={}, secret_path="", root=self.root))
        self.assertEqual(LINUX, TODAY["names"])
        self.assertEqual(scheduler.class_of(["ci-runners-fast", "X64", "linux", "self-hosted"]), "fast")

    def test_listing_todays_classes_by_name_changes_nothing_and_scheduler_settings_still_override(self):
        raw = {**BASE_CONFIG, "classes": [{"name": kind} for kind in TODAY["names"]],
               "scheduler": {**BASE_CONFIG["scheduler"], "warm": {"fast": 3}}}
        cfg = self.load(raw)
        self.assertEqual(cfg.classes, ci_classes.DEFAULT)
        self.assertEqual(cfg.warm, {**TODAY["warm"], "fast": 3})

    def test_a_new_class_brings_its_labels_and_admission_defaults(self):
        cfg = self.load({**BASE_CONFIG, "classes": [{"name": kind} for kind in TODAY["names"]] + [XLARGE]})
        self.assertEqual(cfg.classes.names, (*TODAY["names"], "xlarge"))
        self.assertEqual(cfg.classes.class_of(XLARGE["labels"]), "xlarge")
        self.assertEqual(cfg.classes.size_of("xlarge"), "large")
        self.assertEqual(cfg.classes.placement_classes, (*TODAY["placement"], "xlarge"))
        self.assertEqual(cfg.charge_gib["xlarge"], 8)
        self.assertNotIn("xlarge", cfg.warm)

    def test_medium_lite_is_served_only_when_config_names_it(self):
        # Without `classes` (the live config today) the registry is the four classes; no job's labels map to medium-lite.
        cfg = self.load(BASE_CONFIG)
        self.assertNotIn("medium-lite", cfg.classes.names)
        self.assertIsNone(cfg.classes.class_of(["self-hosted", "Linux", "X64", "ci-runners-medium-lite"]))
        self.assertNotIn("medium-lite", ci_classes.DEFAULT.names)
        # Named in config, it brings its 4 vCPU / 8 GiB values, is placed with medium, and changes no other class.
        cfg = self.load({**BASE_CONFIG, "classes": [{"name": kind} for kind in TODAY["names"]] + [{"name": "medium-lite"}]})
        registry = cfg.classes
        self.assertEqual(registry.names, (*TODAY["names"], "medium-lite"))
        self.assertEqual(registry.class_of(["ci-runners-medium-lite", "X64", "Linux", "self-hosted"]), "medium-lite")
        self.assertEqual(registry.class_of(["self-hosted", "Linux", "X64", "ci-runners-medium"]), "medium")
        self.assertEqual((registry.size_of("medium-lite"), registry.placement_of("medium-lite")), ("medium-lite", "medium"))
        self.assertEqual(registry.placement_classes, TODAY["placement"])
        self.assertEqual(registry.provider_of("medium-lite"), "local")
        self.assertEqual(registry.vcpus()["medium-lite"], 4)
        for setting in ci_classes.SETTINGS:
            self.assertEqual({k: v for k, v in getattr(cfg, setting).items() if k != "medium-lite"}, TODAY[setting], setting)
        self.assertEqual((cfg.charge_gib["medium-lite"], cfg.peak_default_gib["medium-lite"],
                          cfg.scratch_default_gib["medium-lite"], cfg.warm["medium-lite"]), (2, 8.0, 3.0, 0))

    def test_medium_4c_is_served_only_when_config_names_it(self):
        # Without `classes` (the live config today) the registry, its labels, figures and snapshot-less set are as
        # before, and no job's labels map to medium-4c.
        cfg = self.load(BASE_CONFIG)
        self.assertEqual(cfg.classes, ci_classes.DEFAULT)
        self.assertNotIn("medium-4c", cfg.classes.names)
        self.assertIsNone(cfg.classes.class_of(["self-hosted", "Linux", "X64", "ci-runners-medium-4c"]))
        self.assertNotIn("medium-4c", ci_classes.DEFAULT.names)
        for setting in ci_classes.SETTINGS:
            self.assertEqual(getattr(cfg, setting), TODAY[setting], setting)
        # Named in config, it is a 4 vCPU / 16 GiB local class placed with medium, with medium's admission figures
        # (the same 16 GiB guest) and no warm runners; medium and medium-lite keep theirs.
        names = [*TODAY["names"], "medium-lite", "medium-4c"]
        cfg = self.load({**BASE_CONFIG, "classes": [{"name": kind} for kind in names]})
        registry = cfg.classes
        self.assertEqual(registry.names, tuple(names))
        self.assertEqual(registry.class_of(["ci-runners-medium-4c", "X64", "Linux", "self-hosted"]), "medium-4c")
        self.assertEqual(registry.labels("medium-4c"), ["self-hosted", "Linux", "X64", "ci-runners-medium-4c"])
        self.assertEqual(registry.class_of(["self-hosted", "Linux", "X64", "ci-runners-medium"]), "medium")
        self.assertEqual(registry.class_of(["self-hosted", "Linux", "X64", "ci-runners-medium-lite"]), "medium-lite")
        self.assertEqual((registry.size_of("medium-4c"), registry.placement_of("medium-4c")), ("medium-4c", "medium"))
        self.assertEqual(registry.placement_classes, TODAY["placement"])
        self.assertEqual(registry.provider_of("medium-4c"), "local")
        self.assertEqual(registry.vcpus()["medium-4c"], 4)
        for setting in ci_classes.SETTINGS:
            self.assertEqual({k: v for k, v in getattr(cfg, setting).items() if k not in ("medium-lite", "medium-4c")},
                             TODAY[setting], setting)
        self.assertEqual((cfg.charge_gib["medium-4c"], cfg.peak_default_gib["medium-4c"],
                          cfg.scratch_default_gib["medium-4c"], cfg.warm["medium-4c"]), (4, 12.0, 5.0, 0))
        self.assertEqual(tuple(cfg.charge_gib[k] for k in ("medium", "medium-4c")), (TODAY["charge_gib"]["medium"],) * 2)
        self.assertEqual((cfg.charge_gib["medium-lite"], cfg.peak_default_gib["medium-lite"],
                          cfg.scratch_default_gib["medium-lite"], cfg.warm["medium-lite"]), (2, 8.0, 3.0, 0))


class RefusedRegistryTests(Case):
    BAD = {
        "unknown provider": [{"name": "small"}, {**XLARGE, "provider": "mac-studio"}],
        "same label set": [{"name": "small"}, {**XLARGE, "labels": ["ci-runners-small", "x64", "Linux", "self-hosted"]}],
        "placement_class": [{"name": "small", "placement_class": "fast"}, {"name": "fast"}],
        "missing": [{"name": "small"}, {"name": "xlarge", "labels": XLARGE["labels"]}],
        "unknown fields": [{"name": "small", "label": ["x"]}],
        "duplicate": [{"name": "small"}, {"name": "small"}],
        # Not strings, so not hashable as a provider name: still a clear refusal, never a TypeError.
        "provider must be": [{"name": "small", "provider": ["local"]}],
        "provider must be ": [{"name": "small", "provider": {"local": True}}],
        "size must be": [{"name": "small", "size": ["small"]}],
    }

    def config(self, classes):
        return {**BASE_CONFIG, "classes": classes}

    def test_a_bad_name_prefix_refuses_the_config_even_with_a_last_good_registry(self):
        # The names are not the registry: a saved registry does not stand in for them, and nothing starts.
        good = self.load({**BASE_CONFIG, "classes": [{"name": kind} for kind in TODAY["names"]]})
        ci_classes.write_last_good(self.root / "sched" / ci_classes.LAST_GOOD, good.classes)
        with self.assertRaisesRegex(ValueError, "^invalid_name_prefix"):
            self.load({**BASE_CONFIG, "name_prefix": "-"})

    def test_a_bad_registry_is_refused_with_a_clear_error_when_none_was_good_before(self):
        for words, classes in self.BAD.items():
            with self.subTest(words), self.assertRaisesRegex(ValueError, f"invalid classes: .*{words}"):
                self.load(self.config(classes))

    def test_a_bad_registry_keeps_the_last_good_one(self):
        good = self.load({**BASE_CONFIG, "classes": [{"name": kind} for kind in TODAY["names"]] + [XLARGE]})
        ci_classes.write_last_good(self.root / "sched" / ci_classes.LAST_GOOD, good.classes)
        for words, classes in self.BAD.items():
            with self.subTest(words):
                logged = io.StringIO()
                with contextlib.redirect_stderr(logged):
                    cfg = self.load(self.config(classes))
                self.assertEqual(cfg.classes, good.classes)
                self.assertEqual(cfg.charge_gib, good.charge_gib)
                event = json.loads(logged.getvalue())
                self.assertEqual(event["event"], "class_registry_refused")
                self.assertIn(words, event["error"])

    def test_the_last_good_file_round_trips_and_a_garbled_one_is_ignored(self):
        path = self.root / "sched" / ci_classes.LAST_GOOD
        self.assertIsNone(ci_classes.read_last_good(path))
        ci_classes.write_last_good(path, ci_classes.DEFAULT)
        self.assertEqual(ci_classes.read_last_good(path), ci_classes.DEFAULT)
        path.write_text("{not json")
        self.assertIsNone(ci_classes.read_last_good(path))

    def test_parse_never_mutates_its_input(self):
        raw = [{"name": kind} for kind in TODAY["names"]] + [XLARGE]
        before = copy.deepcopy(raw)
        ci_classes.parse(raw)
        self.assertEqual(raw, before)


class ToolTests(unittest.TestCase):
    def test_the_status_page_shows_the_classes_the_scheduler_serves(self):
        registry = ci_classes.parse([{"name": kind} for kind in TODAY["names"]] + [XLARGE])
        self.assertIn(">xlarge<", status_page.queue_section({"classes": registry.dump(), "queue": {}}))
        page = status_page.queue_section({"queue": {}})  # an older scheduler: the default classes
        self.assertNotIn("xlarge", page)
        self.assertIn(">fast<", page)


@unittest.skipIf(LIVE_CONFIG is None, "the live config is not in this tree")
class LiveOverrideTests(Case):
    """A server's own overrides load through the registry exactly as they did before the registry. The expected values
    were printed by the earlier load_config for these same inputs, not derived from this code."""

    # A server's sched/scheduler.env, and what an image rebuild's drain writes.
    WARM = {
        "live": ('{"small":3,"medium":0,"large":0}', {"small": 3, "medium": 0, "large": 0, "fast": 2}),
        "drain": ('{"small":0,"medium":0,"large":0,"fast":0}', {"small": 0, "medium": 0, "large": 0, "fast": 0}),
        "resume": ('{"small":3,"medium":0,"large":0}', {"small": 3, "medium": 0, "large": 0, "fast": 2}),
        "unset": (None, TODAY["warm"]),
    }

    def test_live_env_and_config_overrides_give_mains_effective_settings(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(LIVE_CONFIG))
        for name, (warm, expected) in self.WARM.items():
            with self.subTest(name):
                env = {} if warm is None else {"SCHED_WARM": warm}
                if name == "drain":
                    env["SCHED_MAX_CREATING"] = "0"
                cfg = scheduler.load_config(path, env=env, root=self.root)
                self.assertEqual(cfg.warm, expected)
                self.assertEqual(cfg.max_creating, 0 if name == "drain" else 64)
                self.assertEqual(cfg.charge_gib, TODAY["charge_gib"])
                self.assertEqual(cfg.dynamic_classes, ["small", "medium", "large"])
                dynamic = cfg.dynamic_admission
                self.assertEqual((dynamic["settle_s"], dynamic["max_creates_per_round"], dynamic["slice_high_basis"]),
                                 (3.0, 4, "raw"))
                self.assertEqual(list(dynamic["disk_capacity_rating_bps_by_device"].values()), [200000000])
        # `idle` is pool.py's warm setting, which the scheduler never read and still does not.
        self.assertEqual(LIVE_CONFIG["idle"], {"large": 0, "medium": 0, "small": 0})
        self.assertNotIn("idle", {field.name for field in scheduler.dataclasses.fields(scheduler.Config)})


class LoudFallbackTests(Case):
    def scheduler_for(self, cfg):
        import asyncio
        import scheduler_test

        async def make():
            return scheduler.Scheduler(cfg, scheduler_test.FakeFcd(scheduler_test.Clock()), scheduler_test.FakeGithub(),
                                       scheduler_test.FakeHost())
        return asyncio.run(make())

    def test_a_fallback_to_the_last_good_registry_shows_on_health_status_and_the_page(self):
        good = self.load({**BASE_CONFIG, "classes": [{"name": kind} for kind in TODAY["names"]] + [XLARGE]})
        self.assertIsNone(good.classes_refused)
        sched = self.scheduler_for(good)
        self.assertEqual(set(sched.health()), {"v", "heartbeat_age_s"})  # a healthy reply is unchanged
        self.assertEqual(sched.status()["class_registry"], {"source": "config", "refused": None})
        ci_classes.write_last_good(self.root / "sched" / ci_classes.LAST_GOOD, good.classes)
        with contextlib.redirect_stderr(io.StringIO()):
            cfg = self.load({**BASE_CONFIG, "classes": [{"name": "small", "provider": "mac"}]})
        sched = self.scheduler_for(cfg)
        loud = {"source": "last_good", "refused": cfg.classes_refused}
        self.assertIn("unknown provider 'mac'", cfg.classes_refused)
        # /health is public through the tunnel: it says a fallback is in force, never the config's error text.
        self.assertEqual(sched.health()["class_registry"], {"source": "last_good"})
        self.assertNotIn("mac", json.dumps(sched.health()))
        status = sched.status()
        self.assertEqual(status["class_registry"], loud)
        self.assertIn("running the last good class registry: classes[0]", status_page.registry_notice(status))
        self.assertNotIn("mac", status_page.registry_notice(status, public=True))


if __name__ == "__main__":
    unittest.main()
