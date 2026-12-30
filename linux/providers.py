"""Capacity provider plugins: classes whose runners something other than the local fcd pool starts.

The scheduler runs every class of the `local` provider on this host's fcd pool (capacity.py). A class of any
other provider (ci_classes.py) is served by a plugin: a Python module outside this package, named in config.json:

    "providers": {"plugins": [{"module": "my_fleet", "path": "/opt/my-fleet", "provider": "remote",
                               "settings": {...}}]}

`module` is imported by that name, with `path` (optional) put first on sys.path. `provider` is the provider name the
plugin's classes use in `classes`, and `settings` is the plugin's own configuration, which this package never reads.
ci_runtime_config.plugins checks the shape. Without a plugin the scheduler drives only its local pool, and the
listener answers every /host/* request 404. The scheduler drives at most one plugin fleet today: a second entry is
refused (`plugin_limit`).

The module must define `create(context)`, called once on the scheduler's event loop, returning the fleet. `context`
is a Context: cfg (the scheduler's Config, including the generic host_* listener settings), settings, provider,
classes (the ci_classes.Registry), providers (the scheduler's provider dict: the fleet adds one
capacity.CapacityProvider per machine it drives, named "<provider>:<machine id>"), loop, clock, vm_gone (call
`vm_gone(provider_name, vm_id, reason, exit)` when a VM leaves without being asked to), runner_prefix and log. Three
more are optional, and None from a scheduler that does not give them: jobs (call `jobs()` on the loop for the
scheduler's scheduler.Job records, every status, to see which job a machine is for), github (the primary
repository's scheduler.GitHub client, called off the loop, to read a job back from the API) and interrupted (call
`interrupted(record)` on the loop with a spot interruption notice, {"job_id", "run_id", "run_attempt", "job_name",
"at", ...}, for the reclaim retry: reclaim_retry.py).

What the scheduler calls on the fleet:

- `tick(now)`: every planning pass, before planning.
- `plan(wanted, oldest, tools_wanted)` -> [(class, provider name)]: the VMs to create now, for wanted {class: count}
  ({class: when its oldest unserved job was queued} in `oldest`, {class: count of those needing the class's tools
  label} in `tools_wanted`). The scheduler creates each through that provider.
- `live(class)` -> bool: some machine can start the class now.
- `headroom(class, tools=False)` -> int: VMs of the class it could start now (with the class's tools, when `tools`).
- `remaining_headroom(class, reserved, oldest)` -> int: that room after the {class: count} `reserved` work.
- `restore(vm)`: a saved VM row of one of its providers, after a scheduler restart.
- `health()` -> dict: its view for /status.json (local callers only).
- `routes()` -> {path: fn(payload, authorization) -> (HTTP status, JSON object)}: the endpoints its machines call
  on the scheduler's listener (github_app.serve). Every path starts with "/host/"; fn runs on a listener thread.
- optional `public_health()` -> dict: merged into /health, which anyone can read. Never put a secret in it.
- optional `stalled(now)` -> dict or None: called every planning pass, after `plan`. A dict says the fleet has demand
  it has stopped acting on; it carries {"stalled_classes": [...], ...} and a state snapshot for the journal (local
  only, never /health). The scheduler logs it once (`scheduler_stall`), answers /health 503 and exits non-zero so
  that systemd restarts it with fresh state; a second stall soon after such a restart keeps it up at 503
  (scheduler.py's watch_stall).
- optional `full_age_s(class)` -> seconds or None: how long ago demand for the class last had to wait only because a
  limit was reached (None: never), whichever limit the fleet has: never because of a backoff or an unhealthy fleet.
  /status.json carries it, and on a controller-only host the route guard reads such a class as full, not unhealthy
  (route_guard.py). It is an age and not a flag because a full class has room for a moment whenever a machine leaves.
  Without it a full class is judged like any other class whose jobs wait.
- optional `launch_failures(class)` -> {"count", "since", "backing_off"}: the class's own launches that failed in a
  row since its last successful one, when the first of them did (None: none has), and whether they alone are why the
  class is not `live` now. Failures far apart are not one row (capacity.FAILURE_RUN_GAP_S). The route guard then still
  reads a full class as full through a brief failure. Without it a class that is not `live` is never full.
- optional `shared_limit(class)` -> [class, ...] or None: the classes, this one included, whose machines count towards
  the limit it was last full by; None when that limit is its own. Such a class may bind no job for a long time while
  the others hold the room, so the route guard takes a job any of them bound as the sign that the fleet works.
- optional `shared_room` -> bool: whether its classes draw on one room, so that what a placement answer gives one class
  is no longer there for the others (default False: each class's room is taken as its own within one answer).
- optional `request_timeout_s`: the listener's client socket timeout (default cfg.host_request_timeout_s).

An out-of-package remote-host fleet adapts like this. Its token settings (key set URL, issuer, environment,
organization, host ids) are that plugin's to require, not this package's:

    import remote_hosts

    def create(ctx):
        s = ctx.settings
        tokens = remote_hosts.HostTokens(s["jwks_url"], s["issuer"], s["env"], org=s.get("org"),
                                         host_ids=s.get("host_ids"), now=ctx.clock,
                                         cache_ttl=ctx.cfg.host_jwks_cache_s)
        fleet = remote_hosts.RemoteFleet(ctx.cfg, ctx.classes, ctx.providers, ctx.loop, ctx.clock, tokens,
                                         ctx.vm_gone, ctx.runner_prefix)
        fleet.routes = lambda: {f"/host/{op}": (lambda payload, auth, op=op: fleet.handle_http(op, payload, auth))
                                for op in ("hello", "poll", "exit")}
        fleet.public_health = lambda: ({} if tokens.org is not None
                                       else {"remote_hosts": {"error": "remote_hosts_org_unset"}})
        return fleet

Stdlib only. Every error is a PluginError whose `code` names it.
"""

import dataclasses
import importlib
import sys
from typing import Any, Callable

MAX_PLUGINS = 1  # the scheduler drives one plugin fleet
ROUTE_PREFIX = "/host/"
FLEET_METHODS = ("tick", "plan", "live", "headroom", "remaining_headroom", "restore", "health", "routes")


class PluginError(Exception):
    """A plugin that cannot be loaded or used; `code` names the problem."""

    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclasses.dataclass(frozen=True)
class Plugin:
    """One loaded plugin: its imported module and its config.json entry."""
    module_name: str
    provider: str
    settings: dict
    module: Any


@dataclasses.dataclass
class Context:
    """What a plugin's create(context) is given."""
    cfg: Any
    settings: dict
    provider: str
    classes: Any
    providers: dict
    loop: Any
    clock: Callable
    vm_gone: Callable
    runner_prefix: str
    log: Callable
    jobs: Callable | None = None
    github: Any = None
    interrupted: Callable | None = None


def load(entries, importer=importlib.import_module):
    """The plugins of config.json's entries (ci_runtime_config.plugins), imported, in order. Each entry's module is
    imported by its configured name, with its `path` first on sys.path. Raises PluginError: `plugin_limit` for more
    than MAX_PLUGINS, `plugin_import_failed` when the module does not import, `plugin_invalid` when it has no
    create()."""
    entries = list(entries or ())
    if len(entries) > MAX_PLUGINS:
        raise PluginError("plugin_limit", f"the scheduler drives at most {MAX_PLUGINS} plugin fleet, "
                                          f"not {len(entries)} (providers.plugins)")
    plugins = []
    for entry in entries:
        name = entry["module"]
        path = entry.get("path")
        if path and path not in sys.path:
            sys.path.insert(0, path)
        try:
            module = importer(name)
        except Exception as error:  # noqa: BLE001 - any failure to import is the plugin's, named here
            raise PluginError("plugin_import_failed", f"{name}: {type(error).__name__}: {error}") from None
        if not callable(getattr(module, "create", None)):
            raise PluginError("plugin_invalid", f"{name} defines no create(context)")
        plugins.append(Plugin(name, entry["provider"], dict(entry.get("settings") or {}), module))
    return tuple(plugins)


def routes_of(fleet, name="the plugin"):
    """The fleet's routes(), checked: a dict of callables under ROUTE_PREFIX. Raises PluginError plugin_invalid."""
    routes = fleet.routes()
    if not isinstance(routes, dict) or any(
        not isinstance(path, str) or not path.startswith(ROUTE_PREFIX) or path == ROUTE_PREFIX or not callable(fn)
        for path, fn in routes.items()
    ):
        raise PluginError("plugin_invalid", f"{name}: routes() must map paths under {ROUTE_PREFIX} to callables")
    return dict(routes)


def create(plugin, context):
    """The fleet plugin.module.create(context) returns, checked against the fleet contract. Raises PluginError
    plugin_invalid when create fails or its fleet lacks a method the scheduler calls."""
    try:
        fleet = plugin.module.create(context)
    except PluginError:
        raise
    except Exception as error:  # noqa: BLE001 - a plugin's failure to start refuses the start, named
        raise PluginError("plugin_invalid", f"{plugin.module_name}.create failed: {type(error).__name__}: {error}") from None
    missing = [method for method in FLEET_METHODS if not callable(getattr(fleet, method, None))]
    if missing:
        raise PluginError("plugin_invalid", f"{plugin.module_name}.create returned a fleet without {missing}")
    routes_of(fleet, plugin.module_name)
    return fleet
