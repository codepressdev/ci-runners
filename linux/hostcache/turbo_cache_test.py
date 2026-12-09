#!/usr/bin/env python3
"""Turbo remote cache service tests: a real HTTP server on loopback.

The requests are the ones Turbo 2.10.12 sends to a remote cache (`TURBO_API=... turbo run build`, captured
from the client): GET /v8/artifacts/status, GET and PUT /v8/artifacts/<hash>?slug=<team> with a Bearer token, a
Content-Length, `x-artifact-duration` and a zstd body, and POST /v8/artifacts/events. No network, no waits:
time is a settable clock, and what a test waits for is the event it checks (a response, a closed connection).
"""

import http.client
import importlib.util
import json
import os
import socket
import sqlite3
import tempfile
import threading
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


turbo_cache = load("turbo_cache", HERE / "turbo_cache.py")

HASH = "dbfac9d56c1a3d4f"
REPO_A, REPO_B = ("acme/widgets", 1001), ("acme/other", 2002)
LOCAL = "127.0.0.1"  # every test request comes from here: the caller lookup's entry for it is the job under test
ZSTD = bytes.fromhex("28b52ffd00580d07")  # what Turbo's artifacts start with
TURBO_HEADERS = {
    "Authorization": "Bearer secret-vercel-token",
    "Content-Type": "application/octet-stream",
    "User-Agent": "turbo 2.10.12 1.97.0-nightly linux x86_64",
    "x-artifact-duration": "19627",
    "x-artifact-sha": "ec15e102f95fdb3d46b7b3189b0a9a3cae6b5752",
    "x-artifact-dirty-hash": "48ae94191b6f0dc1a0cbef120e3aeebb2e31e9d175e7cc389b4f08fdd4e27421",
}


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class ServiceCase(unittest.TestCase):
    """A real server on loopback with a store in a temporary directory and a caller lookup the test writes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logged = []
        patcher = mock.patch.object(turbo_cache, "log", lambda event, **fields: self.logged.append((event, fields)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = Clock()
        lookup = tempfile.TemporaryDirectory()  # apart from the store's root, whose listing tests check
        self.addCleanup(lookup.cleanup)
        self.callers_path = os.path.join(lookup.name, "callers.json")
        self.scopes = turbo_cache.Scopes(turbo_cache.gitmirror.Callers(self.callers_path, clock=self.clock))
        self.as_job()  # a push to main of REPO_A unless a test says otherwise
        self.store = turbo_cache.Store(self.tmp.name, max_bytes=1 << 20, clock=self.clock)
        self.port = self.serve(self.store)

    def serve(self, store, **options):
        options.setdefault("min_free_bytes", 0)  # the machine running the tests decides its own free space
        options.setdefault("scopes", self.scopes)
        server = turbo_cache.make_server(("127.0.0.1", 0), store, **options)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()  # shutdown() waits out one poll
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    # -- the caller lookup (the scheduler's callers.json)

    def lookup(self, callers, written_at=None):
        document = {"version": 1, "written_at": self.clock.now if written_at is None else written_at, "callers": callers}
        Path(self.callers_path).write_text(json.dumps(document))

    def as_job(self, event="push", branch="main", repo=REPO_A):
        """The requests that follow come from a job of `repo` (name, id) whose run's event and branch are these."""
        self.lookup({LOCAL: {"repository": repo[0], "repository_id": repo[1], "runner_name": "fc-ci-test", "vm": "vm-test",
                             "job_id": 7, "head_branch": branch, "event": event}})

    def file(self, name, scope="push:main", repository_id=REPO_A[1]):
        return turbo_cache.entry_name(repository_id, scope, name)

    # -- client helpers

    def request(self, method, path, body=None, headers=None, port=None):
        connection = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=30)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def raw(self, payload, port=None):
        """Send bytes, half-close, and return the status and bytes of whatever the service answers."""
        with socket.create_connection(("127.0.0.1", port or self.port), timeout=30) as connection:
            connection.sendall(payload)
            connection.shutdown(socket.SHUT_WR)
            data = b""
            while True:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                data += chunk
        return int(data.split(b" ", 2)[1]), data

    def put(self, name, data, headers=None, query="?slug=ci"):
        return self.request("PUT", "/v8/artifacts/" + name + query, data, {**TURBO_HEADERS, **(headers or {})})

    def get(self, name, query="?slug=ci"):
        return self.request("GET", "/v8/artifacts/" + name + query, None, {"Authorization": "Bearer t"})

    def listing(self):
        return sorted(os.listdir(self.store.artifacts)), sorted(os.listdir(self.store.partial))



class TurboCacheCase(ServiceCase):
    # -- the protocol

    def test_what_turbo_puts_it_gets_back_with_its_headers(self):
        body = ZSTD + os.urandom(100_000)
        response, data = self.put(HASH, body, {"x-artifact-tag": "dGFnLWZyb20tdHVyYm8rLz0="})
        self.assertEqual(response.status, 202)
        self.assertEqual(json.loads(data), {"urls": ["/v8/artifacts/" + HASH]})

        response, data = self.get(HASH)
        self.assertEqual((response.status, data), (200, body))
        self.assertEqual(response.getheader("Content-Type"), "application/octet-stream")
        self.assertEqual(response.getheader("Content-Length"), str(len(body)))
        self.assertEqual(response.getheader("x-artifact-duration"), "19627")
        self.assertEqual(response.getheader("x-artifact-tag"), "dGFnLWZyb20tdHVyYm8rLz0=")

        response, data = self.request("HEAD", "/v8/artifacts/" + HASH + "?teamId=team_abc")
        self.assertEqual((response.status, data), (200, b""))
        self.assertEqual(response.getheader("Content-Length"), str(len(body)))

    def test_a_miss_is_a_404_for_get_and_head(self):
        self.assertEqual(self.get("0123456789abcdef")[0].status, 404)
        self.assertEqual(self.request("HEAD", "/v8/artifacts/0123456789abcdef")[0].status, 404)

    def test_status_events_and_health_answer(self):
        response, data = self.request("GET", "/v8/artifacts/status?slug=ci", None, {"Authorization": "Bearer t"})
        self.assertEqual((response.status, json.loads(data)), (200, {"status": "enabled"}))
        events = json.dumps([{"sessionId": "s", "source": "REMOTE", "event": "HIT", "hash": HASH, "duration": 3}])
        self.assertEqual(self.request("POST", "/v8/artifacts/events?slug=ci", events, {"Content-Type": "application/json"})[0].status, 200)
        response, data = self.request("GET", "/healthz")
        self.assertEqual((response.status, json.loads(data)["ok"]), (200, True))
        self.assertEqual(self.request("POST", "/v8/elsewhere", b"{}")[0].status, 404)

    def test_any_token_and_team_are_served_and_none_is_ever_logged_or_kept(self):
        self.assertEqual(self.put(HASH, ZSTD + b"x", query="")[0].status, 202)
        for headers, query in (({}, ""), ({"Authorization": "Bearer something-else"}, "?slug=other-team"), ({"Authorization": ""}, "?teamId=team_x&slug=y")):
            with self.subTest(headers=headers, query=query):
                response, data = self.request("GET", "/v8/artifacts/" + HASH + query, None, headers)
                self.assertEqual((response.status, data), (200, ZSTD + b"x"))
        everything = json.dumps(self.logged) + json.dumps(self.store.db.execute("SELECT * FROM entries").fetchall())
        self.assertNotIn("secret-vercel-token", everything)

    def test_a_second_upload_of_a_hash_replaces_the_first(self):
        self.put(HASH, ZSTD + b"first", {"x-artifact-tag": "old"})
        self.put(HASH, ZSTD + b"second, longer")
        response, data = self.get(HASH)
        self.assertEqual((data, response.getheader("x-artifact-tag")), (ZSTD + b"second, longer", None))
        self.assertEqual(self.store.total_bytes(), len(ZSTD + b"second, longer"))

    def test_concurrent_uploads_of_one_hash_leave_exactly_one_whole_artifact(self):
        bodies = [ZSTD + bytes([index]) * 200_000 for index in range(8)]
        threads = [threading.Thread(target=self.put, args=(HASH, body)) for body in bodies]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        response, data = self.get(HASH)
        self.assertEqual(response.status, 200)
        self.assertIn(data, bodies)
        self.assertEqual(self.listing(), ([self.file(HASH)], []))

    # -- integrity: nothing that is not what was received is ever served

    def test_a_file_that_no_longer_matches_its_digest_is_never_served_and_is_rebuilt(self):
        body = ZSTD + os.urandom(50_000)
        self.put(HASH, body)
        path = self.store.path(self.file(HASH))
        flipped = bytearray(Path(path).read_bytes())
        flipped[1000] ^= 0xFF  # same size, one byte different: rot, not truncation
        Path(path).write_bytes(bytes(flipped))

        self.assertEqual(self.get(HASH)[0].status, 404)
        self.assertEqual(self.request("HEAD", "/v8/artifacts/" + HASH)[0].status, 404)
        self.assertEqual(self.listing(), ([], []))
        self.assertEqual(self.store.total_bytes(), 0)
        self.assertIn("artifact_corrupt", [event for event, _ in self.logged])

        rebuilt = ZSTD + os.urandom(50_000)  # Turbo missed, ran the task, and uploaded its output
        self.assertEqual(self.put(HASH, rebuilt)[0].status, 202)
        self.assertEqual(self.get(HASH)[1], rebuilt)

    def test_a_truncated_or_vanished_file_is_a_miss_too(self):
        for damage in ("truncate", "delete", "extend"):
            with self.subTest(damage=damage):
                self.put(HASH, ZSTD + os.urandom(10_000))
                path = Path(self.store.path(self.file(HASH)))
                if damage == "truncate":
                    path.write_bytes(path.read_bytes()[:-1])
                elif damage == "extend":
                    path.write_bytes(path.read_bytes() + b"\0")
                else:
                    path.unlink()
                self.assertEqual(self.get(HASH)[0].status, 404)
                self.assertEqual((self.listing(), self.store.total_bytes()), (([], []), 0))

    def test_a_replaced_upload_is_not_dropped_by_a_check_of_the_old_one(self):
        self.put(HASH, ZSTD + b"new")
        self.store.drop(self.file(HASH), "digest-of-the-older-upload")
        self.assertEqual(self.get(HASH)[1], ZSTD + b"new")

    def test_a_body_shorter_than_its_content_length_stores_nothing(self):
        status, _ = self.raw(b"PUT /v8/artifacts/%s HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n" % HASH.encode() + ZSTD)
        self.assertEqual(status, 400)
        self.assertEqual(self.listing(), ([], []))
        self.assertEqual(self.get(HASH)[0].status, 404)

    def test_hashes_that_are_not_turbos_are_refused_before_any_file_is_touched(self):
        for name in ("..%2F..%2Fetc%2Fpasswd", "a.b", "a%00b", "a" * 129, "caf%C3%A9", ".hidden"):
            for method in ("GET", "HEAD", "PUT"):
                with self.subTest(name=name, method=method):
                    status = self.request(method, "/v8/artifacts/" + name, b"x" if method == "PUT" else None)[0].status
                    self.assertEqual(status, 400)
        self.assertEqual(self.request("GET", "/v8/artifacts/../../etc/passwd")[0].status, 404)
        self.assertEqual(self.listing(), ([], []))
        self.assertEqual(sorted(os.listdir(self.tmp.name)), sorted(["artifacts", "partial", "index.sqlite3", "index.sqlite3-shm", "index.sqlite3-wal"]))

    # -- limits

    def test_a_put_without_a_length_or_over_the_limits_is_refused_and_stores_nothing(self):
        small = self.serve(self.store, max_entry_bytes=1000)
        full = self.serve(self.store, min_free_bytes=1 << 62)
        for port, headers, expected in (
            (self.port, "", 411),
            (self.port, "Content-Length: -1\r\n", 400),
            (self.port, "Content-Length: abc\r\n", 400),
            (small, "Content-Length: 1001\r\n", 413),
            (full, "Content-Length: 10\r\n", 507),
        ):
            with self.subTest(headers=headers):
                status, _ = self.raw(("PUT /v8/artifacts/%s HTTP/1.1\r\nHost: x\r\n%s\r\n" % (HASH, headers)).encode(), port)
                self.assertEqual(status, expected)
        self.assertEqual(self.listing(), ([], []))

    def test_an_idle_connection_is_released(self):
        port = self.serve(self.store, idle_seconds=0.2)
        with socket.create_connection(("127.0.0.1", port), timeout=30) as connection:
            self.assertEqual(connection.recv(1), b"")  # returns when the service closes it

    def test_an_artifact_never_costs_more_than_a_few_blocks_of_memory(self):
        size = 8 << 20
        block = os.urandom(1 << 16)
        body = (ZSTD + block * (size // len(block)))[:size]
        tracemalloc.start()
        try:
            self.assertEqual(self.put(HASH, body)[0].status, 202)
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            connection.request("GET", "/v8/artifacts/" + HASH)
            response, received = connection.getresponse(), 0
            while chunk := response.read(1 << 16):
                received += len(chunk)
            connection.close()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(received, size)
        self.assertLess(peak, 1 << 20)

    # -- housekeeping

    def test_eviction_removes_the_least_recently_used_when_over_the_cap(self):
        for name in ("aaaaaaaa", "bbbbbbbb", "cccccccc"):
            self.put(name, os.urandom(400_000))
            self.clock.now += 1
        self.assertEqual(self.get("aaaaaaaa")[0].status, 200)  # a becomes the most recently used
        self.clock.now += 1
        self.assertGreater(self.store.total_bytes(), self.store.max_bytes)
        self.assertEqual(self.store.evict(), 1)
        self.assertEqual(self.get("bbbbbbbb")[0].status, 404)
        self.assertEqual(self.get("aaaaaaaa")[0].status, 200)
        self.assertEqual(self.get("cccccccc")[0].status, 200)
        self.assertEqual(self.listing()[0], sorted([self.file("aaaaaaaa"), self.file("cccccccc")]))

    def test_unused_artifacts_stale_uploads_and_orphans_expire(self):
        self.put("old00000", ZSTD)
        self.put("kept0000", ZSTD)
        self.clock.now += 6 * 86400
        self.as_job()  # the scheduler rewrites its lookup every 15 s; six days on, a fresh one
        self.assertEqual(self.get("kept0000")[0].status, 200)
        self.clock.now += 2 * 86400  # old00000 is now 8 days unused, kept0000 is 2
        stale, fresh = (os.path.join(self.store.partial, name) for name in ("stale.upload", "fresh.upload"))
        Path(stale).write_bytes(b"x")
        Path(fresh).write_bytes(b"x")
        os.utime(stale, (self.clock.now - 7200, self.clock.now - 7200))
        os.utime(fresh, (self.clock.now - 60, self.clock.now - 60))
        Path(self.store.path("orphan00")).write_bytes(b"no record of this file")
        self.store.db.execute("INSERT INTO entries VALUES ('ghost000', 1, 'push:main', 'ghost000', 5, 'x', NULL, NULL, 0, ?)", (self.clock.now,))
        self.assertEqual(self.store.evict(), 1)
        self.assertEqual(self.listing(), ([self.file("kept0000")], ["fresh.upload"]))
        self.assertEqual(self.store.db.execute("SELECT hash FROM entries").fetchall(), [("kept0000",)])

    def test_unfinished_uploads_of_a_dead_process_are_removed_on_start(self):
        Path(self.store.partial, HASH + ".0123456789abcdef").write_bytes(b"half an artifact")
        turbo_cache.Store(self.tmp.name, clock=self.clock)
        self.assertEqual(self.listing(), ([], []))

    def test_an_unreadable_index_starts_an_empty_cache_instead_of_failing(self):
        self.put(HASH, ZSTD + b"data")
        self.store.db.close()
        Path(self.store.index).write_bytes(b"this is not an sqlite database " * 100)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(self.store.index + suffix):
                os.unlink(self.store.index + suffix)
        store = turbo_cache.Store(self.tmp.name, clock=self.clock)
        self.assertIn("index_unreadable", [event for event, _ in self.logged])
        self.assertEqual((sorted(os.listdir(store.artifacts)), store.total_bytes()), ([], 0))
        port = self.serve(store)
        self.assertEqual(self.request("GET", "/v8/artifacts/" + HASH, port=port)[0].status, 404)
        self.assertEqual(self.request("PUT", "/v8/artifacts/" + HASH, ZSTD, port=port)[0].status, 202)
        self.assertEqual(self.request("GET", "/v8/artifacts/" + HASH, port=port)[1], ZSTD)

    def test_the_default_address_is_the_one_the_guest_agent_probes(self):
        agent = load("firecracker_guest_agent", HERE.parent / "firecracker_guest_agent.py")
        listen = turbo_cache.build_parser().parse_args([]).listen
        self.assertEqual(listen, "%s:%d" % (agent.HOSTCACHE["address"], agent.HOSTCACHE["turbo_port"]))



class ScopeCase(ServiceCase):
    """Who may read and write which entries (security review finding F2). Each test runs TurboCacheCase's
    server; the caller lookup names 127.0.0.1 as whichever job the step is acting as."""

    def stored_scopes(self):
        return sorted(self.store.db.execute("SELECT repository_id, scope, hash FROM entries").fetchall())

    def test_a_pull_request_upload_is_never_read_by_a_main_build(self):
        self.as_job("pull_request", "feature/plant")
        self.assertEqual(self.put(HASH, ZSTD + b"not the reviewed code")[0].status, 202)
        self.assertEqual(self.get(HASH)[0].status, 200)  # the pull request reads its own scope
        self.as_job("push", "main")
        self.assertEqual(self.get(HASH)[0].status, 404)
        self.assertEqual(self.request("HEAD", "/v8/artifacts/" + HASH)[0].status, 404)
        self.assertEqual(self.stored_scopes(), [(REPO_A[1], "pull_request:feature/plant", HASH)])

    def test_a_main_upload_is_read_by_pull_requests_of_its_repository(self):
        self.assertEqual(self.put(HASH, ZSTD + b"main")[0].status, 202)
        self.as_job("pull_request", "feature/x")
        self.assertEqual(self.get(HASH)[1], ZSTD + b"main")
        self.assertEqual(self.request("HEAD", "/v8/artifacts/" + HASH)[0].status, 200)

    def test_a_pull_request_reads_its_own_entry_before_mains(self):
        self.put(HASH, ZSTD + b"main")
        self.as_job("pull_request", "feature/x")
        self.put(HASH, ZSTD + b"pull request")
        self.assertEqual(self.get(HASH)[1], ZSTD + b"pull request")
        self.as_job("push", "main")
        self.assertEqual(self.get(HASH)[1], ZSTD + b"main")

    def test_a_pull_request_from_a_branch_named_main_writes_only_its_own_scope(self):
        # A fork's pull request from its branch `main`: head_branch is "main", the event says it is a pull request.
        self.as_job("pull_request", "main")
        self.assertEqual(self.put(HASH, ZSTD + b"planted")[0].status, 202)
        self.assertEqual(self.stored_scopes(), [(REPO_A[1], "pull_request:main", HASH)])
        self.as_job("push", "main")
        self.assertEqual(self.get(HASH)[0].status, 404)
        self.as_job("pull_request", "other")
        self.assertEqual(self.get(HASH)[0].status, 404)

    def test_an_unknown_caller_cannot_write_and_nothing_is_stored(self):
        cases = {
            "unknown_caller": lambda: self.lookup({"192.0.2.9": {"repository": REPO_A[0], "repository_id": REPO_A[1]}}),
            "stale_lookup": lambda: (self.as_job(), self.lookup(json.loads(Path(self.callers_path).read_text())["callers"],
                                                                 written_at=self.clock.now - 121)),
            "no_lookup": lambda: os.unlink(self.callers_path),
            "no_repository_id": lambda: self.lookup({LOCAL: {"repository": REPO_A[0], "repository_id": None,
                                                             "head_branch": "main", "event": "push"}}),
        }
        for why, arrange in cases.items():
            with self.subTest(why=why):
                self.logged.clear()
                arrange()
                response, data = self.put(HASH, ZSTD + b"from nowhere")
                self.assertEqual(response.status, 403)
                # Vercel's error shape: Turbo then prints "Insufficient permissions to write to remote cache" and goes on.
                self.assertEqual(json.loads(data)["error"]["code"], "forbidden")
                self.assertIn(why, json.loads(data)["error"]["message"])
                self.assertEqual((self.listing(), self.store.total_bytes()), (([], []), 0))
                self.assertIn(("artifact_put_refused", {"hash": HASH, "caller": LOCAL, "access": why}), self.logged)

    def test_an_unknown_caller_misses_every_read(self):
        self.put(HASH, ZSTD + b"main")
        self.lookup({})
        self.assertEqual(self.get(HASH)[0].status, 404)
        self.assertEqual(self.request("HEAD", "/v8/artifacts/" + HASH)[0].status, 404)
        port = self.serve(self.store, scopes=None)  # a server with no lookup at all
        self.assertEqual(self.request("GET", "/v8/artifacts/" + HASH, port=port)[0].status, 404)
        self.assertEqual(self.request("PUT", "/v8/artifacts/" + HASH, ZSTD, port=port)[0].status, 403)

    def test_another_repository_cannot_read_or_overwrite_an_entry(self):
        self.put(HASH, ZSTD + b"repository A")
        for event, branch in (("push", "main"), ("pull_request", "feature/x")):
            with self.subTest(event=event):
                self.as_job(event, branch, REPO_B)
                self.assertEqual(self.get(HASH)[0].status, 404)
        self.as_job("push", "main", REPO_B)
        self.put(HASH, ZSTD + b"repository B")
        self.as_job("push", "main", REPO_A)
        self.assertEqual(self.get(HASH)[1], ZSTD + b"repository A")
        self.assertEqual(self.stored_scopes(), [(REPO_A[1], "push:main", HASH), (REPO_B[1], "push:main", HASH)])

    def test_a_job_whose_ref_is_not_known_yet_reads_main_but_cannot_write(self):
        self.put(HASH, ZSTD + b"main")
        for event, branch in ((None, None), ("pull_request", None), (None, "main"), ("push", ""), ("Push!", "main")):
            with self.subTest(event=event, branch=branch):
                self.as_job(event, branch)
                self.assertEqual(self.get(HASH)[1], ZSTD + b"main")
                response, data = self.put("0123456789abcdef", ZSTD + b"x")
                self.assertEqual((response.status, b"ref_unknown" in data), (403, True))
        self.assertEqual(self.stored_scopes(), [(REPO_A[1], "push:main", HASH)])

    def test_other_events_and_branches_each_get_a_scope_only_they_read(self):
        jobs = [("push", "feature/x"), ("merge_group", "gh-readonly-queue/main/pr-1-abc"), ("schedule", "main"),
                ("workflow_dispatch", "main"), ("pull_request_target", "main"), ("pull_request", "a")]
        for index, (event, branch) in enumerate(jobs):
            self.as_job(event, branch)
            self.assertEqual(self.put("hash%04d" % index, ZSTD)[0].status, 202)
        for reader_index, (event, branch) in enumerate([("push", "main")] + jobs + [("pull_request", "b")]):
            self.as_job(event, branch)
            for index in range(len(jobs)):
                with self.subTest(reader=(event, branch), entry=jobs[index]):
                    expected = 200 if reader_index - 1 == index else 404
                    self.assertEqual(self.get("hash%04d" % index)[0].status, expected)

    def test_the_default_branch_comes_from_configuration(self):
        self.scopes.default_branches = {REPO_B[0].lower(): "trunk"}
        self.as_job("push", "trunk", REPO_B)
        self.put(HASH, ZSTD + b"trunk")
        self.as_job("push", "main", REPO_B)  # not B's default branch: a branch scope of its own
        self.put("0123456789abcdef", ZSTD + b"b main")
        self.as_job("pull_request", "x", REPO_B)
        self.assertEqual(self.get(HASH)[1], ZSTD + b"trunk")
        self.assertEqual(self.get("0123456789abcdef")[0].status, 404)
        self.assertEqual(self.scopes.default_scope("Acme/Other"), "push:trunk")  # names compare case-insensitively

    def test_entries_stored_before_the_scoping_are_never_served_and_are_deleted(self):
        legacy = tempfile.TemporaryDirectory()
        self.addCleanup(legacy.cleanup)
        os.makedirs(os.path.join(legacy.name, "artifacts"))
        Path(legacy.name, "artifacts", HASH).write_bytes(ZSTD + b"unscoped")
        db = sqlite3.connect(os.path.join(legacy.name, "index.sqlite3"))
        db.execute("CREATE TABLE artifacts (hash TEXT PRIMARY KEY, size INTEGER NOT NULL, sha256 TEXT NOT NULL,"
                   " duration TEXT, tag TEXT, created REAL NOT NULL, accessed REAL NOT NULL)")
        db.execute("INSERT INTO artifacts VALUES (?, ?, ?, NULL, NULL, 0, 0)", (HASH, 10, "x"))
        db.commit()
        db.close()

        store = turbo_cache.Store(legacy.name, clock=self.clock)
        self.assertIn(("unscoped_entries_dropped", {"entries": 1}), self.logged)
        self.assertEqual((os.listdir(store.artifacts), store.total_bytes()), ([], 0))
        self.assertIsNone(store.db.execute("SELECT name FROM sqlite_master WHERE name='artifacts'").fetchone())
        port = self.serve(store)
        for event, branch in (("push", "main"), ("pull_request", "x")):
            self.as_job(event, branch)
            self.assertEqual(self.request("GET", "/v8/artifacts/" + HASH, port=port)[0].status, 404)

    def test_the_lookup_path_and_default_branches_settings(self):
        path = turbo_cache.default_callers_path
        self.assertEqual(path({}), "/home/ci-runners/ci-server/sched/callers.json")  # no names.json here: the defaults
        self.assertEqual(path({"HOSTCACHE_GITHUB_APP_CONFIG": "/srv/ci/config.json"}), "/srv/ci/sched/callers.json")
        self.assertEqual(path({"HOSTCACHE_GITHUB_APP_CONFIG": "/srv/ci/config.json", "HOSTCACHE_GIT_CALLERS_FILE": "/g.json"}), "/g.json")
        self.assertEqual(path({"HOSTCACHE_GIT_CALLERS_FILE": "/g.json", "HOSTCACHE_TURBO_CALLERS_FILE": "/t.json"}), "/t.json")
        args = turbo_cache.build_parser().parse_args([])
        self.assertEqual((args.default_branch, args.default_branches, args.callers_max_age_seconds), ("main", {}, 120.0))
        args = turbo_cache.build_parser().parse_args(["--default-branches", '{"o/n": "trunk"}'])
        self.assertEqual(args.default_branches, {"o/n": "trunk"})
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            turbo_cache.build_parser().parse_args(["--default-branches", '["trunk"]'])


class InstalledNamesCase(unittest.TestCase):
    """Installed in libexec, the services read the names install-hostcache.sh wrote beside them (names.json)."""

    def install(self, names_json):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        libexec = Path(tmp.name)
        for path in (HERE / "gitmirror.py", HERE / "actions_cache.py", HERE / "turbo_cache.py", HERE.parent / "ci_names.py",
                     HERE.parent / "ci_runtime_config.py"):
            (libexec / path.name).write_bytes(path.read_bytes())
        if names_json is not None:
            (libexec / "names.json").write_text(names_json)
        return libexec

    def test_the_default_caller_lookup_is_under_the_installed_users_root(self):
        names = load("names_for_test", HERE.parent / "ci_names.py")
        libexec = self.install(json.dumps(names.derive("acme-ci", {"user": "builder"}).dump()))
        turbo = load("turbo_installed", libexec / "turbo_cache.py")
        actions = load("actions_installed", libexec / "actions_cache.py")
        self.assertEqual(turbo.default_callers_path({}), "/home/builder/ci-server/sched/callers.json")
        self.assertEqual(actions.default_callers_path({}), "/home/builder/ci-server/sched/callers.json")
        self.assertEqual(turbo.gitmirror.NAMES.hostcache_env_file, "/etc/default/acme-ci-hostcache")

    def test_without_names_json_the_defaults_and_a_refused_one_stops_the_service(self):
        turbo = load("turbo_default", self.install(None) / "turbo_cache.py")
        self.assertEqual(turbo.default_callers_path({}), "/home/ci-runners/ci-server/sched/callers.json")
        with self.assertRaises(ValueError) as refused:
            load("turbo_refused", self.install('{"prefix": "acme"}') / "turbo_cache.py")
        self.assertEqual(refused.exception.code, "invalid_names_file")


if __name__ == "__main__":
    unittest.main()
