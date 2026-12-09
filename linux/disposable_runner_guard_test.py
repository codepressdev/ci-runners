"""disposable-runner-guard.sh: root CI jobs run only on GitHub-hosted runners or server Firecracker guests."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

GUARD = Path(__file__).with_name("disposable-runner-guard.sh")


class DisposableRunnerGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="disposable-guard-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.marker = self.dir / "ci-firecracker-image.json"

    def guard(self, environment, sudo=None):
        path = os.environ["PATH"]
        if sudo is not None:
            # A stand-in for the guest's passwordless sudo (or a sudo that asks for a password).
            bin_dir = self.dir / "bin"
            bin_dir.mkdir(exist_ok=True)
            fake = bin_dir / "sudo"
            fake.write_text(sudo)
            fake.chmod(0o755)
            path = f"{bin_dir}:{path}"
        env = {"PATH": path, "CI_FIRECRACKER_IMAGE_MARKER": str(self.marker), "RUNNER_NAME": "test-runner"}
        if environment is not None:
            env["RUNNER_ENVIRONMENT"] = environment
        return subprocess.run(["bash", str(GUARD)], env=env, capture_output=True, text=True, check=False)

    def assertRefused(self, result, environment):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error::This job creates OS accounts as root; it runs only on a disposable runner", result.stdout)
        self.assertIn(f"got RUNNER_ENVIRONMENT '{environment}'", result.stdout)

    def test_a_github_hosted_runner_is_accepted(self):
        result = self.guard("github-hosted")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("disposable runner: GitHub-hosted", result.stdout)

    def test_a_server_firecracker_guest_is_accepted(self):
        self.marker.write_text(json.dumps({"schema": 1, "backend": "firecracker"}))
        result = self.guard("self-hosted")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("disposable runner: server Firecracker guest", result.stdout)

    def test_a_root_only_marker_is_read_through_passwordless_sudo(self):
        # The image builder runs with UMask=0077, so the guest's marker is 0600 root:root.
        self.marker.write_text(json.dumps({"schema": 1, "backend": "firecracker"}))
        self.marker.chmod(0)
        self.addCleanup(self.marker.chmod, 0o600)
        if os.access(self.marker, os.R_OK):
            self.skipTest("running as root: every file is readable")
        passwordless = '#!/bin/sh\n[ "$1" = -n ] && [ "$2" = cat ] || exit 1\nshift 2\nchmod 0600 "$2" && exec cat "$2"\n'
        result = self.guard("self-hosted", sudo=passwordless)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("disposable runner: server Firecracker guest", result.stdout)

    def test_a_root_only_marker_without_sudo_is_refused(self):
        self.marker.write_text(json.dumps({"schema": 1, "backend": "firecracker"}))
        self.marker.chmod(0)
        self.addCleanup(self.marker.chmod, 0o600)
        if os.access(self.marker, os.R_OK):
            self.skipTest("running as root: every file is readable")
        self.assertRefused(self.guard("self-hosted", sudo="#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n"), "self-hosted")

    def test_a_self_hosted_runner_without_the_marker_is_refused(self):
        # Another self-hosted runner, such as a Mac host runner, and a developer's machine look like this.
        self.assertRefused(self.guard("self-hosted"), "self-hosted")

    def test_an_unset_runner_environment_without_the_marker_is_refused(self):
        self.assertRefused(self.guard(None), "unset")

    def test_a_marker_naming_another_backend_is_refused(self):
        self.marker.write_text(json.dumps({"schema": 1, "backend": "lxd"}))
        self.assertRefused(self.guard("self-hosted"), "self-hosted")

    def test_a_malformed_marker_is_refused(self):
        self.marker.write_text("{not json")
        self.assertRefused(self.guard("self-hosted"), "self-hosted")

    def test_a_symlinked_marker_is_refused(self):
        real = self.dir / "elsewhere.json"
        real.write_text(json.dumps({"backend": "firecracker"}))
        self.marker.symlink_to(real)
        self.assertRefused(self.guard("self-hosted"), "self-hosted")

    def test_a_directory_at_the_marker_path_is_refused(self):
        self.marker.mkdir()
        self.assertRefused(self.guard("self-hosted"), "self-hosted")


if __name__ == "__main__":
    unittest.main()
