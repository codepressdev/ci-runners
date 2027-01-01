#!/usr/bin/env python3
"""Git mirror tests against a local upstream repository; no network, no waits.

Each case runs a real `git` client against the mirror's HTTP server on an ephemeral
loopback port, with the upstream a bare repository in a temporary directory.
"""

import base64
import concurrent.futures
import contextlib
import gzip
import http.client
import http.server
import importlib.util
import io
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock as mock
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("gitmirror", HERE / "gitmirror.py")
gitmirror = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gitmirror)
gitmirror.log = lambda *args, **fields: None

IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
GIT_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "LC_ALL": "C"}


def write_callers(path, callers, written_at=1000.0):
    """The scheduler's callers.json (see Scheduler.publish_callers), replaced atomically as the scheduler does."""
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "written_at": written_at,
                               "callers": {address: {"repository": name, "repository_id": None, "runner_name": "fc-ci-x",
                                                     "vm": "x", "job_id": None, "head_branch": None, "event": None}
                                           for address, name in callers.items()}}))
    os.replace(tmp, path)


def git(cwd, *args, check=True):
    done = subprocess.run(["git", *IDENTITY, *args], cwd=cwd, capture_output=True, text=True, env=GIT_ENV)
    if check and done.returncode:
        raise AssertionError("git %s failed: %s" % (" ".join(args), done.stderr))
    return done


def until(condition, seconds=20):
    """Wait for something another process does; True once it holds."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def processes(marker):
    """{pid: command line} of the processes (not this one) whose arguments contain marker."""
    found = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError):
            line = Path("/proc", pid, "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if marker in line and int(pid) != os.getpid():
                found[int(pid)] = line
    return found


class FlakyUpstream(http.server.ThreadingHTTPServer):
    """A git server over HTTP that misbehaves as told. `plan` has one entry per fetch (each opens with a GET of
    info/refs): "ok", "hang" (never answers), "stall" (half a pack, then nothing) or "cut" (half a pack, then closed)."""

    daemon_threads = True

    def __init__(self, repository, plan):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.repository, self.plan, self.now = Path(repository), list(plan), "ok"
        self.released, self.silent, self.logins = threading.Event(), threading.Event(), []
        self.address = "127.0.0.1:%d" % self.server_address[1]
        self.url = "http://%s/%s" % (self.address, self.repository.name)
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.released.set()
        self.shutdown()
        self.server_close()

    def handle_error(self, request, client_address):  # clients are cut off on purpose
        pass

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def hold(self):
            self.server.silent.set()
            self.server.released.wait(60)

        def do_GET(self):
            self.server.logins.append(self.headers.get("Authorization"))
            self.server.now = self.server.plan.pop(0)
            self.answer()

        def do_POST(self):
            self.answer()

        def answer(self):
            if self.server.now == "hang":
                return self.hold()
            path, _, query = self.path.partition("?")
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            env = dict(GIT_ENV, GIT_PROJECT_ROOT=str(self.server.repository.parent), GIT_HTTP_EXPORT_ALL="1", PATH_INFO=path,
                       REQUEST_METHOD=self.command, QUERY_STRING=query, CONTENT_LENGTH=str(len(body)),
                       CONTENT_TYPE=self.headers.get("Content-Type", ""), GIT_PROTOCOL=self.headers.get("Git-Protocol", ""),
                       HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""))
            head, _, data = subprocess.run(["git", "http-backend"], env=env, input=body, capture_output=True).stdout.partition(b"\r\n\r\n")
            self.send_response(200)
            for line in head.decode().splitlines():
                self.send_header(*line.split(": ", 1))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.server.now != "ok" and b"PACK" in data:
                self.wfile.write(data[: len(data) // 2])
                return self.hold() if self.server.now == "stall" else None
            self.wfile.write(data)


class MirrorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.upstream = root / "upstream.git"
        self.work = root / "work"
        git(root, "init", "--bare", "--quiet", "-b", "main", str(self.upstream))
        git(self.upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
        git(root, "clone", "--quiet", str(self.upstream), str(self.work))
        self.commit("one")
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        self.mirror = gitmirror.Mirror(root / "mirror", {"owner/repo": str(self.upstream)}, refresh_seconds=0)
        self.server = gitmirror.make_server(("127.0.0.1", 0), self.mirror, concurrent_packs=4)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:%d/owner/repo" % self.server.server_address[1]
        self.clones = 0

    def commit(self, text):
        (self.work / "file.txt").write_text(text)
        git(self.work, "add", "file.txt")
        git(self.work, "commit", "--quiet", "-m", text)
        return git(self.work, "rev-parse", "HEAD").stdout.strip()

    def clone(self, *extra):
        self.clones += 1
        target = Path(self.tmp.name) / ("client%d" % self.clones)
        git(self.tmp.name, "-c", "protocol.version=2", "clone", "--quiet", *extra, self.url, str(target))
        return target

    def test_dot_git_suffix_and_protocol_v0_work(self):
        target = Path(self.tmp.name) / "v0"
        git(self.tmp.name, "-c", "protocol.version=0", "clone", "--quiet", self.url + ".git", str(target))
        self.assertEqual((target / "file.txt").read_text(), "one")

    def test_fetch_sees_a_commit_pushed_after_the_mirror_was_made(self):
        client = self.clone()
        newest = self.commit("two")
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "origin")
        self.assertEqual(git(client, "rev-parse", "origin/main").stdout.strip(), newest)

    def test_object_id_not_on_any_mirrored_ref_is_fetched_on_demand(self):
        client = self.clone()
        git(self.work, "checkout", "--quiet", "-b", "side")
        merge = self.commit("pull request merge commit")
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/pull/7/merge")
        self.assertIn("missing", subprocess.run(["git", "--git-dir", self.mirror.path("owner/repo"), "cat-file", "-t", merge], capture_output=True, text=True, env=GIT_ENV).stderr + "missing")
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "origin", merge)
        self.assertEqual(git(client, "rev-parse", "FETCH_HEAD").stdout.strip(), merge)

    def test_stale_miss_after_the_previous_owner_finished(self):
        name = "owner/repo"
        # Reuse a bare mirror made before these pull request commits existed.
        git(self.tmp.name, "clone", "--bare", "--quiet", str(self.upstream), self.mirror.path(name))
        present = git(self.work, "rev-parse", "HEAD").stdout.strip()
        for partial in (False, True):
            with self.subTest(partial=partial):
                first = self.commit("first %s" % partial)
                last = self.commit("last") if partial else first
                git(self.work, "push", "--quiet", "origin", "HEAD:refs/pull/7/merge")
                wanted = [present, last, first, last]
                missing = self.mirror.missing
                observed = []

                def after_read(repo, oids):
                    absent = missing(repo, oids)
                    observed.append(oids)
                    if len(observed) == 1:
                        # Finish another caller between the optimistic read and claiming the key.
                        self.assertEqual(absent, sorted({first, last}))
                        self.mirror.ensure_objects(name, [first])
                        self.assertEqual((self.mirror.inflight, self.mirror.waiting), ({}, {}))
                    return absent

                with mock.patch.object(self.mirror, "missing", after_read), \
                        mock.patch.object(self.mirror, "run", wraps=self.mirror.run) as run, \
                        mock.patch.object(gitmirror, "log") as logged:
                    self.mirror.ensure_objects(name, wanted)
                    self.mirror.ensure_objects(name, wanted)  # now entirely present
                expected = [first, last] if partial else [first]
                fetches = [args[0] for args, _ in run.call_args_list if "fetch" in args[0]]
                self.assertEqual(len(fetches), len(expected))
                self.assertEqual([cmd[cmd.index("origin") + 1:] for cmd in fetches],
                                 [["+%s:%s%s" % (oid, gitmirror.ANCHOR_PREFIX, oid)] for oid in expected])
                counts = [fields["count"] for args, fields in logged.call_args_list if args[0] == "mirror_fetched_objects"]
                self.assertEqual(counts, [1] * len(expected))
                self.assertEqual(observed[-2:], [sorted({first, last}), sorted(set(wanted))])
                self.assertEqual(missing(name, wanted), [])
                for oid in expected:
                    self.assertEqual(git(self.mirror.path(name), "rev-parse", gitmirror.ANCHOR_PREFIX + oid).stdout.strip(), oid)
                self.assertEqual((self.mirror.inflight, self.mirror.waiting), ({}, {}))

    def test_follower_joins_during_owner_recheck(self):
        name = "owner/repo"
        missing = self.mirror.missing
        run = self.mirror.run
        for fail in (False, True):
            with self.subTest(fail=fail):
                wanted = self.commit("wanted")
                newer = self.commit("newer")
                git(self.work, "push", "--quiet", "origin", "HEAD:refs/pull/8/merge")
                joined = threading.Event()
                key = ("objects", name, (wanted,))
                follower = concurrent.futures.Future()

                def follow():
                    try:
                        follower.set_result(self.mirror.ensure_objects(name, [wanted]))
                    except BaseException as error:
                        follower.set_exception(error)

                def recheck(argv, **kwargs):
                    if ("cat-file" in argv and kwargs["input"] == (wanted + "\n").encode()
                            and key in self.mirror.inflight and threading.current_thread() is not thread):
                        pending = self.mirror.inflight[key]
                        result = pending.result

                        def wait():
                            joined.set()
                            return result()

                        with mock.patch.object(pending, "result", wait):
                            thread.start()
                            self.assertTrue(joined.wait(30))
                        if fail:
                            argv[argv.index("--git-dir") + 1] = str(Path(self.tmp.name) / "missing.git")
                            return run(argv, **kwargs)
                        # An independent key can finish during this check and bring in its parent.
                        self.mirror.ensure_objects(name, [newer])
                    return run(argv, **kwargs)

                thread = threading.Thread(target=follow, daemon=True)
                with mock.patch.object(self.mirror, "run", recheck):
                    failure = None
                    if fail:
                        with self.assertRaisesRegex(gitmirror.MirrorError, "cat-file") as caught:
                            self.mirror.ensure_objects(name, [wanted])
                        failure = caught.exception
                    else:
                        self.mirror.ensure_objects(name, [wanted])
                    self.assertTrue(joined.is_set())
                    thread.join(30)
                    self.assertFalse(thread.is_alive())
                    self.assertIs(follower.exception(timeout=0), failure)
                self.assertEqual((self.mirror.inflight, self.mirror.waiting), ({}, {}))
                if fail:
                    self.assertEqual(missing(name, [wanted]), [wanted])
                    self.mirror.ensure_objects(name, [wanted])
                self.assertEqual(missing(name, [wanted]), [])

    def concurrent_fetches_by_id(self, callers, fetch_result=None, timeouts=0):
        """`callers` threads ask for one commit the mirror lacks while the first one's `git fetch` by id is held open
        until the others have joined it. The first `timeouts` tries run out of time. Returns (fetches by id run, one
        result per caller: None or the exception)."""
        self.fetches_by_id = getattr(self, "fetches_by_id", 0) + 1
        git(self.work, "checkout", "--quiet", "--detach")
        merge = self.commit("pull request merge commit %d" % self.fetches_by_id)
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/pull/%d/merge" % self.fetches_by_id)
        released = threading.Event()
        fetches, self.limits = [], []
        real_run = self.mirror.run

        def held(argv, **kwargs):
            if "fetch" in argv and any(gitmirror.ANCHOR_PREFIX in part for part in argv):
                fetches.append(argv)
                self.limits.append(kwargs["timeout"])
                released.wait(30)
                if len(fetches) <= timeouts:
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                if fetch_result is not None:
                    return fetch_result
            return real_run(argv, **kwargs)

        self.mirror.run = held
        progress = threading.Condition()
        settled = {"waiting": 0, "done": 0}

        class Watched(concurrent.futures.Future):
            def result(self, timeout=None):  # only a caller that joined another's fetch waits on its future
                with progress:
                    settled["waiting"] += 1
                    progress.notify_all()
                return super().result(timeout)

        results = queue.Queue()

        def caller():
            try:
                self.mirror.ensure_objects("owner/repo", [merge])
                results.put(None)
            except Exception as error:  # reported by the caller's assertions
                results.put(error)
            with progress:
                settled["done"] += 1
                progress.notify_all()

        threads = [threading.Thread(target=caller, daemon=True) for _ in range(callers)]
        with mock.patch.object(gitmirror.concurrent.futures, "Future", Watched):
            for thread in threads:
                thread.start()
            with progress:  # every caller but the owner is waiting on its fetch, or gave up before it
                joined = progress.wait_for(lambda: settled["waiting"] + settled["done"] >= callers - 1, timeout=30)
            released.set()
            for thread in threads:
                thread.join(30)
        self.mirror.run = real_run
        self.assertTrue(joined, "the other callers never joined the first one's fetch")
        self.assertFalse(any(thread.is_alive() for thread in threads), "a caller is still waiting")
        self.assertEqual(self.mirror.inflight, {})
        return merge, fetches, [results.get_nowait() for _ in range(results.qsize())]

    def test_concurrent_fetches_by_id_of_the_same_objects_share_one_fetch(self):
        for callers in (2, 6):
            with self.subTest(callers=callers):
                logged = []
                original_log = gitmirror.log
                gitmirror.log = lambda event, **fields: logged.append((event, fields))
                try:
                    merge, fetches, results = self.concurrent_fetches_by_id(callers)
                finally:
                    gitmirror.log = original_log
                self.assertEqual(results, [None] * callers)
                self.assertEqual(len(fetches), 1)
                self.assertEqual(self.mirror.waiting, {})
                self.assertEqual(self.mirror.missing("owner/repo", [merge]), [])
                fetched = [fields for event, fields in logged if event == "mirror_fetched_objects"]
                self.assertEqual([(entry["count"], entry["followers"]) for entry in fetched], [(1, callers - 1)])

    def test_a_failed_fetch_by_id_fails_every_caller_waiting_on_it(self):
        merge, fetches, results = self.concurrent_fetches_by_id(4, fetch_result=(128, b"", b"upstream refused"))
        self.assertEqual(len(fetches), 1)
        self.assertTrue(all(isinstance(result, gitmirror.MirrorError) for result in results), results)
        self.assertTrue(all("fetch by id failed" in str(result) for result in results), results)
        self.assertEqual(self.mirror.waiting, {})
        self.assertEqual(self.mirror.missing("owner/repo", [merge]), [merge])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result is results[0] for result in results))
        self.mirror.ensure_objects("owner/repo", [merge])
        self.assertEqual(self.mirror.missing("owner/repo", [merge]), [])
        self.assertEqual((self.mirror.inflight, self.mirror.waiting), ({}, {}))

    def test_callers_waiting_on_one_fetch_by_id_share_its_second_try(self):
        for timeouts in (1, 2):
            with self.subTest(timeouts=timeouts), mock.patch.object(gitmirror, "log") as logged:
                merge, fetches, results = self.concurrent_fetches_by_id(4, timeouts=timeouts)
                self.assertEqual(len(fetches), 2)
                self.assertEqual(fetches[0], fetches[1])
                self.assertEqual(self.limits, [30, 45])
                events = [(args[0], fields.get("attempt"), fields.get("tries")) for args, fields in logged.call_args_list]
                if timeouts == 1:
                    self.assertEqual(results, [None] * 4)
                    self.assertEqual(self.mirror.missing("owner/repo", [merge]), [])
                    self.assertEqual(events[-2:], [("mirror_fetch_gave_up", 1, None), ("mirror_fetched_objects", None, 2)])
                else:
                    self.assertIsInstance(results[0], gitmirror.MirrorError)
                    self.assertIn("after 2 tries", str(results[0]))
                    self.assertEqual(results, [results[0]] * 4)
                    self.assertEqual(events[-2:], [("mirror_fetch_gave_up", 1, None), ("mirror_fetch_gave_up", 2, None)])
                self.assertEqual((self.mirror.inflight, self.mirror.waiting), ({}, {}))
        # CI jobs drop a mirror that is silent for 90 s: the error must reach them before that.
        stops = len(self.limits) * (gitmirror.STOP_SECONDS + gitmirror.KILL_WAIT_SECONDS)
        self.assertLess(sum(self.limits) + stops, 90)

    def test_a_slow_login_token_takes_its_time_from_the_tries(self):
        """GitHub's API can be slow when its git connections hang: a job still hears back within its 90 s."""
        self.mirror.ensure("owner/repo")
        self.mirror.repos["owner/repo"] = "https://github.com/owner/upstream.git"
        real_run = self.mirror.run
        for waits, limits, said in (([20, 0], [30, 27], "after 2 tries"), ([60, 0], [21], "no time left for try 2"),
                                    ([0, 20], [30, 27], "after 2 tries"), ([82], [], "no time left for try 1")):
            now, tokens, given = [0.0], list(waits), []

            def token():
                now[0] += tokens.pop(0)
                return "ghs_madeup"

            def hung(argv, **kwargs):
                if "fetch" not in argv:
                    return real_run(argv, **kwargs)
                given.append(kwargs["timeout"])
                now[0] += kwargs["timeout"] + gitmirror.STOP_SECONDS + gitmirror.KILL_WAIT_SECONDS
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

            self.mirror.clock, self.mirror.token, self.mirror.run = lambda: now[0], token, hung
            with self.subTest(waits=waits), mock.patch.object(gitmirror, "log"), \
                    self.assertRaisesRegex(gitmirror.MirrorError, said):
                self.mirror.ensure_objects("owner/repo", ["a" * 40])
            self.assertEqual(given, limits)
            self.assertLess(now[0], 90)

    # -- a fetch by id from an upstream that hangs, with the real git

    def flaky(self, *plan, limits=(0.4, 30)):
        """A commit only upstream has, and an upstream that answers the mirror's next fetches as `plan` says."""
        (self.work / "big.bin").write_bytes(os.urandom(1 << 20))  # a pack larger than any buffer on its way
        git(self.work, "add", "big.bin")
        merge = self.commit("only upstream")
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/pull/5/merge")
        upstream = FlakyUpstream(self.upstream, plan)
        self.addCleanup(upstream.close)
        self.mirror.ensure("owner/repo")
        git(self.mirror.path("owner/repo"), "config", "remote.origin.url", upstream.url)
        self.mirror.fetch_by_id_seconds = limits
        return merge, upstream

    def assert_nothing_left(self, marker):
        self.assertEqual(processes(marker), {})
        self.assertEqual(gitmirror.TREES.running, set())
        left = [str(path) for path in Path(self.mirror.path("owner/repo")).rglob("*")
                if path.name.startswith("tmp_") or path.suffix in (".lock", ".keep")]
        self.assertEqual(left, [])

    def test_a_job_gets_its_exact_commit_when_the_first_connection_hangs(self):
        client = self.clone()
        self.mirror.refresh_seconds = 3600  # the branches are fresh, so the next fetch from upstream is the one by id
        merge, upstream = self.flaky("hang", "ok")
        with mock.patch.object(gitmirror, "log") as logged:
            git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "origin", merge)
        self.assertEqual(git(client, "rev-parse", "FETCH_HEAD").stdout.strip(), merge)
        events = {args[0]: fields for args, fields in logged.call_args_list}
        gave_up = events["mirror_fetch_gave_up"]
        self.assertEqual((gave_up["attempt"], gave_up["reason"], gave_up["pack_bytes"]), (1, "timeout", 0))
        self.assertGreaterEqual(gave_up["seconds"], 0.4)
        self.assertEqual(events["mirror_fetched_objects"]["tries"], 2)
        self.assertEqual(upstream.plan, [])
        self.assert_nothing_left(upstream.address)

    def test_a_download_cut_off_midway_leaves_no_process_and_no_temporary_pack(self):
        merge, upstream = self.flaky("stall", "ok")
        packs = Path(self.mirror.path("owner/repo"), "objects", "pack")
        others = packs / "tmp_pack_of_another_fetch"  # still being written by someone else: not ours to remove
        others.write_bytes(b"x")
        communicate = subprocess.Popen.communicate
        cut = []

        def run_out(process, input=None, timeout=None):
            if "fetch" in process.args and not cut:  # the limit passes once part of the pack is on disk
                self.assertTrue(until(lambda: any(path.stat().st_size for path in packs.glob("tmp_pack_*") if path != others)))
                cut.append(processes(upstream.address))
                raise subprocess.TimeoutExpired(process.args, timeout)
            return communicate(process, input, timeout)

        with mock.patch.object(subprocess.Popen, "communicate", run_out), mock.patch.object(gitmirror, "log") as logged:
            self.mirror.ensure_objects("owner/repo", [merge])
        self.assertTrue(any("git-remote-http" in line for line in cut[0].values()), cut)
        gave_up = [fields for args, fields in logged.call_args_list if args[0] == "mirror_fetch_gave_up"]
        self.assertEqual(len(gave_up), 1)
        self.assertGreater(gave_up[0]["pack_bytes"], 0)
        self.assertTrue(others.exists())
        others.unlink()
        self.assert_nothing_left(upstream.address)
        self.assertEqual(git(self.mirror.path("owner/repo"), "rev-parse", gitmirror.ANCHOR_PREFIX + merge).stdout.strip(), merge)

    def test_both_connections_hang_and_the_login_stays_in_the_environment(self):
        merge, upstream = self.flaky("hang", "hang", limits=(0.4, 0.4))
        secret = "ghs_madeup"
        header = UpstreamAuthEnvCase.header(secret)
        # The login goes only to github.com addresses; the repository's own config sends this one to the local server.
        self.mirror.repos["owner/repo"] = "https://github.com/owner/upstream.git"
        self.mirror.token = lambda: secret
        repository = self.mirror.path("owner/repo")
        git(repository, "config", "remote.origin.url", "https://github.com/owner/upstream.git")
        git(repository, "config", "url.%s.insteadOf" % upstream.url, "https://github.com/owner/upstream.git")
        lines = []
        end = gitmirror.ProcessTrees._end

        def look(trees, process, locks):
            lines.extend(processes(upstream.address).values())
            lines.extend(processes(repository).values())
            return end(trees, process, locks)

        with mock.patch.object(gitmirror.ProcessTrees, "_end", look), mock.patch.object(gitmirror, "log") as logged, \
                self.assertRaisesRegex(gitmirror.MirrorError, "after 2 tries: not finished after 0.4 s") as caught:
            self.mirror.ensure_objects("owner/repo", [merge])
        self.assertEqual(upstream.logins, [header.split(": ")[1]] * 2)  # the login was used
        self.assertTrue(any("git-remote-http" in line for line in lines), lines)
        said = "\n".join([*lines, str(caught.exception), repr(caught.exception.__context__), str(logged.call_args_list)])
        for hidden in (secret, header.split()[-1], "extraheader"):
            self.assertNotIn(hidden, said)
        self.assertEqual([fields["attempt"] for args, fields in logged.call_args_list if args[0] == "mirror_fetch_gave_up"], [1, 2])
        self.assert_nothing_left(upstream.address)

    def test_a_connection_that_breaks_is_tried_again(self):
        merge, upstream = self.flaky("cut", "ok")
        with mock.patch.object(gitmirror, "log") as logged:
            self.mirror.ensure_objects("owner/repo", [merge])
        self.assertEqual(self.mirror.missing("owner/repo", [merge]), [])
        self.assertEqual([(args[0], fields.get("reason"), fields.get("tries")) for args, fields in logged.call_args_list],
                         [("mirror_fetch_gave_up", "connection", None), ("mirror_fetched_objects", None, 2)])

    def test_a_commit_upstream_does_not_have_is_refused_after_one_try(self):
        merge, upstream = self.flaky("ok")  # a second try would find the plan empty
        unknown = "b" * 40
        with mock.patch.object(gitmirror, "log") as logged, self.assertRaisesRegex(gitmirror.MirrorError, "not our ref"):
            self.mirror.ensure_objects("owner/repo", [unknown])
        self.assertEqual(logged.call_args_list, [])
        self.assertEqual(len(upstream.logins), 1)
        self.assertEqual(self.mirror.missing("owner/repo", [unknown, merge]), [unknown, merge])  # nor any other commit

    def test_only_a_connection_failure_is_tried_again(self):
        at = "fatal: unable to access 'https://github.com/owner/repo.git/': "
        for again, said in ((True, at + "SSL connection timeout"), (True, at + "Could not resolve host: github.com"),
                            (True, at + "Recv failure: Connection reset by peer"),
                            (True, "error: RPC failed; curl 18 transfer closed\nfatal: early EOF\nfatal: fetch-pack: invalid index-pack output"),
                            (False, at + "The requested URL returned error: 403"), (False, at + "The requested URL returned error: 502"),
                            (False, "error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403\nfatal: the remote end hung up unexpectedly"),
                            (False, "fatal: remote error: upload-pack: not our ref " + "b" * 40),
                            (False, "fatal: could not read Username for 'https://github.com': terminal prompts disabled"),
                            (False, "fatal: Unable to create '/x/shallow.lock': File exists.")):
            with self.subTest(said=said):
                self.assertEqual(gitmirror.connection_failed(said), again)

    def test_a_git_that_ignores_the_stop_is_killed_and_its_lock_removed(self):
        merge, upstream = self.flaky("ok")
        root = Path(self.tmp.name)
        lock = Path(self.mirror.path("owner/repo"), gitmirror.ANCHOR_PREFIX + merge + ".lock")
        stubborn = root / "stubborn-git"
        stubborn.write_text("#!/bin/sh\ncase \"$*\" in *fetch*) ;; *) exec git \"$@\" ;; esac\n"
                            "[ -e %s/second ] && exec git \"$@\"\ntouch %s/second\ntrap '' TERM\nmkdir -p %s\ntouch %s\n"
                            "sh -c 'sleep 60; : %s' &\nwait\n" % (root, root, lock.parent, lock, stubborn))
        stubborn.chmod(0o755)
        self.mirror.git = str(stubborn)
        with mock.patch.object(gitmirror, "STOP_SECONDS", 0.1):
            self.mirror.ensure_objects("owner/repo", [merge])
        self.assertEqual(upstream.plan, [])
        self.assertEqual(self.mirror.missing("owner/repo", [merge]), [])
        self.assert_nothing_left(str(stubborn))

    def test_blobless_depth_two_fetch_like_ci(self):
        self.commit("two")
        self.commit("three")
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        sha = git(self.work, "rev-parse", "HEAD").stdout.strip()
        client = Path(self.tmp.name) / "ci"
        client.mkdir()
        git(client, "init", "--quiet")
        git(client, "remote", "add", "origin", self.url)
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "--filter=blob:none", "--depth=2", "origin", sha)
        git(client, "-c", "protocol.version=2", "checkout", "--quiet", "--detach", sha)
        self.assertEqual((client / "file.txt").read_text(), "three")

    def test_unshallow_fetch_of_main_by_name_works_like_ci_does_it(self):
        # CI: shallow blobless fetch of the commit, then `fetch --unshallow origin <sha> +refs/heads/main:...`.
        self.commit("two")
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        sha = git(self.work, "rev-parse", "HEAD").stdout.strip()
        client = Path(self.tmp.name) / "unshallow"
        client.mkdir()
        git(client, "init", "--quiet")
        git(client, "remote", "add", "origin", self.url)
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "--filter=blob:none", "--depth=1", "origin", sha)
        git(client, "checkout", "--quiet", "--detach", sha)
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "--filter=blob:none", "--unshallow", "origin", sha, "+refs/heads/main:refs/remotes/origin/main")
        self.assertEqual(git(client, "rev-parse", "--is-shallow-repository").stdout.strip(), "false")
        self.assertEqual(git(client, "merge-base", "origin/main", sha).stdout.strip(), sha)

    def test_an_older_mirror_loses_the_ref_in_want_setting_when_it_is_next_used(self):
        self.mirror.ensure("owner/repo")
        git(self.mirror.path("owner/repo"), "config", "uploadpack.allowRefInWant", "true")
        self.mirror.configured.clear()
        self.mirror.ensure("owner/repo")
        self.assertNotEqual(git(self.mirror.path("owner/repo"), "config", "--get", "uploadpack.allowRefInWant", check=False).returncode, 0)

    def test_a_failing_or_slow_upstream_never_fails_a_request_for_what_the_mirror_has(self):
        client = self.clone()
        released = threading.Event()
        real_run = self.mirror.run

        def blocked(argv, **kwargs):
            if "fetch" in argv:
                released.wait(30)
                return 1, b"", b"upstream down"
            return real_run(argv, **kwargs)

        self.mirror.run = blocked
        self.mirror.refresh_wait = 0.2
        self.mirror.fetched_at.clear()
        try:
            git(client, "-c", "protocol.version=2", "fetch", "--quiet", "origin")  # waits 0.2 s, serves the refs it has
            self.assertEqual(git(client, "rev-parse", "origin/main").stdout, git(self.upstream, "rev-parse", "main").stdout)
        finally:
            released.set()

    def test_a_mirror_with_no_refs_waits_for_its_first_fetch_and_never_serves_empty(self):
        fresh = gitmirror.Mirror(Path(self.tmp.name) / "fresh", {"owner/repo": str(self.upstream)}, refresh_seconds=0, refresh_wait=0.05, first_refresh_wait=30)
        fresh.refresh("owner/repo")  # a slow first fetch is waited for (here it is quick), then refs exist
        self.assertTrue(fresh.has_refs("owner/repo"))
        broken = gitmirror.Mirror(Path(self.tmp.name) / "broken", {"owner/repo": str(Path(self.tmp.name) / "missing.git")}, refresh_seconds=0, refresh_wait=0.05, first_refresh_wait=30)
        with self.assertRaises(gitmirror.MirrorError):
            broken.refresh("owner/repo")

    def test_a_repository_that_is_not_listed_is_refused_unless_a_pattern_admits_it(self):
        with self.assertRaises(urllib.error.HTTPError) as unlisted:
            urllib.request.urlopen("http://127.0.0.1:%d/owner/repo-extra/info/refs?service=git-upload-pack" % self.server.server_address[1])
        self.assertEqual(unlisted.exception.code, 404)

    def test_a_repository_matching_the_pattern_is_mirrored_on_first_use(self):
        other = Path(self.tmp.name) / "owner-repo-extra.git"
        git(self.tmp.name, "clone", "--bare", "--quiet", str(self.upstream), str(other))
        self.mirror.repo_pattern = gitmirror.re.compile(r"owner/repo[a-z-]*")
        self.mirror.upstream_template = str(other)
        # With a pattern the mirror counts as several repositories, so the caller must be one the lookup names.
        callers = Path(self.tmp.name) / "callers.json"
        write_callers(callers, {"127.0.0.1": "owner/repo-extra"})
        self.mirror.callers = gitmirror.Callers(str(callers), clock=lambda: 1000.0)
        target = Path(self.tmp.name) / "extra"
        git(self.tmp.name, "-c", "protocol.version=2", "clone", "--quiet", "http://127.0.0.1:%d/owner/repo-extra" % self.server.server_address[1], str(target))
        self.assertEqual((target / "file.txt").read_text(), "one")
        with self.assertRaises(urllib.error.HTTPError) as unmatched:
            urllib.request.urlopen("http://127.0.0.1:%d/owner/other/info/refs?service=git-upload-pack" % self.server.server_address[1])
        self.assertEqual(unmatched.exception.code, 404)

    def test_unknown_repository_and_pushes_are_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as unknown:
            urllib.request.urlopen("http://127.0.0.1:%d/other/repo/info/refs?service=git-upload-pack" % self.server.server_address[1])
        self.assertEqual(unknown.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as push:
            urllib.request.urlopen(self.url + "/info/refs?service=git-receive-pack")
        self.assertEqual(push.exception.code, 403)
        self.assertNotEqual(git(self.work, "push", self.url, "HEAD:refs/heads/evil", check=False).returncode, 0)
        self.assertNotIn("evil", git(self.upstream, "branch", "--list").stdout)

    def test_path_traversal_is_not_served(self):
        for path in ("/owner/repo/../../etc/passwd", "/owner/../repo/info/refs?service=git-upload-pack", "/%2e%2e/owner/repo/info/refs"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.server.server_address[1], path))
            self.assertIn(caught.exception.code, (400, 403, 404))

    def test_percent_encoded_dot_dot_segments_are_refused_before_any_repository_lookup(self):
        # Decoded, each is a `..` segment: refused as a path ("not found"), never taken as a repository name.
        with mock.patch.object(self.mirror, "authorize", side_effect=AssertionError("authorize reached")):
            for path in ("/owner/%2e%2e/info/refs?service=git-upload-pack", "/%2e%2e/owner/repo/info/refs",
                         "/owner/.%2E/info/refs?service=git-upload-pack", "/owner/repo/%2e%2e/%2e%2e/etc/passwd"):
                with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.server.server_address[1], path))
                self.assertEqual((caught.exception.code, caught.exception.read()), (404, b"not found\n"))

    def test_repack_writes_a_bitmap_and_keeps_fetched_objects(self):
        self.clone()
        git(self.work, "checkout", "--quiet", "-b", "side")
        merge = self.commit("anchored")
        git(self.work, "push", "--quiet", "origin", "HEAD:refs/pull/9/merge")
        client = self.clone()
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "origin", merge)
        self.mirror.repack("owner/repo")
        packs = os.listdir(os.path.join(self.mirror.path("owner/repo"), "objects", "pack"))
        self.assertTrue(any(name.endswith(".bitmap") for name in packs), packs)
        self.assertEqual(git(self.mirror.path("owner/repo"), "cat-file", "-t", merge).stdout.strip(), "commit")

    # Request bodies are capped. A refused body is answered before the mirror fetches, refreshes or packs anything.
    FETCH = b"0012command=fetch\n0001" + b"0032want " + b"a" * 40 + b"\n0009done\n0000"

    def post(self, body, headers=(), chunked=False):
        """(status, reply body) of a POST to the repository's upload-pack, with the mirror's git work watched."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        self.addCleanup(connection.close)
        with mock.patch.object(self.mirror, "ensure") as ensure, mock.patch.object(self.mirror, "ensure_objects") as objects, \
                mock.patch.object(self.mirror, "refresh") as refresh:
            connection.request("POST", "/owner/repo/git-upload-pack", body=iter(body) if chunked else body,
                               headers={"Content-Type": "application/x-git-upload-pack-request", "Git-Protocol": "version=2", **dict(headers)},
                               encode_chunked=chunked)
            response = connection.getresponse()
            data = response.read()
        self.mirror_work = ensure.call_count + objects.call_count + refresh.call_count
        return response.status, data

    def test_a_body_past_the_cap_is_refused_413_before_the_mirror_does_anything(self):
        with mock.patch.object(gitmirror, "MAX_BODY_BYTES", 64):
            for name, body, headers, chunked in (
                    ("Content-Length past the cap", self.FETCH, (), False),
                    ("declared past the cap, short body", b"x", (("Content-Length", str(10 << 30)),), False),
                    ("chunked past the cap", [self.FETCH[:40], self.FETCH[40:]], (), True)):
                with self.subTest(name):
                    status, data = self.post(body, headers, chunked)
                    self.assertEqual((status, data, self.mirror_work), (413, b"request body too large\n", 0))

    def test_a_gzip_body_that_inflates_past_the_cap_is_refused_413(self):
        with mock.patch.object(gitmirror, "MAX_INFLATED_BYTES", 1000):
            bomb = gzip.compress(self.FETCH + b"0" * 2000)
            self.assertLess(len(bomb), 200)
            status, data = self.post(bomb, (("Content-Encoding", "gzip"),))
            self.assertEqual((status, data, self.mirror_work), (413, b"request body too large\n", 0))

    def test_a_negative_or_malformed_length_is_refused_400(self):
        for length in ("-1", "12abc", "0x10"):
            with self.subTest(length=length):
                status, data = self.post(b"x", (("Content-Length", length),))
                self.assertEqual((status, data, self.mirror_work), (400, b"bad request body\n", 0))

    def test_inflate_stops_at_the_cap_and_refuses_a_truncated_stream(self):
        packed = gzip.compress(b"z" * 5000)
        self.assertEqual(gitmirror.inflate(packed, limit=5000), b"z" * 5000)
        with self.assertRaises(gitmirror.BodyTooLarge):
            gitmirror.inflate(packed, limit=4999)
        with self.assertRaises(EOFError):
            gitmirror.inflate(packed[:-8], limit=5000)
        with self.assertRaises(ValueError):
            gitmirror.inflate(b"not gzip", limit=5000)

    def test_a_body_under_the_cap_still_fetches(self):
        # Protocol v2 clients gzip a large enough request; a small cap that the real request fits stays transparent.
        with mock.patch.object(gitmirror, "MAX_BODY_BYTES", 1 << 20), mock.patch.object(gitmirror, "MAX_INFLATED_BYTES", 1 << 20):
            self.assertEqual((self.clone() / "file.txt").read_text(), "one")

    def test_a_per_repository_key_the_mirror_does_not_know_is_logged_once_and_the_mirror_serves(self):
        # A config.json newer than the mirror's copy of ci_runtime_config.py must not stop the mirror.
        config = Path(self.tmp.name) / "config.json"
        config.write_text(json.dumps({"repositories": [
            "acme/widgets",
            {"repository": "acme/widgets-template", "min_vms": {"medium": 2}, "future_key": 1, "priority": "low"},
        ], "github_app": {}}))
        logged = []
        original = gitmirror.log
        self.addCleanup(setattr, gitmirror, "log", original)
        gitmirror.log = lambda event, **fields: logged.append((event, fields))
        repos = gitmirror.configured_repos("", str(config))
        self.assertEqual(repos, {
            "acme/widgets": "https://github.com/acme/widgets.git",
            "acme/widgets-template": "https://github.com/acme/widgets-template.git",
        })
        self.assertEqual([(event, fields["keys"]) for event, fields in logged], [("config_repository_keys_ignored", ["future_key"])])
        # A config with only keys it knows logs nothing.
        logged.clear()
        config.write_text(json.dumps({"repositories": ["acme/widgets"], "github_app": {}}))
        gitmirror.configured_repos("", str(config))
        self.assertEqual(logged, [])

    def test_a_second_repository_that_starts_the_same_is_served_from_its_own_upstream(self):
        template = Path(self.tmp.name) / "template.git"
        git(self.tmp.name, "init", "--bare", "--quiet", "-b", "main", str(template))
        work = Path(self.tmp.name) / "template-work"
        git(self.tmp.name, "clone", "--quiet", str(template), str(work))
        (work / "file.txt").write_text("template")
        git(work, "add", "file.txt")
        git(work, "commit", "--quiet", "-m", "template")
        git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        callers = Path(self.tmp.name) / "callers.json"
        mirror = gitmirror.Mirror(Path(self.tmp.name) / "mirror2", {"owner/repo": str(self.upstream), "owner/repo-app-template": str(template)},
                                  refresh_seconds=0, callers=gitmirror.Callers(str(callers), clock=lambda: 1000.0))
        server = gitmirror.make_server(("127.0.0.1", 0), mirror, concurrent_packs=4)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        for name, expected in (("owner/repo-app-template", "template"), ("owner/repo", "one")):
            with self.subTest(name=name):
                write_callers(callers, {"127.0.0.1": name})  # a job of that repository is calling
                target = Path(self.tmp.name) / ("clone-" + name.replace("/", "-"))
                git(self.tmp.name, "-c", "protocol.version=2", "clone", "--quiet", "http://127.0.0.1:%d/%s" % (port, name), str(target))
                self.assertEqual((target / "file.txt").read_text(), expected)

    def test_repositories_come_from_the_config_unless_given_explicitly(self):
        config = Path(self.tmp.name) / "config.json"
        config.write_text(json.dumps({"repo": "acme/widgets", "repositories": ["acme/widgets", "acme/widgets-template"],
                                      "router": {"wait_percentile": 0.9}, "github_app": {}}))
        self.assertEqual(gitmirror.configured_repos("", str(config)), {
            "acme/widgets": "https://github.com/acme/widgets.git",
            "acme/widgets-template": "https://github.com/acme/widgets-template.git",
        })
        config.write_text(json.dumps({"repositories": ["acme/widgets"], "git_mirror": {"repositories": {"acme/widgets": "/srv/up.git"}}}))
        self.assertEqual(gitmirror.configured_repos("", str(config)), {"acme/widgets": "/srv/up.git"})
        self.assertEqual(gitmirror.configured_repos('{"a/b": "u"}', str(config)), {"a/b": "u"})
        config.write_text(json.dumps({"repo": "a/b", "repositories": ["c/d"]}))
        with self.assertRaises(ValueError) as refused:
            gitmirror.configured_repos("", str(config))
        self.assertEqual(refused.exception.code, "repository_conflict")


class CallerScopeCase(unittest.TestCase):
    """#25504: a guest reads only the repository its runner was minted for, as the scheduler's callers.json says."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.upstreams = {}
        for name, text in (("acme/alpha", "alpha"), ("acme/beta", "beta")):
            upstream = self.root / (name.replace("/", "-") + ".git")
            git(self.root, "init", "--bare", "--quiet", "-b", "main", str(upstream))
            git(upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
            work = self.root / (name.replace("/", "-") + "-work")
            git(self.root, "clone", "--quiet", str(upstream), str(work))
            (work / "file.txt").write_text(text)
            git(work, "add", "file.txt")
            git(work, "commit", "--quiet", "-m", text)
            git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
            self.upstreams[name] = str(upstream)
        self.callers = self.root / "sched" / "callers.json"
        self.callers.parent.mkdir()
        self.now = [1000.0]
        self.clones = 0

    def serve(self, names):
        mirror = gitmirror.Mirror(self.root / ("mirror-%d" % len(names)), {name: self.upstreams[name] for name in names}, refresh_seconds=0,
                                  callers=gitmirror.Callers(str(self.callers), max_age=120, clock=lambda: self.now[0]))
        server = gitmirror.make_server(("127.0.0.1", 0), mirror, concurrent_packs=4)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = "http://127.0.0.1:%d" % server.server_address[1]
        return mirror

    def clone(self, name):
        """(git's exit code, file.txt or None): a real protocol v2 clone through the mirror."""
        self.clones += 1
        target = self.root / ("client%d" % self.clones)
        done = git(self.root, "-c", "protocol.version=2", "clone", "--quiet", "%s/%s" % (self.base, name), str(target), check=False)
        return done.returncode, (target / "file.txt").read_text() if done.returncode == 0 else None

    def status(self, path):
        try:
            with urllib.request.urlopen(self.base + path) as reply:
                return reply.status
        except urllib.error.HTTPError as error:
            return error.code

    def listed(self):
        with urllib.request.urlopen(self.base + "/repositories.json") as reply:
            return json.loads(reply.read())["repositories"]

    def unknown_caller_cases(self):
        """Each way the lookup can fail to name 127.0.0.1, set up in turn."""
        def no_file():
            if self.callers.exists():
                self.callers.unlink()

        def another_address():
            write_callers(self.callers, {"172.31.240.6": "acme/alpha"})

        def stale():
            write_callers(self.callers, {"127.0.0.1": "acme/alpha"}, written_at=self.now[0] - 121)

        def garbage():
            self.callers.write_text("{not json")

        def other_version():
            self.callers.write_text(json.dumps({"version": 2, "written_at": self.now[0], "callers": {"127.0.0.1": {"repository": "acme/alpha"}}}))

        return (("no lookup file", no_file), ("fresh lookup without this address", another_address), ("lookup older than 120 s", stale),
                ("unreadable lookup", garbage), ("unknown lookup version", other_version))

    def test_with_one_repository_an_unknown_caller_is_served_as_today(self):
        self.serve(["acme/alpha"])
        for case, arrange in self.unknown_caller_cases():
            with self.subTest(case=case):
                arrange()
                self.assertEqual(self.clone("acme/alpha"), (0, "alpha"))
                self.assertEqual(self.listed(), ["acme/alpha"])

    def test_with_one_repository_the_named_caller_is_served_and_a_job_of_another_repository_is_not(self):
        self.serve(["acme/alpha"])
        write_callers(self.callers, {"127.0.0.1": "ACME/Alpha"})  # GitHub names are case-insensitive
        self.assertEqual(self.clone("acme/alpha"), (0, "alpha"))
        write_callers(self.callers, {"127.0.0.1": "acme/beta"})
        self.assertNotEqual(self.clone("acme/alpha")[0], 0)
        self.assertEqual(self.status("/acme/alpha/info/refs?service=git-upload-pack"), 404)
        self.assertEqual(self.listed(), [])

    def test_with_two_repositories_a_job_gets_its_own_repository_and_404_for_the_other(self):
        self.serve(["acme/alpha", "acme/beta"])
        for own, other, text in (("acme/alpha", "acme/beta", "alpha"), ("acme/beta", "acme/alpha", "beta")):
            with self.subTest(job_of=own):
                write_callers(self.callers, {"127.0.0.1": own, "172.31.240.6": other})
                self.assertEqual(self.clone(own), (0, text))
                self.assertNotEqual(self.clone(other)[0], 0)
                self.assertEqual(self.status("/%s/info/refs?service=git-upload-pack" % other), 404)
                self.assertEqual(self.status("/%s.git/info/refs?service=git-upload-pack" % other), 404)
                self.assertEqual(self.listed(), [own])

    def test_with_two_repositories_an_unknown_caller_gets_404_for_every_repository(self):
        mirror = self.serve(["acme/alpha", "acme/beta"])
        for case, arrange in self.unknown_caller_cases():
            with self.subTest(case=case):
                arrange()
                for name in ("acme/alpha", "acme/beta"):
                    self.assertNotEqual(self.clone(name)[0], 0)
                    self.assertEqual(self.status("/%s/info/refs?service=git-upload-pack" % name), 404)
                self.assertEqual(self.listed(), [])
        self.assertFalse(os.path.isdir(mirror.path("acme/alpha")))  # nothing was even fetched for a refused caller

    def test_a_stale_lookup_becomes_fresh_again_when_the_scheduler_rewrites_it(self):
        self.serve(["acme/alpha", "acme/beta"])
        write_callers(self.callers, {"127.0.0.1": "acme/beta"}, written_at=1000.0)
        self.now[0] = 1121.0
        self.assertEqual(self.status("/acme/beta/info/refs?service=git-upload-pack"), 404)
        write_callers(self.callers, {"127.0.0.1": "acme/beta"}, written_at=1120.0)
        self.assertEqual(self.clone("acme/beta"), (0, "beta"))

    def test_a_pattern_counts_as_several_repositories(self):
        mirror = self.serve(["acme/alpha"])
        mirror.repo_pattern = gitmirror.re.compile(r"acme/[a-z]+")
        self.assertFalse(mirror.single_repository())
        self.assertEqual(self.status("/acme/alpha/info/refs?service=git-upload-pack"), 404)


class UpstreamTokenCase(unittest.TestCase):
    """#25504: the upstream token is the App's, scoped; with no App config the mirror does not start."""

    def test_the_token_is_limited_to_the_mirrored_github_repositories_and_contents_read(self):
        made = []

        class FakeAppToken:
            def __init__(self, cfg, repo, **scope):
                made.append((cfg, repo, scope))

            def get(self):
                return "token"

        module = type("github_app", (), {"AppToken": FakeAppToken})
        repos = {"acme/beta": "https://github.com/acme/beta.git", "acme/alpha": "https://github.com/acme/alpha",
                 "local/test": "/srv/local.git"}
        token = gitmirror.github_app_token({"app_id": 1, "private_key_path": "/k"}, repos, module=module)
        self.assertEqual(token(), "token")
        self.assertEqual(made, [({"app_id": 1, "private_key_path": "/k"}, "acme/alpha",
                                 {"repositories": ["acme/alpha", "acme/beta"], "permissions": {"contents": "read"}})])

    def test_without_app_config_the_mirror_refuses_to_start_and_never_runs_gh(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        no_app = root / "no-app.json"
        no_app.write_text(json.dumps({"repo": "acme/alpha"}))
        logged = []
        ran = []
        original = (gitmirror.log, gitmirror.subprocess.run, gitmirror.subprocess.Popen, gitmirror.make_server)
        self.addCleanup(lambda: (setattr(gitmirror, "log", original[0]), setattr(gitmirror.subprocess, "run", original[1]),
                                 setattr(gitmirror.subprocess, "Popen", original[2]), setattr(gitmirror, "make_server", original[3])))
        gitmirror.log = lambda event, **fields: logged.append((event, fields))
        gitmirror.subprocess.run = gitmirror.subprocess.Popen = lambda *args, **kwargs: ran.append(args) or self.fail("ran %r" % (args,))
        gitmirror.make_server = lambda *args, **kwargs: self.fail("the mirror started listening")
        for case, app_config, reason in (("no config", "", "no_app_config"), ("config without github_app", str(no_app), "no_github_app"),
                                         ("missing file", str(root / "absent.json"), "app_config_unreadable")):
            with self.subTest(case=case):
                logged.clear()
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = gitmirror.main(["--root", str(root / "git"), "--app-config", app_config, "--listen", "127.0.0.1:0"])
                self.assertEqual(code, 2)
                self.assertEqual([event for event, _ in logged], ["gitmirror_refused_start"])
                self.assertEqual(logged[0][1]["reason"], reason)
                self.assertIn("HOSTCACHE_GITHUB_APP_CONFIG", stderr.getvalue())
        self.assertEqual(ran, [])
        self.assertFalse(hasattr(gitmirror, "github_token_from_command"))


class UpstreamAuthEnvCase(unittest.TestCase):
    """#33714: the upstream auth header reaches git through GIT_CONFIG_* variables, never through argv, where
    /proc/<pid>/cmdline shows it to every local account."""

    TOKEN = "ghs_secretinstallationtoken"

    @staticmethod
    def header(token):
        return "AUTHORIZATION: basic " + base64.b64encode(("x-access-token:" + token).encode()).decode()

    HEADER = header(TOKEN)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []

    def mirror(self, upstream, token, code=0, err=b""):
        def run(argv, cwd=None, input=None, timeout=900, **kwargs):
            self.calls.append((list(argv), kwargs.get("env")))
            return code, b"", err
        return gitmirror.Mirror(Path(self.tmp.name) / "mirror", {"owner/repo": upstream}, refresh_seconds=0,
                                token=token, run=run)

    def refresh(self, mirror):
        pending = concurrent.futures.Future()
        mirror._refresh_now("owner/repo", pending)
        return pending

    def fetches(self):
        return [(argv, env) for argv, env in self.calls if "fetch" in argv]

    def test_the_authenticated_fetch_carries_the_header_in_the_environment_only(self):
        mirror = self.mirror("https://github.com/owner/repo.git", lambda: self.TOKEN)
        self.refresh(mirror).result(timeout=0)
        mirror._git("owner/repo", "fetch", "--quiet", "origin", "a" * 40, auth=True)
        fetches = self.fetches()
        self.assertEqual(len(fetches), 2)
        for argv, env in fetches:
            joined = " ".join(argv)
            for secret in ("extraheader", "AUTHORIZATION", self.TOKEN, self.HEADER.split()[-1]):
                self.assertNotIn(secret, joined)
            self.assertEqual(env, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader",
                                   "GIT_CONFIG_VALUE_0": self.HEADER})

    def test_no_token_or_a_non_github_upstream_sets_no_auth_variables_and_leaves_argv_alone(self):
        for case, upstream, token in (("no token source", "https://github.com/owner/repo.git", None),
                                      ("empty token", "https://github.com/owner/repo.git", lambda: ""),
                                      ("non-github upstream", "https://example.com/owner/repo.git", lambda: self.TOKEN)):
            with self.subTest(case=case):
                self.calls.clear()
                mirror = self.mirror(upstream, token)
                self.refresh(mirror).result(timeout=0)
                [(argv, env)] = self.fetches()
                self.assertEqual(argv, [mirror.git, "--git-dir", mirror.path("owner/repo"), "fetch", "--quiet", "--no-tags",
                                        "--prune", "origin", *gitmirror.REFSPECS])
                self.assertIsNone(env)

    def test_a_failed_fetch_error_does_not_carry_the_token(self):
        mirror = self.mirror("https://github.com/owner/repo.git", lambda: self.TOKEN, code=128,
                             err=b"fatal: unable to access 'https://github.com/owner/repo.git/': 403")
        error = self.refresh(mirror).exception(timeout=0)
        self.assertIsInstance(error, gitmirror.MirrorError)
        self.assertNotIn(self.TOKEN, str(error))
        self.assertNotIn(self.HEADER.split()[-1], str(error))

    def test_run_adds_the_extra_variables_to_the_fixed_environment_and_git_reads_them(self):
        mirror = gitmirror.Mirror(Path(self.tmp.name) / "mirror", {"owner/repo": "https://github.com/owner/repo.git"},
                                  refresh_seconds=0)
        seen = {}
        real = subprocess.run

        def spy(argv, **kwargs):
            seen.update(kwargs["env"])
            return real(argv, **kwargs)

        with mock.patch.object(gitmirror.subprocess, "run", spy):
            code, out, _ = mirror._run(["git", "config", "--get", "http.extraheader"],
                                       env={"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader",
                                            "GIT_CONFIG_VALUE_0": self.HEADER})
        self.assertEqual((code, out.decode().strip()), (0, self.HEADER))
        self.assertEqual(seen["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(seen["GIT_CONFIG_GLOBAL"], "/dev/null")


class NoRepositoriesCase(unittest.TestCase):
    """With a GitHub App but nothing naming a repository, the mirror refuses to start: it never mirrors a default one."""

    def test_the_mirror_refuses_to_start_without_repositories(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = root / "config.json"
        config.write_text(json.dumps({"github_app": {"app_id": 1, "private_key_path": "/k"}}))
        logged = []
        with mock.patch.object(gitmirror, "log", lambda event, **fields: logged.append((event, fields))), \
                mock.patch.object(gitmirror, "make_server", lambda *args, **kwargs: self.fail("the mirror started listening")), \
                mock.patch.object(gitmirror, "github_app_token", lambda *args, **kwargs: self.fail("a token was minted")):
            for case, argv, reason in (("config without repositories", [], "missing_repositories"),
                                       ("empty --repos", ["--repos", "{}"], "no_repositories"),
                                       ("--repos not JSON", ["--repos", "acme/widgets"], "invalid_repos")):
                with self.subTest(case=case):
                    logged.clear()
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        code = gitmirror.main(["--root", str(root / "git"), "--app-config", str(config), "--listen", "127.0.0.1:0", *argv])
                    self.assertEqual(code, 2)
                    self.assertEqual([(event, fields["reason"]) for event, fields in logged], [("gitmirror_refused_start", reason)])
                    self.assertIn(gitmirror.NAMES.hostcache_env_file, logged[0][1]["fix"])
                    self.assertIn("refusing to start (%s)" % reason, stderr.getvalue())
        self.assertFalse(hasattr(gitmirror, "DEFAULT_REPOS"))


class PackCacheCase(unittest.TestCase):
    """#26158: identical fetches (every CI job of a commit) are answered from one pack build."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.upstream = root / "upstream.git"
        work = root / "work"
        git(root, "init", "--bare", "--quiet", "-b", "main", str(self.upstream))
        git(root, "clone", "--quiet", str(self.upstream), str(work))
        for index in range(3):
            (work / ("f%d.txt" % index)).write_text("content %d\n" % index * 200)
            git(work, "add", ".")
            git(work, "commit", "--quiet", "-m", "c%d" % index)
        git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        self.sha = git(work, "rev-parse", "HEAD").stdout.strip()
        self.now = [1000.0]
        self.mirror = gitmirror.Mirror(root / "mirror", {"owner/repo": str(self.upstream)}, refresh_seconds=0)
        self.cache = gitmirror.PackCache(str(root / "mirror"), 1 << 30, 3600, clock=lambda: self.now[0])
        self.server = gitmirror.make_server(("127.0.0.1", 0), self.mirror, concurrent_packs=4, pack_cache=self.cache)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = "http://127.0.0.1:%d/owner/repo" % self.server.server_address[1]
        self.events = []
        lock = self.logged = threading.Condition()

        def record(event, **fields):
            with lock:
                self.events.append(dict(fields, event=event))
                lock.notify_all()

        original = gitmirror.log
        gitmirror.log = record
        self.addCleanup(setattr, gitmirror, "log", original)
        self.jobs = 0

    def ci_fetch(self, *extra):
        """The Fetch repository step: init, then a depth-limited fetch of one commit id, then checkout."""
        self.jobs += 1
        client = Path(self.tmp.name) / ("job%d" % self.jobs)
        client.mkdir()
        git(client, "init", "--quiet")
        git(client, "remote", "add", "origin", self.url)
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "--depth=1", *extra, "origin", self.sha)
        git(client, "checkout", "--quiet", "--detach", self.sha)
        return client

    def packs_served(self):
        return [e["cache"] for e in self.events if e["event"] == "mirror_served" and e["path"] == "/git-upload-pack"]

    def test_a_second_identical_fetch_is_sent_the_first_ones_pack(self):
        first, second = self.ci_fetch(), self.ci_fetch()
        for client in (first, second):
            self.assertEqual((client / "f2.txt").read_text(), "content 2\n" * 200)
            git(client, "fsck", "--no-progress")
        self.assertEqual(self.packs_served(), ["built", "hit"])
        self.assertEqual(len(self.cache.entries()), 1)

    def test_a_different_shape_of_request_is_its_own_entry(self):
        self.ci_fetch()
        self.ci_fetch("--filter=blob:none")  # the filter line is in the key: never sent the full pack
        # Full pack, blobless pack, then the checkout's lazy fetch of the blobs: three different requests.
        self.assertEqual(self.packs_served(), ["built", "built", "built"])
        self.assertEqual(len(self.cache.entries()), 3)

    def test_concurrent_identical_fetches_share_one_build(self):
        release = threading.Event()
        built = []
        lock = threading.Lock()

        def build(path):
            with lock:
                built.append(path)
            release.wait(30)
            Path(path).write_bytes(b"pack")
            return {"status": 200, "headers": [["Content-Type", "application/x-git-upload-pack-result"]]}

        outcomes, errors = [], []

        def request():
            try:
                meta, stream, outcome = self.cache.get_or_build("k" * 64, build)
                with stream:
                    outcomes.append((outcome, stream.read()))
            except Exception as error:  # reported by the assertion below
                errors.append(error)

        threads = [threading.Thread(target=request) for _ in range(6)]
        for thread in threads:
            thread.start()
        with self.cache.lock:
            self.assertTrue(self.cache.lock.wait_for(lambda: self.cache.followers >= 5, timeout=30))
        release.set()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(built), 1)
        self.assertEqual(sorted(outcomes), [("built", b"pack")] + [("followed", b"pack")] * 5)

    def test_a_build_that_fails_partway_fails_every_follower_and_keeps_nothing(self):
        release = threading.Event()

        def build(path):
            Path(path).write_bytes(b"PACK half of a pack")
            release.wait(30)
            raise gitmirror.MirrorError("backend died mid-pack")

        errors = []

        def request():
            try:
                self.cache.get_or_build("f" * 64, build)
                errors.append(None)
            except gitmirror.MirrorError as error:
                errors.append(str(error))

        threads = [threading.Thread(target=request) for _ in range(4)]
        for thread in threads:
            thread.start()
        with self.cache.lock:
            self.assertTrue(self.cache.lock.wait_for(lambda: self.cache.followers >= 3, timeout=30))
        release.set()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, ["backend died mid-pack"] * 4)  # nobody read the half pack as a whole one
        self.assertEqual(os.listdir(self.cache.root), [])
        self.assertIsNone(self.cache.lookup("f" * 64))

    def test_a_failed_or_unwritable_build_serves_the_fetch_directly(self):
        for failure in (gitmirror.MirrorError("backend died mid-pack"), OSError(28, "No space left on device")):
            with self.subTest(failure=type(failure).__name__):
                def broken(handler, name, rest, query, body, path, failure=failure):
                    Path(path).write_bytes(b"PACK partial")
                    raise failure

                original = gitmirror.Handler._backend_to_file
                gitmirror.Handler._backend_to_file = broken
                try:
                    client = self.ci_fetch()
                finally:
                    gitmirror.Handler._backend_to_file = original
                self.assertEqual((client / "f0.txt").read_text(), "content 0\n" * 200)
                self.assertEqual(self.packs_served()[-1], "none")
                self.assertEqual(os.listdir(self.cache.root), [])

    def test_the_cache_stays_within_its_size_and_drops_entries_past_their_ttl(self):
        cache = gitmirror.PackCache(str(Path(self.tmp.name) / "bounded"), 250, 100, clock=lambda: self.now[0])

        def build_of(size):
            def build(path):
                Path(path).write_bytes(b"x" * size)
                return {"status": 200, "headers": []}
            return build

        for index in range(5):
            self.now[0] += 1
            _, stream, _ = cache.get_or_build("%064d" % index, build_of(100))
            stream.close()
            self.assertLessEqual(sum(size for _, size, _ in cache.entries()), 250)
        self.assertEqual([key for _, _, key in cache.entries()], ["%064d" % 3, "%064d" % 4])  # least recently used went
        meta, stream, outcome = cache.get_or_build("big".ljust(64, "0"), build_of(300))
        with stream:
            self.assertEqual((outcome, len(stream.read())), ("built", 300))  # served, though too big to keep
        self.assertNotIn("big".ljust(64, "0"), [key for _, _, key in cache.entries()])
        self.now[0] += 101
        self.assertIsNone(cache.lookup("%064d" % 4))
        cache.evict()
        self.assertEqual(cache.entries(), [])

    def test_a_restart_drops_builds_it_cut_short(self):
        Path(self.cache.root, "a" * 64 + ".pack.1.2.tmp").write_bytes(b"PACK cut")
        gitmirror.PackCache(str(Path(self.cache.root).parent), 1 << 30, 3600)
        self.assertEqual(os.listdir(self.cache.root), [])

    def test_only_a_fetch_from_nothing_is_cacheable(self):
        def body(*lines):
            return b"".join(b"%04x" % (len(line) + 4) + line for line in lines) + b"0000"

        want = b"want " + b"a" * 40 + b"\n"
        self.assertTrue(gitmirror.cacheable_request(body(b"command=fetch\n", want, b"deepen 1\n", b"done\n")))
        self.assertTrue(gitmirror.cacheable_request(body(want[:-1] + b" multi_ack_detailed side-band-64k ofs-delta\n", b"deepen 2\n")))
        for extra in (b"have " + b"b" * 40 + b"\n", b"include-tag\n", b"want-ref refs/heads/main\n", b"deepen-not main\n"):
            self.assertFalse(gitmirror.cacheable_request(body(b"command=fetch\n", want, extra, b"done\n")), extra)
        self.assertFalse(gitmirror.cacheable_request(body(want[:-1] + b" side-band-64k include-tag\n")))
        self.assertFalse(gitmirror.cacheable_request(body(b"command=ls-refs\n")))
        key = gitmirror.PackCache.key
        self.assertNotEqual(key("o/r", "", "version=2", b"deepen 1"), key("o/r", "", "version=2", b"deepen 2"))
        self.assertNotEqual(key("o/r", "", "version=2", b"x"), key("o/r", "", None, b"x"))
        self.assertNotEqual(key("o/r", "", "version=2", b"x"), key("o/s", "", "version=2", b"x"))

    def timed(self, start_delay, tail_delay=0.0, empty=False, threshold=70.0, cache=True, hold=None):
        """The handler's clock, driven by the backend: its first output comes start_delay seconds after the request
        line and the rest tail_delay seconds after that, without any real waiting. empty: the backend's answer has no
        body. hold: (reached, go) events the backend start waits on."""
        now = [0.0]
        handler = self.server.RequestHandlerClass
        start = gitmirror.Handler._start_backend

        class Stdout:
            def __init__(self, inner):
                self.inner, self.reads = inner, 0

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def read1(self, size):
                self.reads += 1
                if self.reads == 2:
                    now[0] += tail_delay
                if empty:
                    self.inner.read()
                    return b""
                return self.inner.read1(size)

        def delayed(handler_self, *args):
            if hold:
                hold[0].set()
                hold[1].wait(30)
            process, feeder, status, headers = start(handler_self, *args)
            now[0] += start_delay
            process.stdout = Stdout(process.stdout)
            return process, feeder, status, headers

        for name, value in (("clock", staticmethod(lambda: now[0])), ("_start_backend", delayed),
                            ("slow_first_byte_seconds", threshold), ("pack_cache", self.cache if cache else None)):
            if name not in vars(handler):  # a later call in the same test replaces the earlier one
                self.addCleanup(delattr, handler, name)
            setattr(handler, name, value)

    def served_line(self):
        """The upload-pack mirror_served line, once logged: the handler logs it after the client has its answer."""
        with self.logged:
            self.assertTrue(self.logged.wait_for(lambda: self.served(), timeout=30))
        return self.served()[-1]

    def served(self, path="/git-upload-pack"):
        return [e for e in self.events if e["event"] == "mirror_served" and e["path"] == path]

    def slow_lines(self):
        return [e for e in self.events if e["event"] == "mirror_slow_first_byte"]

    def post_ls_refs(self):
        """A protocol v2 ls-refs request: an upload-pack answer that is never cached."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        self.addCleanup(connection.close)
        connection.request("POST", "/owner/repo/git-upload-pack", body=b"0014command=ls-refs\n0000",
                           headers={"Git-Protocol": "version=2", "Content-Type": "application/x-git-upload-pack-request"})
        response = connection.getresponse()
        return response.status, response.read()

    def test_first_byte_s_is_the_wait_for_the_first_byte_not_for_the_whole_answer(self):
        self.timed(start_delay=2, tail_delay=100, cache=False)
        self.ci_fetch()
        packs = self.served()
        self.assertTrue(packs)
        for line in packs:
            self.assertEqual(line["first_byte_s"], 2.0)
            self.assertEqual(line["seconds"], 102.0)
            self.assertGreater(line["bytes"], 0)
            self.assertFalse({"size", "ended_early"} & set(line))  # a streamed answer's size is not known
        self.assertFalse({"first_byte_s", "size", "ended_early"} & set(self.served("/info/refs")[0]))  # upload-pack only
        self.assertEqual(self.slow_lines(), [])  # a long answer that started at once is not a silence

    def test_a_first_byte_past_the_threshold_logs_one_slow_line(self):
        self.timed(start_delay=80, threshold=70)
        self.ci_fetch()
        self.ci_fetch()
        built = [line for line in self.served() if line["cache"] == "built"]
        hit = [line for line in self.served() if line["cache"] == "hit"]
        self.assertEqual((len(built), len(hit)), (1, 1))
        self.assertEqual(built[0]["first_byte_s"], 80.0)
        self.assertEqual(hit[0]["first_byte_s"], 0.0)  # sent from disk at once
        for line in built + hit:
            self.assertEqual((line["size"], line["ended_early"]), (line["bytes"], False))
        slow = [line for line in self.served() if line["first_byte_s"] > 70]
        self.assertEqual(len(self.slow_lines()), len(slow))  # exactly one line per slow answer
        line = next(e for e in self.slow_lines() if e["cache"] == "built")
        self.assertEqual({k: line[k] for k in ("repo", "caller", "bytes", "first_byte_s", "seconds")},
                         {"repo": "owner/repo", "caller": "127.0.0.1", "bytes": built[0]["bytes"], "first_byte_s": 80.0,
                          "seconds": built[0]["seconds"]})

    def test_no_slow_line_under_the_threshold_or_with_the_threshold_off(self):
        for start_delay, threshold in ((60, 70), (80, 0)):
            with self.subTest(start_delay=start_delay, threshold=threshold):
                self.events.clear()
                self.timed(start_delay=start_delay, threshold=threshold, cache=False)
                self.assertEqual(self.post_ls_refs()[0], 200)
                self.assertEqual(self.served_line()["first_byte_s"], float(start_delay))
                self.assertEqual(self.slow_lines(), [])

    def test_an_empty_answer_has_no_first_byte_and_warns_only_past_the_threshold(self):
        for start_delay, slow in ((2, 0), (80, 1)):
            with self.subTest(start_delay=start_delay):
                self.events.clear()
                self.timed(start_delay=start_delay, empty=True, cache=False)
                self.assertEqual(self.post_ls_refs(), (200, b""))
                line = self.served_line()
                self.assertEqual((line["first_byte_s"], line["bytes"]), (None, 0))
                self.assertEqual(len(self.slow_lines()), slow)  # the client waited out the whole answer

    def test_the_closed_client_check_never_blocks_and_counts_only_an_eof_or_a_reset(self):
        def gone(prepare):
            server, client = socket.socketpair()
            self.addCleanup(server.close)
            self.addCleanup(client.close)
            server.settimeout(30)  # as a served connection is: the check must not wait on it
            prepare(client)
            handler = gitmirror.Handler.__new__(gitmirror.Handler)
            handler.connection = server
            answer = handler._client_gone()
            self.assertEqual(server.gettimeout(), 30)
            return answer

        self.assertFalse(gone(lambda client: None))  # connected and quiet: a normal fetch
        self.assertFalse(gone(lambda client: client.sendall(b"GET /next HTTP/1.1\r\n")))  # data waiting: still here
        self.assertTrue(gone(lambda client: client.close()))
        self.assertTrue(gone(lambda client: client.shutdown(socket.SHUT_WR)))
        # A reset over TCP is in the client-gone test below. Of the errors a peek can meet, only a reset means gone:
        # any other one is left to the send that follows.
        class Failing:
            def __init__(self, error):
                self.error = error

            def gettimeout(self):
                return 30

            def settimeout(self, timeout):
                pass

            def recv(self, size, flags=0):
                raise self.error

        for error, expected in ((ConnectionResetError(), True), (OSError(107, "not connected"), False),
                                (ConnectionAbortedError(), False), (BlockingIOError(), False)):
            handler = gitmirror.Handler.__new__(gitmirror.Handler)
            handler.connection = Failing(error)
            self.assertEqual(handler._client_gone(), expected, type(error).__name__)

    def test_a_client_gone_before_any_byte_is_logged_without_a_first_byte(self):
        for reset in (True, False):
            for cache in (False, True):
                with self.subTest(reset=reset, cache=cache):
                    self.events.clear()
                    self.client_gone_before_any_byte(reset, cache)

    def test_a_cached_answer_cut_off_midway_is_logged_as_ended_early(self):
        size = 64 << 20  # far more than both sockets' buffers hold, so the mirror is still sending when the client goes
        building = threading.Event()

        def big(handler_self, name, rest, query, body, path):
            building.set()
            with self.cache.lock:  # the build ends once a second request waits for it
                self.cache.lock.wait_for(lambda: self.cache.followers, timeout=30)
            with open(path, "wb") as out:
                out.truncate(size)
            return {"status": 200, "headers": []}

        def request():
            client = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=30)
            self.addCleanup(client.close)
            self.send_upload_pack(client, self.fetch_body(1))
            return client

        def leave_midway(client):
            self.assertTrue(client.recv(1024).startswith(b"HTTP/1.1 200"))
            client.close()

        with mock.patch.object(self.server.RequestHandlerClass, "_backend_to_file", big):
            first = request()
            self.assertTrue(building.wait(30))
            second = request()
            leave_midway(first)
            leave_midway(second)
            leave_midway(request())
            with self.logged:
                self.assertTrue(self.logged.wait_for(lambda: len(self.served()) == 3, timeout=30))
        self.assertEqual(sorted(line["cache"] for line in self.served()), ["built", "followed", "hit"])
        for line in self.served():
            self.assertEqual((line["size"], line["ended_early"]), (size, True), line["cache"])
            self.assertLess(line["bytes"], size)

    def test_a_client_gone_at_the_first_write_is_logged_with_no_bytes(self):
        client = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=30)
        sendfile = socket.socket.sendfile

        def after_a_reset(connection, stream):  # the headers are out, and the client goes before the first body byte
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
            client.close()
            self.assertTrue(gitmirror._readable([connection], 30))
            return sendfile(connection, stream)

        with mock.patch.object(socket.socket, "sendfile", after_a_reset):
            self.send_upload_pack(client, self.fetch_body(1))
            line = self.served_line()
        self.assertEqual((line["bytes"], line["ended_early"], line["first_byte_s"]), (0, True, None))
        self.assertGreater(line["size"], 0)

    def test_a_cached_answer_that_stalls_or_aborts_is_logged_and_closes_the_connection(self):
        sendfile = socket.socket.sendfile
        for error in (TimeoutError(), ConnectionAbortedError()):
            with self.subTest(error=type(error).__name__):
                self.events.clear()

                def failing(connection, stream, *args):
                    sendfile(connection, stream, 0, 10)
                    raise error

                with mock.patch.object(socket.socket, "sendfile", failing):
                    client = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=30)
                    self.addCleanup(client.close)
                    self.send_upload_pack(client, self.fetch_body(1))
                    with client.makefile("rb") as answer:
                        self.assertEqual(len(answer.read().partition(b"\r\n\r\n")[2]), 10)  # then the end: it was closed
                    line = self.served_line()
                self.assertEqual((line["bytes"], line["ended_early"]), (10, True))
                self.assertGreater(line["size"], 10)

    def fetch_body(self, depth):
        """A protocol v2 fetch from nothing, which the pack cache answers."""
        return b"".join(b"%04x" % (len(line) + 4) + line if line else b"0001"
                        for line in (b"command=fetch\n", None, b"want %s\n" % self.sha.encode(),
                                     b"deepen %d\n" % depth, b"done\n")) + b"0000"

    def send_upload_pack(self, client, body):
        client.sendall(b"POST /owner/repo/git-upload-pack HTTP/1.1\r\nHost: x\r\nGit-Protocol: version=2\r\n"
                       b"Content-Type: application/x-git-upload-pack-request\r\n"
                       b"Content-Length: %d\r\n\r\n" % len(body) + body)

    def client_gone_before_any_byte(self, reset, cache):
        reached, go = threading.Event(), threading.Event()
        self.timed(start_delay=2, cache=cache, hold=(reached, go))
        client = socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=30)
        # A fetch from nothing goes through the pack cache; each depth is its own entry.
        self.send_upload_pack(client, self.fetch_body(1 + reset) if cache else b"0014command=ls-refs\n0000")
        self.assertTrue(reached.wait(30))
        if reset:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        client.close()  # gone (a reset, or a plain close as git does on its low-speed timeout) before any byte
        go.set()
        line = self.served_line()
        self.assertEqual((line["first_byte_s"], line["bytes"], line["cache"]), (None, 0, "built" if cache else "none"))
        self.assertEqual(line.get("ended_early"), True if cache else None)  # only a cached answer's size is known
        self.assertEqual("size" in line, cache)
        self.assertEqual(self.slow_lines(), [])
        with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % self.server.server_address[1], timeout=30) as reply:
            self.assertEqual(reply.status, 200)  # the server still answers


class FastPackCase(unittest.TestCase):
    """HOSTCACHE_GIT_FAST_PACK: only a pack built to answer a request skips the delta search and compresses fast."""

    NAME = "owner/repo"
    FAST = {"pack.window": "0", "pack.compression": "1"}

    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.shared.cleanup)
        root = Path(cls.shared.name)
        cls.upstream, cls.work = root / "upstream.git", root / "work"
        git(root, "init", "--bare", "--quiet", "-b", "main", str(cls.upstream))
        git(cls.upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
        git(cls.upstream, "config", "pack.window", "0")  # upstream sends whole objects: any delta is the mirror's own
        git(root, "clone", "--quiet", str(cls.upstream), str(cls.work))
        cls.shas = []
        for index in range(4):
            lines = ["line %d of the file, changed in commit %d\n" % (n, index if n == index else 0) for n in range(400)]
            (cls.work / "big.txt").write_text("".join(lines))
            (cls.work / ("f%d.txt" % index)).write_text("content %d\n" % index)
            git(cls.work, "add", ".")
            git(cls.work, "commit", "--quiet", "-m", "c%d" % index)
            cls.shas.append(git(cls.work, "rev-parse", "HEAD").stdout.strip())
        cls.old, cls.merge = cls.shas[1], cls.shas[3]
        git(cls.work, "push", "--quiet", "origin", cls.shas[2] + ":refs/heads/main", cls.merge + ":refs/pull/7/merge")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clients = 0

    def serve(self, switch=None, root="mirror"):
        """A mirror started with HOSTCACHE_GIT_FAST_PACK=switch (None: not set); (mirror, url)."""
        home = Path(self.tmp.name) / root
        mirror = gitmirror.Mirror(home, {self.NAME: str(self.upstream)}, refresh_seconds=0)
        with mock.patch.dict(os.environ):
            os.environ.pop("HOSTCACHE_GIT_FAST_PACK", None)
            if switch is not None:
                os.environ["HOSTCACHE_GIT_FAST_PACK"] = switch
            server = gitmirror.make_server(("127.0.0.1", 0), mirror, pack_cache=gitmirror.PackCache(str(home), 1 << 30, 3600))
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return mirror, "http://127.0.0.1:%d/%s" % (server.server_address[1], self.NAME)

    def client(self, url):
        self.clients += 1
        path = Path(self.tmp.name) / ("client%d" % self.clients)
        git(self.tmp.name, "init", "--quiet", str(path))
        git(path, "remote", "add", "origin", url)
        return path

    def fetch(self, client, *what):
        git(client, "-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", *what)

    def objects(self, repository):
        return git(repository, "cat-file", "--batch-all-objects", "--batch-check").stdout.splitlines()

    @contextlib.contextmanager
    def children(self):
        """[(argv, env)] of every process the mirror starts."""
        started, popen = [], subprocess.Popen

        def record(argv, *args, **kwargs):
            started.append((list(argv), kwargs.get("env") or {}))
            return popen(argv, *args, **kwargs)

        with mock.patch.object(subprocess, "Popen", record):
            yield started

    def test_the_switch_decides_what_the_git_that_builds_a_pack_reads(self):
        # git's own trace of the settings each process read, from the HOME http-backend gets. pack-objects is its grandchild.
        for switch, expected in ((None, self.FAST), ("1", self.FAST), ("0", {})):
            with self.subTest(switch=switch):
                root = "mirror-%s" % switch
                traces = Path(self.tmp.name) / ("trace-%s" % switch)
                traces.mkdir()
                (Path(self.tmp.name) / root).mkdir()
                (Path(self.tmp.name) / root / ".gitconfig").write_text(
                    '[trace2]\n\teventTarget = "%s"\n\tconfigParams = pack.window,pack.compression\n' % traces)
                _, url = self.serve(switch, root)
                with self.children() as started:
                    self.fetch(self.client(url), "--depth=1", "origin", self.merge)
                backends = [env for argv, env in started if argv[1:] == ["http-backend"]]
                self.assertTrue(backends)
                self.assertEqual({env.get("GIT_CONFIG_COUNT") for env in backends}, {"2" if expected else None})
                builds = []
                for path in traces.iterdir():
                    events = [json.loads(line) for line in path.read_text().splitlines()]
                    if any(e["event"] == "start" and "pack-objects" in e["argv"] for e in events):
                        builds.append({e["param"]: e["value"] for e in events if e["event"] == "def_param"})
                self.assertEqual(builds, [expected])

    def test_settings_are_added_after_those_already_in_the_environment(self):
        env = dict(GIT_ENV, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraheader", GIT_CONFIG_VALUE_0="kept")
        gitmirror.add_git_config(env, gitmirror.FAST_PACK_SETTINGS)
        read = subprocess.run(["git", "config", "--list"], cwd=self.tmp.name, env=env, capture_output=True, text=True).stdout
        self.assertEqual(read.splitlines(), ["http.extraheader=kept", "pack.window=0", "pack.compression=1"])

    def test_refresh_fetch_by_id_and_repack_do_not_get_the_settings_and_a_repack_still_stores_deltas(self):
        mirror, url = self.serve()
        # Without nice and ionice, which only slow this down on a busy machine.
        with self.children() as started, mock.patch.object(gitmirror.shutil, "which", return_value=None):
            self.fetch(self.client(url), "origin", "main")  # refreshes the mirror
            self.fetch(self.client(url), "--depth=1", "origin", self.merge)  # the mirror fetches this one by id
            control = Path(self.tmp.name) / "control.git"
            shutil.copytree(mirror.path(self.NAME), control)
            mirror.repack(self.NAME)
        own = [(argv, env) for argv, env in started if argv[1] == "--git-dir"]
        for kind in ("+refs/heads/*:refs/heads/*", "+%s:%s%s" % (self.merge, gitmirror.ANCHOR_PREFIX, self.merge), "repack"):
            self.assertTrue([argv for argv, _ in own if kind in argv], kind)
        self.assertEqual([argv for argv, env in own if "GIT_CONFIG_COUNT" in env], [])
        repository = mirror.path(self.NAME)
        self.assertEqual(git(repository, "config", "--local", "--get-regexp", "^pack\\.(window|compression)$", check=False).stdout, "")

        def deltas(path):
            bases = git(path, "cat-file", "--batch-all-objects", "--batch-check=%(deltabase)").stdout.split()
            return sum(1 for base in bases if base != "0" * 40)

        # The control is the same repository before its repack: repacked with the serving settings, it gains no deltas.
        fetched = deltas(control)
        git(control, "-c", "pack.window=0", "repack", "-a", "-d", "--quiet")
        self.assertEqual(deltas(control), fetched)
        self.assertGreater(deltas(repository), fetched)

    def test_every_kind_of_fetch_gets_the_same_objects_as_with_gits_defaults(self):
        got = {}
        for switch in ("1", "0"):
            mirror, url = self.serve(switch, "mirror-" + switch)
            mirror.refresh(self.NAME)
            git(mirror.path(self.NAME), "repack", "-a", "-d", "-b", "--quiet")  # one bitmapped pack, as on the server
            shallow, partial, full, behind = (self.client(url) for _ in range(4))
            self.fetch(shallow, "--depth=1", "origin", self.merge)
            self.fetch(partial, "--depth=2", "--filter=blob:none", "origin", self.merge)
            self.fetch(full, "origin", "+refs/heads/*:refs/remotes/origin/*")
            self.fetch(behind, "origin", self.old + ":refs/heads/old")
            before = self.objects(behind)
            with mock.patch.object(gitmirror, "log") as logged:
                self.fetch(behind, "origin", self.merge)
            sent = [fields for args, fields in logged.call_args_list if args[0] == "mirror_served" and fields["path"] == "/git-upload-pack"]
            self.assertEqual({fields["cache"] for fields in sent}, {"none"})  # it said what it has
            self.assertGreater(len(self.objects(behind)), len(before))
            for name, client in (("shallow", shallow), ("partial", partial), ("full", full), ("behind", behind)):
                git(client, "fsck", "--full", "--no-progress")
                got.setdefault(name, []).append(self.objects(client))
        for name, (fast, default) in got.items():
            with self.subTest(fetch=name):
                self.assertTrue(fast)
                self.assertEqual(fast, default)
        everything = git(self.work, "rev-list", "--objects", self.merge).stdout.splitlines()
        self.assertEqual(len(got["behind"][0]), len(everything))

    def test_an_answer_cached_before_the_switch_changed_is_still_served(self):
        for before, after in (("0", None), (None, "0")):
            with self.subTest(before=before, after=after), mock.patch.object(gitmirror, "log") as logged:
                root = "mirror-%s" % before
                clients = []
                for switch in (before, after):  # a restart on the same folder
                    clients.append(self.client(self.serve(switch, root)[1]))
                    self.fetch(clients[-1], "--depth=1", "origin", self.merge)
                served = [(fields["cache"], fields["bytes"]) for args, fields in logged.call_args_list
                          if args[0] == "mirror_served" and fields["cache"] != "none"]
                self.assertEqual([cache for cache, _ in served], ["built", "hit"])
                self.assertEqual(served[0][1], served[1][1])
                self.assertEqual(self.objects(clients[0]), self.objects(clients[1]))


# A stop drains in flight requests. The service runs in its own process so SIGTERM and the exit code are real;
# its Server is the module's own class around a handler that sends one byte, waits for a line on stdin, then sends the last.
DRAIN_DRIVER = r"""
import http.server, importlib.util, sys, threading
spec = importlib.util.spec_from_file_location("service", sys.argv[1])
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)

class Slow(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args):
        pass
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"a")
        self.wfile.flush()
        sys.stdin.readline()
        self.wfile.write(b"b")

server = service.Server(("127.0.0.1", 0), Slow)
print('{"event": "port", "port": %d}' % server.server_address[1], flush=True)
sys.exit(getattr(service, "gitmirror", service).serve(server, "svc", threading.Event(), poll_interval=0.01))
"""


# The mirror as a service, with one fetch by id under way from the upstream given.
HUNG_FETCH_DRIVER = r"""
import importlib.util, sys, threading
spec = importlib.util.spec_from_file_location("service", sys.argv[1])
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
mirror = service.Mirror(sys.argv[2] + "/mirror", {"owner/repo": sys.argv[3]})
server = service.make_server(("127.0.0.1", 0), mirror)
threading.Thread(target=mirror.ensure_objects, args=("owner/repo", ["a" * 40]), daemon=True).start()
sys.exit(service.serve(server, "svc", threading.Event(), poll_interval=0.01))
"""


class DrainCase(unittest.TestCase):
    def start(self, module, drain_seconds="30"):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOSTCACHE_DRAIN_SECONDS": drain_seconds}
        # its own process group, as under systemd, so serve() ends the group it leads and nothing else
        process = subprocess.Popen([sys.executable, "-I", "-c", DRAIN_DRIVER, str(HERE / module)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True, env=env, start_new_session=True)
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(json.loads(line)) for line in process.stdout], daemon=True).start()
        return process, lines, self.event(lines, "port")["port"]

    def event(self, lines, name):
        while True:
            line = lines.get(timeout=20)  # a generous deadline: the driver logs this event when it gets there
            if line["event"] == name:
                return line

    def slow_request(self, port):
        """A request in flight: its headers and first byte have arrived, its last byte has not."""
        connection = socket.create_connection(("127.0.0.1", port), timeout=20)
        self.addCleanup(connection.close)
        connection.sendall(b"GET /slow HTTP/1.1\r\nHost: x\r\n\r\n")
        reader = connection.makefile("rb")
        self.addCleanup(reader.close)
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            head += reader.read(1)
        self.assertTrue(head.startswith(b"HTTP/1.1 200"), head)
        self.assertEqual(reader.read(1), b"a")
        return reader

    def test_sigterm_finishes_the_request_in_flight_refuses_new_connections_and_exits_zero(self):
        for module in ("gitmirror.py", "actions_cache.py", "cacheproxy.py", "turbo_cache.py"):
            with self.subTest(module=module):
                process, lines, port = self.start(module)
                idle = socket.create_connection(("127.0.0.1", port), timeout=20)  # keep-alive with no request: not waited for
                self.addCleanup(idle.close)
                reader = self.slow_request(port)
                process.send_signal(signal.SIGTERM)
                self.event(lines, "svc_draining")
                with self.assertRaises(ConnectionRefusedError):
                    socket.create_connection(("127.0.0.1", port), timeout=20).close()
                process.stdin.write("go\n")
                process.stdin.flush()
                self.assertEqual(reader.read(1), b"b")
                stopped = self.event(lines, "svc_stopped")
                self.assertEqual((stopped["drained"], stopped["cut"]), (1, 0))
                self.assertEqual(process.wait(timeout=20), 0)

    def test_a_request_accepted_before_the_stop_is_answered_before_the_exit(self):
        """A connection counts from its accept, before any thread has read its request: one accepted by serve_forever just
        before the stop, two still in the listen backlog, on descriptors past select()'s 1024 limit (poll takes them)."""
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < 1200:
            if hard != resource.RLIM_INFINITY and hard < 1200:
                self.skipTest("RLIMIT_NOFILE hard limit is below 1200")
            resource.setrlimit(resource.RLIMIT_NOFILE, (1200, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        filler = []
        while not filler or filler[-1] < 1030:  # every socket below gets a descriptor above 1024
            filler.append(os.open(os.devnull, os.O_RDONLY))
        self.addCleanup(lambda: [os.close(fd) for fd in filler])
        gate = threading.Event()  # holds every handler before it reads its request
        accepted = threading.Event()

        class Held(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def setup(self):
                gate.wait(20)
                super().setup()

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        class Server(gitmirror.Server):
            def process_request(self, request, client_address):
                super().process_request(request, client_address)
                accepted.set()

        server = Server(("127.0.0.1", 0), Held)
        self.addCleanup(gate.set)
        port = server.server_address[1]

        def client():
            sock = socket.create_connection(("127.0.0.1", port), timeout=20)
            self.addCleanup(sock.close)
            self.assertGreater(sock.fileno(), 1024)
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            return sock

        serving = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        serving.start()
        clients = [client()]
        self.assertTrue(accepted.wait(20))
        server.shutdown()  # what SIGTERM does; the accepted request's thread has not read it
        serving.join(20)
        clients += [client(), client()]  # in the backlog
        idle = socket.create_connection(("127.0.0.1", port), timeout=20)  # sends nothing: not waited for once its thread runs
        self.addCleanup(idle.close)
        server.stop_accepting()
        self.assertEqual(server.drain(0), (0, 4))  # every accepted connection counts until its thread looks
        gate.set()
        self.assertEqual(server.drain(20), (3, 0))
        for sock in clients:
            reader = sock.makefile("rb")
            self.addCleanup(reader.close)
            self.assertTrue(reader.readline().startswith(b"HTTP/1.1 200"))
            response = reader.read()  # to EOF: a request answered while draining closes its connection
            self.assertTrue(response.endswith(b"\r\n\r\nok"), response)
        # While draining, a connection whose next request has reached the kernel stays in flight when its thread looks.
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        self.addCleanup(far.close)
        with server._drain:
            server._busy += 1  # counted, as an accept counts it; no thread serves it here
        far.sendall(b"G")
        server._connection_idle(near)
        self.assertNotIn(near, server._idle)
        near.recv(1)
        server._connection_idle(near)
        self.assertIn(near, server._idle)

    def test_a_request_read_but_not_yet_parsed_at_the_stop_is_answered(self):
        """The handler claims its connection before it reads, so a request it has read is in flight however far it got."""
        read, gate = threading.Event(), threading.Event()

        class Parsing(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                rfile = self.rfile

                class Held:  # holds the handler right after it reads the request line, before anything counts it
                    def __getattr__(self, name):
                        return getattr(rfile, name)

                    def readline(self, *args):
                        line = rfile.readline(*args)
                        if not read.is_set():
                            read.set()
                            gate.wait(20)
                        return line

                self.rfile = Held()

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        server = gitmirror.Server(("127.0.0.1", 0), Parsing)
        self.addCleanup(gate.set)
        serving = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        serving.start()
        client = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=20)
        self.addCleanup(client.close)
        with server._drain:  # the handler has found nothing sent and waits, idle: the request arrives after that
            self.assertTrue(server._drain.wait_for(lambda: server._idle, timeout=20))
        client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(read.wait(20))
        server.shutdown()
        serving.join(20)
        server.stop_accepting()
        self.assertEqual(server.drain(0), (0, 1))  # nothing left in the kernel, and still in flight
        gate.set()
        self.assertEqual(server.drain(20), (1, 0))
        reader = client.makefile("rb")
        self.addCleanup(reader.close)
        self.assertTrue(reader.read().endswith(b"\r\n\r\nok"))

    def test_a_stop_ends_a_hung_fetch_by_id_with_the_service(self):
        """The fetch has a process group of its own, which the signal to the service's group does not reach."""
        with tempfile.TemporaryDirectory() as folder:
            upstream = FlakyUpstream(Path(folder) / "upstream.git", ["hang"])
            self.addCleanup(upstream.close)
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOSTCACHE_DRAIN_SECONDS": "0.2"}
            process = subprocess.Popen([sys.executable, "-I", "-c", HUNG_FETCH_DRIVER, str(HERE / "gitmirror.py"), folder, upstream.url],
                                       stdout=subprocess.PIPE, text=True, env=env, start_new_session=True)
            self.addCleanup(process.stdout.close)
            self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
            self.assertTrue(upstream.silent.wait(20))
            self.assertTrue(processes(upstream.address))
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=5), 0)  # the drain and a little more, not the fetch's 30 s
            self.assertTrue(until(lambda: not any("git" in line for line in processes(upstream.address).values()), 5))

    def test_no_fetch_by_id_starts_once_the_service_is_stopping(self):
        trees = gitmirror.ProcessTrees()
        trees.stop()
        # It raises rather than return a mock process: run() would go on to signal the group of that mock's pid.
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("started a command")), \
                self.assertRaisesRegex(gitmirror.MirrorError, "stopping"):
            trees.run(["git", "fetch"])

    def test_an_unsafe_process_id_is_never_signalled(self):
        """killpg(1), which a mock's pid converts to, is kill(-1): it ends every process of this user."""
        with tempfile.TemporaryDirectory() as folder:
            pack = Path(folder, "objects", "tmp_pack_of_this_process")  # what its own group would find, and remove
            pack.parent.mkdir()
            with pack.open("w"), mock.patch.object(gitmirror, "STOP_SECONDS", 0), mock.patch.object(gitmirror, "KILL_WAIT_SECONDS", 0):
                for pid in (mock.MagicMock(), None, True, "77", 77.0, 0, 1, -1, -77, os.getpid(), os.getpgrp()):
                    trees, process = gitmirror.ProcessTrees(), mock.Mock(pid=pid, returncode=None)
                    trees.running.add(process)
                    for path in (lambda: trees._signal(process, signal.SIGTERM, 0), lambda: trees._end(process, []), trees.stop,
                                 lambda: gitmirror.temporary_packs(pid)):
                        with self.subTest(pid=repr(pid)), mock.patch.object(os, "killpg") as killpg, \
                                mock.patch.object(gitmirror, "log") as logged:
                            path()
                            killpg.assert_not_called()
                            logged.assert_called_with("mirror_signal_refused", pid=repr(pid))
                            self.assertTrue(pack.exists())

    def test_a_request_still_running_at_the_deadline_is_cut_and_counted(self):
        process, lines, port = self.start("gitmirror.py", drain_seconds="0.2")
        reader = self.slow_request(port)
        process.send_signal(signal.SIGTERM)
        stopped = self.event(lines, "svc_stopped")
        self.assertEqual((stopped["drained"], stopped["cut"]), (0, 1))
        self.assertEqual(process.wait(timeout=5), 0)  # the deadline plus a few seconds
        self.assertEqual(reader.read(1), b"")  # cut: the client sees a short response, not a whole one


if __name__ == "__main__":
    unittest.main()
