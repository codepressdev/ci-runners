#!/usr/bin/env python3
"""One installer for a Linux CI host: what `install.sh` runs. Stdlib only.

    sudo ./install.sh --config /etc/acme-ci/config.json
    ./install.sh --config config.example.json --dry-run --root /tmp/tree

It installs nothing by itself that another installer of this package already installs. In order:

1. Checks the config, before anything on the machine is touched: config.schema.json (each problem names its field),
   then the loaders that read it at run time (ci_names, host_settings, ci_runtime_config, route_guard). The host
   caches' repository ids come from `hostcache.repository_ids`, else each `repositories` entry's `repository_id`.
2. The CI user and group from the config's names (ci_names.py), with a home of its own for the user services and
   lingering on, so they run without a login; the user joins the kvm group.
3. The files this installer owns, each written only when it differs: the VM slice and IPv4 forwarding (the same files
   bootstrap.py writes), a sudoers drop-in for `install.sudo_commands` (none by default; checked with visudo before
   it is put in place), a polkit rule letting the CI user start, stop and restart `install.polkit_units` (by
   default the host caches), the config copied to `<root>/config.json` (names.root), the host caches' settings
   file (HOSTCACHE_* keys it owns; other lines are kept) and, with an `uplink_watch` section, the uplink watch's
   settings file (UPLINK_WATCH_IFACE).
4. bootstrap.py, only when no image exists yet (neither staged fcd assets nor an installed fcd image).
5. The component installers, in order: fcd/install-fcd.sh, install-scheduler.sh (as the CI user),
   hostcache/install-hostcache.sh, install-route-guard.sh (as the CI user) and, with an `uplink_watch` section,
   install-uplink-watch.sh. Each is idempotent and refuses with its own named error; the first failure stops here.

A controller-only deployment (ci_runtime_config.host_mode: `host.mode` "controller", or no class of provider `local`)
runs on a small machine with no KVM: the scheduler and the route guard only. Its plan has no kvm group, no VM slice
or IPv4 forwarding, no host caches (their settings file, polkit default and installer), no bootstrap or image and no
fcd/install-fcd.sh; the user, lingering, sudoers, the config copy, the scheduler, the route guard and (when
configured) the uplink watch are as on a pool host. `install.polkit_units` is then written only when the config sets it.

Re-running is safe: every step above is skipped or leaves the machine as it was when nothing changed.

--dry-run needs no root: it prints the plan (one line per file and per command). Without --root it changes nothing on
the machine: no file is written or removed. With --root DIR it writes under DIR, and only there, every file the install
would write, those the component installers write included (their units rendered as they render them), and the machine
is read from DIR too: a clean machine, except for what DIR already holds (etc/passwd and etc/group entries, an image).

Exit status: 0 done, 2 refused (nothing changed when the refusal is the config's), 1 a step failed.
"""

import argparse
import dataclasses
import grp
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

import bootstrap
import ci_names
import ci_runtime_config
import host_settings
import json_schema
import route_guard

HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent
SCHEMA = PACKAGE / "config.schema.json"
SYSTEM_UNITS = Path("/etc/systemd/system")
HOSTCACHE_UNITS = ("ci-hostcache@gitmirror.service", "ci-hostcache@actions_cache.service",
                   "ci-hostcache@cacheproxy.service", "ci-hostcache@turbo.service")
HOSTCACHE_DEFAULTS = {"cache_max_gib": 100, "proxy_max_gib": 60, "turbo_max_gib": 50}
# fcd's install defaults (install-fcd.sh): the volume file lives on the root filesystem.
FCD_ROOT = "/var/lib/fcd"
FCD_VOLUME_FILE = "/var/lib/fcd.img"


class InstallError(RuntimeError):
    """A refusal: `code`, then what it is about and how to fix it."""

    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code


# ----------------------------------------------------------------------------------------------- the config


def config_problems(raw, schema=None):
    """Every problem with config `raw` (a parsed config.json), as lines that name the field; [] when it is good."""
    schema = json_schema.load(SCHEMA) if schema is None else schema
    found = json_schema.format_errors(json_schema.errors(schema, raw))
    if found:
        return found  # the loaders would only repeat them less clearly
    checks = (("names", lambda: ci_names.from_config(raw)), ("host", lambda: host_settings.settings(raw)),
              ("repositories", lambda: ci_runtime_config.repositories(raw)), ("route_guard", lambda: _guard(raw)))
    for field, check in checks:
        try:
            check()
        except (ValueError, KeyError, TypeError, InstallError) as error:
            found.append(f"{field} {error}")
    try:
        controller = controller_only(raw)
    except (ValueError, KeyError, TypeError) as error:
        field = "host.mode" if isinstance(error, ci_runtime_config.RuntimeConfigError) else "classes"
        found.append(f"{field} {error}")
        controller = False
    if not controller:  # a controller-only host has no host caches to serve repositories
        try:
            hostcache_repository_ids(raw)
        except InstallError as error:
            found.append(f"hostcache.repository_ids {error}")
    return found


def controller_only(raw):
    """Whether `raw` is a controller-only deployment (ci_runtime_config.host_mode): no fcd pool on this host."""
    return ci_runtime_config.controller_only(raw)


def _guard(raw):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.json"
        path.write_text(json.dumps(raw))
        route_guard.load_config(path, env={}, root=tmp)


def hostcache_repository_ids(raw):
    """The GitHub repository ids the Actions cache serves: `hostcache.repository_ids`, else every `repositories`
    entry's `repository_id`. Refused when neither names them all."""
    ids = (raw.get("hostcache") or {}).get("repository_ids")
    if ids:
        return [int(value) for value in ids]
    entries = raw.get("repositories") or []
    found = [entry.get("repository_id") for entry in entries if isinstance(entry, dict)]
    if len(found) != len(entries) or not found or any(not isinstance(value, int) for value in found):
        raise InstallError("missing_hostcache_repository_ids",
                           "the Actions cache serves only repositories named by id: set hostcache.repository_ids, or "
                           "repository_id on every repositories entry (gh api repos/OWNER/NAME --jq .id prints it)")
    return found


def read_config(path):
    try:
        raw = json.loads(Path(path).read_text())
    except OSError as error:
        raise InstallError("missing_config", f"{path}: {error.strerror or error}") from None
    except ValueError as error:
        raise InstallError("invalid_config", f"{path} is not JSON: {error}") from None
    if not isinstance(raw, dict):
        raise InstallError("invalid_config", f"{path} must hold a JSON object")
    return raw


# ------------------------------------------------------------------------------------------------- the plan


@dataclasses.dataclass
class File:
    path: str  # absolute, on the machine
    text: str
    mode: int = 0o644
    owner: str = "root"
    group: str = "root"
    by: str = "install.sh"  # who writes it: this installer, or the component installer named
    merge_keys: tuple = ()  # a settings file: only these KEY= lines are this installer's; others are kept


@dataclasses.dataclass
class Step:
    what: str
    argv: list
    user: str | None = None  # run as this user (with its systemd user manager), else as root
    env: dict = dataclasses.field(default_factory=dict)
    when: str = ""  # why it runs, or why not

    def line(self):
        env = " ".join(f"{k}={v}" for k, v in sorted(self.env.items()))
        who = f"as {self.user}: " if self.user else ""
        return f"run   {who}{env + ' ' if env else ''}{' '.join(_shown(a) for a in self.argv)}"


def _shown(arg):
    arg = str(arg)
    return arg if arg.startswith("<package>/") else shlex.quote(arg)


@dataclasses.dataclass
class Facts:
    """What the plan reads from the machine (or from --root in a dry run)."""
    group_exists: bool
    user_exists: bool
    user_home: str | None
    image_exists: bool

    @classmethod
    def read(cls, names, root):
        if root == Path("/"):
            try:
                grp.getgrnam(names.group)
                group = True
            except KeyError:
                group = False
            try:
                home = pwd.getpwnam(names.user).pw_dir
            except KeyError:
                home = None
        else:
            group = any(line.split(":")[0] == names.group for line in _lines(root / "etc/group"))
            entry = next((line.split(":") for line in _lines(root / "etc/passwd") if line.split(":")[0] == names.user),
                         None)
            home = entry[5] if entry and len(entry) > 5 else None
        image = any(_under(root, path).is_file() for path in (
            f"{names.firecracker_state}-pool/assets/rootfs.ext4", f"{FCD_ROOT}/images/current/rootfs.ext4"))
        return cls(group, home is not None, home, image)


def _lines(path):
    try:
        return path.read_text().splitlines()
    except OSError:
        return []


def _under(root, path):
    return Path(root) / str(path).lstrip("/")


def mount_unit_name(path):
    """`systemd-escape -p --suffix=mount PATH` for a plain path."""
    parts = [part for part in str(path).split("/") if part]
    escaped = ["".join(ch if ch.isalnum() or ch in "_." else f"\\x{ord(ch):02x}" for ch in part) for part in parts]
    return "-".join(escaped) + ".mount"


def unit_as_installed(template, names, substitutions=None):
    """A unit template as the component installers write it: rendered by ci_names, read back by the shell (which drops
    trailing newlines), @KEY@ placeholders replaced with sed, then one newline (printf '%s\\n')."""
    text = ci_names.render((HERE / template).read_text(), names).rstrip("\n")
    for key, value in (substitutions or {}).items():
        text = text.replace(f"@{key}@", value)
    return text + "\n"


def names_json(names):
    return json.dumps(names.dump(), indent=2, sort_keys=True) + "\n"


def polkit_rule(names, units):
    quoted = ", ".join(json.dumps(unit) for unit in units)
    return (f"// {names.title} CI runners: lets {names.user} start, stop and restart these units, and nothing else.\n"
            f"// Written by install.sh from config.json install.polkit_units; re-run install.sh to change it.\n"
            "polkit.addRule(function (action, subject) {\n"
            f"  var units = [{quoted}];\n"
            "  if (\n"
            '    action.id === "org.freedesktop.systemd1.manage-units" &&\n'
            f"    subject.user === {json.dumps(names.user)} &&\n"
            '    units.indexOf(action.lookup("unit")) >= 0 &&\n'
            '    ["start", "stop", "restart"].indexOf(action.lookup("verb")) >= 0\n'
            "  ) {\n"
            "    return polkit.Result.YES;\n"
            "  }\n"
            "  return polkit.Result.NOT_HANDLED;\n"
            "});\n")


def sudoers(names, commands):
    lines = [f"# {names.title} CI runners: written by install.sh from config.json install.sudo_commands."]
    lines += [f"{names.user} ALL=(root) NOPASSWD: {command}" for command in commands]
    return "\n".join(lines) + "\n"


def settings_lines(values):
    return "".join(f"{key}={value}\n" for key, value in values.items())


def _number(value):
    return f"{value:g}" if isinstance(value, float) else str(value)


def plan(raw, facts, env=None, work=None):
    """The ordered actions (File and Step) of an install of config `raw` on a machine described by `facts`."""
    env = os.environ if env is None else env
    names = ci_names.from_config(raw)
    resolved = host_settings.settings(raw)
    home = f"/home/{names.user}"
    root = names.root
    config_path = f"{root}/config.json"
    install = raw.get("install") or {}
    controller = controller_only(raw)
    actions = []
    files = steps = actions  # one ordered list: a file is written where it stands among the commands

    # 2. The user and group.
    if not facts.group_exists:
        steps.append(Step("group", ["groupadd", "--system", names.group]))
    if not facts.user_exists:
        steps.append(Step("user", ["useradd", "--system", "--gid", names.group, "--create-home", "--home-dir", home,
                                   "--shell", "/usr/sbin/nologin", names.user]))
    elif facts.user_home != home:
        # bootstrap.py --host-setup makes the user without a home; its user services need one.
        steps.append(Step("home", ["usermod", "--home", home, names.user], when=f"its home was {facts.user_home}"))
    steps.append(Step("home dir", ["install", "-d", "-o", names.user, "-g", names.group, "-m", "0750", home]))
    if controller:
        steps.append(Step("vm host", [], when="controller-only host: no kvm group, VM slice, IPv4 forwarding, host "
                                              "caches, image or fcd"))
    else:
        steps.append(Step("kvm", ["usermod", "--append", "--groups", "kvm", names.user]))
    steps.append(Step("linger", ["loginctl", "enable-linger", names.user]))

    # 3. This installer's own files.
    if not controller:
        files.append(File(str(SYSTEM_UNITS / names.slice), bootstrap.slice_unit_text(names)))
        sysctl = f"/etc/sysctl.d/90-{names.prefix}-ip-forward.conf"
        files.append(File(sysctl, bootstrap.IP_FORWARD_SYSCTL))
        steps.append(Step("slice", ["systemctl", "daemon-reload"]))
        steps.append(Step("slice", ["systemctl", "start", names.slice]))
        steps.append(Step("ip_forward", ["sysctl", "--load", sysctl]))
    commands = install.get("sudo_commands") or []
    files.append(File(f"/etc/sudoers.d/{names.prefix}-ci-runners", sudoers(names, commands) if commands else "",
                      mode=0o440))
    if not controller or "polkit_units" in install:
        files.append(File(f"/etc/polkit-1/rules.d/50-{names.prefix}-ci-runners.rules",
                          polkit_rule(names, install.get("polkit_units", list(HOSTCACHE_UNITS)))))
    steps.append(Step("state dir", ["install", "-d", "-o", names.user, "-g", names.group, "-m", "0700", root]))
    files.append(File(config_path, json.dumps(raw, indent=2) + "\n", mode=0o600, owner=names.user, group=names.group))
    uplink = raw.get("uplink_watch")
    if controller:
        # 3 (the uplink watch's settings) and 5 (the scheduler, the route guard, the uplink watch): no 4.
        actions += _uplink_settings(names, uplink)
        actions += _scheduler(names, home, root, config_path)
        actions += _route_guard(names, home, root, config_path)
        actions += _uplink_watch(names, uplink, config_path)
        return actions
    cache = {**HOSTCACHE_DEFAULTS, **(raw.get("hostcache") or {})}
    hostcache_settings = {"HOSTCACHE_GITHUB_APP_CONFIG": config_path,
                          "HOSTCACHE_CACHE_REPOSITORY_IDS": ",".join(map(str, hostcache_repository_ids(raw))),
                          "HOSTCACHE_CACHE_MAX_GIB": _number(cache["cache_max_gib"]),
                          "HOSTCACHE_PROXY_MAX_GIB": _number(cache["proxy_max_gib"]),
                          "HOSTCACHE_TURBO_MAX_GIB": _number(cache["turbo_max_gib"])}
    files.append(File(names.hostcache_env_file, settings_lines(hostcache_settings),
                      merge_keys=tuple(hostcache_settings)))
    actions += _uplink_settings(names, uplink)

    # 4. A first image, when there is none.
    work = work or f"/var/tmp/{names.prefix}-bootstrap"
    if facts.image_exists:
        steps.append(Step("bootstrap", [], when="skipped: an image exists"))
    else:
        steps.append(Step("bootstrap", ["python3", "-B", "<package>/linux/bootstrap.py", "--config", config_path,
                                        "--work", work], when="no image yet"))

    # 5. The component installers, and what each of them writes.
    fcd_root = env.get("FCD_ROOT", FCD_ROOT)
    volume = env.get("FCD_VOLUME_FILE", FCD_VOLUME_FILE)
    by = "install-fcd.sh"
    files.append(File(str(SYSTEM_UNITS / names.fcd_unit), unit_as_installed("fcd/fcd.service", names, {"ROOT": fcd_root}),
                      by=by))
    if "host" in raw:
        files.append(File(str(SYSTEM_UNITS / f"{names.fcd_unit}.d/host-settings.conf"),
                          "[Service]\nEnvironment=FCD_CLASS_SHAPES=%s\nEnvironment=FCD_SCRATCH_FLOOR_GIB=%s\n" % (
                              host_settings.fcd_class_shapes(resolved), resolved["mem_reserve_gib"]), by=by))
    if not env.get("FCD_VOLUME_DEVICE"):
        files.append(File(str(SYSTEM_UNITS / mount_unit_name(fcd_root)),
                          f"[Unit]\nDescription={names.title} fcd copy-on-write volume\n\n[Mount]\nWhat={volume}\n"
                          f"Where={fcd_root}\nType=xfs\nOptions=loop,noatime\n\n[Install]\nWantedBy=local-fs.target\n",
                          by=by))
    files.append(File(f"{names.fcd_libexec}/names.json", names_json(names), by=by))
    as_root = {"CI_RUNNERS_CONFIG": config_path}
    steps.append(Step("fcd", ["bash", "<package>/linux/fcd/install-fcd.sh"], env=dict(as_root)))

    actions += _scheduler(names, home, root, config_path)

    by = "install-hostcache.sh"
    files.append(File(str(SYSTEM_UNITS / "ci-hostcache@.service"),
                      unit_as_installed("hostcache/ci-hostcache@.service", names), by=by))
    files.append(File(f"{names.hostcache_libexec}/names.json", names_json(names), by=by))
    steps.append(Step("hostcache", ["bash", "<package>/linux/hostcache/install-hostcache.sh"], env=dict(as_root)))

    actions += _route_guard(names, home, root, config_path)
    actions += _uplink_watch(names, uplink, config_path)
    return actions


def _uplink_settings(names, uplink):
    if uplink is None:
        return []
    values = {"UPLINK_WATCH_IFACE": uplink["iface"]} if uplink.get("iface") else {}
    return [File(names.uplink_env_file, settings_lines(values), merge_keys=("UPLINK_WATCH_IFACE",))]


def _as_user(root, config_path):
    return {"CI_SERVER_ROOT": root, "CI_RUNNERS_CONFIG": config_path}


def _scheduler(names, home, root, config_path):
    user_units = f"{home}/.config/systemd/user"
    actions = [File(f"{user_units}/ci-server-scheduler.service",
                    unit_as_installed("ci-server-scheduler.service", names, {"ROOT": root}),
                    owner=names.user, group=names.group, by="install-scheduler.sh")]
    for unit in ("ci-server-scheduler-recover.service", "ci-server-scheduler-recover.timer"):
        actions.append(File(f"{user_units}/{unit}", unit_as_installed(unit, names, {"ROOT": root}),
                            owner=names.user, group=names.group, by="install-scheduler.sh"))
    actions.append(Step("scheduler", ["bash", "<package>/linux/install-scheduler.sh", "--enable", "--start"],
                        user=names.user, env=_as_user(root, config_path)))
    return actions


def _route_guard(names, home, root, config_path):
    return [File(f"{home}/.config/systemd/user/ci-server-route-guard.service",
                 unit_as_installed("ci-server-route-guard.service", names, {"ROOT": root}),
                 owner=names.user, group=names.group, by="install-route-guard.sh"),
            Step("route guard", ["bash", "<package>/linux/install-route-guard.sh", "--enable", "--start"],
                 user=names.user, env=_as_user(root, config_path))]


def _uplink_watch(names, uplink, config_path):
    if uplink is None:
        return []
    by = "install-uplink-watch.sh"
    return [File(str(SYSTEM_UNITS / "ci-server-uplink-watch.service"),
                 unit_as_installed("ci-server-uplink-watch.service", names, {"LIBDIR": names.uplink_libdir}), by=by),
            File(str(SYSTEM_UNITS / "ci-server-uplink-watch.timer"),
                 unit_as_installed("ci-server-uplink-watch.timer", names), by=by),
            File(f"{names.uplink_libdir}/names.json", names_json(names), by=by),
            Step("uplink watch", ["bash", "<package>/linux/install-uplink-watch.sh", "install", "--config",
                                  config_path, "--enable", "--start"])]


def merged(existing, file):
    """The text to write for `file` over `existing` text (None: no file yet)."""
    if not file.merge_keys or existing is None:
        return file.text
    ours = dict(line.split("=", 1) for line in file.text.splitlines())
    kept = [line for line in existing.splitlines() if line.split("=", 1)[0] not in file.merge_keys]
    return "".join(line + "\n" for line in kept) + settings_lines(ours)


# ---------------------------------------------------------------------------------------------- the machine


class Machine:
    """What a real install does to the machine. Tests give a fake."""

    def __init__(self, root=Path("/")):
        self.root = Path(root)

    def read(self, path):
        try:
            return _under(self.root, path).read_text()
        except OSError:
            return None

    def mode(self, path):
        try:
            return _under(self.root, path).stat().st_mode & 0o7777
        except OSError:
            return None

    def write(self, file, text):
        target = _under(self.root, file.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.partial")
        partial.write_text(text)
        os.chmod(partial, file.mode)
        if self.root == Path("/"):
            shutil.chown(partial, file.owner, file.group)
            if file.path.startswith("/etc/sudoers.d/"):
                checked = subprocess.run(["visudo", "-cf", str(partial)], capture_output=True, text=True)
                if checked.returncode != 0:
                    partial.unlink()
                    raise InstallError("sudoers_refused", f"visudo refused install.sudo_commands: {checked.stdout}"
                                                          f"{checked.stderr}".strip())
        os.replace(partial, target)

    def remove(self, path):
        _under(self.root, path).unlink(missing_ok=True)

    def run(self, step, package):
        argv = [str(a).replace("<package>", str(package)) for a in step.argv]
        env = {**os.environ, **step.env}
        if step.user:
            uid = pwd.getpwnam(step.user).pw_uid
            runtime = f"/run/user/{uid}"
            for _ in range(100):  # lingering starts the user's manager; wait for its bus
                if Path(runtime, "bus").exists():
                    break
                time.sleep(0.1)
            readable = subprocess.run(["runuser", "-u", step.user, "--", "test", "-r", argv[1]])
            if readable.returncode != 0:
                raise InstallError("package_not_readable",
                                   f"{step.user} cannot read {argv[1]}: put the package where the CI user can read it "
                                   "(for example /opt/ci-runners, mode 0755)")
            argv = ["runuser", "-u", step.user, "--", "env", f"HOME=/home/{step.user}", f"XDG_RUNTIME_DIR={runtime}",
                    f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus", *[f"{k}={v}" for k, v in step.env.items()],
                    *argv]
        print(f"install: {step.what}: {shlex.join(argv)}", file=sys.stderr, flush=True)
        if subprocess.run(argv, env=env).returncode != 0:
            raise InstallError("step_failed", f"{step.what} failed (above); fix it and run install.sh again: the steps "
                                              "before it are kept and skipped next time")


def apply(actions, machine, package, dry_run, out=print):
    """In order: write each file (all of them under --root in a dry run; only this installer's on a real machine) and
    run each step. A file is written only when it differs; an empty sudoers file means none. A dry run against the
    machine itself (root /, no --root) only prints: it writes and removes nothing."""
    changes = not dry_run or Path(machine.root) != Path("/")
    for action in actions:
        if isinstance(action, Step):
            if not action.argv:
                out(f"skip  {action.what} ({action.when})")
                continue
            out(action.line())
            if not dry_run:
                machine.run(action, package)
            continue
        file = action
        if not dry_run and file.by != "install.sh":
            continue
        existing = machine.read(file.path)
        text = merged(existing, file)
        if file.path.startswith("/etc/sudoers.d/") and not text:
            if existing is not None:
                out(f"remove {file.path} (install.sudo_commands is empty)")
                if changes:
                    machine.remove(file.path)
            continue
        same = existing == text and (machine.mode(file.path) in (None, file.mode) or dry_run)
        out(f"{'keep ' if same else 'write'} {file.path} {file.mode:04o} {file.owner}:{file.group} ({file.by})")
        if not same and changes:
            machine.write(file, text)


def _platform():
    return {"darwin": "macOS", "win32": "Windows", "cygwin": "Windows"}.get(sys.platform, sys.platform)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    parser.add_argument("--config", required=True, help="the deployment's config.json (config.schema.json)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan; without --root, change nothing on the "
                                                               "machine")
    parser.add_argument("--root", help="with --dry-run: write the planned files under this directory (and nowhere "
                                       "else), and read the machine from it")
    parser.add_argument("--work", help="bootstrap's work directory (default /var/tmp/<prefix>-bootstrap)")
    args = parser.parse_args(argv)
    try:
        if args.root and not args.dry_run:
            raise InstallError("root_needs_dry_run", "--root is for --dry-run (tests); a real install writes to /")
        raw = read_config(args.config)
        problems = config_problems(raw)
        if problems:
            for line in problems:
                print(f"install: config: {line}", file=sys.stderr)
            raise InstallError("config_refused", f"{args.config} has {len(problems)} problem(s), each named above; "
                                                 "nothing on this machine was changed")
        if not args.dry_run and not sys.platform.startswith("linux"):
            raise InstallError("linux_only", f"install.sh is not available on {_platform()}: it installs a Linux CI "
                                             "host (Ubuntu 24.04 with KVM); --dry-run works anywhere")
        if not args.dry_run and os.geteuid() != 0:
            raise InstallError("root_required", "run it with sudo (or use --dry-run)")
        root = Path(args.root or "/").resolve()
        names = ci_names.from_config(raw)
        facts = Facts.read(names, root)
        actions = plan(raw, facts, work=args.work)
        work = Path(args.work or f"/var/tmp/{names.prefix}-bootstrap")
        if not args.dry_run and not facts.image_exists and not controller_only(raw) and (work / "build").exists():
            raise InstallError("bootstrap_work_exists", f"{work}/build is left from an earlier bootstrap: remove {work} "
                                                        "or pass --work with a new directory")
        print(f"install: {names.prefix}: config {names.root}/config.json; {'dry run' if args.dry_run else 'installing'}")
        apply(actions, Machine(root), PACKAGE, args.dry_run)
    except InstallError as error:
        print(f"install: {error}", file=sys.stderr)
        return 1 if error.code == "step_failed" else 2
    if not args.dry_run:
        print(f"install: done; check the host with: sudo {PACKAGE}/doctor --config {names.root}/config.json")
    elif args.root:
        print("install: done (dry run: the planned files were written under --root; nothing else changed)")
    else:
        print("install: done (dry run: nothing changed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
