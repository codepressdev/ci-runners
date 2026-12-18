"""config.schema.json: it loads in json_schema, config.example.json passes it and every loader, it lists every key the
loaders read, and a wrong config is refused naming the field."""

import ast
import copy
import dataclasses
import json
from pathlib import Path
import tempfile
import unittest

import ci_classes
import ci_names
import ci_runtime_config
import dynamic_admission
import host_settings
import json_schema
import placement
import route_guard
import scheduler

HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent
SCHEMA = json.loads((PACKAGE / "config.schema.json").read_text())
EXAMPLE = json.loads((PACKAGE / "config.example.json").read_text())
VALIDATOR = json_schema.Validator(SCHEMA)


def function(source, name):
    """The ast of function `name` in the module file `source`."""
    tree = ast.parse((HERE / source).read_text())
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def get_keys(node, receiver):
    """The string keys of every `<receiver>.get("key", ...)` call under `node`."""
    return {call.args[0].value for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "get"
            and isinstance(call.func.value, ast.Name) and call.func.value.id == receiver
            and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)}


def scheduler_skipped():
    """The Config fields scheduler.load_config never reads from the `scheduler` section: the tuple of its
    `if field.name in (...): continue`."""
    for node in ast.walk(function("scheduler.py", "load_config")):
        if (isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute) and node.left.attr == "name"
                and isinstance(node.ops[0], ast.In) and isinstance(node.comparators[0], ast.Tuple)):
            return {element.value for element in node.comparators[0].elts}
    raise AssertionError("scheduler.load_config no longer skips fields with `if field.name in (...)`")


def properties(*path):
    """The property names of the schema object at `path` (`$defs/<name>` resolved)."""
    node = SCHEMA
    for key in path:
        node = node["properties"][key]
    if "$ref" in node:
        node = SCHEMA["$defs"][node["$ref"].rsplit("/", 1)[1]]
    return set(node["properties"])


def errors(document):
    return VALIDATOR.errors(document)


class SchemaTest(unittest.TestCase):
    def test_the_schema_uses_only_keywords_the_validator_knows(self):
        json_schema.Validator(SCHEMA)  # raises SchemaError (unsupported_keyword, unresolved_ref) otherwise

    def test_every_property_has_a_one_line_description(self):
        missing = []

        def walk(node, where):
            if isinstance(node, dict):
                for name, sub in (node.get("properties") or {}).items():
                    text = sub.get("description") if isinstance(sub, dict) else None
                    if not isinstance(text, str) or not text.strip() or "\n" in text:
                        missing.append(f"{where}.{name}")
                for key, sub in node.items():
                    walk(sub, f"{where}.{key}")
            elif isinstance(node, list):
                for sub in node:
                    walk(sub, where)

        walk(SCHEMA, "#")
        self.assertEqual(missing, [])

    def test_the_top_level_is_strict_and_requires_the_essentials(self):
        self.assertIs(SCHEMA["additionalProperties"], False)
        self.assertEqual(set(SCHEMA["required"]), {"repositories", "github_app", "route_guard"})
        self.assertIn("$schema", SCHEMA["properties"])


class ExampleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "config.json"
        self.path.write_text(json.dumps(EXAMPLE))

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_example_passes_the_schema(self):
        self.assertEqual(errors(EXAMPLE), [])

    def test_the_example_loads_in_every_loader(self):
        names = ci_names.from_config(EXAMPLE)
        self.assertEqual(names.user, "acme")
        self.assertEqual(host_settings.settings(EXAMPLE)["image_copy"], "sparse")
        self.assertEqual(ci_runtime_config.repositories(EXAMPLE), ("acme/widgets",))
        self.assertEqual(ci_runtime_config.repository_identities(EXAMPLE)["acme/widgets"]["repository_id"], "1001")
        self.assertEqual(ci_runtime_config.webhook(EXAMPLE)[0], None)  # polling mode
        self.assertEqual(ci_runtime_config.plugins(EXAMPLE), [])
        ci_runtime_config.git_mirror(EXAMPLE)
        ci_runtime_config.priority_room(EXAMPLE)
        ci_classes.from_config(EXAMPLE)
        guard = route_guard.load_config(self.path, env={}, root=self.root)
        self.assertEqual(guard.routes, {"RUNNER_LINUX_SMALL": "small"})
        cfg = scheduler.load_config(self.path, env={}, root=self.root)
        self.assertTrue(cfg.polling)
        self.assertEqual(cfg.poll_workflows, ["ci.yml"])
        self.assertEqual(cfg.repo, "acme/widgets")

    def test_the_example_uses_documentation_values_only(self):
        self.assertEqual(EXAMPLE["github_app"]["app_id"], 1001)
        self.assertEqual(EXAMPLE["hostcache"]["repository_ids"], [1001])
        self.assertNotIn("webhook", EXAMPLE)
        self.assertNotIn("public_url", EXAMPLE)


class CoverageTest(unittest.TestCase):
    def test_every_scheduler_setting_load_config_reads_is_in_the_scheduler_section(self):
        fields = {field.name for field in dataclasses.fields(scheduler.Config)}
        skipped = scheduler_skipped()
        self.assertLessEqual(skipped, fields)
        self.assertEqual(properties("scheduler"), fields - skipped)

    def test_every_dynamic_admission_setting_is_listed(self):
        self.assertEqual(properties("scheduler", "dynamic_admission"), set(dynamic_admission.DEFAULTS))

    def test_every_host_key_is_in_host(self):
        self.assertEqual(properties("host"), host_settings.KEYS)

    def test_every_name_field_is_in_names(self):
        self.assertEqual(properties("names"), set(ci_names.FIELDS[1:]))

    def test_every_route_guard_key_the_loaders_read_is_in_route_guard(self):
        read = (get_keys(function("route_guard.py", "load_config"), "section")
                | get_keys(function("ci_runtime_config.py", "route_guard"), "section")
                | get_keys(function("ci_runtime_config.py", "offhost_extra_routes"), "section")
                | set(route_guard.KNOBS))
        self.assertIn("route_variables", read)  # the scan still finds what it looks for
        self.assertEqual(properties("route_guard"), read)

    def test_router_classes_and_repositories_match_their_loaders(self):
        self.assertEqual(properties("router"), set(placement.DEFAULTS))
        self.assertEqual(properties("router", "pool_speed"), set(placement.POOL_SPEED_DEFAULTS))
        self.assertEqual(set(SCHEMA["properties"]["classes"]["items"]["properties"]), set(ci_classes.FIELDS))
        self.assertEqual(set(SCHEMA["$defs"]["repository"]["properties"]),
                         set(ci_runtime_config.POLICY_KEYS) | set(ci_runtime_config.IDENTITY_KEYS))

    def test_the_github_app_keys_are_the_ones_github_app_reads(self):
        self.assertEqual(properties("github_app"), {"app_id", "private_key_path", "installation_id"})


class RefusalTest(unittest.TestCase):
    def refused(self, change):
        document = copy.deepcopy(EXAMPLE)
        change(document)
        return errors(document)

    def assertNames(self, found, path, words):
        self.assertTrue(any(p == path and words in m for p, m in found), found)

    def test_an_unknown_image_copy(self):
        found = self.refused(lambda d: d["host"].update(image_copy="fast"))
        self.assertNames(found, "host.image_copy", 'must be one of "sparse", "full", not "fast"')

    def test_a_misspelt_top_level_key(self):
        found = self.refused(lambda d: d.update(repositorys=d.pop("repositories")))
        self.assertNames(found, "repositorys", "is not a known setting")
        self.assertNames(found, "repositories", "is required")

    def test_no_repositories(self):
        self.assertNames(self.refused(lambda d: d.pop("repositories")), "repositories", "is required")
        self.assertNames(self.refused(lambda d: d.update(repositories=[])), "repositories", "at least 1")

    def test_a_name_prefix_with_capitals(self):
        self.assertNames(self.refused(lambda d: d.update(name_prefix="Acme")), "name_prefix", "must match")

    def test_no_route_variables(self):
        found = self.refused(lambda d: d["route_guard"].pop("route_variables"))
        self.assertNames(found, "route_guard.route_variables", "is required")
        found = self.refused(lambda d: d["route_guard"].update(route_variables={}))
        self.assertNames(found, "route_guard.route_variables", "at least 1")

    def test_an_uplink_interface_with_a_space(self):
        found = self.refused(lambda d: d["uplink_watch"].update(iface="eth 0"))
        self.assertNames(found, "uplink_watch.iface", "must match")

    def test_polling_mode_needs_no_poll_workflows(self):
        self.assertEqual(self.refused(lambda d: d.pop("scheduler")), [])

    def test_a_misspelt_scheduler_setting(self):
        found = self.refused(lambda d: d["scheduler"].update(poll_workflow=["ci.yml"]))
        self.assertNames(found, "scheduler.poll_workflow", "is not a known setting")

    def test_a_poll_workflow_that_is_not_a_workflow_file(self):
        found = self.refused(lambda d: d["scheduler"].update(poll_workflows=["ci"]))
        self.assertNames(found, "scheduler.poll_workflows[0]", "must match")

    def test_a_work_folder_the_scheduler_refuses(self):
        self.assertEqual(SCHEMA["properties"]["scheduler"]["properties"]["work_folder"]["pattern"],
                         scheduler.WORK_FOLDER.pattern)  # one rule: the schema says what load_config refuses
        self.assertEqual(self.refused(lambda d: d["scheduler"].update(work_folder="/home/runner/_work")), [])
        for value in ("../x", ""):
            found = self.refused(lambda d: d["scheduler"].update(work_folder=value))
            self.assertNames(found, "scheduler.work_folder", "must match")

    def test_an_owner_id_without_a_repository_id(self):
        found = self.refused(lambda d: d.update(repositories=[{"repository": "acme/widgets",
                                                               "repository_owner_id": 1002}]))
        self.assertNames(found, "repositories[0].repository_id", "is required when")

    def test_a_relative_private_key_path(self):
        found = self.refused(lambda d: d["github_app"].update(private_key_path="app.pem"))
        self.assertNames(found, "github_app.private_key_path", "must match")

    def test_invalid_dynamic_vcpu_cap_settings_are_refused(self):
        for key in ("max_active_vcpus", "vcpu_recover_margin"):
            with self.subTest(key=key):
                found = self.refused(lambda d, k=key: d["scheduler"].update(dynamic_admission={k: -1}))
                self.assertNames(found, f"scheduler.dynamic_admission.{key}", "at least 0")
                found_str = self.refused(lambda d, k=key: d["scheduler"].update(dynamic_admission={k: "176"}))
                self.assertNames(found_str, f"scheduler.dynamic_admission.{key}", "number")

    def test_invalid_router_pool_speed_settings_are_refused(self):
        self.assertEqual(self.refused(lambda d: d.update(router={"pool_speed": {"window_s": 180.0}})), [])
        found = self.refused(lambda d: d.update(router={"pool_speed": {"unknown": 1}}))
        self.assertNames(found, "router.pool_speed.unknown", "is not a known setting")
        found_zero = self.refused(lambda d: d.update(router={"pool_speed": {"window_s": 0}}))
        self.assertNames(found_zero, "router.pool_speed.window_s", "more than 0")
        found_frac = self.refused(lambda d: d.update(router={"pool_speed": {"degrade_busy_fraction": 1.5}}))
        self.assertNames(found_frac, "router.pool_speed.degrade_busy_fraction", "at most 1")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for bad in (
                {"degrade_busy_fraction": 0.4, "recover_busy_fraction": 0.4},
                {"degrade_slowdown_ratio": 1.15, "recover_slowdown_ratio": 1.2},
                {"degrade_cpu_psi": 2.0, "recover_cpu_psi": 2.0},
            ):
                with self.subTest(bad=bad):
                    doc = copy.deepcopy(EXAMPLE)
                    doc["router"] = {"pool_speed": bad}
                    path.write_text(json.dumps(doc))
                    with self.assertRaisesRegex(ValueError, "must be below"):
                        scheduler.load_config(path, env={}, root=Path(tmp))


class PartialConfigTest(unittest.TestCase):
    """bootstrap.config.json and host_settings.live-config.json are partial configs (no github_app, no route guard):
    the sections they do carry must pass the schema's own rules for them."""

    PARTIAL = json_schema.Validator({
        "$defs": SCHEMA["$defs"],
        "type": "object",
        "additionalProperties": False,
        "properties": {key: SCHEMA["properties"][key] for key in ("repositories", "name_prefix", "names", "host")},
    })

    def test_the_partial_configs_pass_their_sections(self):
        for name in ("bootstrap.config.json", "host_settings.live-config.json"):
            if not (HERE / name).exists():
                continue  # the live config is not in the public tree
            with self.subTest(name):
                raw = json.loads((HERE / name).read_text())
                self.assertIn("host", raw)
                self.assertEqual(self.PARTIAL.errors(raw), [])

    def test_the_host_definition_alone_refuses_an_unknown_key(self):
        host = json_schema.Validator({"$defs": SCHEMA["$defs"], "$ref": "#/$defs/host"})
        self.assertEqual(host.errors(json.loads((HERE / "bootstrap.config.json").read_text())["host"]), [])
        found = host.errors({"rootfs_size_gb": 8})
        self.assertTrue(any(p == "rootfs_size_gb" and "is not a known setting" in m for p, m in found), found)


if __name__ == "__main__":
    unittest.main()
