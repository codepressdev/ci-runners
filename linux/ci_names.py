#!/usr/bin/env python3
"""Every name the CI runner runtime gives a host: its user and group, slices, units, paths, tags and runner labels.

They all come from one `name_prefix` in config.json (default DEFAULT_PREFIX), and config.json's `names` object
overrides any single one of them by its field name. A deployment that sets `"name_prefix": "codepress"` and
`"names": {"title": "CodePress"}` gets the names the runtime had before they were configurable:

| field             | from the prefix P (`base`: P, or P-ci when no dash-separated word of P is `ci`) | P = codepress |
| ----------------- | ------------------------------------------------------------------------------- | ------------- |
| user, group       | P                                                                               | codepress |
| title             | DEFAULT_TITLE (unit descriptions; not a name anything looks up)                 | set: CodePress |
| label_prefix      | base: runner labels are `<label_prefix>-<class>`                                | codepress-ci |
| slice             | base without dashes + .slice (a dash in a slice name means a parent slice)      | codepressci.slice |
| control_slice     | base without dashes + -control.slice                                            | codepressci-control.slice |
| root              | /home/<user>/ci-server                                                          | /home/codepress/ci-server |
| fcd_unit          | P-fcd.service                                                                   | codepress-fcd.service |
| fcd_libexec       | /usr/local/libexec/P-fcd                                                        | |
| fcd_env_file      | /etc/default/P-fcd                                                              | |
| fcd_tag           | P-fcd: fcd's TAP alias and firewall comment (TAP_ALIAS, FW_TAG)                 | codepress-fcd |
| fcd_tune_unit     | P-fcd-loop-dio.service                                                          | |
| fcd_tune_state    | /var/lib/P-fcd-tune                                                             | |
| fcd_sysctl_file   | 91-P-fcd-writeback.conf                                                         | |
| firecracker_libexec | /usr/local/libexec/P-firecracker                                              | |
| firecracker_unit_prefix | P-fc-: the image builder's and pool helper's VM units                     | codepress-fc- |
| firecracker_tag   | P-firecracker: their TAP aliases                                                | |
| firecracker_state | /var/lib/P-firecracker: <it>-pool, -build and -pilot                            | /var/lib/codepress-firecracker |
| firecracker_build | <firecracker_state>-build: the image builder's root (assets, runs, builds)      | /var/lib/codepress-firecracker-build |
| image_tag         | P-fc-image: the image builder VM's TAP alias                                    | |
| image_run_root    | /run/P-fc-image                                                                 | |
| hostcache_libexec | /usr/local/libexec/P-hostcache                                                  | |
| hostcache_env_file | /etc/default/P-hostcache                                                       | |
| uplink_libdir     | /usr/local/lib/P-uplink-watch                                                   | |
| uplink_state      | P-uplink-watch: the uplink watch's StateDirectory under /var/lib                | |
| uplink_env_file   | /etc/default/P-uplink-watch                                                     | |
| user_agent        | base-route-guard: the route guard's HTTP User-Agent                             | codepress-ci-route-guard |

The units keep their own names whatever the prefix (ci-server-scheduler, ci-server-route-guard,
ci-server-uplink-watch, ci-hostcache@); unit files are templates with `{{field}}` placeholders (render, units).

A daemon that does not read config.json (fcd, the host caches, the uplink watch, the image builder's helper) reads
the names its installer wrote beside it: `names.json` in its own directory (installed). Without that file it uses
the defaults, never another deployment's names. A names.json written before `firecracker_build` existed may lack only
that field: it is derived from `firecracker_state`, as when config.json does not override it. Overriding it moves the
image builder's root, for example onto fcd's XFS store (`/var/lib/fcd/image-builder`), where the builder clones by
reflink only (firecracker_image.py, firecracker_host.py).

Stdlib only, and importable on its own (fcd loads it from beside itself). Every refusal is a NamesError whose
`code` names it.

CLI:
  python3 ci_names.py json [--config PATH]               the resolved names as JSON (an installer's names.json)
  python3 ci_names.py get FIELD [--config PATH]          one name
  python3 ci_names.py render TEMPLATE [--config PATH] [--set KEY=VALUE ...]   one unit template, rendered
  python3 ci_names.py units DIR [--config PATH] [--set KEY=VALUE ...]         every unit template, rendered into DIR
Without --config: the defaults.
"""

import argparse
import dataclasses
import json
from pathlib import Path
import re
import sys

DEFAULT_PREFIX = "ci-runners"
DEFAULT_TITLE = "Self-hosted"
NAMES_FILE = "names.json"  # what an installer writes beside a daemon that does not read config.json
HERE = Path(__file__).resolve().parent

PREFIX = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
PREFIX_MAX = 24  # P-fcd-loop-dio.service and the user name stay well inside systemd's and useradd's limits
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,99}")  # a user, group, unit, tag or label name
PATH = re.compile(r"/[A-Za-z0-9_./-]{1,200}")
TITLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
PLACEHOLDER = re.compile(r"\{\{([a-z_]+)\}\}")

# The unit templates in this package, by the path the installer renders: (template, the unit's installed name).
UNIT_TEMPLATES = (
    ("ci-server-scheduler.service", "ci-server-scheduler.service"),
    ("ci-server-scheduler-recover.service", "ci-server-scheduler-recover.service"),
    ("ci-server-scheduler-recover.timer", "ci-server-scheduler-recover.timer"),
    ("ci-server-route-guard.service", "ci-server-route-guard.service"),
    ("ci-server-uplink-watch.service", "ci-server-uplink-watch.service"),
    ("ci-server-uplink-watch.timer", "ci-server-uplink-watch.timer"),
    ("fcd/fcd.service", "{{fcd_unit}}"),
    ("hostcache/ci-hostcache@.service", "ci-hostcache@.service"),
)


class NamesError(ValueError):
    """A refused name; `code` names the problem."""

    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code


@dataclasses.dataclass(frozen=True)
class Names:
    prefix: str
    title: str
    user: str
    group: str
    label_prefix: str
    slice: str
    control_slice: str
    root: str
    fcd_unit: str
    fcd_libexec: str
    fcd_env_file: str
    fcd_tag: str
    fcd_tune_unit: str
    fcd_tune_state: str
    fcd_sysctl_file: str
    firecracker_libexec: str
    firecracker_unit_prefix: str
    firecracker_tag: str
    firecracker_state: str
    firecracker_build: str
    image_tag: str
    image_run_root: str
    hostcache_libexec: str
    hostcache_env_file: str
    uplink_libdir: str
    uplink_state: str
    uplink_env_file: str
    user_agent: str

    def label(self, kind):
        """The runner label of a local class: `<label_prefix>-<class>`."""
        return f"{self.label_prefix}-{kind}"

    def dump(self):
        return dataclasses.asdict(self)


FIELDS = tuple(field.name for field in dataclasses.fields(Names))
PATH_FIELDS = frozenset(name for name in FIELDS if name == "root" or name.endswith(("_libexec", "_env_file", "_libdir"))
                        or name in ("fcd_tune_state", "firecracker_state", "firecracker_build", "image_run_root"))
# Fields a names.json written before they existed may lack: derive() fills each from the others.
DERIVED_FIELDS = frozenset(("firecracker_build",))


def derive(prefix=DEFAULT_PREFIX, overrides=None):
    """The names of `prefix`, with `overrides` ({field: value}) replacing any of them. Raises NamesError."""
    if not isinstance(prefix, str) or len(prefix) > PREFIX_MAX or not PREFIX.fullmatch(prefix):
        raise NamesError("invalid_name_prefix",
                         f"name_prefix must be lowercase words joined by dashes, at most {PREFIX_MAX} characters, "
                         f"not {prefix!r}")
    overrides = {} if overrides is None else overrides
    if not isinstance(overrides, dict):
        raise NamesError("invalid_names", "names must be an object of name overrides")
    unknown = sorted(set(overrides) - set(FIELDS) - {"prefix"})
    if unknown or "prefix" in overrides:
        raise NamesError("unknown_name", f"names has unknown fields {unknown or ['prefix']} (known: {', '.join(FIELDS[1:])})")
    base = prefix if "ci" in prefix.split("-") else f"{prefix}-ci"
    flat = base.replace("-", "")
    user = overrides.get("user", prefix)
    values = {
        "prefix": prefix,
        "title": DEFAULT_TITLE,
        "user": user,
        "group": overrides.get("group", user),
        "label_prefix": base,
        "slice": f"{flat}.slice",
        "control_slice": f"{flat}-control.slice",
        "root": f"/home/{user}/ci-server",
        "fcd_unit": f"{prefix}-fcd.service",
        "fcd_libexec": f"/usr/local/libexec/{prefix}-fcd",
        "fcd_env_file": f"/etc/default/{prefix}-fcd",
        "fcd_tag": f"{prefix}-fcd",
        "fcd_tune_unit": f"{prefix}-fcd-loop-dio.service",
        "fcd_tune_state": f"/var/lib/{prefix}-fcd-tune",
        "fcd_sysctl_file": f"91-{prefix}-fcd-writeback.conf",
        "firecracker_libexec": f"/usr/local/libexec/{prefix}-firecracker",
        "firecracker_unit_prefix": f"{prefix}-fc-",
        "firecracker_tag": f"{prefix}-firecracker",
        "firecracker_state": f"/var/lib/{prefix}-firecracker",
        "firecracker_build": overrides.get("firecracker_state", f"/var/lib/{prefix}-firecracker") + "-build",
        "image_tag": f"{prefix}-fc-image",
        "image_run_root": f"/run/{prefix}-fc-image",
        "hostcache_libexec": f"/usr/local/libexec/{prefix}-hostcache",
        "hostcache_env_file": f"/etc/default/{prefix}-hostcache",
        "uplink_libdir": f"/usr/local/lib/{prefix}-uplink-watch",
        "uplink_state": f"{prefix}-uplink-watch",
        "uplink_env_file": f"/etc/default/{prefix}-uplink-watch",
        "user_agent": f"{base}-route-guard",
    }
    values.update(overrides)
    for name in FIELDS[1:]:
        value = values[name]
        pattern = TITLE if name == "title" else PATH if name in PATH_FIELDS else WORD
        if not isinstance(value, str) or not pattern.fullmatch(value) or ".." in value:
            kind = "a title" if name == "title" else "an absolute path" if name in PATH_FIELDS else "a name"
            raise NamesError("invalid_name", f"names.{name} must be {kind}, not {value!r}")
    for name in ("slice", "control_slice"):
        if not values[name].endswith(".slice"):
            raise NamesError("invalid_name", f"names.{name} must end in .slice, not {values[name]!r}")
    for name in ("fcd_unit", "fcd_tune_unit"):
        if not values[name].endswith(".service"):
            raise NamesError("invalid_name", f"names.{name} must end in .service, not {values[name]!r}")
    return Names(**values)


DEFAULT = derive()


def from_config(raw):
    """The names of a parsed config.json: its `name_prefix` (default DEFAULT_PREFIX) and its `names` overrides."""
    raw = raw or {}
    return derive(raw.get("name_prefix", DEFAULT_PREFIX), raw.get("names"))


def read_config(path):
    try:
        raw = json.loads(Path(path).read_text())
    except OSError as error:
        raise NamesError("missing_config", f"{path}: {error.strerror or error}") from None
    except ValueError as error:
        raise NamesError("invalid_config", f"{path} is not JSON: {error}") from None
    if not isinstance(raw, dict):
        raise NamesError("invalid_config", f"{path} must hold a JSON object")
    return raw


def installed(directory=HERE):
    """The names an installer wrote to `directory`/names.json beside a daemon, or DEFAULT when there is none. A file
    that is there but refused raises: a daemon must not run under another deployment's names."""
    path = Path(directory) / NAMES_FILE
    try:
        text = path.read_text()
    except FileNotFoundError:
        return DEFAULT
    try:
        values = json.loads(text)
    except ValueError as error:
        raise NamesError("invalid_names_file", f"{path} is not JSON: {error}") from None
    if not isinstance(values, dict) or not set(FIELDS) - DERIVED_FIELDS <= set(values) <= set(FIELDS):
        raise NamesError("invalid_names_file", f"{path} must hold every name ({', '.join(FIELDS)})")
    names = derive(values["prefix"], {key: value for key, value in values.items() if key != "prefix"})
    return names


def render(text, names, extra=None):
    """`text` with each `{{field}}` replaced by that name, and each `{{key}}` of `extra` by its value. A placeholder
    that names neither is refused (an unrendered unit must never be installed)."""
    values = {**names.dump(), **(extra or {})}

    def one(match):
        if match.group(1) not in values:
            raise NamesError("unknown_placeholder", f"{{{{{match.group(1)}}}}} names no field")
        return str(values[match.group(1)])

    return PLACEHOLDER.sub(one, text)


def units(names, extra=None, here=HERE):
    """{installed unit name: rendered text} of every unit template in this package."""
    return {render(target, names): render((here / template).read_text(), names, extra)
            for template, target in UNIT_TEMPLATES}


def _pairs(values):
    out = {}
    for value in values or ():
        key, sep, rest = value.partition("=")
        if not sep or not re.fullmatch(r"[a-z_]+", key):
            raise NamesError("invalid_set", f"--set takes key=value, not {value!r}")
        out[key] = rest
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("json").add_argument("--config")
    get = sub.add_parser("get", help="print each field on its own line (an installer reads them in one call)")
    get.add_argument("fields", nargs="+", choices=FIELDS, metavar="FIELD")
    get.add_argument("--config")
    get.add_argument("--write-json", metavar="PATH", help="also write the names as JSON (names.json) to PATH")
    get.add_argument("--write-unit", nargs=2, metavar=("TEMPLATE", "PATH"),
                     help="also render the unit template TEMPLATE to PATH")
    one = sub.add_parser("render")
    one.add_argument("template")
    every = sub.add_parser("units")
    every.add_argument("directory")
    for command in (one, every):
        command.add_argument("--config")
        command.add_argument("--set", action="append", help="KEY=VALUE for an install-time {{KEY}} placeholder")
    args = parser.parse_args(argv)
    try:
        names = from_config(read_config(args.config)) if args.config else DEFAULT
        if args.command == "json":
            print(json.dumps(names.dump(), indent=2, sort_keys=True))
        elif args.command == "get":
            if args.write_json:
                Path(args.write_json).write_text(json.dumps(names.dump(), indent=2, sort_keys=True) + "\n")
            if args.write_unit:
                template, path = args.write_unit
                Path(path).write_text(render(Path(template).read_text(), names))
            print("\n".join(getattr(names, field) for field in args.fields))
        elif args.command == "render":
            sys.stdout.write(render(Path(args.template).read_text(), names, _pairs(args.set)))
        else:
            out = Path(args.directory)
            out.mkdir(parents=True, exist_ok=True)
            for name, text in units(names, _pairs(args.set)).items():
                (out / name).write_text(text)
                print(out / name)
    except (OSError, NamesError) as error:
        print(f"ci_names: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
