"""restore_diag, run by an operator as root, never follows a link in a VM's folder (owned by the VM user)."""

import asyncio
import importlib.util
import os
from pathlib import Path
import shutil
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "restore_diag", Path(__file__).resolve().parent / "restore_diag.py"
)
restore_diag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore_diag)


@unittest.skipUnless(hasattr(os, "O_PATH"), "O_PATH and /proc/self/fd are Linux")
class NoFollowTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_api_and_vsock_probes_never_reach_a_socket_through_a_link(self):
        directory = Path(tempfile.mkdtemp(prefix="rdg", dir="/tmp"))
        self.addCleanup(shutil.rmtree, directory, True)
        served = []

        async def serve(reader, writer):
            served.append(True)
            writer.write(b"OK 1\n")
            writer.close()

        other = directory / "other.sock"
        server = await asyncio.start_unix_server(serve, path=str(other))
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        for name in ("api.sock", "v.sock"):
            (directory / name).symlink_to(other)
        self.assertEqual(
            await restore_diag.api_state(directory / "api.sock"),
            "api:ConnectionRefusedError",
        )
        result, _ = await restore_diag.vsock_probe(directory / "v.sock")
        self.assertEqual(result, "os:ConnectionRefusedError")
        self.assertEqual(served, [])
        result, _ = await restore_diag.vsock_probe(
            other
        )  # the socket itself, by its own name
        self.assertEqual(result, "OK")
        self.assertEqual(served, [True])

    def test_the_console_is_never_read_through_a_link(self):
        directory = Path(tempfile.mkdtemp(prefix="rdg", dir="/tmp"))
        self.addCleanup(shutil.rmtree, directory, True)
        secret = directory / "root-only"
        secret.write_bytes(b"secret\n")
        (directory / "console.log").symlink_to(secret)
        with self.assertRaises(OSError):
            restore_diag.console_bytes(directory / "console.log")
        (directory / "real.log").write_bytes(b"booted\n")
        self.assertEqual(
            restore_diag.console_bytes(directory / "real.log"), b"booted\n"
        )


if __name__ == "__main__":
    unittest.main()
