#!/usr/bin/env python3
"""Host-local Turborepo remote cache for the CI server's guests. Stdlib only.

Turbo replays a task's recorded outputs (a zstd tarball) when the task's hash was seen before, from
`.turbo/cache` on the same machine or from a remote cache over HTTP. A fresh VM has no `.turbo/cache`, so
every package build, lint and typecheck either runs or crosses the host's one internet link to Vercel's
cache. This serves Turbo's remote cache API from the host's disk instead:

  GET  /v8/artifacts/status        {"status": "enabled"}
  GET  /v8/artifacts/<hash>        the artifact (200) or a miss (404); HEAD answers the same without the body
  PUT  /v8/artifacts/<hash>        store the artifact (Content-Length required, as Vercel's API requires)
  POST /v8/artifacts/events        cache analytics: accepted and dropped

Artifacts are files named by Turbo's task hash, a hash of everything the task reads, so a file never needs
invalidating, only evicting (unused for the ttl, then least recently used over the cap). Each one is stored
with the SHA-256 of the bytes that were received, and it is read back against that digest before it is
served: a file that rotted, was cut short or was replaced on disk is deleted and answered as a miss, so Turbo
runs the task and uploads a good artifact. A PUT whose body is shorter than its Content-Length stores nothing.
`x-artifact-duration` and `x-artifact-tag` (Turbo's HMAC when `remoteCache.signature` is on) are kept and
returned verbatim.

Every entry belongs to one repository and one ref scope, keyed (repository id, scope, task hash), the way the Actions
cache keys GitHub's entries. A guest is identified by its source address through the scheduler's caller lookup
(`sched/callers.json`, read with gitmirror.Callers; fcd's firewall stops a guest from using another slot's address):

  * its scope is "<event>:<head_branch>" from the lookup. Only a `push` to the repository's default branch writes the
    default-branch scope ("push:<default>"); a `pull_request` job from a branch named like the default branch writes
    "pull_request:main", which no other job reads. The default branch comes from this service's settings
    (--default-branch, --default-branches), never from the lookup or a branch name alone.
  * a PUT writes only the caller's own scope. A GET or HEAD reads the caller's own scope, then its repository's
    default-branch scope. Nothing is shared across repositories or between two non-default scopes.
  * a caller the lookup names whose event or branch GitHub has not reported yet reads the default-branch scope only and
    cannot write (403). A caller the lookup does not name (no file, a stale file, a warm VM before its job, the host
    itself), or names without a repository id, misses on every read and cannot write (403). Turbo treats both as a miss
    and runs the task.

Entries from before the scoping (the unscoped `artifacts` table) cannot be traced to a repository or ref, so the first
start of this version drops that table and deletes their files: a one-time cold cache. The bearer token and team slug
are still accepted whatever they are and never logged: they are placeholders, not credentials.

Caching is never needed for correctness: a guest uses this service only if it answers when its runner starts,
otherwise Turbo keeps its own configuration, and Turbo treats an unreachable cache as a miss.
"""

import argparse
import hashlib
import http.server
import importlib.util
import json
import os
import re
import secrets
import shutil
import socketserver
import sqlite3
import sys
import threading
import time
import urllib.parse

# Every copy between a socket, a file and the digest moves this much at a time (as cacheproxy.py does): a request
# holds a few blocks whatever the artifact's size, because glibc keeps a freed larger block in the thread's own malloc arena.
CHUNK = 1 << 16
MAX_JSON = 1 << 20
HASH = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
ARTIFACT = re.compile(r"/v8/artifacts/([^/]+)\Z")
DURATION = re.compile(r"[0-9]{1,12}\Z")
TAG = re.compile(r"[A-Za-z0-9+/=_.:-]{1,512}\Z")




def _sibling(name):
    """A module installed beside this file (libexec: the installer copies gitmirror.py there) or beside it in the source
    tree. The unit runs `python3 -I`, which keeps this directory off sys.path."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    spec = importlib.util.spec_from_file_location("hostcache_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gitmirror = _sibling("gitmirror")  # Callers (the scheduler's callers.json) and the drain on stop, shared by every host service
# The scheduler's callers.json under the host's ci-server root, from the names the installer wrote beside these
# services (gitmirror.NAMES).
DEFAULT_CALLERS = gitmirror.NAMES.root + "/sched/callers.json"
EVENT = re.compile(r"[a-z_]{1,64}\Z")


def log(event, **fields):
    print(json.dumps({"event": event, "t": round(time.time(), 3), **fields}, sort_keys=True), flush=True)


def copy_exact(source, target, length, digest):
    """`length` bytes from source to target, hashed on the way. A source that ends first is an error: nothing short is stored."""
    remaining = length
    while remaining:
        chunk = source.read(min(CHUNK, remaining))
        if not chunk:
            raise EOFError("client closed before the declared length")
        target.write(chunk)
        digest.update(chunk)
        remaining -= len(chunk)


def sha256_of(handle):
    digest = hashlib.sha256()
    buffer = bytearray(CHUNK)
    view = memoryview(buffer)
    while True:
        count = handle.readinto(buffer)
        if not count:
            return digest.hexdigest()
        digest.update(view[:count])


def entry_name(repository_id, scope, name):
    """The file (and index key) of task hash `name` in one repository's scope: the same hash in two scopes is two entries."""
    return hashlib.sha256(("%d\n%s\n%s" % (repository_id, scope, name)).encode()).hexdigest()


class Access:
    """What one caller may do: read `reads` (its own scope first), write `write` (or nothing), and why."""

    def __init__(self, why, repository_id=None, reads=(), write=None):
        self.why, self.repository_id, self.reads, self.write = why, repository_id, tuple(reads), write


class Scopes:
    """A guest address -> its Access, from the scheduler's caller lookup and the configured default branches."""

    def __init__(self, callers, default_branch="main", default_branches=None):
        self.callers = callers  # gitmirror.Callers, or None: no lookup, every caller is unknown
        self.default_branch = default_branch
        self.default_branches = {name.lower(): branch for name, branch in (default_branches or {}).items()}

    def default_scope(self, repository):
        return "push:" + self.default_branches.get(repository.lower(), self.default_branch)

    def access(self, address):
        entry, why = self.callers.lookup(address) if self.callers is not None else (None, "no_lookup")
        if entry is None:
            return Access(why)
        repository_id = entry.get("repository_id")
        if type(repository_id) is not int:
            return Access("no_repository_id")
        default = self.default_scope(entry["repository"])
        event, branch = entry.get("event"), entry.get("head_branch")
        if not (isinstance(event, str) and EVENT.match(event) and isinstance(branch, str) and 0 < len(branch) <= 255
                and "\0" not in branch):
            return Access("ref_unknown", repository_id, [default])
        # Only a push names the branch the code is on; any other event (a pull request's head branch, a merge queue's
        # temporary branch, a schedule) gets a scope of its own even when its branch is called like the default.
        own = "%s:%s" % (event, branch)
        return Access("caller", repository_id, [own] if own == default else [own, default], own)


class Store:
    """Artifacts as files, their scope, size, digest, duration and tag in SQLite; evicted by least recent use.

    An artifact's `name` is its entry_name: the file under artifacts/ and the index's key."""

    def __init__(self, root, max_bytes=50 << 30, ttl_seconds=7 * 86400, partial_seconds=3600, clock=time.time):
        self.root = os.path.abspath(root)
        self.max_bytes, self.ttl, self.partial_seconds, self.clock = max_bytes, ttl_seconds, partial_seconds, clock
        self.lock = threading.RLock()
        self.artifacts = os.path.join(self.root, "artifacts")
        self.partial = os.path.join(self.root, "partial")
        for directory in (self.artifacts, self.partial):
            os.makedirs(directory, exist_ok=True)
        self.index = os.path.join(self.root, "index.sqlite3")
        try:
            self.db = self.open_index()
        except sqlite3.OperationalError:
            raise  # busy, unwritable, out of space: not a sign the index is bad
        except sqlite3.DatabaseError as error:
            # The index is the record of what each file must contain. Without it nothing on disk can be trusted, and the cache
            # is disposable: start empty rather than crash-loop (which would leave every job on Vercel).
            log("index_unreadable", error=str(error)[:200])
            self.reset()
            self.db = self.open_index()
        with self.lock:
            self.sweep_files()
            for name in os.listdir(self.partial):  # no upload is in flight yet
                os.unlink(os.path.join(self.partial, name))

    def open_index(self):
        db = sqlite3.connect(self.index, check_same_thread=False, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS entries (name TEXT PRIMARY KEY, repository_id INTEGER NOT NULL, scope TEXT NOT NULL,"
                " hash TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, duration TEXT, tag TEXT, created REAL NOT NULL,"
                " accessed REAL NOT NULL)"
            )
            db.execute("SELECT COUNT(*) FROM entries").fetchone()
            # Entries stored before the scoping have no repository or ref to prove where they came from: never served. Their
            # files go in the sweep that follows (files the index does not record are deleted).
            legacy = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone()[0]
            if legacy:
                count = db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
                db.execute("DROP TABLE artifacts")
                log("unscoped_entries_dropped", entries=count)
        except sqlite3.DatabaseError:
            db.close()
            raise
        return db

    def reset(self):
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(self.index + suffix):
                os.unlink(self.index + suffix)
        for directory in (self.artifacts, self.partial):
            shutil.rmtree(directory, ignore_errors=True)
            os.makedirs(directory, exist_ok=True)

    def path(self, name):
        return os.path.join(self.artifacts, name)

    # -- writing

    def put(self, repository_id, scope, hash_, stream, length, duration=None, tag=None):
        """Store exactly `length` bytes from stream as task hash `hash_` in one repository's scope, replacing any earlier
        one there. Returns the SHA-256."""
        name = entry_name(repository_id, scope, hash_)
        partial = os.path.join(self.partial, "%s.%s" % (name, secrets.token_hex(8)))
        digest = hashlib.sha256()
        try:
            with open(partial, "wb") as handle:
                copy_exact(stream, handle, length, digest)
            now = self.clock()
            with self.lock:
                os.replace(partial, self.path(name))
                self.db.execute(
                    "INSERT OR REPLACE INTO entries (name, repository_id, scope, hash, size, sha256, duration, tag, created, accessed)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (name, repository_id, scope, hash_, length, digest.hexdigest(), duration, tag, now, now),
                )
        except BaseException:
            if os.path.exists(partial):
                os.unlink(partial)
            raise
        return digest.hexdigest()

    # -- reading

    def open(self, name):
        """(open file, size, duration, tag) of artifact `name` if its bytes still match the digest recorded when they were
        received, else None. A file that does not match is deleted: the next PUT for the hash starts clean."""
        with self.lock:
            row = self.db.execute("SELECT size, sha256, duration, tag FROM entries WHERE name=?", (name,)).fetchone()
            if row is None:
                return None
            try:
                handle = open(self.path(name), "rb", buffering=0)
            except FileNotFoundError:
                self.drop(name, row[1])
                return None
            self.db.execute("UPDATE entries SET accessed=? WHERE name=?", (self.clock(), name))
        try:
            if sha256_of(handle) != row[1]:
                log("artifact_corrupt", hash=name, size=row[0])
                self.drop(name, row[1])
                handle.close()
                return None
            handle.seek(0)
        except BaseException:
            handle.close()
            raise
        return handle, row[0], row[2], row[3]

    # -- housekeeping

    def drop(self, name, sha256):
        """Delete artifact `name` as recorded with `sha256`. A newer upload under the same name is left alone."""
        with self.lock:
            if self.db.execute("DELETE FROM entries WHERE name=? AND sha256=?", (name, sha256)).rowcount:
                try:
                    os.unlink(self.path(name))
                except FileNotFoundError:
                    pass

    def total_bytes(self):
        with self.lock:
            return self.db.execute("SELECT COALESCE(SUM(size),0) FROM entries").fetchone()[0]

    def sweep_files(self):
        """Files nothing records (a crash between the rename and the index) and records of files that are gone."""
        with self.lock:
            known = {row[0] for row in self.db.execute("SELECT name FROM entries")}
            present = set(os.listdir(self.artifacts))
            for name in present - known:
                os.unlink(self.path(name))
            for name in known - present:
                self.db.execute("DELETE FROM entries WHERE name=?", (name,))

    def evict(self):
        """Unfinished uploads past partial_seconds, orphans, artifacts unused for the ttl, then least recently used
        until under 90% of the cap. Returns how many artifacts went for age or size."""
        now = self.clock()
        with self.lock:
            for name in os.listdir(self.partial):
                path = os.path.join(self.partial, name)
                try:
                    if os.path.getmtime(path) < now - self.partial_seconds:
                        os.unlink(path)
                except FileNotFoundError:  # the upload finished and moved it since the listing
                    pass
            self.sweep_files()
            removed = 0
            for name, sha256 in self.db.execute("SELECT name, sha256 FROM entries WHERE accessed<?", (now - self.ttl,)).fetchall():
                self.drop(name, sha256)
                removed += 1
            total = self.total_bytes()
            if total <= self.max_bytes:
                return removed
            for name, sha256, size in self.db.execute("SELECT name, sha256, size FROM entries ORDER BY accessed ASC").fetchall():
                if total <= self.max_bytes * 0.9:
                    break
                self.drop(name, sha256)
                total -= size
                removed += 1
            return removed


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hostcache-turbo-cache"
    store = None
    scopes = None  # Scopes; None: every caller is unknown
    max_entry_bytes = 4 << 30
    min_free_bytes = 10 << 30

    def log_message(self, format, *args):
        return

    # -- helpers

    def _send(self, status, body=b"", content_type="application/json", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, document):
        self._send(status, json.dumps(document).encode())

    def _refuse(self, status, message):
        """An answer sent without reading the request's body: the connection cannot be reused."""
        self.close_connection = True
        self._send(status, (message + "\n").encode(), "text/plain")

    def _name(self, path):
        match = ARTIFACT.fullmatch(path)
        if not match:
            return None
        if not HASH.fullmatch(match.group(1)):
            self._refuse(400, "bad artifact hash")
            return False
        return match.group(1)

    def _access(self):
        return self.scopes.access(self.client_address[0]) if self.scopes is not None else Access("no_lookup")

    # -- routes

    def do_GET(self):
        self._read()

    def do_HEAD(self):
        self._read()

    def _read(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/healthz":
            return self._json(200, {"ok": True, "bytes": self.store.total_bytes()})
        if path == "/v8/artifacts/status":
            return self._json(200, {"status": "enabled"})
        name = self._name(path)
        if name is None:
            return self._send(404, b"not found\n", "text/plain")
        if name is False:
            return
        access, found, scope = self._access(), None, None
        for scope in access.reads:
            found = self.store.open(entry_name(access.repository_id, scope, name))
            if found is not None:
                break
        if self.command == "GET":
            log("artifact_get", hash=name, hit=found is not None, scope=scope if found is not None else None,
                caller=self.client_address[0], access=access.why)
        if found is None:
            return self._send(404, b'{"error":"artifact not found"}')
        handle, size, duration, tag = found
        with handle:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            if duration:
                self.send_header("x-artifact-duration", duration)
            if tag:
                self.send_header("x-artifact-tag", tag)
            self.end_headers()
            if self.command == "HEAD":
                return
            self.wfile.flush()
            try:
                self.connection.sendfile(handle, 0, size)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path != "/v8/artifacts/events":
            return self._refuse(404, "not found")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._refuse(400, "bad Content-Length")
        if length > MAX_JSON:
            return self._refuse(413, "body too large")
        self.rfile.read(length)
        self._json(200, {})

    def do_PUT(self):
        name = self._name(urllib.parse.urlsplit(self.path).path)
        if name is None:
            return self._refuse(404, "not found")
        if name is False:
            return
        access = self._access()
        if access.write is None:
            # Turbo prints a warning for a refused upload and carries on: the task already ran.
            log("artifact_put_refused", hash=name, caller=self.client_address[0], access=access.why)
            self.close_connection = True  # the body is not read
            return self._json(403, {"error": {"code": "forbidden", "message": "this job cannot write the cache (%s)" % access.why}})
        declared = self.headers.get("Content-Length")
        if declared is None:
            return self._refuse(411, "Content-Length required")
        try:
            length = int(declared)
        except ValueError:
            return self._refuse(400, "bad Content-Length")
        if length < 0:
            return self._refuse(400, "bad Content-Length")
        if length > self.max_entry_bytes:
            return self._refuse(413, "artifact too large")
        if shutil.disk_usage(self.store.root).free - length < self.min_free_bytes:
            return self._refuse(507, "cache disk is nearly full")
        duration, tag = self.headers.get("x-artifact-duration", ""), self.headers.get("x-artifact-tag", "")
        try:
            self.store.put(access.repository_id, access.write, name, self.rfile, length, duration if DURATION.fullmatch(duration) else None,
                           tag if TAG.fullmatch(tag) else None)
        except (EOFError, ConnectionError, TimeoutError):
            return self._refuse(400, "body shorter than Content-Length")
        except OSError as error:
            log("artifact_put_failed", hash=name, error=str(error)[:200])
            return self._refuse(507, "cannot store the artifact")
        log("artifact_put", hash=name, bytes=length, scope=access.write, caller=self.client_address[0])
        self._json(202, {"urls": ["/v8/artifacts/" + name]})


class QuietServerMixin:
    def handle_error(self, request, client_address):
        """A client that goes away mid-transfer is not an error worth a traceback."""
        error = sys.exc_info()[1]
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            super().handle_error(request, client_address)


class Server(gitmirror.DrainingServerMixin, QuietServerMixin, socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


def make_server(address, store, scopes=None, idle_seconds=None, max_entry_bytes=4 << 30, min_free_bytes=10 << 30):
    """`scopes`: who may read and write what (Scopes); None refuses every write and misses every read.
    `idle_seconds`: a guest that is destroyed mid-session never closes its keep-alive connections, and each one would
    hold a thread (and the malloc arena that thread owns) for as long as the service runs."""
    attributes = {"store": store, "scopes": scopes, "timeout": idle_seconds, "max_entry_bytes": max_entry_bytes,
                  "min_free_bytes": min_free_bytes}
    return Server(address, type("BoundHandler", (Handler,), attributes))


def housekeeping(store, stop, interval):
    while not stop.wait(interval):
        try:
            removed = store.evict()
            if removed:
                log("artifacts_evicted", entries=removed, bytes=store.total_bytes())
        except Exception as error:  # a failed sweep must not stop the service
            log("artifacts_evict_failed", error=str(error)[:200])


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    env = os.environ.get
    parser.add_argument("--root", default=env("HOSTCACHE_TURBO_ROOT", "/var/lib/ci-hostcache/turbo"))
    parser.add_argument("--listen", default=env("HOSTCACHE_TURBO_LISTEN", "172.31.250.1:8804"))
    parser.add_argument("--max-gib", type=float, default=float(env("HOSTCACHE_TURBO_MAX_GIB", "50")))
    parser.add_argument("--ttl-days", type=float, default=float(env("HOSTCACHE_TURBO_TTL_DAYS", "7")))
    parser.add_argument("--max-entry-mib", type=float, default=float(env("HOSTCACHE_TURBO_MAX_ENTRY_MIB", "4096")))
    parser.add_argument("--min-free-gib", type=float, default=float(env("HOSTCACHE_TURBO_MIN_FREE_GIB", "10")))
    parser.add_argument("--partial-seconds", type=float, default=float(env("HOSTCACHE_TURBO_PARTIAL_SECONDS", "3600")))
    parser.add_argument("--sweep-seconds", type=float, default=float(env("HOSTCACHE_TURBO_SWEEP_SECONDS", "300")))
    parser.add_argument("--idle-seconds", type=float, default=float(env("HOSTCACHE_TURBO_IDLE_SECONDS", "300")))
    parser.add_argument("--callers", default=default_callers_path(os.environ),
                        help="the scheduler's callers.json (default: HOSTCACHE_TURBO_CALLERS_FILE, else the git mirror's, else "
                             "sched/callers.json beside HOSTCACHE_GITHUB_APP_CONFIG, else %s)" % DEFAULT_CALLERS)
    parser.add_argument("--callers-max-age-seconds", type=float,
                        default=float(env("HOSTCACHE_TURBO_CALLERS_MAX_AGE_SECONDS", str(gitmirror.CALLERS_MAX_AGE_SECONDS))))
    parser.add_argument("--default-branch", default=env("HOSTCACHE_TURBO_DEFAULT_BRANCH", "main"),
                        help="every repository's default branch, unless --default-branches names it")
    parser.add_argument("--default-branches", type=default_branches, default=env("HOSTCACHE_TURBO_DEFAULT_BRANCHES", "{}"),
                        help='JSON {"owner/name": "branch"} for repositories whose default branch is not --default-branch')
    return parser


def default_callers_path(env):
    explicit = env.get("HOSTCACHE_TURBO_CALLERS_FILE") or env.get("HOSTCACHE_GIT_CALLERS_FILE")
    if explicit:
        return explicit
    app_config = env.get("HOSTCACHE_GITHUB_APP_CONFIG")
    if app_config:
        return os.path.join(os.path.dirname(os.path.abspath(app_config)), "sched", "callers.json")
    return DEFAULT_CALLERS


def default_branches(raw):
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not v for k, v in value.items()):
        raise argparse.ArgumentTypeError('expected JSON {"owner/name": "branch"}')
    return value


def main(argv=None):
    args = build_parser().parse_args(argv)
    store = Store(args.root, max_bytes=int(args.max_gib * (1 << 30)), ttl_seconds=args.ttl_days * 86400, partial_seconds=args.partial_seconds)
    host, _, port = args.listen.rpartition(":")
    callers = gitmirror.Callers(args.callers, max_age=args.callers_max_age_seconds)
    scopes = Scopes(callers, args.default_branch, args.default_branches)
    server = make_server((host, int(port)), store, scopes, idle_seconds=args.idle_seconds, max_entry_bytes=int(args.max_entry_mib * (1 << 20)),
                         min_free_bytes=int(args.min_free_gib * (1 << 30)))
    stop = threading.Event()
    threading.Thread(target=housekeeping, args=(store, stop, args.sweep_seconds), daemon=True).start()
    log("turbo_cache_listening", listen=args.listen, root=store.root, max_gib=args.max_gib, callers=args.callers,
        default_branch=args.default_branch, default_branches=args.default_branches)
    return gitmirror.serve(server, "turbo_cache", stop)


if __name__ == "__main__":
    sys.exit(main())
