"""Toolchain profiles (image_profile.py): the format, the minimal profile, the standalone build command's plan, what the
builder stages from a profile, and the readiness a profile asks of a guest. Simulated: no download, VM, Docker or root."""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import build_image
import firecracker_image as image
import firecracker_image_builder as builder

HERE = Path(__file__).resolve().parent
PACKAGE = HERE.parent
REPOSITORY = PACKAGE.parents[1]
MINIMAL = HERE / "profiles" / "minimal"
profiles = image.profiles

spec = importlib.util.spec_from_file_location("profile_guest_agent", HERE / "firecracker_guest_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)
ID = "a" * 32
CMDLINE = f"ci.fc_id={ID} ci.fc_ip=172.31.254.2/30 ci.fc_gateway=172.31.254.1 ci.fc_dns=1.1.1.1,9.9.9.9 ci.fc_job_seconds=1200"

# Every file this process opens or lists while `recording` holds a list: an audit hook sees the reads no mock can miss.
recording = None


def _audit(event, args):
    if recording is not None and event in ("open", "os.listdir", "os.scandir") and args and isinstance(args[0], (str, bytes, os.PathLike)):
        recording.append(os.path.realpath(os.fsdecode(args[0])))


sys.addaudithook(_audit)


@contextlib.contextmanager
def reads():
    """The repository files opened or listed inside the block (temporary directories and the system are left out)."""
    global recording
    seen, recording = [], []
    try:
        yield seen
    finally:
        # A checkout of the package alone can sit beside the temporary directory (both under one runner's temp
        # folder), so that directory is left out by name too.
        scratch = Path(os.path.realpath(tempfile.gettempdir()))
        seen.extend(sorted({path for path in recording
                            if Path(path).is_relative_to(REPOSITORY) and not Path(path).is_relative_to(scratch)}))
        recording = None


def write_profile(directory, **changes):
    """A copy of the minimal profile with `changes`, and a bake.sh, in `directory`."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    row = {**json.loads((MINIMAL / "profile.json").read_text()), **changes}
    (directory / "profile.json").write_text(json.dumps(row))
    (directory / "bake.sh").write_text("# SIMULATED bake\n")
    return directory


class Scratch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="image-profile-")
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))


class ProfileFormatTests(Scratch):
    def test_the_minimal_profile_is_ubuntu_the_runner_node_lts_and_git_without_pnpm_or_docker(self):
        profile = profiles.load(MINIMAL)
        self.assertEqual(profile["name"], "minimal")
        self.assertEqual((profile["toolchains"]["pnpm"], profile["toolchains"]["docker"]), (False, False))
        self.assertEqual((profile["readiness"]["pnpm"], profile["readiness"]["docker"]), (False, False))
        self.assertIs(profile["readiness"]["clients"], False, "no PostgreSQL clients or gh to require")
        self.assertEqual(int(profile["toolchains"]["node"]["version"].split(".")[0]) % 2, 0, "an even, LTS, Node line")
        self.assertEqual((profile["inputs"], profile["prepull_images"], profile["action_archives"]), ([], [], []))
        self.assertTrue(profiles.kernel_release_ok(profiles.summary(profile), "6.8.0-147-generic"))
        self.assertFalse(profiles.kernel_release_ok(profiles.summary(profile), "6.8.0-147-generic-extra"))
        self.assertEqual(profiles.input_plan(profile), [("profile/profile.json", MINIMAL / "profile.json"),
                                                         ("profile/bake.sh", MINIMAL / "bake.sh")])

    def test_a_profile_that_asks_for_what_it_does_not_install_or_names_what_it_cannot_is_refused(self):
        minimal = json.loads((MINIMAL / "profile.json").read_text())
        cases = (
            ({"readiness": {**minimal["readiness"], "docker": True}}, "profile_readiness_needs_docker"),
            ({"readiness": {**minimal["readiness"], "pnpm": True}}, "profile_readiness_needs_pnpm"),
            ({"readiness": {**minimal["readiness"], "kernel_release": "6.8.0-["}}, "profile_kernel_release_invalid"),
            ({"readiness": {**minimal["readiness"], "clients": "no"}}, "profile_readiness_invalid"),
            ({"prepull_images": ["postgres:16"]}, "profile_prepull_needs_docker"),
            ({"pnpm_pin": {"package_json": "package.json"}, "inputs": ["package.json"]}, "profile_pnpm_pin_needs_pnpm"),
            ({"inputs": ["../outside.txt"]}, "profile_input_invalid"),
            ({"inputs": ["/etc/hostname"]}, "profile_input_invalid"),
            ({"inputs": ["profile/bake.sh"]}, "profile_input_reserved"),
            ({"drift": {"toolchain": ["nowhere.txt"]}}, "profile_drift_names_unknown_input"),
            ({"drift": {"soon": []}}, "profile_drift_invalid"),
            ({"action_archives": ["acme/widgets v1"]}, "profile_action_archives_invalid"),
            ({"toolchains": {**minimal["toolchains"], "node": {"version": "26", "sha256": "0" * 64}}}, "profile_node_pin_invalid"),
            ({"schema": 2}, "profile_schema"),
            ({"extra": True}, "profile_key_unknown"),
        )
        for index, (changes, code) in enumerate(cases):
            with self.subTest(code=code), self.assertRaisesRegex(profiles.ProfileError, "^" + code):
                profiles.load(write_profile(self.root / str(index), **changes))
        (self.root / "nobake").mkdir()
        (self.root / "nobake" / "profile.json").write_text((MINIMAL / "profile.json").read_text())
        with self.assertRaisesRegex(profiles.ProfileError, "^profile_file_missing: bake.sh"):
            profiles.load(self.root / "nobake")

    def test_an_input_that_is_a_link_is_refused(self):
        directory = write_profile(self.root / "p", inputs=["data.txt"])
        (directory / "data.txt").symlink_to("/etc/hostname")
        with self.assertRaisesRegex(profiles.ProfileError, "profile_input_is_a_link: data.txt"):
            profiles.input_plan(profiles.load(directory))

    def test_guest_setup_reads_each_profile_value_the_way_it_uses_it(self):
        script = (HERE / "guest-setup.sh").read_text()
        body = script[script.index("profile_value() {"):script.index("\n}\n", script.index("profile_value() {")) + 2]
        profile = write_profile(self.root / "p", toolchains={"apt": ["make", "zip"], "node": None, "pnpm": True, "docker": True},
                                action_archives=["acme/widgets " + "a" * 40]) / "profile.json"
        calls = ["name", "toolchains.docker", "toolchains.apt", "toolchains.node.version", "action_archives", "prepull_images"]
        done = subprocess.run(["bash", "-c", "set -euo pipefail\n" + body + "".join(f"\necho \"[{c}]\"; profile_value {c}" for c in calls)],
                              env={**os.environ, "profile_json": str(profile)}, capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout, "[name]\nminimal\n[toolchains.docker]\ntrue\n[toolchains.apt]\nmake\nzip\n"
                                      "[toolchains.node.version]\n[action_archives]\nacme/widgets " + "a" * 40 + "\n[prepull_images]\n")
        lists = body + "\n" + script[script.index("profile_list() {"):script.index("\n}\n", script.index("profile_list() {")) + 2]
        done = subprocess.run(["bash", "-c", "set -euo pipefail\n" + lists + "\nprofile_list apt toolchains.apt\n"
                               "profile_list images prepull_images\necho \"${#apt[@]} ${apt[1]} ${#images[@]}\""],
                              env={**os.environ, "profile_json": str(profile)}, capture_output=True, text=True)
        self.assertEqual(done.stdout, "2 zip 0\n")
        broken = subprocess.run(["bash", "-c", "set -euo pipefail\n" + lists + "\nprofile_list apt toolchains.apt\necho unreachable"],
                                env={**os.environ, "profile_json": str(self.root / "absent.json")}, capture_output=True, text=True)
        self.assertNotEqual(broken.returncode, 0, "an unreadable profile stops the build, not an empty list")
        self.assertNotIn("unreachable", broken.stdout)


def build_args(work, profile=MINIMAL, **changes):
    values = {"profile": str(profile), "release_date": "20261201", "work": str(work), "keyring": "/usr/share/keyrings/ubuntu.gpg",
              "firecracker": "/usr/local/bin/firecracker", "firecracker_sha256": "f" * 64, "runner_version": "2.330.0",
              "runner_sha256": "a" * 64, "pnpm_version": None, "pnpm_sha256": None, "helper": "/usr/local/libexec/x/firecracker_host.py",
              "classes": "small", "boots": 1, "build_seconds": 3600, "dry_run": True, "config": None, "stop": "check",
              "host_policy": None}
    return argparse.Namespace(**{**values, **changes})


class BuildPlanTests(Scratch):
    def no_fetch(self, url, destination):
        self.fail("downloaded " + url)

    def test_a_dry_run_with_the_minimal_profile_reads_nothing_outside_the_package_and_the_profile(self):
        with reads() as seen:
            plan = build_image.build(build_args(self.root / "work"), fetch=self.no_fetch)
        self.assertTrue(plan["dry_run"])
        self.assertTrue(seen, "the plan reads the profile")
        outside = [path for path in seen if not Path(path).is_relative_to(HERE)]
        self.assertEqual(outside, [], "everything read is in the package's linux/ (the builder's sources and profiles/minimal)")
        for path in plan["reads"]:
            self.assertTrue(Path(path).is_relative_to(HERE) or Path(path).is_relative_to(MINIMAL), path)
        self.assertEqual(plan["stages"], ["profile/profile.json", "profile/bake.sh"])
        self.assertEqual(plan["pnpm"], False)
        self.assertTrue(all(row["url"].startswith("https://cloud-images.ubuntu.com/releases/noble/release-20261201/")
                            for row in plan["downloads"]))
        self.assertFalse((self.root / "work").exists(), "a dry run writes nothing")

    def test_work_keeps_downloads_config_and_build_under_the_same_absolute_directory(self):
        work = self.root / "store" / "images" / "candidate"
        plan = build_image.build(build_args(work), fetch=self.no_fetch)
        self.assertEqual(plan["writes"], {"config": str(work / "config.json"), "build": str(work / "build")})
        self.assertTrue(all(Path(row["file"]).is_relative_to(work / "downloads") for row in plan["downloads"]))
        with self.assertRaisesRegex(RuntimeError, "absolute_work_directory_required"):
            build_image.build(build_args("relative"), fetch=self.no_fetch)

    def test_a_profile_naming_a_missing_input_stops_before_any_download_and_names_it(self):
        profile = write_profile(self.root / "p", inputs=["present.txt", "missing.txt"])
        (profile / "present.txt").write_text("SIMULATED")
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), \
                    self.assertRaisesRegex(profiles.ProfileError, r"^profile_input_missing: missing\.txt$"):
                build_image.build(build_args(self.root / "work", profile, dry_run=dry_run), fetch=self.no_fetch)
        self.assertFalse((self.root / "work").exists())
        # The builder's own prepare stops there too, before it reads the config or makes its output.
        with self.assertRaisesRegex(profiles.ProfileError, "missing.txt"):
            image.prepare(self.root / "no-config.json", self.root / "out", profile)
        self.assertFalse((self.root / "out").exists())

    def test_the_pnpm_pin_is_given_exactly_when_the_profile_installs_pnpm(self):
        with self.assertRaisesRegex(RuntimeError, "profile_takes_no_pnpm_pin"):
            build_image.build(build_args(self.root / "w", pnpm_version="9.0.0", pnpm_sha256="b" * 64), fetch=self.no_fetch)
        pnpm = write_profile(self.root / "pnpm", toolchains={"apt": [], "node": None, "pnpm": True, "docker": False})
        with self.assertRaisesRegex(RuntimeError, "profile_needs_pnpm_pin"):
            build_image.build(build_args(self.root / "w", pnpm), fetch=self.no_fetch)
        self.assertTrue(build_image.build(build_args(self.root / "w", pnpm, pnpm_version="9.0.0", pnpm_sha256="b" * 64),
                                          fetch=self.no_fetch)["pnpm"])

    def test_the_build_refuses_to_start_without_the_root_helper_and_its_names(self):
        helper = self.root / "libexec" / "firecracker_host.py"
        helper.parent.mkdir()
        helper.write_text("SIMULATED")
        (helper.parent / "ci_names.py").write_text("SIMULATED")
        with self.assertRaisesRegex(RuntimeError, "helper_names_missing names.json"):
            build_image.build(build_args(self.root / "work", helper=str(helper), dry_run=False), fetch=self.no_fetch)
        with self.assertRaisesRegex(RuntimeError, "helper_missing"):
            build_image.build(build_args(self.root / "work", helper=str(self.root / "absent.py"), dry_run=False), fetch=self.no_fetch)

    def test_the_build_downloads_checks_each_signed_row_and_runs_every_stage_on_the_config_it_wrote(self):
        helper = self.root / "libexec" / "firecracker_host.py"
        helper.parent.mkdir()
        for name in ("firecracker_host.py", "ci_names.py", "names.json"):
            (helper.parent / name).write_text("SIMULATED")
        kernel = bytearray(4096)
        kernel[0x202:0x206] = b"HdrS"
        struct.pack_into("<H", kernel, 0x20e, 0x100)
        kernel[0x300:0x300 + 29] = b"6.8.0-147-generic (SIMULATED)"
        bodies = {build_image.IMAGE_NAME: b"SIMULATED IMAGE", build_image.BOOT_NAMES["kernel"]: bytes(kernel),
                  build_image.BOOT_NAMES["initrd"]: b"SIMULATED INITRD"}
        digest = {name: hashlib.sha256(body).hexdigest() for name, body in bodies.items()}
        fetched = []

        def fetch(url, destination):
            fetched.append(url.rsplit("/release-20261201/", 1)[1])
            name = destination.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if name == "SHA256SUMS":
                listed = [build_image.IMAGE_NAME] if destination.parent.name == "downloads" else list(build_image.BOOT_NAMES.values())
                destination.write_text("".join(f"{digest[n]} *{n}\n" for n in listed))
            else:
                destination.write_bytes(bodies.get(name, b"SIMULATED SIGNATURE"))

        def run(argv, **kwargs):
            self.assertEqual(argv[0], "gpgv")
            return SimpleNamespace(returncode=0, stdout=("[GNUPG:] VALIDSIG " + image.SIGNER + " x\n").encode(), stderr=b"")

        stages = []
        keyring = self.root / "keyring.gpg"
        keyring.write_text("SIMULATED")
        args = build_args(self.root / "work", helper=str(helper), dry_run=False, keyring=str(keyring))
        with patch.object(build_image.os, "geteuid", return_value=0):
            result = build_image.build(args, fetch=fetch, run=run,
                                       run_all=lambda *a, **k: stages.append((a, k)) or {"check": {"passed": True}})
        self.assertEqual(result, {"check": {"passed": True}})
        self.assertEqual(fetched, [name for name, _ in build_image.downloads("20261201")])
        config = json.loads((self.root / "work" / "config.json").read_text())
        self.assertNotIn("pnpm", config, "the minimal profile installs no pnpm")
        self.assertEqual(config["kernel"]["release"], "6.8.0-147-generic")
        self.assertEqual(config["origin"]["sha256"], digest[build_image.IMAGE_NAME])
        self.assertEqual(stages[0][1]["profile"], str(MINIMAL))
        self.assertEqual(stages[0][0][:2], (str(self.root / "work" / "config.json"), str(self.root / "work" / "build")))

    def test_a_kernel_the_profile_does_not_accept_stops_the_build_before_any_stage(self):
        helper = self.root / "libexec" / "firecracker_host.py"
        helper.parent.mkdir()
        for name in ("firecracker_host.py", "ci_names.py", "names.json"):
            (helper.parent / name).write_text("SIMULATED")
        keyring = self.root / "keyring.gpg"
        keyring.write_text("SIMULATED")
        kernel = bytearray(4096)
        kernel[0x202:0x206] = b"HdrS"
        struct.pack_into("<H", kernel, 0x20e, 0x100)
        kernel[0x300:0x300 + 18] = b"6.11.0-9-generic x"
        bodies = {build_image.BOOT_NAMES["kernel"]: bytes(kernel)}

        def body(name):
            return bodies.get(name, b"SIMULATED " + name.encode())

        def fetch(url, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.name == "SHA256SUMS":
                listed = [build_image.IMAGE_NAME] if destination.parent.name == "downloads" else list(build_image.BOOT_NAMES.values())
                destination.write_text("".join(f"{hashlib.sha256(body(n)).hexdigest()} *{n}\n" for n in listed))
            else:
                destination.write_bytes(body(destination.name))

        def run(argv, **kwargs):
            return SimpleNamespace(returncode=0, stdout=("[GNUPG:] VALIDSIG " + image.SIGNER + " x\n").encode(), stderr=b"")

        with patch.object(build_image.os, "geteuid", return_value=0), \
                self.assertRaisesRegex(RuntimeError, "matching_ubuntu_generic_kernel_required 6.11.0-9-generic"):
            build_image.build(build_args(self.root / "work", helper=str(helper), dry_run=False, keyring=str(keyring)),
                              fetch=fetch, run=run, run_all=lambda *a, **k: self.fail("built for a kernel the profile refuses"))

    def test_a_download_that_does_not_match_its_signed_row_stops_the_build(self):
        helper = self.root / "libexec" / "firecracker_host.py"
        helper.parent.mkdir()
        for name in ("firecracker_host.py", "ci_names.py", "names.json"):
            (helper.parent / name).write_text("SIMULATED")
        keyring = self.root / "keyring.gpg"
        keyring.write_text("SIMULATED")

        def fetch(url, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(f"{'0' * 64} *{build_image.IMAGE_NAME}\n" if destination.name == "SHA256SUMS" else "SIMULATED")

        def run(argv, **kwargs):
            return SimpleNamespace(returncode=0, stdout=("[GNUPG:] VALIDSIG " + image.SIGNER + " x\n").encode(), stderr=b"")

        with patch.object(build_image.os, "geteuid", return_value=0), \
                self.assertRaisesRegex(RuntimeError, "download_hash_mismatch " + build_image.IMAGE_NAME):
            build_image.build(build_args(self.root / "work", helper=str(helper), dry_run=False, keyring=str(keyring)),
                              fetch=fetch, run=run, run_all=lambda *a, **k: self.fail("built from an unchecked download"))


class BuildOptionTests(Scratch):
    """--scratch-gib (the RAM scratch drive baked into the class snapshots) and --rust-target-base with its sha256 (a pinned
    archive in the image, for a profile that declares one). Without them the command line, the plan and the build are as before."""

    SCRATCH = "small=6,medium=12,large=24"

    def no_fetch(self, url, destination):
        self.fail("downloaded " + url)

    def rust_profile(self):
        directory = write_profile(self.root / "rust", inputs=["install-base.py"], rust_target_base={"installer": "install-base.py"})
        (directory / "install-base.py").write_text("SIMULATED installer")
        return directory

    def archive(self, data=b"SIMULATED base"):
        path = self.root / "base.tar.gz"
        path.write_bytes(data)
        return str(path), hashlib.sha256(data).hexdigest()

    def test_the_current_command_line_parses_as_before_with_no_scratch_drive_or_base(self):
        args = build_image.parser().parse_args([
            "--profile", str(MINIMAL), "--release-date", "20261201", "--runner-version", "2.330.0", "--runner-sha256", "a" * 64,
            "--firecracker", "/usr/local/bin/firecracker", "--firecracker-sha256", "f" * 64, "--keyring", "/k.gpg",
            "--work", str(self.root / "work"), "--dry-run"])
        self.assertEqual((args.scratch_gib, args.rust_target_base, args.rust_target_base_sha256), ("", None, None))
        plan = build_image.build(args, fetch=self.no_fetch)
        self.assertEqual(plan, build_image.build(build_args(self.root / "work", classes="small,medium,large", boots=20, build_seconds=5400,
                                                            keyring="/k.gpg", helper=image.HELPER), fetch=self.no_fetch))
        self.assertNotIn("scratch_gib", plan)
        self.assertNotIn("rust_target_base", plan)
        self.assertEqual(sorted(plan["operator_files"]), ["firecracker", "keyring"])

    def test_scratch_gib_is_in_the_plan_and_a_value_the_snapshot_stage_refuses_stops_before_any_download(self):
        plan = build_image.build(build_args(self.root / "work", scratch_gib=self.SCRATCH), fetch=self.no_fetch)
        self.assertEqual(plan["scratch_gib"], {"small": 6.0, "medium": 12.0, "large": 24.0})
        for bad, reason in (("tiny=6", "bad_scratch_gib_class"), ("small=0", "bad_scratch_gib_size"), ("small=x", "bad_scratch_gib_size"),
                            ("small=6,small=8", "bad_scratch_gib_class")):
            for dry_run in (True, False):
                with self.subTest(bad=bad, dry_run=dry_run), self.assertRaisesRegex(RuntimeError, reason):
                    build_image.build(build_args(self.root / "work", scratch_gib=bad, dry_run=dry_run), fetch=self.no_fetch)
        self.assertFalse((self.root / "work").exists())

    def test_a_rust_target_base_needs_both_values_a_profile_that_declares_it_and_a_file_that_hashes_to_its_pin(self):
        path, digest = self.archive()
        rust = self.rust_profile()
        cases = ((dict(rust_target_base=path), rust, "rust_target_base_pair_required"),
                 (dict(rust_target_base_sha256=digest), rust, "rust_target_base_pair_required"),
                 (dict(rust_target_base=path, rust_target_base_sha256="XYZ"), rust, "rust_target_base_sha256_invalid"),
                 (dict(rust_target_base="base.tar.gz", rust_target_base_sha256=digest), rust, "rust_target_base_absolute_required"),
                 (dict(rust_target_base=path, rust_target_base_sha256=digest), MINIMAL, "profile_takes_no_rust_target_base"),
                 (dict(rust_target_base=path, rust_target_base_sha256="0" * 64), rust, "rust_target_base_hash_mismatch"))
        for values, profile, reason in cases:
            for dry_run in (True, False):  # before the helper, root or any download
                with self.subTest(reason=reason, values=values, dry_run=dry_run), self.assertRaisesRegex(RuntimeError, reason):
                    build_image.build(build_args(self.root / "work", profile, dry_run=dry_run, **values), fetch=self.no_fetch)
        self.assertFalse((self.root / "work").exists())
        plan = build_image.build(build_args(self.root / "work", rust, rust_target_base=path, rust_target_base_sha256=digest), fetch=self.no_fetch)
        self.assertEqual(plan["rust_target_base"], {"file": path, "sha256": digest})
        self.assertEqual(plan["operator_files"]["rust_target_base"], path)

    def fetched(self):
        """What fetch_verified answers once every download checked out: {name: path} and the kernel's release."""
        files = {}
        for name, _ in build_image.downloads("20261201"):
            path = self.root / "downloads" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"SIMULATED " + name.encode())
            files[name] = path
        return files, "6.8.0-147-generic"

    def build(self, profile=MINIMAL, **values):
        """A whole build with the stages recorded, not run: (run_all's keyword arguments, the config it was given)."""
        helper = self.root / "libexec" / "firecracker_host.py"
        helper.parent.mkdir(exist_ok=True)
        for name in ("firecracker_host.py", "ci_names.py", "names.json"):
            (helper.parent / name).write_text("SIMULATED")
        work = self.root / "work"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()  # fetch_verified made it
        stages = []
        with patch.object(build_image.os, "geteuid", return_value=0):
            build_image.build(build_args(work, profile, helper=str(helper), dry_run=False, classes="small,medium,large", **values),
                              fetched=self.fetched(), run_all=lambda *a, **k: stages.append(k) or {"check": {"passed": True}})
        return stages[0], json.loads((work / "config.json").read_text())

    def test_the_snapshot_stage_gets_the_scratch_drive_and_the_config_the_base_and_neither_without_them(self):
        stages, config = self.build()
        self.assertNotIn("scratch_gib", stages)
        self.assertNotIn("rust_target_base", config)
        path, digest = self.archive()
        stages, config = self.build(self.rust_profile(), scratch_gib=self.SCRATCH, rust_target_base=path, rust_target_base_sha256=digest)
        self.assertEqual(stages["scratch_gib"], {"small": 6.0, "medium": 12.0, "large": 24.0})
        self.assertEqual(config["rust_target_base"], {"file": path, "sha256": digest})
        image.rust_target_base(config, profiles.load(self.root / "rust"))  # the row prepare checks and stages

    def test_run_all_hands_the_scratch_drive_to_the_snapshot_stage(self):
        seen = []
        with patch.object(image, "snapshot", lambda *a, **k: seen.append((a, k)) or {}), contextlib.redirect_stderr(io.StringIO()):
            image.run_all("/c.json", "/out", "/h.py", start="snapshot", stop="snapshot", scratch_gib={"small": 6.0})
        self.assertEqual(seen[0][0][3], {"small": 6.0})


class StagingTests(Scratch):
    """What the builder copies into the image for a profile, read the way prepare reads it."""

    def test_the_minimal_profile_stages_the_sources_and_its_own_files_and_nothing_from_the_repository(self):
        cfg = {"runner": {"version": "2.330.0", "sha256": "a" * 64}}  # no pnpm pin at all: no pnpm check may run
        with reads() as seen:
            sources = image.stage(cfg, profiles.load(MINIMAL), self.root / "inputs")
        self.assertEqual(sorted(sources), sorted((*image.SOURCES, "profile/profile.json", "profile/bake.sh")))
        for path in seen:
            self.assertTrue(Path(path).is_relative_to(HERE), path)
        for forbidden in (PACKAGE / "package.json", REPOSITORY / "package.json", REPOSITORY / "pnpm-lock.yaml"):
            self.assertNotIn(str(forbidden), seen)
        self.assertFalse((self.root / "inputs" / "package.json").exists())

    def test_the_pnpm_pin_is_checked_only_for_a_profile_that_asks_and_then_strictly(self):
        profile_dir = write_profile(self.root / "p", inputs=["package.json"], pnpm_pin={"package_json": "package.json"},
                                    toolchains={"apt": [], "node": None, "pnpm": True, "docker": False})
        (profile_dir / "package.json").write_text(json.dumps({"name": "widgets", "packageManager": "pnpm@9.1.0+sha512.abc"}))
        profile = profiles.load(profile_dir)
        image.stage({"pnpm": {"version": "9.1.0"}}, profile, self.root / "ok")
        with self.assertRaisesRegex(RuntimeError, "source_pnpm_pin_mismatch"):
            image.stage({"pnpm": {"version": "9.2.0"}}, profile, self.root / "bad")
        # The same package.json in a profile without pnpm_pin is only an input: nothing compares it with anything.
        plain = profiles.load(write_profile(self.root / "q", inputs=["package.json"]))
        (self.root / "q" / "package.json").write_text("{}")
        self.assertIn("package.json", image.stage({}, plain, self.root / "plain"))

    def test_a_profile_input_may_not_replace_one_of_the_builders_own_sources(self):
        directory = write_profile(self.root / "p", inputs=["guest-setup.sh"])
        (directory / "guest-setup.sh").write_text("SIMULATED replacement")
        with self.assertRaisesRegex(RuntimeError, "profile_input_collides_with_source guest-setup.sh"):
            image.stage({}, profiles.load(directory), self.root / "inputs")
        # The dry-run plan refuses it too, so a build stops before any download.
        with self.assertRaisesRegex(RuntimeError, "profile_input_collides_with_source guest-setup.sh"):
            build_image.plan(build_args(self.root / "work", profile=str(directory)))

    def test_a_rust_target_base_needs_a_profile_that_installs_it(self):
        archive = self.root / "base.tar.gz"
        archive.write_bytes(b"SIMULATED")
        cfg = {"rust_target_base": {"file": str(archive), "sha256": image.sha(archive)}}
        with self.assertRaisesRegex(RuntimeError, "profile_takes_no_rust_target_base"):
            image.stage(cfg, profiles.load(MINIMAL), self.root / "inputs")
        directory = write_profile(self.root / "rust", inputs=["install-base.py"], rust_target_base={"installer": "install-base.py"})
        (directory / "install-base.py").write_text("SIMULATED installer")
        sources = image.stage(cfg, profiles.load(directory), self.root / "with-base")
        self.assertIn("terminal-rust-base.py", sources, "the installer is staged under the name the bake runs")
        self.assertIn("terminal-rust-base.tar.gz", sources)


DOCKER_AND_PNPM = {"name": "widgets", "toolchains": {"apt": [], "node": {"version": "26.12.1", "sha256": "0" * 64}, "pnpm": True, "docker": True},
                   "readiness": {"docker": True, "pnpm": True, "kernel_release": "6\\.8\\.0-[0-9]+-generic"}}


class GuestReadinessTests(Scratch):
    """The guest agent, the in-guest builder and the host's build and seal checks read readiness from the profile."""

    def guest(self, profile, docker=False, pnpm=False):
        etc = self.root / "etc"
        etc.mkdir(exist_ok=True)
        (etc / "hosts").write_text("127.0.0.1 localhost\n")
        if profile is not None:
            (etc / "ci-server-inputs.json").write_text(json.dumps({"backend": "firecracker", "profile": profile}))
        (self.root / "proc").mkdir(exist_ok=True)
        (self.root / "proc/uptime").write_text("3.0 1.0\n")
        self.commands = []

        def run(argv, timeout=30, data=None):
            self.commands.append(argv)
            tool = argv[7] if argv[:1] == ["/usr/sbin/runuser"] else argv[0]
            if (tool == "docker" and not docker) or (tool == "pnpm" and not pnpm):
                raise agent.GuestError("command_failed")
            return "1001" if argv[-2:] == ["id", "-u"] else "SIMULATED"

        for name in ("state", "runtime", "sys"):
            (self.root / name).mkdir(exist_ok=True)
        return agent.Guest(agent.boot_config(CMDLINE), "BOOT", self.root / "state", self.root / "runtime", run,
                           etc_dir=etc, sys_dir=self.root / "sys", proc_dir=self.root / "proc", resolver=self.root / "resolv.conf")

    def tools(self):
        return {argv[7] for argv in self.commands if argv[:1] == ["/usr/sbin/runuser"]}

    def test_a_minimal_guest_without_dockerd_or_pnpm_is_ready(self):
        guest = self.guest(profiles.summary(profiles.load(MINIMAL)))
        prepared = guest.prepare()
        self.assertEqual((prepared["ready"], prepared["docker_version"], prepared["smoke"]), (True, None, None))
        self.assertNotIn(["systemctl", "start", "docker.service"], self.commands, "no daemon to start")
        info = guest.info()
        self.assertEqual((info["ready"], info["docker_ready"], info["docker_required"], info["uid"]), (True, False, False, 1001))
        self.assertEqual(set(info["tools"]), {"git", "node", "runner"})
        self.assertNotIn("pnpm", self.tools())
        ready = guest.ready()
        self.assertEqual((ready["ready"], ready["docker_ready"], ready["docker_required"]), (True, False, False))

    def test_a_profile_that_requires_docker_and_pnpm_still_enforces_both(self):
        guest = self.guest(DOCKER_AND_PNPM, docker=False, pnpm=True)
        with self.assertRaises(agent.GuestError):
            guest.prepare()  # Docker does not answer
        self.assertEqual(guest.ready()["ready"], False)
        with self.assertRaises(agent.GuestError):
            self.guest(DOCKER_AND_PNPM, docker=True, pnpm=False).info()  # pnpm does not answer its version
        guest = self.guest(DOCKER_AND_PNPM, docker=True, pnpm=True)
        with patch.object(agent.Guest, "smoke", return_value={"service_network": True}):
            self.assertEqual(guest.prepare()["ready"], True)
        self.assertIn(["systemctl", "start", "docker.service"], self.commands)
        self.assertEqual({"pnpm", "docker"} <= set(guest.info()["tools"]), True)
        self.assertEqual(guest.ready()["ready"], True)

    def test_an_image_from_before_profiles_still_needs_docker(self):
        guest = self.guest(None, docker=False, pnpm=True)
        self.assertEqual((guest.ready()["ready"], guest.ready()["docker_required"]), (False, True))

    def provision(self, profile, readiness):
        """firecracker_image_builder.provision up to its readiness check, with every command simulated."""
        payload = self.root / str(builder.PAYLOAD).lstrip("/")
        payload.mkdir(parents=True)
        names = ("guest-setup.sh", "guest_client_probe.py", "guest_loopback_probe.py", "hostcache_preload.mjs",
                 "firecracker_guest_agent.py", "firecracker-guest-agent.service")
        for name in names:
            (payload / name).write_text("SIMULATED " + name)
        for directory in ("etc/systemd/system/multi-user.target.wants", "proc/sys/kernel/random"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        (self.root / "proc/cmdline").write_text("SIMULATED")
        (self.root / "proc/sys/kernel/random/boot_id").write_text("BOOT")
        inputs = {"files": {n: builder.sha(payload / n) for n in names}, "build_seconds": 3600, "apt_quiesce_seconds": 1,
                  "runner": {"version": "2.330.0", "sha256": "a" * 64}, "origin": {},
                  "kernel": {"sha256": "c" * 64, "release": "6.8.0-147-generic"}, "initrd": {"sha256": "d" * 64},
                  "firecracker": {"sha256": "e" * 64}, "profile": profile}
        (self.root / "etc/ci-server-inputs.json").write_text(json.dumps(inputs))
        setup = []

        class Guest:
            def __init__(self, *args, **kwargs):
                pass

            def prepare(self):
                return {"ready": True}

            def info(self):
                return readiness

        fake = SimpleNamespace(boot_config=lambda text: {"id": ID}, configure_network=lambda *a, **k: None, Guest=Guest,
                               runtime_dirs=lambda: None)

        def run(argv, timeout=30):
            if argv[:1] == ["bash"]:
                setup.append(argv)
            return "6.8.0-147-generic" if argv == ["uname", "-r"] else ""

        result = builder.provision(inputs, fake, root=self.root, run=run, emit=lambda *a: None, lock_held=lambda path: False)
        return result, setup

    def test_the_builder_accepts_a_guest_without_docker_only_when_its_profile_carries_none(self):
        minimal = profiles.summary(profiles.load(MINIMAL))
        result, setup = self.provision(minimal, {"ready": True, "uid": 1001, "docker_ready": False})
        self.assertEqual(result["status"], "READY_NOT_QUALIFIED")
        self.assertEqual(len(setup[0]), 4, "guest-setup.sh gets the runner pin and no pnpm pin")
        for path in ("etc/ci-firecracker-build-result.json", "etc/ci-firecracker-image.json"):
            (self.root / path).unlink(missing_ok=True)
        (self.root / "etc/systemd/system/multi-user.target.wants/ci-firecracker-agent.service").unlink()
        shutil.rmtree(self.root / str(builder.PAYLOAD).lstrip("/"))
        with self.assertRaisesRegex(RuntimeError, "builder_readiness_incomplete"):
            self.provision(DOCKER_AND_PNPM, {"ready": True, "uid": 1001, "docker_ready": False})

    def test_sealing_takes_a_guest_without_docker_only_when_the_profile_carries_none(self):
        root = self.root / "guest"
        for path in ("etc", "usr/local/lib/ci-firecracker-build", "var/lib/systemd", "etc/systemd/system/multi-user.target.wants"):
            (root / path).mkdir(parents=True, exist_ok=True)
        (root / "etc/ci-server-inputs.json").write_text("{}")
        (root / "etc/systemd/system/ci-firecracker-image-builder.service").write_text("SIMULATED")
        (root / "etc/systemd/system/multi-user.target.wants/ci-firecracker-image-builder.service").symlink_to("../ci-firecracker-image-builder.service")
        inputs_sha = image.sha(root / "etc/ci-server-inputs.json")
        result = {"status": "READY_NOT_QUALIFIED", "id": "r" * 32, "inputs_sha256": inputs_sha, "sources": {"a": "b"},
                  "readiness": {"ready": True, "uid": 1001, "docker_ready": False}}
        (root / "etc/ci-firecracker-build-result.json").write_text(json.dumps(result))
        (root / "etc/ci-firecracker-image.json").write_text(json.dumps({"build_result_sha256": image.sha(root / "etc/ci-firecracker-build-result.json")}))
        with self.assertRaisesRegex(RuntimeError, "actual_build_readiness_missing_or_mismatch"):
            image.seal_root(root, {"a": "b"}, {"id": "r" * 32}, inputs_sha)
        self.assertEqual(image.seal_root(root, {"a": "b"}, {"id": "r" * 32}, inputs_sha, need_docker=False)["status"],
                         "READY_NOT_QUALIFIED")

    def test_the_host_reads_the_docker_requirement_from_the_verified_profile(self):
        self.assertEqual(profiles.readiness(profiles.summary(profiles.load(MINIMAL))), {"docker": False, "pnpm": False})
        self.assertEqual(profiles.readiness(DOCKER_AND_PNPM), {"docker": True, "pnpm": True})
        self.assertEqual(profiles.readiness(None), {"docker": True, "pnpm": True}, "a build from before profiles")


if __name__ == "__main__":
    unittest.main()
