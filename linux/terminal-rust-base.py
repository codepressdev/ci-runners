#!/usr/bin/env python3
"""Optional image-carried dependency cache for Terminal's Tauri and PTY targets.

Capture immediately after an exact Swatinem restore, before any compiler runs:
that cache has already pruned the workspace's own artifacts. The image rootfs
is private COW per VM, so hardlinks here write directory metadata, not 3+ GB of
artifact contents. Any incompatible base or failed link is an ordinary miss.
"""
import argparse
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib

BASE = Path("/opt/ci/terminal-rust-base")
TARGET = Path("apps/terminal/src-tauri/target")
TARGETS = {"target": TARGET, "pty-target": Path("apps/terminal/pty-broker/target")}
TREES = (*TARGETS, "registry", "git")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def input_sha(path):
    """Own releases rebuild through Cargo; their version is not a dependency key."""
    if path.name not in ("Cargo.toml", "Cargo.lock"):
        return sha(path)
    value = tomllib.loads(path.read_text())
    if path.name == "Cargo.toml":
        package = value.get("package", {})
        if isinstance(package.get("version"), str):
            package["version"] = "<local-package-version>"
    else:
        for package in value.get("package", []):
            if "source" not in package and "version" in package:
                package["version"] = "<local-package-version>"
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def absolute(path):
    """Keep Cargo's literal paths and refuse redirects at every ancestor."""
    path = Path(os.path.abspath(path))
    require(all(not item.is_symlink() for item in (path, *path.parents)), "symlink_path")
    return path


def version(tool, cwd):
    return subprocess.run([tool, "-vV"], cwd=cwd, check=True, capture_output=True, text=True).stdout


def compatibility(workspace, cargo_home, env=None, tool_version=version):
    workspace, cargo_home = absolute(workspace), absolute(cargo_home)
    env = os.environ if env is None else env
    crate = workspace/TARGET.parent
    files, seen = {}, set()

    def record(path):
        path = absolute(path)
        files[str(path)] = input_sha(path) if path.is_file() else None

    def manifest(path):
        path = absolute(path)
        require(path.is_relative_to(workspace), "external_path_dependency")
        if path in seen:
            return
        seen.add(path)
        record(path)
        record(path.with_name("Cargo.lock"))
        data = tomllib.loads(path.read_text())

        def dependencies(table):
            for name, value in table.items():
                if name in ("dependencies", "build-dependencies", "dev-dependencies", "patch", "replace"):
                    for spec in value.values():
                        if isinstance(spec, dict) and "path" in spec:
                            manifest(path.parent/spec["path"]/"Cargo.toml")
                        elif isinstance(spec, dict):
                            dependencies({"dependencies": spec})
                elif name in ("target", "workspace") and isinstance(value, dict):
                    if name == "workspace":
                        dependencies(value)
                    else:
                        for target in value.values():
                            dependencies(target)
        dependencies(data)

    for target in TARGETS.values():
        current = workspace/target.parent
        require((current/"Cargo.toml").is_file() and (current/"Cargo.lock").is_file(), "missing_rust_inputs")
        manifest(current/"Cargo.toml")
        for directory in (current, *current.parents):
            for name in ("rust-toolchain", "rust-toolchain.toml", ".cargo/config", ".cargo/config.toml"):
                record(directory/name)
            if directory.is_relative_to(workspace) and (directory/"Cargo.toml").is_file():
                manifest(directory/"Cargo.toml")
    for name in ("config", "config.toml"):
        record(cargo_home/name)
    compiler_env = {name: hashlib.sha256(value.encode()).hexdigest() for name, value in env.items()
                    if re.match(r"^(RUST|CARGO_(BUILD|TARGET|PROFILE|ENCODED_RUSTFLAGS)|CC(?:_|$)|CXX(?:_|$)|AR(?:_|$)|LD(?:_|$)|CFLAGS|CXXFLAGS|LDFLAGS|PKG_CONFIG|OPENSSL|SDKROOT$|MACOSX_DEPLOYMENT_TARGET$)", name)}
    # Swatinem sets this default at restore; a hit must preserve it in GITHUB_ENV.
    compiler_env["CARGO_INCREMENTAL"] = hashlib.sha256(env.get("CARGO_INCREMENTAL", "0").encode()).hexdigest()
    return {"workspace": str(workspace), "cargo_home": str(cargo_home),
            "system": platform.system(), "arch": platform.machine(),
            "os_release": sha("/etc/os-release"), "rustc": tool_version("rustc", crate),
            "cargo": tool_version("cargo", crate), "inputs": files, "environment": compiler_env}


def entries(root):
    """Only files and directories: neither capture nor install accepts links."""
    root = absolute(root)
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in sorted((*dirs, *files)):
            path = Path(directory)/name
            mode = path.lstat().st_mode
            require(stat.S_ISDIR(mode) or stat.S_ISREG(mode), "non_regular_cache_entry")
            yield path


def inventory(paths):
    sizes = [path.stat().st_size for path in paths if path.is_file()]
    return {"files": len(sizes), "bytes": sum(sizes)}


def capture(output, workspace, cargo_home, from_restored_cache=False, **kwargs):
    require(from_restored_cache, "capture_requires_pruned_cache_restore_before_compilation")
    workspace, cargo_home = absolute(workspace), absolute(cargo_home)
    trees = {name: workspace/target for name, target in TARGETS.items()}
    trees.update({name: cargo_home/name for name in ("registry", "git") if (cargo_home/name).exists()})
    require(all(trees[name].is_dir() for name in TARGETS), "empty_rust_target")
    paths = {name: list(entries(root)) for name, root in trees.items()}
    counts = {name: inventory(items) for name, items in paths.items()}
    require(all(counts[name]["files"] for name in TARGETS), "empty_rust_target")
    value = {"schema": 1, "compatibility": compatibility(workspace, cargo_home, **kwargs),
             "trees": list(trees), "inventory": counts}
    # Preserve the exact captured inputs for provenance without invalidating
    # dependency reuse when only an own package's release version changes.
    value["input_sha256"] = {name: sha(name) if digest is not None else None
                             for name, digest in value["compatibility"]["inputs"].items()}
    output = absolute(output)
    require(not output.exists(), "new_archive_required")
    try:
        with tarfile.open(output, "w:gz", dereference=True, compresslevel=1) as archive:
            content = json.dumps(value, sort_keys=True).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(content), 0o644
            archive.addfile(info, io.BytesIO(content))
            for name, root in trees.items():
                for path in (root, *paths[name]):
                    info = archive.gettarinfo(str(path), name+"/"+path.relative_to(root).as_posix())
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    nanoseconds = path.stat().st_mtime_ns
                    info.pax_headers["mtime"] = f"{nanoseconds//1_000_000_000}.{nanoseconds%1_000_000_000:09d}"
                    if path.is_file():
                        with path.open("rb") as stream:
                            archive.addfile(info, stream)
                    else:
                        archive.addfile(info)
        return {"file": str(output), "sha256": sha(output)}
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def manifest_value(value):
    require(isinstance(value, dict) and value.get("schema") == 1 and
            isinstance(value.get("compatibility"), dict) and isinstance(value.get("trees"), list) and
            set(TARGETS) <= set(value["trees"]) and len(set(value["trees"])) == len(value["trees"]) and
            set(value["trees"]) <= set(TREES), "invalid_manifest")
    require(isinstance(value.get("inventory"), dict) and set(value["inventory"]) == set(value["trees"]) and
            all(isinstance(counts, dict) and set(counts) == {"files", "bytes"} and
                all(type(number) is int and number >= 0 for number in counts.values())
                for counts in value["inventory"].values()), "invalid_inventory")
    return value


def install(archive_path, expected_sha, base=BASE, owner=(1001, 1001)):
    """Verify the pin and the complete archive before touching the destination."""
    archive_path, base = absolute(archive_path), absolute(base)
    require(re.fullmatch(r"[a-f0-9]{64}", expected_sha) and sha(archive_path) == expected_sha, "archive_sha_mismatch")
    require(not base.exists(), "new_base_required")
    with tarfile.open(archive_path, "r:*") as archive:
        members = archive.getmembers()
        paths = set()
        for member in members:
            path = PurePosixPath(member.name)
            require(not path.is_absolute() and ".." not in path.parts and path.parts and
                    path.parts[0] in (*TREES, "manifest.json") and member.name not in paths and
                    (member.isdir() or member.isreg()) and not member.pax_headers.get("linkpath"), "unsafe_archive_entry")
            require(path.parts[0] != "manifest.json" or (len(path.parts) == 1 and member.isreg()), "unsafe_manifest_entry")
            paths.add(member.name)
        value = manifest_value(json.load(archive.extractfile("manifest.json")))
        require({PurePosixPath(member.name).parts[0] for member in members} == {"manifest.json", *value["trees"]}, "archive_tree_mismatch")
        require(all(any(member.isreg() and member.name.startswith(name+"/") for member in members) for name in TARGETS), "empty_rust_target")
        for name in value["trees"]:
            sizes = [member.size for member in members if member.isreg() and member.name.startswith(name+"/")]
            require(value["inventory"][name] == {"files": len(sizes), "bytes": sum(sizes)}, "archive_inventory_mismatch")
        base.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".terminal-rust-base-", dir=base.parent) as temporary:
            staged = Path(temporary)/"base"
            staged.mkdir(mode=0o755)
            for member in members:
                destination = staged/member.name
                destination.parent.mkdir(parents=True, exist_ok=True)
                if member.isdir():
                    destination.mkdir(exist_ok=True)
                else:
                    with destination.open("xb") as stream:
                        shutil.copyfileobj(archive.extractfile(member), stream)
                    # ci must own hardlinked artifacts (fs.protected_hardlinks),
                    # while root-owned base directories prevent replacing them.
                    if owner is not None:
                        os.chown(destination, *owner)
                    destination.chmod(0o755 if member.mode & 0o111 else 0o644)
                nanoseconds = int(Decimal(member.pax_headers.get("mtime", str(member.mtime)))*1_000_000_000)
                os.utime(destination, ns=(nanoseconds, nanoseconds))
            for directory, _, _ in os.walk(staged):
                Path(directory).chmod(0o755)
            (staged/"ready.json").write_text(json.dumps({"schema": 1, "archive_sha256": expected_sha,
                                                        "manifest_sha256": sha(staged/"manifest.json")}))
            (staged/"ready.json").chmod(0o644)
            os.rename(staged, base)


def seed(workspace, cargo_home, base=BASE, env=None, link=os.link, **kwargs):
    """Return a miss after cleaning every partially created hardlink."""
    env = os.environ if env is None else env
    made_files, made_dirs = [], []
    try:
        require(env.get("RUNNER_NAME", "").startswith("fc-ci-"), "not_firecracker")
        workspace, cargo_home, base = absolute(workspace), absolute(cargo_home), absolute(base)
        marker = json.loads(absolute(base/"ready.json").read_text())
        manifest_path = absolute(base/"manifest.json")
        require(isinstance(marker, dict) and marker.get("schema") == 1 and re.fullmatch(r"[a-f0-9]{64}", marker.get("archive_sha256", "")) and
                marker.get("manifest_sha256") == sha(manifest_path), "invalid_ready_marker")
        value = manifest_value(json.loads(manifest_path.read_text()))
        require(value["compatibility"] == compatibility(workspace, cargo_home, env=env, **kwargs), "incompatible_base")
        plan = []
        for name in value["trees"]:
            source = base/name
            require(source.is_dir(), "missing_base_tree")
            paths = list(entries(source))
            require(inventory(paths) == value["inventory"][name], "incomplete_base_tree")
            destination = workspace/TARGETS[name] if name in TARGETS else cargo_home/name
            for path in (source, *paths):
                target = absolute(destination/path.relative_to(source))
                if path.is_dir():
                    require(not target.exists() or target.is_dir(), "destination_conflict")
                else:
                    require(not target.exists(), "destination_conflict")
                ancestor = target.parent
                while not ancestor.exists():
                    ancestor = ancestor.parent
                require(path.stat().st_dev == ancestor.stat().st_dev, "different_filesystem")
                plan.append((path, target))
        for source, target in plan:
            missing = []
            directory = target if source.is_dir() else target.parent
            while not directory.exists():
                missing.append(directory)
                directory = directory.parent
            for directory in reversed(missing):
                directory.mkdir()
                made_dirs.append(directory)
            if source.is_file():
                link(source, target, follow_symlinks=False)
                made_files.append(target)
        return True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        for path in reversed(made_files):
            path.unlink()
        for path in reversed(made_dirs):
            path.rmdir()
        print("terminal Rust base miss: "+type(error).__name__, file=sys.stderr)
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="op", required=True)
    export = operations.add_parser("capture")
    export.add_argument("output")
    export.add_argument("--from-restored-cache", action="store_true", required=True)
    bake = operations.add_parser("install")
    bake.add_argument("archive")
    bake.add_argument("sha256")
    for command in (bake, operations.add_parser("seed")):
        command.add_argument("--base", default=str(BASE))
    for command in (export, operations.choices["seed"]):
        command.add_argument("--workspace", default=os.environ.get("GITHUB_WORKSPACE"))
        command.add_argument("--cargo-home", default=os.environ.get("CARGO_HOME", str(Path.home()/".cargo")))
    args = parser.parse_args(argv)
    try:
        if args.op == "capture":
            print(json.dumps(capture(args.output, args.workspace, args.cargo_home, args.from_restored_cache)))
        elif args.op == "install":
            install(args.archive, args.sha256, args.base)
        else:
            return 0 if seed(args.workspace, args.cargo_home, args.base) else 1
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as error:
        print("terminal Rust base: "+type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
