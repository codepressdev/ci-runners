#!/usr/bin/env python3
"""The CI server's runtime settings from `<root>/config.json`: repositories, public URL, guarded routes, git mirror.

Stdlib only. Every server reader of these values (scheduler, route guard, git mirror, the analysis CLIs, the image
rebuild plan) reads them here, so a second repository or another public host is a config edit, not a code edit.

There are no built-in deployment values: no repository, public URL, route variables or token issuer is assumed.
`repositories` is required; every other key is optional, and an unset one turns its feature off (said below).

- `repositories` (required): ["owner/name", ...]. A config without it is refused at load (`missing_repositories`).
  The first one is the primary repository (README, "The primary repository"): the scheduler serves runners for it
  and the route guard owns its route variables; every listed one may ask the router for placement (OIDC
  `repository` claim). An entry may instead be an object
  `{"repository": "owner/name", "priority": int, "max_vms": {class: int}, "min_vms": {class: int}, "hosted": bool}`:
  the scheduler serves waiting jobs by priority (higher first), then age, and never holds more than `max_vms`
  claimed or running VMs of a class for that repository; while it holds fewer than its `min_vms` of a class, that many
  of its oldest queued jobs go ahead of every other repository's (a floor, not reserved idle VMs; clamped to
  `max_vms`, repository_floors); `"hosted": false` makes /place answer `server` for its local classes, never a hosted
  runner. All optional; the primary's priority defaults above every other's, another's to 0 (repository_policies),
  and `hosted` defaults to true (repository_hosted_off).
  The object may also carry `"repository_id": int` and `"repository_owner_id": int`, GitHub's numeric ids
  (repository_identities): a /place token for that repository must carry the same ids as well as the name. An entry
  without `repository_id` is still checked by name only, and the scheduler logs one warning for it.
- `router_oidc.audience`: the audience every /place token must be minted for, this deployment's own. No
  default: unset, every /place request is refused while local classes run as before.
- `repo`: the legacy single repository. It is accepted only beside `repositories`, and must name its first entry
  (`repository_conflict`); alone it is refused like no repository at all.
- `public_url`: where the tunnel serves /health, /status and /place. No default: unset, the route guard does not
  probe the public /health and the off-host probe refuses to run (`missing_public_url`). In polling mode (no
  `webhook`) the scheduler's listener also serves /place only while it is set.
- `webhook`: `{"secret_path": path, "port": int}`, GitHub's `workflow_job` deliveries to the scheduler's listener (port
  default DEFAULT_LISTENER_PORT). No default: unset, the scheduler runs in polling mode (README, "Without a public
  webhook URL"): it reads every repository's queued jobs every `scheduler.queued_poll_s`, and its listener answers
  every delivery 404. A `webhook` without `secret_path` is refused (`invalid_webhook`).
  `route_guard.public_url`, which the guard already read, still overrides it for the guard.
- `route_guard.known_classes`: the server classes the guard can route and reads queues for. Default
  DEFAULT_KNOWN_CLASSES. Not `route_guard.classes`: that key stays the hand-set list of routes the guard turns on.
- `route_guard.route_variables`: {RUNNER_* variable: class}, the repository variables the guard sets and unsets. No
  default: unset, the guard owns no route and refuses to start (`missing_route_variables`).
- `route_guard.offhost_extra_routes`: {RUNNER_* variable: class} the off-host guard also unsets, never sets: routes
  of classes the server's config adds that the off-host runner's copy of the config may not list. Default none.
- `git_mirror.repositories`: {owner/name: upstream URL} for the host's git mirror. Default each of `repositories`
  mapped to its GitHub URL.
- `providers.plugins`: [{"module": name, "path": directory, "provider": name, "settings": {...}}], capacity provider
  plugins loaded from outside the package (providers.py). Default none: the scheduler drives only its local fcd
  pool, and the listener answers every /host/* request 404.
- `retry`: {"enabled": bool, "max_per_job": int, "check_s": number}, the automatic re-run of a job lost to a spot
  reclaim (reclaim_retry.py). Default on only when `providers.plugins` names the `ec2_spot` module; off otherwise.
- `scorecard.path`: a hosted-runner comparison file the status page and the router's start marks read (absolute, or
  under the root). Default none: no such file is read.
- `name_prefix` and `names`: the names the runtime gives the host (ci_names.py). Default prefix ci-runners.
- `host.mode`: `"pool"` or `"controller"`. Unset, the classes decide: a deployment is controller-only when no class of
  the registry has provider `local` (every class belongs to a plugin provider), else a pool host. A controller-only
  host runs only the scheduler and the route guard: no fcd, no image, no host caches, no VM slice, no KVM (README,
  "Controller-only mode"). A contradiction is refused at load: `"controller"` beside a local class
  (`controller_mode_local_class`; a config without `classes` has the four local default classes), `"pool"` with no
  local class (`pool_mode_without_local_class`), any other value (`invalid_host_mode`). host_mode resolves it.
- `admission.priority_room`: true (the default) or false. While a higher-priority repository's job is
  refused for room, the scheduler starts no VM for a lower-priority repository, its `min_vms` floor excepted.

Every error is a RuntimeConfigError whose `code` names it. The file is only ever read, never rewritten.
Unknown top-level keys are ignored, as the scheduler and the guard always ignored them. An unknown key inside a
`repositories` entry is refused (`invalid_repository`) by the readers that apply policy, so a typo there never
passes silently. A reader that needs only the names (the git mirror) reads `lenient=True`: it ignores the
entries' other keys, known or not, so a config.json newer than its copy of this file cannot take it down;
`unknown_repository_keys` names what it ignored, for its log.

CLI: `python3 ci_runtime_config.py repository [--config PATH]` prints the primary repository of PATH (default
$CI_SERVER_CONFIG, else DEFAULT_CONFIG); a missing file is refused (`missing_config`), never answered with a guess.
"""

import argparse
import json
import os
from pathlib import Path
import re
import sys

try:
    import ci_names
except ImportError:  # run as `python3 -I`, or loaded by path (the host caches): ci_names.py is installed beside this file
    import importlib.util

    _spec = importlib.util.spec_from_file_location("ci_names", Path(__file__).resolve().with_name("ci_names.py"))
    ci_names = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(ci_names)

DEFAULT_KNOWN_CLASSES = ("small", "medium", "large", "fast")  # the default class registry's local classes
DEFAULT_ROOT = Path(ci_names.DEFAULT.root)
DEFAULT_CONFIG = DEFAULT_ROOT / "config.json"
CONFIG_ENV = "CI_SERVER_CONFIG"  # the analysis CLIs read this config.json path instead of DEFAULT_CONFIG

REPOSITORY = re.compile(r"[\w.-]+/[\w.-]+")  # the pattern the scheduler and the guard always checked `repo` with
VARIABLE = re.compile(r"[A-Z][A-Z0-9_]*")
CLASS_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


class RuntimeConfigError(ValueError):
    """A refused config value; `code` names the problem."""

    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code


def github_url(repository):
    return f"https://github.com/{repository}.git"


def _valid_repository(value):
    return isinstance(value, str) and REPOSITORY.fullmatch(value) is not None


POLICY_KEYS = ("repository", "priority", "max_vms", "min_vms", "hosted")
IDENTITY_KEYS = ("repository_id", "repository_owner_id")
AUDIENCE = re.compile(r"[\x21-\x7e]{1,256}")  # printable, no spaces: GitHub mints `aud` from the request as given


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _entry(index, value):
    """(owner/name, explicit priority or None, {class: cap}, hosted, {class: floor}) of one `repositories` entry: a
    string, or an object. A floor above the class's cap is clamped to the cap."""
    if not isinstance(value, dict):
        if not _valid_repository(value):
            raise RuntimeConfigError("invalid_repository", f"repositories[{index}] must be owner/name, not {value!r}")
        return value, None, {}, True, {}
    name = value.get("repository")
    if not _valid_repository(name):
        raise RuntimeConfigError("invalid_repository", f"repositories[{index}].repository must be owner/name, not {name!r}")
    unknown = sorted(set(value) - set(POLICY_KEYS) - set(IDENTITY_KEYS))
    if unknown:
        raise RuntimeConfigError("invalid_repository", f"repositories[{index}] has unknown keys {unknown}")
    _identity(index, value)
    priority = value.get("priority")
    if priority is not None and (not _is_int(priority) or abs(priority) > 1000):
        raise RuntimeConfigError("invalid_repository_priority",
                                 f"repositories[{index}].priority must be an integer from -1000 to 1000, not {priority!r}")
    caps = value.get("max_vms")
    caps = {} if caps is None else caps
    if not isinstance(caps, dict) or any(
            not isinstance(kind, str) or not CLASS_NAME.fullmatch(kind) or not _is_int(cap) or cap < 1
            for kind, cap in caps.items()):
        raise RuntimeConfigError("invalid_repository_max_vms",
                                 f"repositories[{index}].max_vms must map a class to a positive integer, not {caps!r}")
    floors = value.get("min_vms")
    floors = {} if floors is None else floors
    if not isinstance(floors, dict) or any(
            not isinstance(kind, str) or not CLASS_NAME.fullmatch(kind) or not _is_int(floor) or floor < 0
            for kind, floor in floors.items()):
        raise RuntimeConfigError("invalid_repository_min_vms",
                                 f"repositories[{index}].min_vms must map a class to a non-negative integer, not {floors!r}")
    floors = {kind: min(floor, caps.get(kind, floor)) for kind, floor in floors.items()}
    hosted = value.get("hosted", True)
    if not isinstance(hosted, bool):
        raise RuntimeConfigError("invalid_repository_hosted", f"repositories[{index}].hosted must be true or false, not {hosted!r}")
    return name, priority, dict(caps), hosted, {kind: floor for kind, floor in floors.items() if floor}


def _identity(index, value):
    """{"repository_id": str | None, "repository_owner_id": str | None} of one object entry, as decimal strings (the
    form GitHub's OIDC claims carry). An owner id needs a repository id beside it."""
    ids = {}
    for key in IDENTITY_KEYS:
        number = value.get(key)
        if number is not None and (not _is_int(number) or number < 1):
            raise RuntimeConfigError("invalid_repository_id",
                                     f"repositories[{index}].{key} must be GitHub's positive integer id, not {number!r}")
        ids[key] = None if number is None else str(number)
    if ids["repository_owner_id"] is not None and ids["repository_id"] is None:
        raise RuntimeConfigError("invalid_repository_id",
                                 f"repositories[{index}].repository_owner_id needs repository_id beside it")
    return ids


def _entry_name(index, value):
    """owner/name of one `repositories` entry, for a reader that needs only the name: the entry's other keys, known or
    not and well formed or not, are not judged (the scheduler, which applies them, refuses a bad one itself)."""
    name = value.get("repository") if isinstance(value, dict) else value
    if not _valid_repository(name):
        where = f"repositories[{index}].repository" if isinstance(value, dict) else f"repositories[{index}]"
        raise RuntimeConfigError("invalid_repository", f"{where} must be owner/name, not {name!r}")
    return name


def unknown_repository_keys(raw):
    """The keys of `repositories` entries this version does not know, sorted: what a lenient read ignored."""
    entries = (raw or {}).get("repositories")
    if not isinstance(entries, list):
        return []
    known = set(POLICY_KEYS) | set(IDENTITY_KEYS)
    return sorted({key for value in entries if isinstance(value, dict) for key in value} - known)


def repositories(raw, lenient=False):
    """The configured repositories, the primary first. There is no default: a config without `repositories` is
    refused (`missing_repositories`), whatever else it names. `lenient`: only each entry's name is checked
    (_entry_name), for a reader that applies no per-repository policy."""
    raw = raw or {}
    has_repo = "repo" in raw
    if "repositories" not in raw:
        raise RuntimeConfigError("missing_repositories",
                                 "config.json must list the repositories it serves: \"repositories\": [\"owner/name\"]")
    if has_repo and not _valid_repository(raw["repo"]):
        raise RuntimeConfigError("invalid_repository", f"repo must be owner/name, not {raw['repo']!r}")
    listed = raw["repositories"]
    if not isinstance(listed, list) or not listed:
        raise RuntimeConfigError("invalid_repository", "repositories must be a nonempty list of owner/name")
    name_of = _entry_name if lenient else (lambda index, value: _entry(index, value)[0])
    listed = [name_of(index, value) for index, value in enumerate(listed)]
    if len(set(listed)) != len(listed):
        raise RuntimeConfigError("invalid_repository", "repositories lists a repository twice")
    if has_repo and raw["repo"] != listed[0]:
        raise RuntimeConfigError(
            "repository_conflict", f"repo {raw['repo']!r} is not the first of repositories {listed!r}"
        )
    return tuple(listed)


def effective_priorities(names, explicit):
    """{owner/name: priority} for `names` (the primary first): `explicit` where set, else 0, and the primary, unset,
    above every other (at least 1), so a config that sets nothing serves the primary first and the rest by age."""
    priorities = {name: explicit.get(name, 0) for name in names[1:]}
    priorities[names[0]] = explicit.get(names[0], max([0, *priorities.values()]) + 1)
    return {name: priorities[name] for name in names}


def repository_policies(raw):
    """({owner/name: priority}, {owner/name: {class: max VMs}}) of `repositories`, every listed repository in the
    first (effective_priorities) and only the capped ones in the second. A config without the fields: the primary
    above the rest at 0, no caps."""
    listed = repositories(raw)
    entries = (raw or {}).get("repositories")
    explicit, caps = {}, {}
    if isinstance(entries, list):
        for index, value in enumerate(entries):
            name, priority, cap, _hosted, _floors = _entry(index, value)
            if priority is not None:
                explicit[name] = priority
            if cap:
                caps[name] = cap
    return effective_priorities(listed, explicit), caps


def repository_hosted_off(raw):
    """The listed repositories whose entry sets `"hosted": false`: /place never sends their jobs to a hosted runner."""
    repositories(raw)  # refuses a malformed list first
    entries = (raw or {}).get("repositories")
    if not isinstance(entries, list):
        return ()
    return tuple(name for name, _priority, _caps, hosted, _floors in (_entry(i, v) for i, v in enumerate(entries))
                 if not hosted)


def repository_floors(raw):
    """{owner/name: {class: min VMs}} of `repositories`, only the entries that set a nonzero `min_vms`, each
    floor clamped to the entry's `max_vms` of the class. A config without the field: {}."""
    repositories(raw)  # refuses a malformed list first
    entries = (raw or {}).get("repositories")
    if not isinstance(entries, list):
        return {}
    return {name: floors for name, _priority, _caps, _hosted, floors in (_entry(i, v) for i, v in enumerate(entries))
            if floors}


def repository_identities(raw):
    """{owner/name: {"repository_id": str, "repository_owner_id": str | None}} of the `repositories` entries that set a
    `repository_id`. The rest are absent: router_oidc checks their tokens by name only."""
    repositories(raw)  # refuses a malformed list first
    entries = (raw or {}).get("repositories")
    if not isinstance(entries, list):
        return {}
    identities = {}
    for index, value in enumerate(entries):
        if isinstance(value, dict):
            ids = _identity(index, value)
            if ids["repository_id"] is not None:
                identities[value["repository"]] = ids
    return identities


def router_audience(raw):
    """`router_oidc.audience`: the audience /place tokens must be minted for, or None when unset. There is no
    default, so no two deployments accept each other's tokens by accident."""
    section = (raw or {}).get("router_oidc")
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_router_oidc", "router_oidc must be an object")
    value = section.get("audience")
    if value is None:
        return None
    if not isinstance(value, str) or not AUDIENCE.fullmatch(value):
        raise RuntimeConfigError("invalid_router_audience",
                                 "router_oidc.audience must be 1 to 256 printable characters without spaces")
    return value


def priority_room(raw):
    """`admission.priority_room`: whether the scheduler keeps room for a higher-priority repository's refused
    jobs by starting no VM for a lower-priority one meanwhile. Default true; false is the rollback."""
    section = (raw or {}).get("admission")
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_admission", "admission must be an object")
    value = section.get("priority_room", True)
    if not isinstance(value, bool):
        raise RuntimeConfigError("invalid_priority_room", f"admission.priority_room must be true or false, not {value!r}")
    return value


def public_url(raw):
    """`public_url` without its trailing slash, or None when unset (no public /health is probed)."""
    value = (raw or {}).get("public_url")
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", value):
        raise RuntimeConfigError("invalid_public_url", f"public_url must be an http(s) URL, not {value!r}")
    return value.rstrip("/")


DEFAULT_LISTENER_PORT = 8787


def webhook(raw):
    """(secret_path, port) of `webhook`, or (None, DEFAULT_LISTENER_PORT) when unset: polling mode, no deliveries."""
    value = (raw or {}).get("webhook")
    if value is None:
        return None, DEFAULT_LISTENER_PORT
    if not isinstance(value, dict) or not isinstance(value.get("secret_path"), str) or not value["secret_path"]:
        raise RuntimeConfigError("invalid_webhook", "webhook must be an object with a secret_path, or unset for polling")
    return value["secret_path"], value.get("port", DEFAULT_LISTENER_PORT)  # the port as webhook mode always read it


def _registry_names(raw):
    """The class names config.json's registry declares, or None when ci_classes is not installed beside this file or
    refuses `classes` (the scheduler reports and survives that itself; the guard does not judge it)."""
    try:
        import ci_classes
    except ImportError:
        return None
    try:
        return set(ci_classes.from_config(raw).names)
    except ValueError:
        return None


def route_guard(raw):
    """(known_classes, route_variables) of `route_guard`. Explicit values are checked against each other and
    against the class registry. route_variables is {} when unset: the guard owns no route (route_guard.py refuses
    to start on that)."""
    section = (raw or {}).get("route_guard") or {}
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_route_guard", "route_guard must be an object")
    registry = None
    known = section.get("known_classes")
    if known is None:
        known = DEFAULT_KNOWN_CLASSES
    else:
        if (not isinstance(known, list) or not known or len(set(map(str, known))) != len(known)
                or any(not isinstance(kind, str) or not CLASS_NAME.fullmatch(kind) for kind in known)):
            raise RuntimeConfigError("invalid_known_classes", "route_guard.known_classes must list distinct class names")
        registry = _registry_names(raw)
        unknown = sorted(set(known) - registry) if registry is not None else []
        if unknown:
            raise RuntimeConfigError("unknown_route_class", f"route_guard.known_classes names {unknown}, not in the class registry")
        known = tuple(known)
    variables = section.get("route_variables")
    if variables is None:
        variables = {}
    else:
        if not isinstance(variables, dict) or not variables or any(
            not isinstance(name, str) or not VARIABLE.fullmatch(name) for name in variables
        ):
            raise RuntimeConfigError("invalid_route_variables", "route_guard.route_variables must map RUNNER_* names to classes")
        registry = registry if registry is not None else _registry_names(raw)
        for name, kind in variables.items():
            if kind not in known or (registry is not None and kind not in registry):
                raise RuntimeConfigError(
                    "unknown_route_class",
                    f"route_guard.route_variables.{name} names {kind!r}, not one of route_guard.known_classes {list(known)}"
                    + (" in the class registry" if registry is not None else ""),
                )
        variables = dict(variables)
    return known, variables


def git_mirror(raw, listed=None, lenient=False):
    """{owner/name: upstream URL} the host git mirror serves. `lenient`: read `repositories` for its names only
    (repositories), as the mirror does, which applies no per-repository policy."""
    listed = repositories(raw, lenient=lenient) if listed is None else listed
    section = (raw or {}).get("git_mirror")
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_git_mirror", "git_mirror must be an object")
    mirrored = section.get("repositories")
    if mirrored is None:
        return {repository: github_url(repository) for repository in listed}
    if not isinstance(mirrored, dict) or not mirrored:
        raise RuntimeConfigError("invalid_git_mirror", "git_mirror.repositories must map owner/name to an upstream URL")
    for name, url in mirrored.items():
        if not _valid_repository(name) or not isinstance(url, str) or not url.strip():
            raise RuntimeConfigError("invalid_git_mirror", f"git_mirror.repositories entry {name!r} must be owner/name: URL")
    return dict(mirrored)


def offhost_extra_routes(raw):
    """`route_guard.offhost_extra_routes`: {RUNNER_* variable: class} the off-host guard unsets beside the route
    variables (never sets). {} when unset. The classes are not checked against a registry: an unset needs none."""
    section = (raw or {}).get("route_guard") or {}
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_route_guard", "route_guard must be an object")
    extra = section.get("offhost_extra_routes")
    if extra is None:
        return {}
    if not isinstance(extra, dict) or any(
        not isinstance(name, str) or not VARIABLE.fullmatch(name) or not isinstance(kind, str)
        or not CLASS_NAME.fullmatch(kind) for name, kind in extra.items()
    ):
        raise RuntimeConfigError("invalid_route_variables",
                                 "route_guard.offhost_extra_routes must map RUNNER_* names to class names")
    return dict(extra)


def plugins(raw):
    """`providers.plugins`: [{"module", "path" (or None), "provider", "settings"}], in order. [] when unset. Only
    the shape is checked here; providers.load imports them (the scheduler alone does)."""
    section = (raw or {}).get("providers")
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_providers", "providers must be an object")
    entries = section.get("plugins")
    entries = [] if entries is None else entries
    if not isinstance(entries, list):
        raise RuntimeConfigError("invalid_plugin", "providers.plugins must be a list of plugin objects")
    out, provided = [], set()
    for index, entry in enumerate(entries):
        where = f"providers.plugins[{index}]"
        if not isinstance(entry, dict):
            raise RuntimeConfigError("invalid_plugin", f"{where} must be an object")
        unknown = sorted(set(entry) - {"module", "path", "provider", "settings"})
        if unknown:
            raise RuntimeConfigError("invalid_plugin", f"{where} has unknown keys {unknown}")
        module, path, provider = entry.get("module"), entry.get("path"), entry.get("provider")
        if not isinstance(module, str) or not MODULE.fullmatch(module):
            raise RuntimeConfigError("invalid_plugin", f"{where}.module must be a Python module name, not {module!r}")
        if path is not None and (not isinstance(path, str) or not path.startswith("/")):
            raise RuntimeConfigError("invalid_plugin", f"{where}.path must be an absolute directory, not {path!r}")
        if not isinstance(provider, str) or not CLASS_NAME.fullmatch(provider) or provider == "local":
            raise RuntimeConfigError("invalid_plugin",
                                     f"{where}.provider must name the provider its classes use (not local), not {provider!r}")
        if provider in provided:
            raise RuntimeConfigError("invalid_plugin", f"{where}: two plugins provide {provider!r}")
        settings = entry.get("settings")
        settings = {} if settings is None else settings
        if not isinstance(settings, dict):
            raise RuntimeConfigError("invalid_plugin", f"{where}.settings must be an object")
        provided.add(provider)
        out.append({"module": module, "path": path, "provider": provider, "settings": dict(settings)})
    return out


def plugin_providers(raw):
    """The provider names config.json's plugins add beside `local` (for the class registry). A refused plugin list
    adds none."""
    try:
        return frozenset(entry["provider"] for entry in plugins(raw))
    except RuntimeConfigError:
        return frozenset()


EC2_SPOT_MODULE = "ec2_spot"  # the in-package EC2 spot provider plugin (linux/ec2_spot)
RETRY_DEFAULTS = {"max_per_job": 1, "check_s": 30}


def retry(raw):
    """`retry`: {"enabled", "max_per_job", "check_s"}, the automatic re-run of jobs lost to a spot reclaim
    (reclaim_retry.py). `enabled` defaults to true when `providers.plugins` names the EC2 spot provider (module
    `ec2_spot`), else false; a deployment that names its own subclass module sets it. `max_per_job` (default 1) is
    the most re-runs of one job of a run, `check_s` (default 30) how often a run is read until it completes."""
    section = (raw or {}).get("retry")
    section = {} if section is None else section
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_retry", "retry must be an object")
    unknown = sorted(set(section) - {"enabled", *RETRY_DEFAULTS})
    if unknown:
        raise RuntimeConfigError("invalid_retry", f"retry has unknown keys {unknown}")
    try:
        configured = plugins(raw)
    except RuntimeConfigError:
        configured = []
    ec2 = any(entry["module"].split(".")[0] == EC2_SPOT_MODULE for entry in configured)
    enabled = section.get("enabled", ec2)
    if not isinstance(enabled, bool):
        raise RuntimeConfigError("invalid_retry", f"retry.enabled must be true or false, not {enabled!r}")
    value = {**RETRY_DEFAULTS, **{key: section[key] for key in RETRY_DEFAULTS if key in section}}
    if not _is_int(value["max_per_job"]) or value["max_per_job"] < 0:
        raise RuntimeConfigError("invalid_retry", "retry.max_per_job must be an integer >= 0")
    if isinstance(value["check_s"], bool) or not isinstance(value["check_s"], (int, float)) or value["check_s"] <= 0:
        raise RuntimeConfigError("invalid_retry", "retry.check_s must be a number > 0")
    return {"enabled": enabled, **value}


HOST_MODES = ("pool", "controller")


def host_mode(raw, local_classes=None):
    """`host.mode` resolved: "controller" (no local class: the scheduler and the route guard only) or "pool" (this host
    runs the local fcd pool). `local_classes`: the registry's classes of provider `local`; None reads them from `raw`'s
    `classes` with ci_classes (a refused registry raises its ValueError). Contradictions raise RuntimeConfigError:
    `invalid_host_mode`, `controller_mode_local_class`, `pool_mode_without_local_class`."""
    host = (raw or {}).get("host")
    mode = host.get("mode") if isinstance(host, dict) else None
    if mode is not None and mode not in HOST_MODES:
        raise RuntimeConfigError("invalid_host_mode", f"host.mode must be one of {', '.join(HOST_MODES)}, not {mode!r}")
    if local_classes is None:
        import ci_classes

        local_classes = ci_classes.from_config(raw).of_provider(ci_classes.LOCAL)
    local = tuple(local_classes)
    if mode == "controller" and local:
        raise RuntimeConfigError(
            "controller_mode_local_class",
            f"host.mode is controller, but classes {list(local)} have provider local (a config without classes has the "
            "four local default classes): give every class a plugin provider, or remove host.mode")
    if mode == "pool" and not local:
        raise RuntimeConfigError(
            "pool_mode_without_local_class",
            "host.mode is pool, but no class has provider local: use controller, or remove host.mode")
    return "pool" if local else "controller"


def controller_only(raw, local_classes=None):
    """Whether config.json `raw` describes a controller-only host (host_mode)."""
    return host_mode(raw, local_classes) == "controller"


def scorecard_path(raw, root):
    """`scorecard.path` as a Path (relative to `root` when not absolute), or None when unset: nothing reads one."""
    section = (raw or {}).get("scorecard")
    if section is None:
        return None
    if not isinstance(section, dict):
        raise RuntimeConfigError("invalid_scorecard", "scorecard must be an object")
    value = section.get("path")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise RuntimeConfigError("invalid_scorecard", f"scorecard.path must be a file path, not {value!r}")
    path = Path(value)
    return path if path.is_absolute() else Path(root) / path


def read(path):
    """The parsed config.json at `path` (never rewritten)."""
    try:
        raw = json.loads(Path(path).read_text())
    except ValueError as error:
        raise RuntimeConfigError("invalid_config", f"{path} is not JSON: {error}") from None
    if not isinstance(raw, dict):
        raise RuntimeConfigError("invalid_config", f"{path} must hold a JSON object")
    return raw


def configured_repository(path=None, env=None):
    """The primary repository of the server's config.json (path, else $CI_SERVER_CONFIG, else DEFAULT_CONFIG). A
    missing or refused config raises: a CLI must not quietly report on another repository than the server serves."""
    env = os.environ if env is None else env
    path = Path(path or env.get(CONFIG_ENV) or DEFAULT_CONFIG)
    try:
        raw = read(path)
    except FileNotFoundError:
        raise RuntimeConfigError("missing_config", f"{path} does not exist; pass --config or set {CONFIG_ENV}") from None
    return repositories(raw)[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("repository", help="print the primary repository").add_argument("--config")
    args = parser.parse_args(argv)
    try:
        print(configured_repository(args.config))
    except (OSError, RuntimeConfigError) as error:
        print(f"ci_runtime_config: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
