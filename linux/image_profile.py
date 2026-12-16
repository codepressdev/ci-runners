#!/usr/bin/env python3
"""A guest image toolchain profile: what the image builder bakes on top of the base guest, and what a ready guest is.

A profile is a directory:

- `profile.json` (this module checks it; nothing in it is optional by accident):
  - `schema`: 1. `name`: lowercase letters, digits and dashes.
  - `input_root` (optional): the directory, relative to the profile directory, that `inputs` are named from. Without
    it the inputs are files of the profile directory. A profile kept beside a repository names that repository's root.
  - `inputs`: the files the image carries, each a relative path under the input root. They are staged next to the
    builder's sources under the same relative name and hash-bound with them. No absolute path, `..` or link.
  - `pnpm_workspace` (optional): `{"file": <an input>, "extra_projects": [<dir>...]}`. Every project the workspace
    file lists under `packages:` (its package.json and .npmrc), the patch files it lists under `patchedDependencies:`
    and each extra project's package.json, pnpm-lock.yaml and pnpm-workspace.yaml become inputs too.
  - `rust_target_base` (optional): `{"installer": <an input>}`. Only a profile with it accepts a config's
    `rust_target_base` archive pin; the installer is staged as `terminal-rust-base.py`, which the bake runs.
  - `pnpm_pin` (optional): `{"package_json": <an input>}`. Its `packageManager` must be `pnpm@<the config's pnpm
    version>`. Needs `toolchains.pnpm`.
  - `toolchains`: `apt` (Ubuntu packages added to the base ones), `node` (null, or `{"version", "sha256"}` of the
    official linux-x64 tarball: the system Node; an optional `sha256_arm64`, the linux-arm64 tarball's, is what an
    arm64 EC2 image build needs (ec2_spot/build_ami.py --arch arm64)), `pnpm` (true: install the config's pnpm pin), `docker` (true:
    Docker Engine from Docker's apt repository, with the job user in its group).
  - `prepull_images`: image tags pulled into the image's Docker store (needs `toolchains.docker`).
  - `action_archives`: `"owner/repo <40-hex sha>"` rows the runner copies instead of downloading the action.
  - `readiness`: `docker` (a ready guest has a running Docker daemon that passed the smoke container), `pnpm` (the
    pnpm pin answers `pnpm --version`), `kernel_release` (a full-match regular expression the config's guest kernel
    release must match), `tools` (optional `{name: argv}` the guest agent runs as the job user for its info),
    `clients` (optional, default true: guest-setup.sh requires the PostgreSQL clients and the GitHub CLI, psql,
    pg_isready and gh, to answer the job user; false for a profile that installs none of them).
  - `rootfs_size_gib` (optional): whole GiB (1 to 80) of the guest's root disk when the deployment's config sets no
    `host.rootfs_size_gib` (host_settings.py). Without it, 80.
  - `drift`: `{tier: [staged name, ...]}`, the inputs whose change makes an image stale, by how soon a refresh should
    rebuild (`toolchain`: next run; `lockfile`: when the image is old enough). Each name is `profile.json`,
    `bake.sh` or an input.
- `bake.sh`: run by guest-setup.sh as root in the builder guest, after the base guest and the profile's toolchains
  are in and before the runner and readiness checks. It is sourced, so guest-setup.sh's functions and variables are
  available to it (`staged_inputs` is the directory holding the inputs).

The builder reads nothing for an image but its own sources and what the profile names.
"""

import json
from pathlib import Path
import re

SCHEMA = 1
PROFILE_FILE = "profile.json"
BAKE_FILE = "bake.sh"
# Where the profile's own files land among the staged inputs (and in the builder guest's payload).
STAGED_DIR = "profile"
RUST_INSTALLER = "terminal-rust-base.py"
DRIFT_TIERS = ("toolchain", "lockfile")
KEYS = {"schema", "name", "description", "input_root", "inputs", "pnpm_workspace", "rust_target_base", "pnpm_pin",
        "toolchains", "prepull_images", "action_archives", "readiness", "drift", "rootfs_size_gib"}
REQUIRED = {"schema", "name", "inputs", "toolchains", "prepull_images", "action_archives", "readiness", "drift"}
# The base guest's readiness when an image carries no profile (an image from before profiles): Docker and pnpm.
LEGACY_READINESS = {"docker": True, "pnpm": True}


class ProfileError(RuntimeError):
    """A profile the builder will not use. The message is a fixed code, then what it is about."""


def require(ok, code, detail=None):
    if not ok:
        raise ProfileError(code if detail is None else code + ": " + str(detail))


def relative_name(value, code):
    """A plain relative path: no absolute path, no `.`/`..` part, no empty part, no backslash."""
    require(isinstance(value, str) and value and "\\" not in value and not value.startswith("/") and
            all(part not in ("", ".", "..") for part in value.split("/")), code, value)
    return value


def _input_root(directory, row):
    if "input_root" not in row:
        return directory
    value = row["input_root"]
    require(isinstance(value, str) and value and not value.startswith("/"), "profile_input_root_invalid", value)
    root = (directory / value).resolve()
    require(root.is_dir(), "profile_input_root_missing", value)
    return root


def _strings(value, code):
    require(isinstance(value, list) and all(isinstance(item, str) and item for item in value) and
            len(set(value)) == len(value), code)
    return list(value)


def load(directory):
    """The checked profile in `directory`: a dict with the profile's own fields plus `directory` and `root`."""
    directory = Path(directory).resolve()
    require(directory.is_dir(), "profile_directory_missing", directory)
    for name in (PROFILE_FILE, BAKE_FILE):
        path = directory / name
        require(path.is_file() and not path.is_symlink(), "profile_file_missing", name)
    try:
        row = json.loads((directory / PROFILE_FILE).read_text())
    except ValueError as error:
        raise ProfileError("profile_json_unreadable: " + str(error)) from None
    require(isinstance(row, dict), "profile_json_unreadable")
    require(row.get("schema") == SCHEMA, "profile_schema", row.get("schema"))
    unknown = sorted(set(row) - KEYS)
    require(not unknown, "profile_key_unknown", ",".join(unknown))
    missing = sorted(REQUIRED - set(row))
    require(not missing, "profile_key_missing", ",".join(missing))
    require(isinstance(row["name"], str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", row["name"]), "profile_name_invalid")
    inputs = [relative_name(name, "profile_input_invalid") for name in _strings(row["inputs"], "profile_inputs_invalid")]
    reserved = [name for name in inputs if name.split("/")[0] == STAGED_DIR]
    require(not reserved, "profile_input_reserved", ",".join(reserved))

    toolchains = row["toolchains"]
    require(isinstance(toolchains, dict) and set(toolchains) == {"apt", "node", "pnpm", "docker"}, "profile_toolchains_invalid")
    apt = _strings(toolchains["apt"], "profile_apt_invalid")
    require(all(re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", name) for name in apt), "profile_apt_invalid")
    node = toolchains["node"]
    require(node is None or (isinstance(node, dict) and {"version", "sha256"} <= set(node) <= {"version", "sha256", "sha256_arm64"} and
            isinstance(node["version"], str) and re.fullmatch(r"\d+\.\d+\.\d+", node["version"]) and
            all(isinstance(node[key], str) and re.fullmatch(r"[a-f0-9]{64}", node[key])
                for key in ("sha256", "sha256_arm64") if key in node)), "profile_node_pin_invalid")
    require(type(toolchains["pnpm"]) is bool and type(toolchains["docker"]) is bool, "profile_toolchains_invalid")

    readiness = row["readiness"]
    require(isinstance(readiness, dict) and {"docker", "pnpm", "kernel_release"} <= set(readiness) <=
            {"docker", "pnpm", "kernel_release", "tools", "clients"}, "profile_readiness_invalid")
    require(type(readiness["docker"]) is bool and type(readiness["pnpm"]) is bool and
            type(readiness.get("clients", True)) is bool, "profile_readiness_invalid")
    require(not readiness["docker"] or toolchains["docker"], "profile_readiness_needs_docker")
    require(not readiness["pnpm"] or toolchains["pnpm"], "profile_readiness_needs_pnpm")
    pattern = readiness["kernel_release"]
    try:
        require(isinstance(pattern, str) and pattern and re.compile(pattern), "profile_kernel_release_invalid")
    except re.error:
        raise ProfileError("profile_kernel_release_invalid") from None
    tools = readiness.get("tools", {})
    require(isinstance(tools, dict) and all(re.fullmatch(r"[a-z0-9_-]{1,32}", name) and isinstance(argv, list) and argv and
            all(isinstance(part, str) and part for part in argv) for name, argv in tools.items()), "profile_readiness_tools_invalid")

    images = _strings(row["prepull_images"], "profile_prepull_images_invalid")
    require(all(re.fullmatch(r"[a-z0-9][a-z0-9._/:@-]{0,254}", tag) for tag in images), "profile_prepull_images_invalid")
    require(not images or toolchains["docker"], "profile_prepull_needs_docker")
    archives = _strings(row["action_archives"], "profile_action_archives_invalid")
    require(all(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+ [a-f0-9]{40}", pin) for pin in archives),
            "profile_action_archives_invalid")

    workspace = row.get("pnpm_workspace")
    if workspace is not None:
        require(isinstance(workspace, dict) and set(workspace) <= {"file", "extra_projects"} and "file" in workspace,
                "profile_pnpm_workspace_invalid")
        require(workspace["file"] in inputs, "profile_pnpm_workspace_not_an_input", workspace["file"])
        for project in _strings(workspace.get("extra_projects", []), "profile_pnpm_workspace_invalid"):
            relative_name(project, "profile_pnpm_workspace_invalid")
    rust = row.get("rust_target_base")
    if rust is not None:
        require(isinstance(rust, dict) and set(rust) == {"installer"} and rust["installer"] in inputs,
                "profile_rust_target_base_invalid")
    pin = row.get("pnpm_pin")
    if pin is not None:
        require(isinstance(pin, dict) and set(pin) == {"package_json"} and pin["package_json"] in inputs,
                "profile_pnpm_pin_invalid")
        require(toolchains["pnpm"], "profile_pnpm_pin_needs_pnpm")

    size = row.get("rootfs_size_gib", 80)
    require(type(size) is int and 1 <= size <= 80, "profile_rootfs_size_gib_invalid", size)

    drift = row["drift"]
    require(isinstance(drift, dict) and set(drift) <= set(DRIFT_TIERS), "profile_drift_invalid")
    known = {PROFILE_FILE, BAKE_FILE, *inputs}
    for tier, names in drift.items():
        for name in _strings(names, "profile_drift_invalid"):
            require(name in known, "profile_drift_names_unknown_input", name)
    return {**row, "directory": directory, "root": _input_root(directory, row)}


def summary(profile):
    """What the image records and the guest agent reads (/etc/ci-server-inputs.json `profile`)."""
    return {"name": profile["name"], "toolchains": profile["toolchains"], "readiness": profile["readiness"],
            "prepull_images": profile["prepull_images"], "action_archives": profile["action_archives"],
            "drift": profile["drift"]}


def _source(root, name):
    """An input's file under the input root: present, a regular file, and no link on the way."""
    path = root
    for part in name.split("/"):
        path = path / part
        require(not path.is_symlink(), "profile_input_is_a_link", name)
    require(path.is_file(), "profile_input_missing", name)
    return path


def patch_inputs(workspace):
    """Patch files that a pnpm-workspace.yaml lists under patchedDependencies, as paths relative to it.

    `pnpm fetch` fails on a listed patch it cannot read, so the bake needs them next to the lockfile that pins their
    hashes. The bake copies the patches/ directory, so they must live there.
    """
    patches, listed = [], False
    for line in Path(workspace).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            listed = line.rstrip() == "patchedDependencies:"
            continue
        if listed:
            entry = re.fullmatch(r"\s+(?:\"[^\"]+\"|'[^']+'|[^\s:]+):\s+(\S+)\s*", line)
            require(entry, "patched_dependency_unreadable")
            path = Path(entry[1].strip("\"'"))
            require(not path.is_absolute() and path.parts[:1] == ("patches",) and len(path.parts) > 1 and
                    ".." not in path.parts, "patch_path_unsupported")
            patches.append(path.as_posix())
    return patches


def workspace_inputs(root, workspace_file="pnpm-workspace.yaml", extra_projects=()):
    """Manifests that `pnpm install --frozen-lockfile` reads beside the lockfile, for the whole workspace.

    The projects are what the workspace file lists under `packages:`: `dir/*` is every child directory that holds a
    package.json, a plain `dir` is itself; each gives its package.json and the .npmrc beside it. Each extra project (a
    separately locked project the bake installs too) gives its package.json, pnpm-lock.yaml and pnpm-workspace.yaml. A
    directory that is not there stages nothing.
    """
    root = Path(root)
    patterns, listed = [], False
    for line in (root/workspace_file).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            require(not line.startswith("packages:") or line.rstrip() == "packages:", "workspace_packages_unreadable")
            listed = line.rstrip() == "packages:"
            continue
        if listed:
            entry = re.fullmatch(r"\s+-\s+(?:\"([^\"]+)\"|'([^']+)'|([^\s#'\"]+))\s*(?:#.*)?", line)
            require(entry, "workspace_packages_unreadable")
            pattern = next(group for group in entry.groups() if group)
            require(re.fullmatch(r"[\w.@-]+(?:/[\w.@-]+)*(?:/\*)?", pattern) and ".." not in pattern.split("/"),
                    "workspace_package_glob_unsupported")
            patterns.append(pattern)
    names = []
    for pattern in patterns:
        base = Path(pattern.removesuffix("/*"))
        wildcard = pattern.endswith("/*")
        directories = sorted(path.name for path in (root/base).iterdir() if path.is_dir()) if wildcard and (root/base).is_dir() else []
        for directory in ([base/name for name in directories if name != "node_modules"] if wildcard else [base]):
            if (root/directory/"package.json").is_file():
                names += [(directory/name).as_posix() for name in ("package.json", ".npmrc") if (root/directory/name).is_file()]
    for project in extra_projects:
        directory = Path(project)
        names += [(directory/name).as_posix() for name in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml") if (root/directory/name).is_file()]
    for name in names:
        require(not (root/name).is_symlink(), "workspace_input_is_a_link")
    return list(dict.fromkeys(names))


def input_plan(profile):
    """[(staged name, source path)]: every file the profile puts in the image, checked to be there before anything
    is copied or downloaded. The profile's own profile.json and bake.sh come first, under profile/."""
    directory, root = profile["directory"], profile["root"]
    plan = [(STAGED_DIR + "/" + PROFILE_FILE, directory / PROFILE_FILE), (STAGED_DIR + "/" + BAKE_FILE, directory / BAKE_FILE)]
    names = list(profile["inputs"])
    missing = [name for name in names if not (root / name).is_file() and not (root / name).is_symlink()]
    require(not missing, "profile_input_missing", ",".join(missing))
    workspace = profile.get("pnpm_workspace")
    if workspace is not None:
        _source(root, workspace["file"])
        workspace_dir = Path(workspace["file"]).parent
        extras = [(workspace_dir / name).as_posix() for name in patch_inputs(root / workspace["file"])]
        extras += [(workspace_dir / name).as_posix() for name in
                   workspace_inputs(root / workspace_dir, Path(workspace["file"]).name, workspace.get("extra_projects", ()))]
        names += [name.removeprefix("./") for name in extras]
    rust = profile.get("rust_target_base")
    seen = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        staged = RUST_INSTALLER if rust is not None and name == rust["installer"] else name
        plan.append((staged, _source(root, name)))
    staged_names = [name for name, _ in plan]
    require(len(set(staged_names)) == len(staged_names), "profile_inputs_collide")
    return plan


def kernel_release_ok(profile_summary, release):
    """Whether the guest kernel release matches the profile's pattern."""
    return isinstance(release, str) and re.fullmatch(profile_summary["readiness"]["kernel_release"], release) is not None


def readiness(profile_summary):
    """The readiness a profile asks for; an image without a profile asks for the legacy one."""
    if not profile_summary:
        return dict(LEGACY_READINESS)
    return {"docker": profile_summary["readiness"]["docker"], "pnpm": profile_summary["readiness"]["pnpm"]}
