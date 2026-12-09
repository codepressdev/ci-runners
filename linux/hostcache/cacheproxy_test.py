#!/usr/bin/env python3
"""Caching proxy tests against a fake registry on loopback. No network, no waits."""

import http.client
import http.server
import gc
import importlib.util
import io
import json
import os
import re
import socket
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("cacheproxy", HERE / "cacheproxy.py")
cacheproxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cacheproxy)
cacheproxy.log = lambda *args, **fields: None


class Registry:
    """A registry that counts what it is asked and can be taken down."""

    def __init__(self):
        self.requests, self.down, self.etag, self.gate = [], False, '"v1"', None
        self.if_none_match = []
        self.hold, self.arrived = None, threading.Event()  # a packument request waits for `hold`; `arrived` is set when one reaches the registry
        self.objects = {}  # path -> (body, content type), served as they are
        self.posted = 0  # bytes of request bodies taken
        registry = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_GET(self):
                registry.requests.append((self.command, self.path, self.headers.get("Authorization"), self.headers.get("Accept")))
                if registry.down:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path in registry.objects:
                    body, kind = registry.objects[self.path]
                elif self.path.endswith(".tgz"):
                    if registry.gate is not None:
                        registry.gate.wait(30)
                    body, kind = b"TARBALL" * 20000, "application/octet-stream"
                else:
                    registry.if_none_match.append(self.headers.get("If-None-Match"))
                    registry.arrived.set()
                    if registry.hold is not None:
                        registry.hold.wait(30)
                    if self.headers.get("If-None-Match") == registry.etag:
                        self.send_response(304)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    base = "http://127.0.0.1:%d" % registry.port
                    body = json.dumps({"name": "left-pad", "dist": {"tarball": base + "/left-pad/-/left-pad-1.0.0.tgz"}, "accept": self.headers.get("Accept")}).encode()
                    kind = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                if kind == "application/json":
                    self.send_header("ETag", registry.etag)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                registry.requests.append((self.command, self.path, self.headers.get("Authorization"), None))
                body = b'{"audited":true}'
                registry.posted += len(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class RegistryCase(unittest.TestCase):
    max_stale = 0  # seconds past the ttl that a packument is served before it is refreshed

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = Registry()
        self.addCleanup(self.registry.server.shutdown)
        self.addCleanup(self.registry.server.server_close)
        self.clock = [1_800_000_000.0]
        self.cache = cacheproxy.Cache(self.tmp.name, clock=lambda: self.clock[0])
        rules = {"npm": cacheproxy.Rule("http://127.0.0.1:%d" % self.registry.port, immutable=r"\.tgz$", ttl=300, rewrite=True, max_stale=self.max_stale)}
        self.server = cacheproxy.make_server(("127.0.0.1", 0), self.cache, rules)
        self.server.RequestHandlerClass.retry_pause = 0
        self.server.RequestHandlerClass.refresher.pause = 0
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.now = lambda: self.clock[0]

    def get(self, path, headers=None, method="GET", body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def upstream_gets(self, suffix):
        return [r for r in self.registry.requests if r[1].endswith(suffix)]

    def store_as_the_registry_sent_it(self, kind="full"):
        """What the cache held before packuments were stored rewritten: the registry's bytes and a meta without `rewritten`."""
        self.get("/npm/left-pad", {} if kind == "full" else {"Accept": "application/vnd.npm.install-v1+json"})
        path = self.cache.path("npm", "npm|%s|left-pad" % kind)
        with open(path, "wb") as handle:
            handle.write(json.dumps({"name": "left-pad", "dist": {"tarball": "http://127.0.0.1:%d/left-pad/-/left-pad-1.0.0.tgz" % self.registry.port}}).encode())
        meta = self.cache.read_meta(path)
        del meta["rewritten"], meta["ino"]
        self.cache.write_meta(path, meta)
        return path


class ProxyCase(RegistryCase):
    def test_a_tarball_is_downloaded_once_and_served_from_disk_after(self):
        for _ in range(3):
            response, data = self.get("/npm/left-pad/-/left-pad-1.0.0.tgz")
            self.assertEqual((response.status, len(data)), (200, 7 * 20000))
        self.assertEqual(len(self.upstream_gets(".tgz")), 1)
        self.assertEqual(self.get("/npm/left-pad/-/left-pad-1.0.0.tgz", method="HEAD")[0].getheader("Content-Length"), str(7 * 20000))

    def test_serving_an_object_marks_it_recently_used_for_eviction_at_most_once_a_minute(self):
        path = self.cache.path("npm", "npm|full|left-pad/-/left-pad-1.0.0.tgz")
        self.get("/npm/left-pad/-/left-pad-1.0.0.tgz")
        with mock.patch.object(cacheproxy.os, "utime", wraps=os.utime) as touch:
            for accessed, touches in ((time.time() - 3600, 1), (time.time() - 10, 0)):  # the kernel's own atime update on a read is not the proxy's touch
                os.utime(path, (accessed, accessed))
                touch.reset_mock()
                self.get("/npm/left-pad/-/left-pad-1.0.0.tgz")
                self.assertEqual(touch.call_count, touches, accessed)

    def test_packuments_point_their_tarballs_back_at_the_proxy(self):
        response, data = self.get("/npm/left-pad")
        document = json.loads(data)
        self.assertEqual(document["dist"]["tarball"], "http://127.0.0.1:%d/npm/left-pad/-/left-pad-1.0.0.tgz" % self.port)
        self.assertEqual(response.getheader("Content-Type"), "application/json")

    def test_a_packument_is_stored_with_this_hosts_urls_and_rewritten_only_for_another_host(self):
        host = "127.0.0.1:%d" % self.port
        stored = "http://%s/npm/left-pad/-/left-pad-1.0.0.tgz" % host
        path = self.cache.path("npm", "npm|full|left-pad")
        self.get("/npm/left-pad")
        with open(path) as handle:
            self.assertEqual(json.load(handle)["dist"]["tarball"], stored)  # the file is the response: served as it is
        self.assertEqual(self.cache.read_meta(path)["rewritten"], "http://%s/npm/" % host)
        elsewhere = json.loads(self.get("/npm/left-pad", {"Host": "172.31.250.1:8803"})[1])
        self.assertEqual(elsewhere["dist"]["tarball"], "http://172.31.250.1:8803/npm/left-pad/-/left-pad-1.0.0.tgz")
        self.assertEqual(json.loads(self.get("/npm/left-pad")[1])["dist"]["tarball"], stored)
        with open(path) as handle:
            self.assertEqual(json.load(handle)["dist"]["tarball"], stored)  # and serving another host did not change it

    def test_a_packument_stored_before_rewriting_is_converted_by_the_request_that_finds_it(self):
        path = self.store_as_the_registry_sent_it()
        tarball = "http://127.0.0.1:%d/npm/left-pad/-/left-pad-1.0.0.tgz" % self.port
        self.assertEqual(json.loads(self.get("/npm/left-pad")[1])["dist"]["tarball"], tarball)
        with open(path) as handle:
            self.assertEqual(json.load(handle)["dist"]["tarball"], tarball)  # now the file is the response
        self.assertEqual(self.cache.read_meta(path)["rewritten"], "http://127.0.0.1:%d/npm/" % self.port)
        self.assertEqual(len(self.upstream_gets("/left-pad")), 1)  # converting asked the registry for nothing

    def test_a_packument_is_served_for_its_ttl_then_revalidated_with_the_etag(self):
        self.get("/npm/left-pad")
        self.get("/npm/left-pad")
        self.assertEqual(len(self.upstream_gets("/left-pad")), 1)
        orig = cacheproxy.time.time
        cacheproxy.time.time = lambda: self.clock[0] + 301
        self.addCleanup(setattr, cacheproxy.time, "time", orig)
        response, _ = self.get("/npm/left-pad")
        self.assertEqual(response.status, 200)
        fetches = self.upstream_gets("/left-pad")
        self.assertEqual(len(fetches), 2)  # the second was a conditional request answered 304
        self.assertTrue(self.cache.read_meta(self.cache.path("npm", "npm|full|left-pad"))["fetched"] > self.clock[0] + 300)

    def test_the_abbreviated_and_full_packument_are_cached_apart(self):
        abbreviated = json.loads(self.get("/npm/left-pad", {"Accept": "application/vnd.npm.install-v1+json"})[1])
        full = json.loads(self.get("/npm/left-pad", {"Accept": "application/json"})[1])
        self.assertIn("install-v1", abbreviated["accept"])
        self.assertEqual(full["accept"], "application/json")

    def test_stale_metadata_is_served_when_the_registry_is_down_but_a_cold_miss_fails(self):
        self.get("/npm/left-pad")
        orig = cacheproxy.time.time
        cacheproxy.time.time = lambda: self.clock[0] + 10_000
        self.addCleanup(setattr, cacheproxy.time, "time", orig)
        self.registry.down = True
        self.assertEqual(self.get("/npm/left-pad")[0].status, 200)
        self.assertEqual(self.get("/npm/never-seen")[0].status, 503)

    def test_a_flaky_upstream_is_retried_before_giving_up(self):
        failures = [2]
        real = self.server.RequestHandlerClass.upstream_open

        def flaky(request, timeout=None):
            if failures[0]:
                failures[0] -= 1
                raise OSError("connection reset by peer")
            return real(request, timeout=timeout)

        self.server.RequestHandlerClass.upstream_open = staticmethod(flaky)
        self.assertEqual(self.get("/npm/left-pad/-/left-pad-3.0.0.tgz")[0].status, 200)
        failures[0] = 3
        self.assertEqual(self.get("/npm/left-pad/-/left-pad-4.0.0.tgz")[0].status, 502)

    def test_requests_with_credentials_and_non_get_calls_are_passed_through_uncached(self):
        for _ in range(2):
            self.get("/npm/@scope%2fprivate", {"Authorization": "Bearer secret"})
        self.assertEqual(len(self.upstream_gets("private")), 2)
        self.assertEqual([r[2] for r in self.upstream_gets("private")], ["Bearer secret"] * 2)
        response, data = self.get("/npm/-/npm/v1/security/advisories/bulk", {"Content-Type": "application/json"}, method="POST", body=b"{}")
        self.assertEqual((response.status, json.loads(data)), (200, {"audited": True}))
        before = self.registry.posted  # a body of many blocks reaches a real upstream whole, with the length the client gave
        self.get("/npm/-/npm/v1/security/advisories/bulk", {"Content-Type": "application/json"}, method="POST", body=b"b" * 300_000)
        self.assertEqual(self.registry.posted - before, 300_000)

    def test_concurrent_misses_share_one_upstream_download(self):
        self.registry.gate = threading.Event()
        results = []

        def fetch():
            results.append(len(self.get("/npm/left-pad/-/left-pad-2.0.0.tgz")[1]))

        threads = [threading.Thread(target=fetch) for _ in range(5)]
        for thread in threads:
            thread.start()
        self.registry.gate.set()
        for thread in threads:
            thread.join(30)
        self.assertEqual(results, [7 * 20000] * 5)
        self.assertEqual(len(self.upstream_gets("left-pad-2.0.0.tgz")), 1)

    def test_unknown_routes_are_refused_and_old_objects_are_swept(self):
        self.assertEqual(self.get("/other/x")[0].status, 404)
        self.get("/npm/left-pad/-/left-pad-1.0.0.tgz")
        self.cache.ttl = 10
        self.clock[0] += 3600
        old = self.cache.path("npm", "npm|full|left-pad/-/left-pad-1.0.0.tgz")
        os.utime(old, (self.clock[0] - 3000, self.clock[0] - 3000))
        self.assertEqual(self.cache.sweep(), 1)
        self.assertFalse(os.path.exists(old))

    def test_a_silent_connection_releases_its_thread_after_the_idle_timeout(self):
        rules = {"npm": cacheproxy.Rule("http://127.0.0.1:%d" % self.registry.port)}
        server = cacheproxy.make_server(("127.0.0.1", 0), self.cache, rules, idle_seconds=0.05)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        silent = socket.create_connection(server.server_address, timeout=30)
        self.addCleanup(silent.close)
        self.assertEqual(silent.recv(1), b"")  # the proxy hung up on it: nothing was ever sent


class ConditionalRequestCase(RegistryCase):
    """A client that already holds the copy the cache would send is told so (304) instead of being sent it again: pnpm verifying a
    lockfile asks for every packument with the ETag of the one baked in its image, and the registry answers those 304."""

    LAST_MODIFIED = "Wed, 21 Oct 2015 07:28:00 GMT"

    def setUp(self):
        super().setUp()
        self.filled = self.get("/npm/left-pad")  # the registry's ETag is "v1"

    def keep(self, **changes):
        """The cached copy's meta with `changes` applied; None removes a field."""
        path = self.cache.path("npm", "npm|full|left-pad")
        meta = {**self.cache.read_meta(path), **changes}
        self.cache.write_meta(path, {name: value for name, value in meta.items() if value is not None})

    def statuses(self, header, values, **others):
        return {value: self.get("/npm/left-pad", {header: value, **others})[0].status for value in values}

    def test_a_matching_if_none_match_gets_304_with_the_validators_and_no_body(self):
        self.keep(**{"last-modified": self.LAST_MODIFIED, "cache-control": "public, max-age=300"})
        response, data = self.get("/npm/left-pad", {"If-None-Match": '"v1"'})
        self.assertEqual((response.status, data), (304, b""))
        self.assertEqual([response.getheader(name) for name in ("ETag", "Last-Modified", "Cache-Control")], ['"v1"', self.LAST_MODIFIED, "public, max-age=300"])
        self.assertIsNone(response.getheader("Content-Length"))
        self.assertEqual(len(self.upstream_gets("/left-pad")), 1)  # answered from the copy, the registry was not asked

    def test_the_connection_serves_the_next_request_after_a_304(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(connection.close)
        connection.request("GET", "/npm/left-pad", headers={"If-None-Match": '"v1"'})
        first = connection.getresponse()
        first.read()
        sock = connection.sock
        connection.request("GET", "/npm/left-pad")
        second = connection.getresponse()
        self.assertEqual((first.status, first.will_close, second.status, second.read()), (304, False, 200, self.filled[1]))
        self.assertIs(connection.sock, sock)  # the same connection, so nothing of the 304 was left unread on it

    def test_a_head_request_is_answered_the_same_way(self):
        response, data = self.get("/npm/left-pad", {"If-None-Match": '"v1"'}, method="HEAD")
        self.assertEqual((response.status, data, response.getheader("ETag")), (304, b"", '"v1"'))
        response, data = self.get("/npm/left-pad", {"If-None-Match": '"v0"'}, method="HEAD")
        self.assertEqual((response.status, data, response.getheader("Content-Length")), (200, b"", str(len(self.filled[1]))))

    def test_a_different_if_none_match_gets_the_whole_document(self):
        response, data = self.get("/npm/left-pad", {"If-None-Match": '"v0"'})
        self.assertEqual((response.status, data, response.getheader("ETag")), (200, self.filled[1], '"v1"'))

    def test_a_request_with_no_validators_gets_the_whole_document(self):
        for headers in ({}, {"If-None-Match": ""}, {"If-Modified-Since": self.LAST_MODIFIED}):  # the registry sent no Last-Modified to compare it with
            response, data = self.get("/npm/left-pad", headers)
            self.assertEqual((response.status, data, response.getheader("Content-Length")), (200, self.filled[1], str(len(data))), headers)

    def test_the_registrys_validators_and_cache_control_reach_the_client_on_a_fill_and_on_a_hit(self):
        names = ("ETag", "Last-Modified", "Cache-Control")
        self.assertEqual(self.filled[0].getheader("ETag"), '"v1"')
        self.keep(**{"last-modified": self.LAST_MODIFIED, "cache-control": "public, max-age=300"})
        for headers in ({}, {"Host": "172.31.250.1:8803"}):  # a copy stored for this host, and one rewritten on the way out for another
            response, data = self.get("/npm/left-pad", headers)
            self.assertEqual(([response.getheader(name) for name in names], data == self.filled[1]), (['"v1"', self.LAST_MODIFIED, "public, max-age=300"], not headers), headers)

    def test_weak_and_list_forms_match_by_weak_comparison(self):
        matching = ('"v1"', 'W/"v1"', '"a", "v1"', '"a","v1"', 'W/"a", W/"v1", "b"', '"v0",\t W/"v1"')
        self.assertEqual(self.statuses("If-None-Match", matching), dict.fromkeys(matching, 304))
        other = ('"v2"', 'W/"v2"', '"a", "b"', 'v1', '"v1', 'W/', '"V1"')
        self.assertEqual(self.statuses("If-None-Match", other), dict.fromkeys(other, 200))
        self.keep(etag='W/"v1"')  # the copy's own tag may be the weak one
        self.assertEqual(self.statuses("If-None-Match", ('"v1"', 'W/"v1"', '"x", "v1"')), dict.fromkeys(('"v1"', 'W/"v1"', '"x", "v1"'), 304))
        self.assertEqual(self.statuses("If-None-Match", ('"v2"', 'W/"v2"')), {'"v2"': 200, 'W/"v2"': 200})

    def test_a_comma_inside_a_tag_does_not_split_it(self):
        self.keep(etag='"a,b"')
        self.assertEqual(self.statuses("If-None-Match", ('"a,b"', '"x", W/"a,b"', '"a", "b"')), {'"a,b"': 304, '"x", W/"a,b"': 304, '"a", "b"': 200})

    def test_if_modified_since_is_compared_with_last_modified_when_there_is_no_if_none_match(self):
        self.keep(**{"last-modified": self.LAST_MODIFIED})
        since = (self.LAST_MODIFIED, "Thu, 22 Oct 2015 07:28:00 GMT", "Wednesday, 21-Oct-15 07:28:00 GMT", "Wed Oct 21 07:28:00 2015")
        before = ("Wed, 21 Oct 2015 07:27:59 GMT", "Tue, 20 Oct 2015 07:28:00 GMT", "yesterday", "Wed, 21 Foo 2015 07:28:00 GMT", "Wed, 21 Oct 99999999999 07:28:00 GMT", "")
        self.assertEqual(self.statuses("If-Modified-Since", since), dict.fromkeys(since, 304))
        self.assertEqual(self.statuses("If-Modified-Since", before), dict.fromkeys(before, 200))
        response, data = self.get("/npm/left-pad", {"If-Modified-Since": self.LAST_MODIFIED})
        self.assertEqual((response.status, data), (304, b""))  # the copy has an ETag as well: the request did not name it

    def test_if_modified_since_is_enough_for_a_copy_that_has_no_etag(self):
        self.keep(etag=None, **{"last-modified": self.LAST_MODIFIED})
        response, data = self.get("/npm/left-pad", {"If-Modified-Since": self.LAST_MODIFIED})
        self.assertEqual((response.status, data, response.getheader("ETag"), response.getheader("Last-Modified")), (304, b"", None, self.LAST_MODIFIED))

    def test_if_modified_since_is_ignored_when_the_request_carries_if_none_match(self):
        later = "Thu, 22 Oct 2015 07:28:00 GMT"
        self.keep(**{"last-modified": self.LAST_MODIFIED})
        self.assertEqual(self.statuses("If-None-Match", ('"v0"',), **{"If-Modified-Since": later}), {'"v0"': 200})
        self.keep(etag=None)  # nothing for a tag to match, so nothing to say the client holds it
        self.assertEqual(self.statuses("If-None-Match", ('"v1"',), **{"If-Modified-Since": later}), {'"v1"': 200})

    def test_a_request_that_goes_upstream_carries_the_clients_validators_there(self):
        response, data = self.get("/npm/right-pad", {"If-None-Match": '"v1"'})  # not cached: the registry decides, and says 304
        self.assertEqual((response.status, data, self.registry.if_none_match[-1]), (304, b"", '"v1"'))
        self.assertIsNone(self.cache.read_meta(self.cache.path("npm", "npm|full|right-pad")))
        response, data = self.get("/npm/right-pad", {"If-None-Match": '"v0"'})  # the registry's copy is another: sent, and cached
        self.assertEqual((response.status, json.loads(data)["name"], self.registry.if_none_match[-1]), (200, "left-pad", '"v0"'))
        self.assertEqual(self.get("/npm/right-pad", {"If-None-Match": '"v1"'})[0].status, 304)
        response, _ = self.get("/npm/@scope%2fprivate", {"Authorization": "Bearer secret", "If-None-Match": '"v1"'})
        self.assertEqual((response.status, self.registry.if_none_match[-1]), (304, '"v1"'))


class StaleWhileRevalidateCase(RegistryCase):
    """A burst of installs must not wait on the registry for every packument that went stale at once. The registry here
    can be held shut, so "the response did not wait for it" is the fact that the response arrived while it was shut."""

    max_stale = 3600
    ABBREVIATED = {"Accept": "application/vnd.npm.install-v1+json"}

    def setUp(self):
        super().setUp()
        self.now = [time.time()]
        patcher = mock.patch.object(cacheproxy.time, "time", lambda: self.now[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.refresher = self.server.RequestHandlerClass.refresher

    def fetched(self, kind="full"):
        return self.cache.read_meta(self.cache.path("npm", "npm|%s|left-pad" % kind))["fetched"]

    def hold_registry(self):
        self.registry.hold = threading.Event()
        self.registry.arrived.clear()
        self.addCleanup(self.registry.hold.set)  # a failed test must not leave the registry's threads waiting

    def test_a_packument_past_its_ttl_is_served_at_once_and_refreshed_behind_the_response(self):
        first = self.get("/npm/left-pad", self.ABBREVIATED)[1]
        filled = self.fetched("abbreviated")
        self.now[0] += 600  # past the ttl (300), well inside max_stale
        self.hold_registry()
        response, data = self.get("/npm/left-pad", self.ABBREVIATED)  # the registry is shut: this returns only if it did not wait for it
        self.assertEqual((response.status, data), (200, first))
        self.assertTrue(self.registry.arrived.wait(30), "the refresh never reached the registry")
        self.assertEqual(self.fetched("abbreviated"), filled)  # still the old copy: the refresh has not finished
        self.registry.hold.set()
        self.assertTrue(self.refresher.wait_idle(30))
        gets = self.upstream_gets("/left-pad")
        self.assertEqual(len(gets), 2)
        self.assertEqual(gets[1][3], self.ABBREVIATED["Accept"])  # refreshed in the representation that was asked for
        self.assertEqual(self.fetched("abbreviated"), filled + 600)  # the 304 made the copy current
        self.get("/npm/left-pad", self.ABBREVIATED)
        self.assertEqual(len(self.upstream_gets("/left-pad")), 2)  # and the next request is served from it as fresh

    def test_requests_for_a_stale_key_trigger_one_refresh(self):
        self.get("/npm/left-pad")
        self.now[0] += 600
        self.hold_registry()
        statuses = []
        threads = [threading.Thread(target=lambda: statuses.append(self.get("/npm/left-pad")[0].status)) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(statuses, [200] * 12)  # every one was answered while the single refresh was still held
        self.assertTrue(self.registry.arrived.wait(30))
        self.assertEqual((len(self.refresher.pending), len(self.refresher.queue)), (1, 0))  # one task, already taken by a worker: the others were not queued
        self.registry.hold.set()
        self.assertTrue(self.refresher.wait_idle(30))
        self.assertEqual(len(self.upstream_gets("/left-pad")), 2)  # the fill, and one refresh

    def test_a_stale_packument_stored_before_rewriting_is_converted_and_then_revalidated_by_etag(self):
        path = self.store_as_the_registry_sent_it()
        filled = self.fetched()
        self.now[0] += 600
        tarball = "http://127.0.0.1:%d/npm/left-pad/-/left-pad-1.0.0.tgz" % self.port
        self.assertEqual(json.loads(self.get("/npm/left-pad")[1])["dist"]["tarball"], tarball)
        self.assertTrue(self.refresher.wait_idle(30))
        self.assertEqual(self.registry.if_none_match[-1], self.registry.etag)  # a 304, not the document again
        self.assertEqual(self.fetched(), filled + 600)
        with open(path) as handle:
            self.assertEqual(json.load(handle)["dist"]["tarball"], tarball)

    def test_a_request_that_finds_the_file_replaced_before_its_meta_waits_for_the_pair(self):
        """A file is replaced, then its meta is written. A request for one host that lands between the two, while a refresh for another
        host is writing, must not send the other host's URLs because the meta it read still names its own."""
        self.get("/npm/left-pad")  # stored for this host
        path = self.cache.path("npm", "npm|full|left-pad")
        mine, other = "127.0.0.1:%d" % self.port, "other.example:8803"
        self.now[0] += 600
        self.registry.etag = '"v2"'  # the refresh gets a new document, not a 304
        in_the_gap, release, waiting = threading.Event(), threading.Event(), threading.Event()
        write_meta, locked = self.cache.write_meta, self.cache.locked

        def held_between_the_file_and_its_meta(target, meta):
            if meta.get("rewritten") == "http://%s/npm/" % other:
                in_the_gap.set()
                release.wait(30)
            return write_meta(target, meta)

        def noticing_who_waits(key):
            if in_the_gap.is_set():  # the refresh took its lock before the gap: whoever asks now found a file and a meta that do not belong together
                waiting.set()
            return locked(key)

        self.addCleanup(release.set)
        responses = []
        reader = threading.Thread(target=lambda: responses.append(self.get("/npm/left-pad")))
        with mock.patch.object(self.cache, "write_meta", held_between_the_file_and_its_meta), mock.patch.object(self.cache, "locked", noticing_who_waits):
            self.get("/npm/left-pad", {"Host": other})  # served from the stale copy; the refresh it queues rewrites for `other`
            self.assertTrue(in_the_gap.wait(30), "the refresh never reached the gap between the file and its meta")
            self.assertEqual(self.cache.read_meta(path)["rewritten"], "http://%s/npm/" % mine)  # the meta is still the old one
            reader.start()
            self.assertTrue(waiting.wait(30), "the reader trusted a meta that does not describe the file it opened")
            release.set()
            reader.join(30)
            self.assertTrue(self.refresher.wait_idle(30))
        response, data = responses[0]
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["dist"]["tarball"], "http://%s/npm/left-pad/-/left-pad-1.0.0.tgz" % mine)

    def test_a_copy_stored_before_rewriting_is_converted_before_its_revalidation_so_no_request_waits_for_the_registry(self):
        """The revalidation of a stale copy holds the key's lock across the registry fetch. A request that found the copy as the
        registry sent it would need that lock to pair its meta with its file, so the first request converts it, before the
        revalidation is queued; every request after that is answered while the registry is still held."""
        path = self.store_as_the_registry_sent_it()
        self.now[0] += 600
        self.hold_registry()
        self.get("/npm/left-pad")  # converts the copy, serves it, queues the revalidation
        self.assertTrue(self.registry.arrived.wait(30), "the revalidation never reached the registry")
        self.assertIn("ino", self.cache.read_meta(path))
        for _ in range(3):  # the registry is held and so is the key's lock: these return only if they need neither
            response, data = self.get("/npm/left-pad")
            self.assertEqual((response.status, json.loads(data)["dist"]["tarball"]), (200, "http://127.0.0.1:%d/npm/left-pad/-/left-pad-1.0.0.tgz" % self.port))

    def test_a_packument_older_than_max_stale_is_revalidated_before_the_response(self):
        self.get("/npm/left-pad")
        self.now[0] += self.max_stale + 1
        response, _ = self.get("/npm/left-pad")
        self.assertEqual(response.status, 200)
        self.assertEqual(len(self.upstream_gets("/left-pad")), 2)  # asked before the response came back, nothing left to do behind it
        self.assertTrue(self.refresher.wait_idle(30))
        self.assertEqual(len(self.upstream_gets("/left-pad")), 2)
        self.assertEqual(self.fetched(), self.now[0])

    def test_a_client_holding_the_stale_copy_is_told_so_at_once_and_the_refresh_still_runs(self):
        self.get("/npm/left-pad")
        filled = self.fetched()
        self.now[0] += 600
        self.hold_registry()
        response, data = self.get("/npm/left-pad", {"If-None-Match": '"v1"'})  # the registry is shut: this returns only if it did not wait for it
        self.assertEqual((response.status, data), (304, b""))
        self.assertTrue(self.registry.arrived.wait(30), "the refresh never reached the registry")
        self.registry.hold.set()
        self.assertTrue(self.refresher.wait_idle(30))
        self.assertEqual((self.fetched(), len(self.upstream_gets("/left-pad"))), (filled + 600, 2))

    def test_a_copy_past_max_stale_is_revalidated_with_the_caches_own_etag_before_a_client_that_holds_it_is_answered(self):
        self.get("/npm/left-pad")
        self.now[0] += self.max_stale + 1
        response, data = self.get("/npm/left-pad", {"If-None-Match": '"v1"'})
        self.assertEqual((response.status, data, self.registry.if_none_match[-1]), (304, b"", '"v1"'))  # the registry said 304 to the cache, which says it to the client
        self.assertEqual(self.fetched(), self.now[0])
        self.now[0] += self.max_stale + 1
        self.registry.etag = '"v2"'  # now the registry's copy is another, and the client's "v0" is neither
        response, data = self.get("/npm/left-pad", {"If-None-Match": '"v0"'})
        self.assertEqual((response.status, response.getheader("ETag"), self.registry.if_none_match[-1]), (200, '"v2"', '"v1"'))  # revalidated with the cache's tag, not the client's
        self.assertEqual(json.loads(data)["name"], "left-pad")
        self.assertEqual(self.get("/npm/left-pad", {"If-None-Match": '"v2"'})[0].status, 304)

    def test_a_copy_is_served_and_the_failure_logged_when_the_registry_is_down(self):
        first = self.get("/npm/left-pad")[1]
        filled = self.fetched()
        self.registry.down = True
        with mock.patch.object(cacheproxy, "log") as log:
            self.now[0] += self.max_stale + 1  # asked first, and served from the copy when that fails
            self.assertEqual(self.get("/npm/left-pad"), (mock.ANY, first))
            self.assertEqual([call.args[0] for call in log.call_args_list], ["proxy_upstream_failed"])
            self.assertTrue(log.call_args.kwargs["stale"])
            log.reset_mock()
            self.now[0] = filled + 600  # within max_stale: served at once, the refresh fails behind it and says so
            self.assertEqual(self.get("/npm/left-pad"), (mock.ANY, first))
            self.assertTrue(self.refresher.wait_idle(30))
            self.assertEqual([call.args[0] for call in log.call_args_list], ["proxy_refresh_failed"])
        self.assertEqual(self.fetched(), filled)  # not made current by a failure
        self.registry.down = False
        self.get("/npm/left-pad")  # and the next request tries again
        self.assertTrue(self.refresher.wait_idle(30))
        self.assertEqual(self.fetched(), self.now[0])

    def test_max_stale_stays_under_the_minimum_release_age_of_the_repository(self):
        """A lockfile install checks each locked version against its packument's publish times. A version that passes the age
        policy is older than that, so any copy younger than it lists the version (a package the policy excludes is not fetched)."""
        # test-cost-ok: a drift check on one number, so the stale bound cannot outgrow the repository's minimumReleaseAge unnoticed
        path = HERE / ".." / ".." / ".." / ".." / "pnpm-workspace.yaml"  # the repository root, from packages/ci-runners/linux/hostcache
        if not path.exists():
            self.skipTest("not inside the monorepo, whose pnpm-workspace.yaml sets the release age")
        workspace = path.read_text()
        minutes = int(re.search(r"^minimumReleaseAge:\s*(\d+)", workspace, re.M).group(1))
        self.assertLess(cacheproxy.RULES["npm"].max_stale, minutes * 60)


class Wire:
    """The proxy's end of a connection, with nothing on the other end: the request is bytes, the reply is counted (and kept, when asked)."""

    def __init__(self, request, keep=False):
        self.request, self.keep, self.head, self.sent, self.responses = request, keep, None, 0, 0
        self.body, self.after_head = bytearray(), None  # the reply's body when kept; what to do once the head has been sent

    def makefile(self, mode, buffering=-1):
        return io.BufferedReader(io.BytesIO(self.request))

    def settimeout(self, seconds):
        pass

    def gettimeout(self):
        return None

    def sendall(self, data):
        first = self.head is None
        self.head = self.head or bytes(data)
        self.sent += len(data)
        self.responses += data.startswith(b"HTTP/1.1 ")
        if self.keep and not first:
            self.body += data
        if first and self.after_head:
            self.after_head()

    def sendfile(self, handle, offset=0, count=None):
        handle.seek(offset)
        while count:
            block = handle.read(min(count, 1 << 16))
            if not block:  # what socket.sendfile does at the end of the file: it stops, and the client waits for the rest
                raise EOFError("the file ended before the length that was sent")
            self.sent += len(block)
            if self.keep:
                self.body += block
            count -= len(block)

    def close(self):
        pass

    def shutdown(self, how):
        pass


class Upstream:
    """urlopen's stand-in: serves its objects (path -> (body, content type)), and a small document for any other path."""

    def __init__(self):
        self.objects, self.asked, self.received, self.unsized = {}, 0, 0, set()
        self.promised, self.fail_after = {}, None  # path -> a Content-Length longer than the body; bytes of a request body taken before the connection resets

    def __call__(self, request, timeout=None):
        self.asked += 1
        if request.data is not None:  # a request body is read as it is sent, like a socket
            while True:
                block = request.data.read(1 << 16)
                if not block:
                    break
                self.received += len(block)
                if self.fail_after is not None and self.received >= self.fail_after:
                    raise ConnectionResetError("upstream went away")
        path = urllib.parse.urlsplit(request.full_url).path
        body, kind = self.objects.get(path) or (json.dumps({"dist": {"tarball": "https://registry.npmjs.org" + path + ".tgz"}}).encode(), "application/json")
        response = io.BytesIO(body)
        response.status, response.headers = 200, {"Content-Length": str(len(body)), "Content-Type": kind, "ETag": '"v1"'}
        if path in self.unsized:
            del response.headers["Content-Length"]
        if path in self.promised:
            response.headers["Content-Length"] = str(self.promised[path])
        return response


class HandlerCase(unittest.TestCase):
    """The proxy ran for 9 hours at 13.6 GB resident with 5.7 GB more swapped: every request that held a whole object (a
    packument read and then replaced) left freed blocks in its thread's malloc arena, and a thread of its own, per
    connection, had its own arena. What a request may hold must not depend on the size of the object, nor on how many
    requests came before. These drive the real handler, one request at a time, without a network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.upstream, self.cache = Upstream(), cacheproxy.Cache(self.tmp.name)
        self.server = cacheproxy.make_server(("127.0.0.1", 0), self.cache, upstream_open=self.upstream)
        self.addCleanup(self.server.server_close)

    def wire(self, path, method="GET", headers="", body=b"", host="172.31.250.1:8803", keep=False):
        return Wire(("%s %s HTTP/1.1\r\nHost: %s\r\nAccept: application/json\r\n%s\r\n" % (method, path, host, headers)).encode() + body, keep)

    def handle(self, wire):
        self.server.RequestHandlerClass(wire, ("172.31.241.9", 40000), self.server)
        return wire

    def serve(self, path, method="GET", headers="", body=b"", host="172.31.250.1:8803"):
        return self.handle(self.wire(path, method, headers, body, host))

    def body_size(self, wire):
        head, _, _ = wire.head.partition(b"\r\n\r\n")
        return wire.sent - len(head) - 4, int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0])

    def peak_of(self, action):
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            action()
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    def test_a_large_packument_is_rewritten_in_blocks_as_it_is_cached_and_when_it_is_served(self):
        link = b'"https://registry.npmjs.org/typescript/-/typescript-5.0.0.tgz",'
        document = b'{"name":"typescript","tarballs":[' + link * ((12 << 20) // len(link)) + b'"end"]}'
        self.upstream.objects["/typescript"] = (document, "application/json")
        expected = len(document.replace(b"https://registry.npmjs.org/", b"http://172.31.250.1:8803/npm/"))
        wires = []
        peak = self.peak_of(lambda: wires.append(self.serve("/npm/typescript")))  # the first request fills the cache, rewriting as it writes
        self.assertEqual(self.body_size(wires[0]), (expected, expected))
        self.assertLess(peak, 1 << 20, "a 12 MiB packument must not be held whole while it is rewritten into the cache")
        # then it is a file: served from disk as it is for the host it was stored for, and rewritten a block at a time for another
        for host, size in (("172.31.250.1:8803", expected), ("172.31.241.9:80", len(document.replace(b"https://registry.npmjs.org/", b"http://172.31.241.9:80/npm/")))):
            with self.subTest(host=host):
                peak = self.peak_of(lambda: wires.append(self.serve("/npm/typescript", host=host)))
                self.assertEqual(self.body_size(wires[-1]), (size, size))
                self.assertLess(peak, 1 << 20, "a 12 MiB packument must not be held whole while it is served")
        self.assertEqual(self.upstream.asked, 1)

    def test_a_large_tarball_is_filled_from_the_upstream_in_blocks(self):
        self.upstream.objects["/left-pad/-/left-pad-9.0.0.tgz"] = (b"T" * (12 << 20), "application/octet-stream")
        wires = []
        peak = self.peak_of(lambda: wires.append(self.serve("/npm/left-pad/-/left-pad-9.0.0.tgz")))
        self.assertEqual(self.body_size(wires[0]), (12 << 20, 12 << 20))
        self.assertLess(peak, 512 << 10, "a 12 MiB tarball must not be held whole while it is cached")

    def test_a_credentialed_request_is_passed_through_in_blocks_both_ways(self):
        self.upstream.objects["/private/-/private-1.0.0.tgz"] = (b"T" * (12 << 20), "application/octet-stream")
        download = self.wire("/npm/private/-/private-1.0.0.tgz", headers="Authorization: Bearer secret\r\n")
        peak = self.peak_of(lambda: self.handle(download))
        self.assertEqual(self.body_size(download), (12 << 20, 12 << 20))
        self.assertLess(peak, 512 << 10, "a 12 MiB credentialed reply must not be held whole")
        publish = self.wire("/npm/private", "PUT", "Content-Length: %d\r\nContent-Type: application/octet-stream\r\n" % (12 << 20), b"P" * (12 << 20))
        peak = self.peak_of(lambda: self.handle(publish))
        self.assertEqual(self.upstream.received, 12 << 20)
        self.assertTrue(publish.head.startswith(b"HTTP/1.1 200 "))
        self.assertLess(peak, 512 << 10, "a 12 MiB request body must not be held whole")

    def test_a_reply_without_a_length_is_relayed_and_ends_with_the_connection(self):
        self.upstream.objects["/chunked"] = (b"C" * (200 << 10), "application/json")
        self.upstream.unsized.add("/chunked")
        wire = self.serve("/npm/chunked", headers="Authorization: Bearer secret\r\n")
        head, _, _ = wire.head.partition(b"\r\n\r\n")
        self.assertNotIn(b"Content-Length", head)
        self.assertEqual(wire.sent - len(head) - 4, 200 << 10)

    # What a pipelined second request would get shows whether the proxy kept the connection: it answers one request only
    # if it closed after the first.
    def test_a_reply_cut_short_by_the_upstream_ends_the_connection(self):
        self.upstream.objects["/cut"] = (b"X" * 1000, "application/octet-stream")
        self.upstream.promised["/cut"] = 5000  # http.client returns what arrived, with no error, when a body ends early
        first = self.wire("/npm/cut", headers="Authorization: Bearer secret\r\n")
        wire = Wire(first.request + self.wire("/healthz").request)
        self.handle(wire)
        self.assertEqual(wire.responses, 1)

    def test_a_credentialed_get_and_a_fully_taken_put_keep_the_connection(self):
        self.upstream.objects["/private"] = (b"X" * 1000, "application/json")
        get = self.wire("/npm/private", headers="Authorization: Bearer secret\r\n")
        put = self.wire("/npm/private", "PUT", "Content-Length: %d\r\n" % (200 << 10), b"P" * (200 << 10))
        for first in (get, put):
            wire = Wire(first.request + self.wire("/healthz").request)
            self.handle(wire)
            self.assertEqual(wire.responses, 2)

    def test_a_request_body_the_upstream_did_not_take_ends_the_connection(self):
        self.upstream.fail_after = 64 << 10
        put = self.wire("/npm/private", "PUT", "Content-Length: %d\r\n" % (1 << 20), b"P" * (1 << 20))
        wire = Wire(put.request + self.wire("/healthz").request)
        self.handle(wire)
        self.assertTrue(wire.head.startswith(b"HTTP/1.1 502 "))
        self.assertEqual(wire.responses, 1)  # the rest of the body is not read as requests

    def test_the_lock_table_keeps_only_the_keys_in_use(self):
        with self.cache.locked("a"):
            with self.cache.locked("b"):
                self.assertEqual(sorted(self.cache.locks), ["a", "b"])
        self.assertEqual(self.cache.locks, {})
        with self.assertRaises(ZeroDivisionError):
            with self.cache.locked("a"):
                1 / 0
        self.assertEqual(self.cache.locks, {})

    def test_resident_memory_stays_flat_over_ten_thousand_requests(self):
        link = b'"https://registry.npmjs.org/typescript/-/typescript-5.0.0.tgz",'
        self.upstream.objects["/big"] = (b'{"tarballs":[' + link * ((16 << 10) // len(link)) + b'"end"]}', "application/json")
        self.upstream.objects["/left-pad/-/left-pad-7.0.0.tgz"] = (b"T" * (16 << 10), "application/octet-stream")
        total, warmup = 10_000, 2_000

        def resident():
            with open("/proc/self/statm") as handle:
                return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")

        for number in range(total):
            if number == warmup:
                gc.collect()
                before = resident()
            kind = number % 10  # one in ten asks for a package nobody asked for before
            path = "/npm/unique-%d" % number if kind == 0 else "/npm/left-pad/-/left-pad-7.0.0.tgz" if kind < 4 else "/npm/big"
            wire = self.serve(path, "HEAD" if kind > 7 else "GET")
            self.assertTrue(wire.head.startswith(b"HTTP/1.1 200 "), (path, wire.head[:40]))
        gc.collect()
        growth = resident() - before
        self.assertEqual(self.cache.locks, {})
        self.assertEqual(self.upstream.asked, 2 + total // 10)  # the packument, the tarball, and every unique package
        self.assertLess(growth, 16 << 20, "resident memory grew %d MiB over the last %d requests" % (growth >> 20, total - warmup))

    def test_a_large_packument_is_refreshed_in_blocks(self):
        link = b'"https://registry.npmjs.org/typescript/-/typescript-5.0.0.tgz",'
        self.upstream.objects["/typescript"] = (b'{"tarballs":[' + link * ((12 << 20) // len(link)) + b'"end"]}', "application/json")
        self.serve("/npm/typescript")
        refresher, later = self.server.RequestHandlerClass.refresher, time.time() + 600  # past the ttl, inside max_stale

        def serve_stale_and_wait_for_the_refresh():
            self.serve("/npm/typescript")
            self.assertTrue(refresher.wait_idle(30))

        with mock.patch.object(cacheproxy.time, "time", lambda: later):
            peak = self.peak_of(serve_stale_and_wait_for_the_refresh)
        self.assertEqual(self.upstream.asked, 2)  # the fill, and the refresh
        self.assertLess(peak, 1 << 20, "a 12 MiB packument must not be held whole while it is refreshed")

    def test_a_file_replaced_while_it_is_being_answered_is_sent_whole_with_its_own_length(self):
        """The length of a response was the size of the file at one moment and the bytes were the file at the next: a refresh that
        landed between the two (the head is sent in between) gave a body cut short, or one the client waited on for ever."""
        link = b'"https://registry.npmjs.org/typescript/-/typescript-5.0.0.tgz",'
        small, large = (b'{"tarballs":[' + link * count + b'"end"]}' for count in (20, 4000))
        rewrite = (b"https://registry.npmjs.org/", b"http://172.31.250.1:8803/npm/")
        refresher, rule = self.server.RequestHandlerClass.refresher, self.server.RequestHandlerClass.rules["npm"]
        schedule = refresher.schedule
        for first, second in ((small, large), (large, small)):  # the file grows under the reader, and shrinks
            with self.subTest(first=len(first), second=len(second)):
                name = "/typescript-%d" % len(first)
                self.upstream.objects[name] = (first, "application/json")
                self.serve("/npm" + name)
                self.upstream.objects[name] = (second, "application/json")
                path = self.cache.path("npm", "npm|full|" + name.lstrip("/"))
                wire = self.wire("/npm" + name, keep=True)

                def replace_the_file():  # a real refresh, run to completion between the head and the body
                    schedule("npm|full|" + name.lstrip("/"), rule, path, rule.base + name, "application/json", rewrite)
                    self.assertTrue(refresher.wait_idle(30))

                wire.after_head = replace_the_file
                # The handler queues its own refresh of the stale copy before it opens the file; left to run, that worker can
                # replace the file first (it did on loaded 2-vCPU CI), and the whole new document is then served. Hold it so the
                # one refresh lands between the head and the body, which is the case under test.
                queued = []
                with mock.patch.object(cacheproxy.time, "time", lambda: time.time_ns() / 1e9 + 600), \
                        mock.patch.object(refresher, "schedule", lambda key, *rest: queued.append(key)):  # past the ttl, inside max_stale
                    self.handle(wire)
                self.assertEqual(queued, ["npm|full|" + name.lstrip("/")])  # served stale, with its refresh queued
                declared = int(wire.head.split(b"Content-Length: ")[1].split(b"\r\n")[0])
                self.assertEqual(len(wire.body), declared)
                self.assertEqual(bytes(wire.body), first.replace(*rewrite))  # the document it started with, whole
                self.assertEqual(self.cache.read_meta(path)["ino"], os.stat(path).st_ino)  # and the refresh did land
                self.assertEqual(os.path.getsize(path), len(second.replace(*rewrite)))

    def test_resident_memory_stays_flat_over_ten_thousand_requests_served_stale(self):
        """Every hundred requests every packument is past its ttl again, so a refresh runs for each of them behind the next
        request: 4,000 refreshes on the worker threads while the requests go on."""
        packuments, total, warmup = 40, 10_000, 2_000
        link = b'"https://registry.npmjs.org/typescript/-/typescript-5.0.0.tgz",'
        for number in range(packuments):
            self.upstream.objects["/p%d" % number] = (b'{"tarballs":[' + link * ((16 << 10) // len(link)) + b'"end"]}', "application/json")
        refresher, clock = self.server.RequestHandlerClass.refresher, [time.time()]

        def resident():
            with open("/proc/self/statm") as handle:
                return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")

        with mock.patch.object(cacheproxy.time, "time", lambda: clock[0]):
            for number in range(total):
                if number == warmup:
                    self.assertTrue(refresher.wait_idle(60))
                    gc.collect()
                    before = resident()
                if number % 100 == 0:
                    clock[0] += 400
                wire = self.serve("/npm/p%d" % (number % packuments))
                self.assertTrue(wire.head.startswith(b"HTTP/1.1 200 "), wire.head[:40])
            self.assertTrue(refresher.wait_idle(60))
        gc.collect()
        growth = resident() - before
        self.assertEqual((self.cache.locks, refresher.pending), ({}, set()))
        self.assertGreater(self.upstream.asked, 20 * packuments)  # the refreshes ran: many more asks than the fills
        self.assertLess(growth, 16 << 20, "resident memory grew %d MiB over the last %d requests" % (growth >> 20, total - warmup))


class RewriteCase(unittest.TestCase):
    OLD, NEW = b"https://registry.npmjs.org/", b"http://172.31.250.1:8803/npm/"

    def test_a_streamed_rewrite_equals_replace_whatever_the_block_size(self):
        old, new = self.OLD, self.NEW
        documents = [
            b"",
            b"no registry url in here",
            old,
            old + old + b"x" + old,
            b"x" * 100 + old + b"y" * 100,
            b"tail is a prefix of the url: " + old[:-1],
            b"tail is a prefix of the url: " + old[:5],
            b'{"dist":{"tarball":"' + old + b'left-pad/-/left-pad-1.0.0.tgz"},"other":"' + old + b'right-pad"}' * 3,
        ]
        for block in (1, 2, 7, 26, 27, 28, 64, 1000, 1 << 16):
            with mock.patch.object(cacheproxy, "CHUNK", block):
                for document in documents:
                    with self.subTest(block=block, document=document[:40]):
                        streamed = b"".join(cacheproxy.rewritten(io.BytesIO(document), old, new))
                        self.assertEqual(streamed, document.replace(old, new))


class PartialFileCase(unittest.TestCase):
    """The sweep skips `.partial.` names, so a file a failed write left behind would stay for good, one per key and thread."""

    def partials(self, root):
        return [name for _, _, names in os.walk(root) for name in names if ".partial." in name]

    def test_a_failed_write_or_conversion_leaves_no_partial_file_and_the_stored_copy_alone(self):
        with tempfile.TemporaryDirectory() as root:
            cache = cacheproxy.Cache(root)
            path = cache.path("npm", "npm|full|left-pad")
            old, new = b"https://registry.npmjs.org/", b"http://172.31.250.1:8803/npm/"
            cache.write(path, {"status": 200, "fetched": 1.0}, io.BytesIO(b'{"u":"' + old + b'x"}'))

            class Lost:
                def read(self, count):
                    raise OSError("connection lost")

            with self.assertRaises(OSError):
                cache.write(path, {"status": 200, "fetched": 2.0}, Lost())
            with self.assertRaises(OSError), mock.patch.object(cacheproxy.Rewriter, "finish", side_effect=OSError("disk full")):
                cache.convert(path, cache.read_meta(path), (old, new))
            self.assertEqual((self.partials(root), open(path, "rb").read(), cache.read_meta(path)["fetched"]), ([], b'{"u":"' + old + b'x"}', 1.0))
            with self.assertRaises(OSError), mock.patch.object(cacheproxy.json, "dump", side_effect=OSError("disk full")):  # and so does a meta that cannot be written
                cache.write_meta(path, {"status": 200, "fetched": 3.0})
            self.assertEqual((self.partials(root), cache.read_meta(path)["fetched"]), ([], 1.0))


if __name__ == "__main__":
    unittest.main()
