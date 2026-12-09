#!/usr/bin/env python3
"""Snapshot verification shutdown: real hashes and SIGTERM, with host effects faked."""

import asyncio
import concurrent.futures
import hashlib
import importlib.util
import json
from pathlib import Path
import signal
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "fcd_verify_stop", Path(__file__).with_name("fcd.py")
)
fcd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fcd)
GENEROUS = 30  # only bounds hangs; every successful wait has an independent producer


class HashStopTest(unittest.TestCase):
    def test_cancelled_reads_never_return_a_partial_digest(self):
        for stop_before_read in (False, True):
            with self.subTest(stop_before_read=stop_before_read):
                stop = threading.Event()
                reads = []
                if stop_before_read:
                    stop.set()

                class Stream:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_):
                        self.closed = True

                    def readinto(self, buffer):
                        assert not reads, "hash continued reading after shutdown"
                        reads.append(True)
                        buffer[:4] = b"data"
                        stop.set()
                        return 4

                stream = Stream()
                with patch.object(fcd, "open", return_value=stream, create=True):
                    with self.assertRaises(concurrent.futures.CancelledError):
                        fcd.hash_file("snapshot", stop)
                self.assertEqual(len(reads), 0 if stop_before_read else 1)
                self.assertTrue(stream.closed)

    def test_uncancelled_hash_still_reads_every_byte(self):
        data = b"full integrity check" * 100
        with tempfile.TemporaryDirectory(prefix="fcd-hash-") as root:
            path = Path(root) / "memory"
            path.write_bytes(data)
            with patch.object(fcd, "HASH_CHUNK", 31):
                self.assertEqual(
                    fcd.hash_file(path, threading.Event()), hashlib.sha256(data).hexdigest()
                )


async def sigterm_child():
    """Run the production signal/shutdown path; never invoke a real host operation."""
    loop = asyncio.get_running_loop()
    ready, reading = asyncio.Event(), asyncio.Event()
    hashes, readers, cancelled, events = [], [], [], []
    lock = threading.Lock()
    state = SimpleNamespace(host=None, swept=False)
    real_hash = fcd.hash_file

    class Host(fcd.SystemHost):
        def __init__(self, cfg):
            super().__init__(cfg)
            state.host = self

        async def purge_trash(self):
            return 0

        async def sweep(self):
            assert self.verify_stop.is_set(), "SIGTERM did not request hash cancellation"
            assert readers and all(
                not thread.is_alive() for thread in readers
            ), "verifier outlived close"
            assert len(cancelled) == len(hashes), "a hash escaped cancellation"
            assert not self.snapshots, "interrupted verification published a snapshot"
            assert not any(event == "snapshot_ready" for event in events)
            state.swept = True

    class Daemon:
        def __init__(self, cfg, host):
            self.host, self.slots = host, []

        async def start(self):
            self.host.loop = loop
            snapshot = SimpleNamespace(
                klass="small",
                files={
                    name: (hashlib.sha256(b"data").hexdigest(), 4)
                    for name in fcd.SNAPSHOT_FILES
                },
                path=lambda name: name,
            )
            self.host.snapshot_status["small"] = {
                "state": "verifying", "error": None
            }
            self.host.verify_task = asyncio.create_task(
                self.host._verify_snapshots([snapshot])
            )

        async def bind(self):
            pass

        async def shutdown(self):
            assert self.host.verify_stop.is_set(), (
                "signal handler did not stop verification before VM shutdown"
            )

    class SlowStream:
        def __init__(self):
            self.reads = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def readinto(self, buffer):
            self.reads += 1
            assert self.reads == 1, "hash continued reading after shutdown"
            with lock:
                readers.append(threading.current_thread())
                if len(readers) == 2:
                    loop.call_soon_threadsafe(reading.set)
            assert state.host.verify_stop.wait(GENEROUS), (
                "signal never released the in-flight read"
            )
            buffer[:4] = b"data"
            return 4

    def observed_hash(path, stop):
        with lock:
            hashes.append(path)
        try:
            return real_hash(path, stop)
        except concurrent.futures.CancelledError:
            with lock:
                cancelled.append(path)
            raise

    def notify(message):
        if message == "READY=1":
            ready.set()  # serve installed its actual SIGTERM handler before notifying

    cfg = fcd.Config(verify_workers=2, pin_memory=False)
    with (
        patch.object(fcd, "SystemHost", Host),
        patch.object(fcd, "Fcd", Daemon),
        patch.object(fcd, "notify", notify),
        patch.object(fcd, "log", lambda event, **_: events.append(event)),
        patch.object(fcd, "hash_file", observed_hash),
        patch.object(
            fcd, "open", side_effect=lambda *_args, **_kwargs: SlowStream(), create=True
        ),
    ):
        serving = asyncio.create_task(fcd.serve(cfg))
        await asyncio.wait_for(ready.wait(), GENEROUS)
        await asyncio.wait_for(reading.wait(), GENEROUS)
        print("verifying", flush=True)
        await serving
    assert state.swept
    print(
        json.dumps({
            "cancelled": len(cancelled), "readers": len(readers), "swept": state.swept
        }),
        flush=True,
    )


class VerifySignalStopTest(unittest.IsolatedAsyncioTestCase):
    async def test_sigterm_during_full_verification_exits_cleanly_without_sigkill(self):
        # A fresh process is necessary: deliver SIGTERM only to this fixture's PID,
        # after the real serve() handler and both slow verification reads are ready.
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-S", str(Path(__file__).resolve()), "--sigterm-child",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            line = await asyncio.wait_for(child.stdout.readline(), GENEROUS)
            self.assertEqual(line, b"verifying\n")
            child.send_signal(signal.SIGTERM)
            stdout, stderr = await asyncio.wait_for(child.communicate(), GENEROUS)
            self.assertEqual(child.returncode, 0, stderr.decode())
            result = json.loads(stdout)
            self.assertGreaterEqual(result["cancelled"], 2)
            self.assertEqual(result["readers"], 2)
            self.assertTrue(result["swept"])
        finally:
            if child.returncode is None:
                child.kill()  # failed/hung fixture cleanup; the success path must exit with code 0
                await child.communicate()


if __name__ == "__main__":
    if sys.argv[1:] == ["--sigterm-child"]:
        asyncio.run(sigterm_child())
    else:
        unittest.main()
