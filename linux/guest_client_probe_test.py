"""Exercise the baked probe with PATH-isolated executables, without a VM, DB or GitHub."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROBE = Path(__file__).with_name("guest_client_probe.py")
# Stand-in stdout for each command; gh prints a version line plus its release URL.
OUTPUTS = {
    "pg_isready": "pg_isready (PostgreSQL) 16.11 (Ubuntu 16.11-0ubuntu0.24.04.1)",
    "psql": "psql (PostgreSQL) 16.11 (Ubuntu 16.11-0ubuntu0.24.04.1)",
    "gh": (
        "gh version 2.102.1 (2026-10-20)\n"
        "https://github.com/cli/cli/releases/tag/v2.102.1"
    ),
}
# The probe reports one line per command.
VERSIONS = {name: output.split("\n")[0] for name, output in OUTPUTS.items()}


class ClientProbeTests(unittest.TestCase):
    def test_actual_probe_accepts_versions_and_rejects_unusable_clients(self):
        # These stand-ins prove lookup/execute/validation, not package installation,
        # ci-user permissions, or a connection to real PostgreSQL/Redis services.
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)

            def write_client(name, output, exit_code=0, mode=0o755):
                path = bindir / name
                path.write_text(
                    "#!/bin/sh\n"
                    '[ "$#" = 1 ] && [ "$1" = --version ] || exit 99\n'
                    f"printf '%s\\n' '{output}'\n"
                    f"exit {exit_code}\n"
                )
                path.chmod(mode)

            def run_probe():
                return subprocess.run(
                    [sys.executable, str(PROBE)],
                    env={**os.environ, "PATH": directory},
                    capture_output=True,
                    text=True,
                )

            for name, output in OUTPUTS.items():
                write_client(name, output)
            result = run_probe()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), VERSIONS)
            self.assertEqual(result.stderr, "")

            for name in OUTPUTS:
                for failure in (
                    "missing",
                    "nonexecutable",
                    "failing",
                    "empty",
                    "malformed",
                    "multiline",
                ):
                    with self.subTest(command=name, failure=failure):
                        if failure == "missing":
                            (bindir / name).unlink()
                        else:
                            write_client(
                                name,
                                {
                                    "empty": "",
                                    "malformed": "not a client version",
                                    "multiline": OUTPUTS[name] + "\nextra output",
                                }.get(failure, OUTPUTS[name]),
                                exit_code=1 if failure == "failing" else 0,
                                mode=0o644 if failure == "nonexecutable" else 0o755,
                            )
                        result = run_probe()
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        self.assertIn(name, result.stderr)
                        write_client(name, OUTPUTS[name])

    def test_probe_rejects_gh_release_url_for_another_version(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, output in OUTPUTS.items():
                path = Path(directory) / name
                if name == "gh":
                    output = output.replace("/tag/v2.102.1", "/tag/v2.0.0")
                path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\n")
                path.chmod(0o755)
            result = subprocess.run(
                [sys.executable, str(PROBE)],
                env={**os.environ, "PATH": directory},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("gh", result.stderr)


if __name__ == "__main__":
    unittest.main()
