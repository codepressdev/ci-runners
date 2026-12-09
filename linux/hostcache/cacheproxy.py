#!/usr/bin/env python3
"""Host-local caching proxy for package registries and tool downloads. Stdlib only.

A job's `pnpm install` pulls its packages from registry.npmjs.org, and on a server whose internet link
carries ~48 MB/s for every VM together, a cold store means minutes of "Tarball download average speed
10 KiB/s" (a Terminal job measured 232 s of install against 35 s on Blacksmith, whose pnpm store lives on a
sticky disk). This serves the same bytes from the host's disk after the first download of each.

  GET /<name>/<path>   ->  the upstream configured as <name>, cached

Routes (RULES): `npm` is registry.npmjs.org. Tarballs are immutable and cached for good; packuments and other
metadata are served as they are for `ttl` seconds. After that, up to `max_stale` seconds, the cached copy is still
served at once and refreshed in the background (one refresh per key at a time, on a few worker threads, with the
upstream's ETag so a 304 costs one tiny request): a burst of installs must not wait on the registry for every
packument that went stale together. Past `max_stale` the upstream is asked before the response, and a copy of any age
is served if the upstream is unreachable. Packuments are stored with their `dist.tarball` URLs already pointing back here (rewritten
as they are cached, for the host that asked), so a hit is a plain file sent by the kernel; a copy for another host, or from before
documents were stored rewritten, is rewritten on the way out. Concurrent requests for the same missing object share one upstream download.

A client that already holds the copy a hit would send (its If-None-Match names the cached ETag, compared weakly, or with no If-None-Match its
If-Modified-Since is not before the cached Last-Modified) gets a 304 with the validators and no body, as the registry would give: pnpm
verifying a lockfile asks for every packument with the ETag of the one baked in its image. A request that must go upstream carries its
validators there as it always did.

A request that carries credentials is passed through untouched and never cached; so is anything that is not a
GET or HEAD. Caching is never needed for correctness: a guest only points its package manager here while this
answers (the guest agent probes the port), and every response is the upstream's own bytes.
"""

import argparse
import calendar
import collections
import contextlib
import email.utils
import hashlib
import http.client
import http.server
import json
import os
import re
import shutil
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# Every copy between sockets and disk moves this much at a time. A request never holds more than a few blocks, whatever
# the size of the object: a 1 MiB read per chunk, or a whole packument read to rewrite it, is a block that glibc
# keeps in the thread's own malloc arena after it is freed, and one arena per concurrent connection added up to 13 GiB.
CHUNK = 1 << 16
PROXY_HEADERS = ("Content-Type", "ETag", "Last-Modified", "Cache-Control")
ENTITY_TAG = re.compile(r'(?:W/)?"[^"]*"')  # a comma is a legal character inside one, so a list is read tag by tag, not split on commas


def log(event, **fields):
    print(json.dumps({"event": event, "t": round(time.time(), 3), **fields}, sort_keys=True), flush=True)


def opaque_tags(value):
    """The entity-tags of an ETag or If-None-Match value without their W/ prefix, which RFC 9110's weak comparison ignores."""
    return {tag.removeprefix("W/") for tag in ENTITY_TAG.findall(value)}


def http_date(value):
    """Epoch seconds of an HTTP-date (any of the three formats), or None when `value` is not one."""
    try:
        parsed = email.utils.parsedate_tz(value) if value else None
        return calendar.timegm(parsed[:6]) - (parsed[9] or 0) if parsed else None
    except (ValueError, OverflowError):
        return None


class Rewriter:
    """Replaces `old` with `new` in a stream pushed through it a block at a time. Everything after a block's last match could
    be the start of one that the next block completes, so its last len(old) - 1 bytes wait for it."""

    def __init__(self, old, new):
        self.old, self.new, self.carry = old, new, b""

    def feed(self, block):
        """The bytes that can be sent now, for a non-empty `block`."""
        *before, rest = (self.carry + block).split(self.old)
        head = self.new.join(before) + self.new if before else b""
        keep = len(rest) - len(self.old) + 1
        self.carry = rest[max(0, keep):]
        return head + rest[:max(0, keep)]

    def finish(self):
        *before, rest = self.carry.split(self.old)
        return (self.new.join(before) + self.new if before else b"") + rest


def rewritten(source, old, new):
    """The bytes of a file-like with every `old` replaced by `new`, as one piece per block read."""
    rewriter = Rewriter(old, new)
    while True:
        block = source.read(CHUNK)
        if not block:
            yield rewriter.finish()
            return
        yield rewriter.feed(block)


class Body:
    """A request body as a file-like for urllib: at most `length` bytes of the client's stream, read as the upstream takes them."""

    def __init__(self, stream, length):
        self.stream, self.left = stream, length

    def read(self, size=-1):
        data = self.stream.read(self.left if size is None or size < 0 else min(size, self.left))
        self.left -= len(data)
        return data


class Rule:
    def __init__(self, base, immutable=r"$^", ttl=300, rewrite=False, max_stale=0):
        self.base = base.rstrip("/")
        self.immutable = re.compile(immutable)
        self.ttl = ttl
        self.rewrite = rewrite
        self.max_stale = max_stale  # a copy older than `ttl` and younger than this is served at once and refreshed behind the response


# `max_stale` stays under the repository's `minimumReleaseAge` (pnpm-workspace.yaml, 2 days): a lockfile install checks every
# locked version against its packument's publish times, and a version that passes that policy is older than any copy
# served here, so the copy lists it. cacheproxy_test.py binds the two numbers.
RULES = {
    "npm": Rule("https://registry.npmjs.org", immutable=r"\.tgz$", ttl=300, rewrite=True, max_stale=86400),
}


class Cache:
    """Files on disk: <root>/<rule>/<aa>/<sha256 of the key>{,.json}; the sidecar holds the headers."""

    def __init__(self, root, max_bytes=100 << 30, ttl_seconds=14 * 86400, clock=time.time):
        self.root, self.max_bytes, self.ttl, self.clock = os.path.abspath(root), max_bytes, ttl_seconds, clock
        os.makedirs(self.root, exist_ok=True)
        self.locks, self.locks_guard = {}, threading.Lock()  # key -> [lock, requests holding or waiting for it]

    def path(self, rule, key):
        digest = hashlib.sha256(key.encode()).hexdigest()
        return os.path.join(self.root, rule, digest[:2], digest)

    @contextlib.contextmanager
    def locked(self, key):
        """Hold the key's lock. The table keeps a key only while a request uses it."""
        with self.locks_guard:
            entry = self.locks.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self.locks_guard:
                entry[1] -= 1
                if not entry[1]:
                    del self.locks[key]

    def read_meta(self, path):
        try:
            descriptor = os.open(path + ".json", os.O_RDONLY)  # a hit reads this for every request: no buffered file object
            try:
                return json.loads(os.read(descriptor, 1 << 16))
            finally:
                os.close(descriptor)
        except (OSError, ValueError):
            return None

    def write(self, path, meta, source, length=None, transform=None):
        """Copy `source` (a file-like) to path atomically, then record meta, through `transform` (a Rewriter) when there is one.
        The meta names the file's inode, which is how a reader that found the file replaced before this meta was written knows
        the pair is not yet a pair. Returns the byte count written; `length` is the count expected from `source`."""
        partial = path + ".partial.%d" % threading.get_ident()
        received = written = 0
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(partial, "wb") as handle:
                while True:
                    chunk = source.read(CHUNK)
                    if not chunk:
                        break
                    received += len(chunk)
                    chunk = transform.feed(chunk) if transform else chunk
                    handle.write(chunk)
                    written += len(chunk)
                if transform:
                    tail = transform.finish()
                    handle.write(tail)
                    written += len(tail)
                inode = os.fstat(handle.fileno()).st_ino
            if length is not None and received != length:
                raise OSError("short read from upstream: %d of %d" % (received, length))
            os.replace(partial, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(partial)
            raise
        self.write_meta(path, {**meta, "ino": inode})
        return written

    def convert(self, path, meta, rewrite):
        """Replace a copy stored as the registry sent it by one with `rewrite` applied, as `write` would have stored it. No upstream."""
        partial = path + ".partial.%d" % threading.get_ident()
        rewriter = Rewriter(*rewrite)
        try:
            with open(path, "rb") as source, open(partial, "wb") as target:
                while True:
                    block = source.read(CHUNK)
                    if not block:
                        break
                    target.write(rewriter.feed(block))
                target.write(rewriter.finish())
                inode = os.fstat(target.fileno()).st_ino
            os.replace(partial, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(partial)
            raise
        self.write_meta(path, {**meta, "rewritten": rewrite[1].decode(), "ino": inode})

    def write_meta(self, path, meta):
        temporary = path + ".json.partial.%d" % threading.get_ident()
        try:
            with open(temporary, "w") as handle:
                json.dump(meta, handle)
            os.replace(temporary, path + ".json")
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    def sweep(self):
        """Delete objects not used for the ttl, then the least recently used until under 90% of the cap."""
        files = []
        for directory, _, names in os.walk(self.root):
            for name in names:
                if name.endswith(".json") or ".partial." in name:
                    continue
                full = os.path.join(directory, name)
                try:
                    stat = os.stat(full)
                except OSError:
                    continue
                files.append((stat.st_atime, stat.st_size, full))
        total, removed = sum(size for _, size, _ in files), 0
        for accessed, size, full in sorted(files):
            if accessed >= self.clock() - self.ttl and total <= self.max_bytes:
                break
            if accessed < self.clock() - self.ttl or total > self.max_bytes * 0.9:
                for path in (full, full + ".json"):
                    if os.path.exists(path):
                        os.unlink(path)
                total -= size
                removed += 1
        return removed


def fetch(cache, upstream_open, request, path, stale, pause, attempts, rewrite=None):
    """Get `request` from the upstream into the cache at `path`, revalidating `stale` (its meta) by ETag when it has one.
    `rewrite` is (old, new): a JSON document is stored with every `old` replaced by `new`, and the meta says for which `new`.

    Returns (meta, None) once the cache holds a current copy, (None, ("answer", status, body, headers)) when the upstream gave
    a final answer that is not a copy (a 404, a 304 to a request that carried its own validators), or (None, ("failed", error))
    when every attempt failed."""
    if stale and stale.get("etag"):
        request.add_unredirected_header("If-None-Match", stale["etag"])
    failure = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(pause * attempt)
        try:
            with upstream_open(request, timeout=30) as response:
                if response.status != 200:
                    return None, ("answer", response.status, response.read(), {})
                length = response.headers.get("Content-Length")
                meta = {"status": 200, "fetched": time.time(), "etag": response.headers.get("ETag"),
                        **{header.lower(): response.headers.get(header) for header in PROXY_HEADERS if response.headers.get(header)}}
                transform = None
                if rewrite and "json" in (meta.get("content-type") or ""):
                    transform, meta["rewritten"] = Rewriter(*rewrite), rewrite[1].decode()
                cache.write(path, meta, response, int(length) if length is not None else None, transform)
                return meta, None
        except urllib.error.HTTPError as error:
            if error.code == 304 and stale:
                stale["fetched"] = time.time()
                cache.write_meta(path, stale)
                return stale, None
            if error.code < 500 and error.code != 429:
                return None, ("answer", error.code, error.read(), {name: error.headers[name] for name in PROXY_HEADERS if error.headers.get(name)})
            failure = error
        except (OSError, urllib.error.URLError) as error:
            failure = error
    return None, ("failed", failure)


class Refresher:
    """Brings the cached copies that were served past their ttl up to date, behind the responses that served them.

    A few worker threads, however many keys are stale: a thread per refresh would give every one of them a malloc arena
    (an earlier leak), and the registry should see a few connections, not a burst. A key is queued at most once until its
    refresh is done, and the refresh takes the key's lock, as a request that fills a missing object does."""

    def __init__(self, cache, upstream_open, workers=8, pending_max=16384, pause=0.5, attempts=3):
        self.cache, self.upstream_open, self.pause, self.attempts = cache, upstream_open, pause, attempts
        self.workers, self.pending_max = workers, pending_max
        self.queue, self.pending, self.closed = collections.deque(), set(), False
        self.cond, self.threads = threading.Condition(), []

    def schedule(self, key, rule, path, url, accept, rewrite):
        """Queue a refresh of the key unless one is queued or running; a full queue drops it, and the next request asks again."""
        with self.cond:
            if self.closed or key in self.pending or len(self.pending) >= self.pending_max:
                return
            self.pending.add(key)
            self.queue.append((key, rule, path, url, accept, rewrite))
            if len(self.threads) < self.workers and len(self.threads) < len(self.pending):
                thread = threading.Thread(target=self._work, daemon=True)
                self.threads.append(thread)
                thread.start()
            self.cond.notify()

    def wait_idle(self, timeout):
        """True once nothing is queued or running."""
        with self.cond:
            return self.cond.wait_for(lambda: not self.pending, timeout)

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def _work(self):
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.queue or self.closed)
                if self.closed:
                    return
                task = self.queue.popleft()
            try:
                self._refresh(*task)
            except Exception as error:  # one key's failure must not end the worker
                log("proxy_refresh_failed", url=task[3][:120], error=str(error)[:160])
            finally:
                with self.cond:
                    self.pending.discard(task[0])
                    self.cond.notify_all()

    def _refresh(self, key, rule, path, url, accept, rewrite):
        with self.cache.locked(key):
            meta = self.cache.read_meta(path)
            if not meta or not os.path.exists(path) or time.time() - meta["fetched"] < rule.ttl:
                return  # gone, or fresh: a request or an earlier refresh has made it current since this was queued
            headers = {"User-Agent": "hostcache-proxy", "Accept-Encoding": "identity", **({"Accept": accept} if accept else {})}
            request = urllib.request.Request(url, headers=headers, method="GET")
            _, outcome = fetch(self.cache, self.upstream_open, request, path, meta, self.pause, self.attempts, rewrite)
        if outcome is not None:  # the copy stays as it was, and the next request asks again
            log("proxy_refresh_failed", url=url[:120], error=str(outcome[1] if outcome[0] == "failed" else "upstream answered %s" % outcome[1])[:160])


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hostcache-proxy"
    cache = None
    rules = None
    refresher = None
    retry_pause = 0.5
    timeout = None  # seconds a connection may sit silent before its thread is released (see make_server)
    upstream_open = staticmethod(urllib.request.urlopen)

    def log_message(self, format, *args):
        return

    def _error(self, status, text):
        body = (text + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self._serve()

    def do_GET(self):
        self._serve()

    def do_POST(self):
        self._passthrough_only()

    do_PUT = do_DELETE = do_PATCH = do_POST

    def _route(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/healthz":
            return "healthz", None, None
        parts = parsed.path.lstrip("/").split("/", 1)
        rule = self.rules.get(parts[0])
        if rule is None or len(parts) < 2:
            return None, None, None
        rest = parts[1]
        return parts[0], rule, rest + ("?" + parsed.query if parsed.query else "")

    def _headers_for_upstream(self):
        headers = {"User-Agent": "hostcache-proxy", "Accept-Encoding": "identity"}
        for name in ("Accept", "Authorization", "If-None-Match", "If-Modified-Since", "npm-command", "npm-auth-type"):
            if self.headers.get(name):
                headers[name] = self.headers[name]
        return headers

    def _upstream_request(self, url):
        return urllib.request.Request(url, headers=self._headers_for_upstream(), method="GET")

    def _passthrough_only(self):
        name, rule, rest = self._route()
        if rule is None:
            return self._error(404, "unknown route")
        length = int(self.headers.get("Content-Length") or 0)
        headers = {**self._headers_for_upstream(), "Content-Type": self.headers.get("Content-Type", "application/json")}
        if length:  # the body goes upstream as it arrives; urllib would otherwise send a file-like chunked
            headers["Content-Length"] = str(length)
        body = Body(self.rfile, length) if length else None
        request = urllib.request.Request(rule.base + "/" + rest, data=body, method=self.command, headers=headers)
        self._relay(request)
        if body is not None and body.left:  # the upstream answered or failed before taking it all: what is left is not a request
            self.close_connection = True

    def _relay(self, request):
        try:
            with self.upstream_open(request, timeout=60) as response:
                self._send_stream(response.status, response)
        except urllib.error.HTTPError as error:
            self._send_stream(error.code, error)
        except (OSError, urllib.error.URLError) as error:
            self._error(502, "upstream: %s" % str(error)[:120])

    def _send_stream(self, status, source):
        """The upstream's reply, passed on a block at a time. A reply with no Content-Length ends where the connection does.
        Once the headers are out a failure can only cut the body short, which the client sees as the broken transfer it is."""
        self.send_response(status)
        for name in PROXY_HEADERS:
            if source.headers.get(name):
                self.send_header(name, source.headers[name])
        length = source.headers.get("Content-Length")
        if length is None:
            self.close_connection = True
        else:
            self.send_header("Content-Length", length)
        self.end_headers()
        if self.command == "HEAD":
            return
        sent = 0
        try:
            while True:
                block = source.read(CHUNK)
                if not block:
                    break
                self.wfile.write(block)
                sent += len(block)
        except (OSError, http.client.HTTPException):
            self.close_connection = True
        if length is not None and sent != int(length):  # read(n) of a body cut off upstream just returns less, with no error
            self.close_connection = True

    def _send_bytes(self, status, payload, headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _serve(self):
        name, rule, rest = self._route()
        if name == "healthz":
            return self._send_bytes(200, b"ok\n", {"Content-Type": "text/plain"})
        if rule is None:
            return self._error(404, "unknown route")
        url = rule.base + "/" + rest
        if self.headers.get("Authorization"):
            return self._relay(self._upstream_request(url))  # credentials: never cached, never shared
        accept = "abbreviated" if "vnd.npm.install-v1" in (self.headers.get("Accept") or "") else "full"
        key = "%s|%s|%s" % (name, accept, rest)
        immutable = bool(rule.immutable.search(rest.split("?")[0]))
        path = self.cache.path(name, key)
        rewrite = ((rule.base + "/").encode(), ("http://%s/%s/" % (self._host(), name)).encode()) if rule.rewrite else None
        meta = self.cache.read_meta(path)  # no lock: only to decide what to do; what is sent is paired with its file in _open_cached
        age = time.time() - meta["fetched"] if meta and os.path.exists(path) else None
        fresh = age is not None and (immutable or age < rule.ttl)
        stale_ok = age is not None and not fresh and age < rule.max_stale and bool(self.refresher)  # served as it is, refreshed behind this
        if age is not None and not immutable and rewrite is not None and not meta.get("rewritten") and "json" in (meta.get("content-type") or ""):
            self._convert_locked(key, path, rewrite)  # stored before packuments were stored rewritten: this request converts it, before a refresh is queued
        if stale_ok:
            self.refresher.schedule(key, rule, path, url, self.headers.get("Accept"), rewrite)
        if not (fresh or stale_ok) and not self._fill_locked(rule, key, path, url, rewrite, immutable):
            return
        opened = self._open_cached(rule, key, path)
        if opened is None:  # swept between the lookup and now: a miss like any other
            if not self._fill_locked(rule, key, path, url, rewrite, immutable):
                return
            opened = self._open_cached(rule, key, path)
            if opened is None:
                return self._error(502, "cache entry unavailable")
        self._send_cached(rule, opened, name)

    def _convert_locked(self, key, path, rewrite):
        """One local pass over an old copy, under its lock. Requests that wait for the lock wait for this and nothing longer: no
        registry fetch is queued for the key until this has returned, so none can hold the lock across one."""
        with self.cache.locked(key):
            meta = self.cache.read_meta(path)
            if meta and not meta.get("rewritten") and "json" in (meta.get("content-type") or ""):
                try:
                    self.cache.convert(path, meta, rewrite)
                except FileNotFoundError:  # swept meanwhile: the request finds no entry and fills it
                    pass

    def _fill_locked(self, rule, key, path, url, rewrite, immutable):
        """Make the entry current under its lock, so concurrent misses share one download. False once a reply has been sent instead."""
        with self.cache.locked(key):
            meta = self.cache.read_meta(path)
            if meta and os.path.exists(path) and (immutable or time.time() - meta["fetched"] < rule.ttl):
                return True
            return self._fill(rule, self._upstream_request(url), path, meta if meta and os.path.exists(path) else None, rewrite) is not None

    def _open_cached(self, rule, key, path):
        """(handle, meta, stat) of the cached file, open, with the meta that describes this very file; None if there is no entry.

        A file is replaced before its meta is written, and a packument's meta says which host's URLs the file holds, so the pair
        is trusted without the lock only when the meta names the inode that was opened (or the meta cannot matter: a document that
        is not rewritten). Otherwise it is read again under the key's lock, where no writer is half way. Everything sent afterwards
        comes from this handle, so a replacement of the file cannot change the length it was sent with."""
        for locked in (False, True):
            with self.cache.locked(key) if locked else contextlib.nullcontext():
                try:
                    handle = open(path, "rb")
                except OSError:
                    return None
                meta, stat = self.cache.read_meta(path), os.fstat(handle.fileno())
                if meta and (locked or meta.get("ino") == stat.st_ino or not (rule.rewrite and "json" in (meta.get("content-type") or ""))):
                    return handle, meta, stat
                handle.close()
        return None

    def _host(self):
        return self.headers.get("Host") or "%s:%d" % self.server.server_address[:2]

    ATTEMPTS = 3

    def _fill(self, rule, request, path, stale, rewrite):
        """Fetch from the upstream into the cache. Returns the entry's meta, or None after replying itself.

        The upstream is the host's one congested link: a reset, a timeout or a 5xx is retried (including a body
        that breaks off half way) before it is given up on, and a stale copy beats giving up."""
        meta, outcome = fetch(self.cache, self.upstream_open, request, path, stale, self.retry_pause, self.ATTEMPTS, rewrite)
        if outcome is None:
            return meta
        if outcome[0] == "answer":  # the upstream's own answer to the client: a 404, a 304 for a request that was conditional
            self._send_bytes(*outcome[1:])
            return None
        log("proxy_upstream_failed", url=request.full_url[:120], error=str(outcome[1])[:160], stale=bool(stale))
        if stale:
            return stale  # stale beats an upstream outage
        if isinstance(outcome[1], urllib.error.HTTPError):
            self._send_bytes(outcome[1].code, outcome[1].read(), {})
        else:
            self._error(502, "upstream: %s" % str(outcome[1])[:120])
        return None

    def _send_validators(self, meta):
        """The upstream's ETag, Last-Modified and Cache-Control, which the copy was stored with, on a 200 and on its 304 alike. The rewritten
        bytes are a function of the upstream's copy and the host that asked, and a client's own copy of the URL is for that host, so the
        upstream's ETag names them. Last-Modified goes with the Cache-Control that bounds how long a client may go without asking."""
        for name in ("ETag", "Last-Modified", "Cache-Control"):
            if meta.get(name.lower()):
                self.send_header(name, meta[name.lower()])

    def _not_modified(self, meta):
        """True when the client's validators say it holds this copy (RFC 9110 13.1.2, 13.1.3). If-None-Match is compared weakly with the
        ETag; If-Modified-Since, which a request that carries If-None-Match does not get to use, with Last-Modified. A request that
        sends neither, or a validator that is not one, is not conditional: the copy is sent."""
        listed = self.headers.get("If-None-Match")
        if listed is not None:
            return bool(opaque_tags(meta.get("etag") or "") & opaque_tags(listed))
        since, modified = http_date(self.headers.get("If-Modified-Since")), http_date(meta.get("last-modified"))
        return since is not None and modified is not None and modified <= since

    def _send_not_modified(self, meta):
        """What a 200 would have been without its body. No Content-Length: RFC 9110 8.6 allows one on a 304 only if it is the 200's."""
        self.send_response(304)
        self._send_validators(meta)
        self.end_headers()

    def _send_rewritten(self, handle, old, new, content_type, meta):
        """An open cached document with `old` replaced by `new`, a block at a time: the Content-Length is counted in a first pass
        over the (immutable) file, so the response is what reading it whole and replacing would have been."""
        length = sum(len(piece) for piece in rewritten(handle, old, new))
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self._send_validators(meta)
        self.end_headers()
        if self.command == "HEAD":
            return
        handle.seek(0)
        try:
            for piece in rewritten(handle, old, new):
                self.wfile.write(piece)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_cached(self, rule, opened, name):
        handle, meta, stat = opened
        with handle:
            if time.time() - stat.st_atime > 60:
                os.utime(handle.fileno())  # recency for eviction, to the minute
            if self._not_modified(meta):
                return self._send_not_modified(meta)  # the client's copy is this one: no body, and none of the passes below
            content_type = meta.get("content-type") or "application/octet-stream"
            if rule.rewrite and "json" in content_type:
                # Stored with this host's URLs already in it (the one host the guests use) it is a file like any other. A copy made
                # for another host, or before documents were stored rewritten, is rewritten on the way out.
                new = "http://%s/%s/" % (self._host(), name)
                if meta.get("rewritten") != new:
                    return self._send_rewritten(handle, (meta.get("rewritten") or rule.base + "/").encode(), new.encode(), content_type, meta)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(stat.st_size))
            self._send_validators(meta)
            self.end_headers()
            if self.command == "HEAD":
                return
            self.wfile.flush()
            try:
                self.connection.sendfile(handle, 0, stat.st_size)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True



def _sibling(name):
    """A module installed beside this file (libexec: the installer copies gitmirror.py there) or beside it in the source
    tree. The unit runs `python3 -I`, which keeps this directory off sys.path."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    spec = importlib.util.spec_from_file_location("hostcache_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gitmirror = _sibling("gitmirror")  # the drain on stop, shared by every host service


class QuietServerMixin:
    def handle_error(self, request, client_address):
        """A client that goes away mid-transfer (git and pnpm abort requests) is not an error worth a traceback."""
        error = sys.exc_info()[1]
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            super().handle_error(request, client_address)

class Server(gitmirror.DrainingServerMixin, QuietServerMixin, socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 512

    def server_close(self):
        if self.RequestHandlerClass.refresher:
            self.RequestHandlerClass.refresher.close()
        super().server_close()


def make_server(address, cache, rules=None, upstream_open=urllib.request.urlopen, idle_seconds=None, refresh_workers=8):
    """`idle_seconds`: a guest that is destroyed mid-session never closes its keep-alive connections, and each one would
    hold a thread (and the malloc arena that thread owns) for as long as the proxy runs. `refresh_workers`: threads that
    refresh the copies served past their ttl (0: none, every stale copy is revalidated before the response)."""
    attributes = {"cache": cache, "rules": rules or RULES, "upstream_open": staticmethod(upstream_open), "timeout": idle_seconds}
    handler = type("BoundHandler", (Handler,), attributes)
    server = Server(address, handler)
    if refresh_workers:  # asks the server's handler class for its upstream at each fetch, so a replaced upstream_open serves both paths
        handler.refresher = Refresher(cache, lambda request, timeout=None: server.RequestHandlerClass.upstream_open(request, timeout=timeout), workers=refresh_workers)
    return server


def housekeeping(cache, stop, interval):
    while not stop.wait(interval):
        try:
            removed = cache.sweep()
            if removed:
                log("proxy_evicted", objects=removed)
        except Exception as error:  # a failed sweep must not stop the proxy
            log("proxy_sweep_failed", error=str(error)[:200])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    env = os.environ.get
    parser.add_argument("--root", default=env("HOSTCACHE_PROXY_ROOT", "/var/lib/ci-hostcache/proxy"))
    parser.add_argument("--listen", default=env("HOSTCACHE_PROXY_LISTEN", "172.31.250.1:8803"))
    parser.add_argument("--max-gib", type=float, default=float(env("HOSTCACHE_PROXY_MAX_GIB", "100")))
    parser.add_argument("--ttl-days", type=float, default=float(env("HOSTCACHE_PROXY_TTL_DAYS", "14")))
    parser.add_argument("--sweep-seconds", type=float, default=float(env("HOSTCACHE_PROXY_SWEEP_SECONDS", "900")))
    parser.add_argument("--idle-seconds", type=float, default=float(env("HOSTCACHE_PROXY_IDLE_SECONDS", "300")))
    parser.add_argument("--max-stale-seconds", type=float, default=float(env("HOSTCACHE_PROXY_MAX_STALE_SECONDS", str(RULES["npm"].max_stale))), help="age up to which a packument past its ttl is served before it is refreshed; 0 asks the registry first")
    parser.add_argument("--refresh-workers", type=int, default=int(env("HOSTCACHE_PROXY_REFRESH_WORKERS", "8")))
    args = parser.parse_args(argv)
    cache = Cache(args.root, max_bytes=int(args.max_gib * (1 << 30)), ttl_seconds=args.ttl_days * 86400)
    host, _, port = args.listen.rpartition(":")
    RULES["npm"].max_stale = args.max_stale_seconds
    server = make_server((host, int(port)), cache, idle_seconds=args.idle_seconds, refresh_workers=args.refresh_workers)
    stop = threading.Event()
    threading.Thread(target=housekeeping, args=(cache, stop, args.sweep_seconds), daemon=True).start()
    log("cacheproxy_listening", listen=args.listen, root=cache.root, routes=sorted(RULES))
    return gitmirror.serve(server, "cacheproxy", stop)


if __name__ == "__main__":
    sys.exit(main())
