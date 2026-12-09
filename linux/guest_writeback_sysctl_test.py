"""The writeback sysctl guest-setup.sh bakes into Firecracker images, executed, not re-typed."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from image_publication_test import shell_function

GUEST_SETUP = Path(__file__).with_name("guest-setup.sh")


def baked_settings():
    function = shell_function(GUEST_SETUP.read_text(), "write_guest_writeback_sysctl")
    with tempfile.TemporaryDirectory(prefix="guest-sysctl-") as tmp:
        subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{function}\nwrite_guest_writeback_sysctl"],
            check=True,
            env={"PATH": os.environ["PATH"], "CI_SERVER_SYSCTL_DIR": tmp},
        )
        written = Path(tmp) / "91-ci-server-writeback.conf"
        mode = written.stat().st_mode & 0o777
        settings = dict(
            line.split("=", 1) for line in written.read_text().splitlines() if line and not line.startswith("#")
        )
    return settings, mode


class GuestWritebackSysctlTests(unittest.TestCase):
    def test_the_guest_holds_a_jobs_writes_in_ram_for_longer_than_most_jobs_live(self):
        settings, mode = baked_settings()
        self.assertEqual(
            sorted(settings),
            ["vm.dirty_background_ratio", "vm.dirty_expire_centisecs", "vm.dirty_ratio", "vm.dirty_writeback_centisecs"],
        )
        # 600 s: longer than 9 of 10 jobs on the server (p90 522 s), and the kernel default is 30 s.
        self.assertEqual(settings["vm.dirty_expire_centisecs"], "60000")
        # Ratios of available memory, so they shrink on their own as a job's memory grows.
        self.assertEqual((settings["vm.dirty_background_ratio"], settings["vm.dirty_ratio"]), ("40", "60"))
        self.assertLess(int(settings["vm.dirty_background_ratio"]), int(settings["vm.dirty_ratio"]))
        # no periodic flusher: the first-tick flush of a job's opening burst is what the other settings cannot stop
        self.assertEqual(settings["vm.dirty_writeback_centisecs"], "0")
        self.assertEqual(mode, 0o644)


if __name__ == "__main__":
    unittest.main()
