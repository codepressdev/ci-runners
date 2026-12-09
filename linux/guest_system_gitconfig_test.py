"""The system gitconfig guest-setup.sh lets a Firecracker image carry, executed against real git, not re-typed.

`git remote get-url origin` expands insteadOf, and code and tests derive the repository from origin, so the host
mirror's rules must reach only the commands that fetch. A job cannot switch a system include off for the processes
that matter (Turbo's strict env mode strips GIT_CONFIG_NOSYSTEM), so the image must not install one.
"""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from image_publication_test import shell_function

GUEST_SETUP = Path(__file__).with_name("guest-setup.sh")
GITHUB = "https://github.com/acme/codepress.git"
MIRROR = "http://172.31.250.1:8801/acme/codepress"
# What /etc/gitconfig held in earlier snapshot images (read with debugfs).
LEGACY_IMAGE_GITCONFIG = "[include]\n\tpath = /run/ci-hostcache/gitconfig\n"

spec = importlib.util.spec_from_file_location("fc_guest", Path(__file__).with_name("firecracker_guest_agent.py"))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class GuestSystemGitconfigTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="guest-system-gitconfig-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.system = self.root / "etc-gitconfig"
        self.environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": str(self.system),
        }

    def build_guard(self):
        function = shell_function(GUEST_SETUP.read_text(), "assert_no_system_git_rewrites")
        return subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{function}\nassert_no_system_git_rewrites"],
            capture_output=True,
            text=True,
            env=self.environment,
        )

    def origin_reads(self, *include):
        repository = self.root / "repository"
        if not repository.exists():
            subprocess.run(["git", "init", "-q", str(repository)], check=True, env=self.environment)
            subprocess.run(["git", "-C", str(repository), "remote", "add", "origin", GITHUB], check=True, env=self.environment)
        args = [item for path in include for item in ("-c", f"include.path={path}")]
        result = subprocess.run(
            ["git", *args, "-C", str(repository), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            env=self.environment,
            check=True,
        )
        return result.stdout.strip()

    def publish_rules(self):
        config = {**agent.HOSTCACHE, "run_dir": str(self.root / "hostcache")}
        agent.hostcache_wiring(config, reachable=lambda address, port: True,
                               repositories=lambda address, port: ("acme/codepress",))
        return self.root / "hostcache" / "gitconfig"

    def test_the_build_fails_for_the_system_include_the_snapshot_images_carry(self):
        self.system.write_text(LEGACY_IMAGE_GITCONFIG)
        result = self.build_guard()
        self.assertNotEqual(result.returncode, 0, "an image whose /etc/gitconfig includes the mirror rules must not build")
        self.assertIn("include.path", result.stderr)
        # The reason, shown on real git: origin reads the mirror once the published file is included system-wide.
        rules = self.publish_rules()
        self.system.write_text(f"[include]\n\tpath = {rules}\n")
        self.assertEqual(self.origin_reads(), MIRROR)

    def test_the_build_fails_for_any_system_wide_url_rewrite(self):
        for text in ('[url "https://mirror.example/x"]\n\tinsteadOf = https://github.com/x\n',
                     '[url "https://github.com/x"]\n\tpushInsteadOf = https://github.com/x\n'):
            with self.subTest(text=text):
                self.system.write_text(text)
                self.assertNotEqual(self.build_guard().returncode, 0)

    def test_the_build_fails_for_a_conditional_include_of_the_rules(self):
        # git lists it as includeif.<condition>.path, which `^include\.` does not match.
        rules = self.publish_rules()
        self.system.write_text(f'[includeIf "gitdir:/"]\n\tpath = {rules}\n')
        result = self.build_guard()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("includeif", result.stderr)
        self.assertEqual(self.origin_reads(), MIRROR, "the include applies: this is the state the guard must stop")

    def test_the_build_does_not_pass_on_a_system_gitconfig_git_cannot_read(self):
        self.system.write_text("[include\n\tpath = /run/ci-hostcache/gitconfig\n")
        result = self.build_guard()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("bad config line", result.stderr)

    def test_an_image_without_a_system_gitconfig_builds_and_keeps_origin_on_github(self):
        self.assertFalse(self.system.exists())
        self.assertEqual(self.build_guard().returncode, 0)
        # Other system settings are allowed.
        self.system.write_text('[filter "lfs"]\n\tclean = git-lfs clean -- %f\n')
        self.assertEqual(self.build_guard().returncode, 0)
        self.system.unlink()
        rules = self.publish_rules()
        self.assertEqual(rules.read_text(), agent.git_mirror_rules("172.31.250.1", 8801, ["acme/codepress"]))
        # Published, not included: only a command handed the file is sent to the mirror.
        self.assertEqual(self.origin_reads(), GITHUB)
        self.assertEqual(self.origin_reads(rules), MIRROR)


if __name__ == "__main__":
    unittest.main()
