#!/usr/bin/env python3
"""Host-local git mirror for the CI server's Firecracker guests. Stdlib only.

Why: every guest checks the repository out over the host's one internet link, which
tops out near 48 MB/s for all 70 VMs together. This keeps a bare mirror of the
repositories CI uses on the host and serves them to guests over the TAP network, so a
checkout (blobless depth 2, or the whole history) never crosses the WAN.

It speaks git's smart HTTP by running `git http-backend` (upload-pack only), so the
protocol, gzip bodies, partial clone filters and protocol v2 are git's own. What it adds:

  * freshness: before it answers a ref advertisement (`info/refs`, or a v2 `ls-refs`) it
    fetches from upstream when the mirror is older than `refresh_seconds`; concurrent
    requests share one fetch.
  * on-demand objects: a `want <oid>` the mirror does not have (a pull request's merge
    commit, a commit pushed a second ago) is fetched from upstream by that id before the
    request is served, so `git fetch origin $GITHUB_SHA` works for any commit GitHub does.
  * no pushes, no repositories that were not listed, no path outside the mirror root.
  * each job reads only its own repository: a request from a guest address is served only for the repository the
    scheduler minted that guest's runner for (`Callers`, the scheduler's callers.json); any other mirrored repository
    answers 404. With exactly one repository mirrored, a caller the lookup does not name is served as before (there
    is nothing else to leak, and a lookup failure must not fail every checkout); with two or more it gets 404.
  * upstream fetches use only an installation token of the CI GitHub App limited to the mirrored repositories and
    `contents: read`. Without App config the mirror refuses to start; it never uses a person's `gh` login.

Caching is never needed for correctness: a guest that cannot reach this service uses
GitHub directly (the guest agent only points git here when the service answers).

Which repositories: HOSTCACHE_GIT_REPOS (or --repos) when set; else, with --app-config, that config.json's
`git_mirror.repositories` (ci_runtime_config.py: default, its `repositories` each from GitHub); else the
loader's documented default. `GET /repositories.json` lists the repositories served, so a guest writes
insteadOf rules for exactly those (firecracker_guest_agent.py).
"""

import argparse
import base64
import concurrent.futures
import contextlib
import hashlib
import http.server
import json
import os
import re
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import zlib


def _sibling(name):
    """A module installed beside this file (libexec) or in the parent directory (the source tree). The unit runs
    `python3 -I`, which puts neither directory on sys.path."""
    import importlib.util

    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.path.join(here, name + ".py"), os.path.join(os.path.dirname(here), name + ".py")):
        if os.path.exists(candidate):
            break
    spec = importlib.util.spec_from_file_location(name, candidate)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_names = _sibling("ci_names")
# ci_runtime_config imports ci_names by name, which `python3 -I` cannot find on sys.path: give it the copy beside this file.
sys.modules.setdefault("ci_names", ci_names)
runtime_config = _sibling("ci_runtime_config")
# The host's names (its user's ci-server root, the settings file) as the installer wrote them beside this file in
# names.json; the defaults without one. There is no default repository: the mirror serves what it is told to.
NAMES = ci_names.installed(os.path.dirname(os.path.abspath(__file__)))
# Only the repositories listed are mirrored. A pattern (--repo-pattern) can admit more on first use, but is off by
# default: the mirror's App token covers only the listed repositories, so GitHub refuses a fetch of any other, and a
# mirror with a pattern counts as one with several repositories (an unknown caller gets 404).
REPO_PATH = re.compile(r"^/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(/.*)$")
OID = re.compile(r"^[0-9a-f]{40}$")
# Branches and tags are mirrored as refs; pull request merge commits arrive by object id.
REFSPECS = ("+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*")
ANCHOR_PREFIX = "refs/hostcache/fetched/"
SERVICE = "git-upload-pack"
GITHUB_UPSTREAM = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
REPOSITORY_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# How old the scheduler's callers.json may be before the mirror stops trusting it (the scheduler rewrites it at least
# every SCHED_CALLERS_HEARTBEAT_S, 15 s by default). A stale or missing lookup names no caller.
CALLERS_MAX_AGE_SECONDS = 120.0
# Request body caps: a guest must not exhaust the host's memory through the mirror. An upload-pack request is
# want/have lines (50 bytes each) and a few capabilities; even a long negotiation stays far below these. A body over
# the first, raw or chunked, or one that inflates past the second, is answered 413 before the mirror runs anything.
MAX_BODY_BYTES = 64 << 20
MAX_INFLATED_BYTES = 256 << 20


def log(event, **fields):
    print(json.dumps({"event": event, "t": round(time.time(), 3), **fields}, sort_keys=True), flush=True)


def pkt_lines(data):
    """Payload of each pkt-line in data; None stands for a flush, delimiter or response-end packet."""
    index = 0
    while index + 4 <= len(data):
        try:
            length = int(data[index : index + 4], 16)
        except ValueError:
            return
        if length < 4:
            yield None
            index += 4
            continue
        yield data[index + 4 : index + length]
        index += length


def request_wants(body):
    """(command, object ids wanted) of a git-upload-pack request body (v0/v1 or v2)."""
    command, wants = None, []
    for line in pkt_lines(body):
        if line is None:
            continue
        text = line.rstrip(b"\n").decode("latin-1")
        if text.startswith("command="):
            command = text[len("command=") :]
        elif text.startswith("want "):
            oid = text.split(" ")[1]
            if OID.match(oid):
                wants.append(oid)
    return command, wants


# Request lines that make an upload-pack answer depend on more than the immutable commits it names: what the client
# already has, ref names (whose targets move) and tags (which can be added later). Such a request is never cached.
UNCACHEABLE_PREFIXES = (b"have ", b"want-ref ", b"deepen-not ")


def cacheable_request(body):
    """True for a fetch from nothing: object ids wanted, no haves, nothing that names a ref or asks for tags. The
    answer to such a request is a function of its bytes, because the objects a commit id names never change."""
    wants = False
    for line in pkt_lines(body):
        if line is None:
            continue
        text = line.rstrip(b"\n")
        if text.startswith(UNCACHEABLE_PREFIXES) or text == b"include-tag":  # v2: one argument per line
            return False
        if text.startswith(b"want "):
            wants = True
            if b"include-tag" in text.split(b" ")[2:]:  # v0/v1: capabilities follow the first want's id
                return False
    return wants


class PackCache:
    """Upload-pack answers to identical fetches, kept on disk.

    Every CI job of a commit sends the same request (depth 1 or 2 of that commit, no haves), and building its
    ~180 MB shallow pack costs `git pack-objects` 15 s and 30 s of CPU each time: the objects are deltas against
    history the pack leaves out, so each must be inflated and compressed again. The first request for a key builds
    the answer into a file; concurrent identical requests wait for that one build (single-flight) and every later
    one is sent the file. Entries expire `ttl` seconds after their last use and the least recently used go first
    when the total passes `max_bytes`. The cache is never needed for correctness: a failed build serves the
    request without it."""

    def __init__(self, root, max_bytes, ttl, clock=time.time, wait=900.0):
        self.root = os.path.join(root, "pack-cache")
        self.wait = wait  # how long an identical request waits for the build under way
        self.max_bytes = max_bytes
        self.ttl = ttl
        self.clock = clock
        self.lock = threading.Condition()  # notified when a request starts waiting for another's build
        self.inflight = {}
        self.followers = 0  # requests that waited for another's build
        os.makedirs(self.root, exist_ok=True)
        for entry in os.listdir(self.root):  # a build cut short by a restart left only its temporary file
            if ".tmp" in entry:
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(self.root, entry))

    @property
    def enabled(self):
        return self.max_bytes > 0 and self.ttl > 0

    @staticmethod
    def key(name, query, protocol, body):
        digest = hashlib.sha256()
        for part in (name.encode(), query.encode(), (protocol or "").encode(), body):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
        return digest.hexdigest()

    def _paths(self, key):
        return os.path.join(self.root, key + ".pack"), os.path.join(self.root, key + ".json")

    def lookup(self, key):
        """(meta, open file) of a live entry, or None. A hit counts as a use, for expiry and eviction."""
        data, meta_path = self._paths(key)
        try:
            with open(meta_path) as handle:
                meta = json.load(handle)
            stream = open(data, "rb")
        except (OSError, ValueError):
            return None
        now = self.clock()
        if now - os.fstat(stream.fileno()).st_mtime > self.ttl:
            stream.close()
            return None
        with contextlib.suppress(OSError):
            os.utime(data, (now, now))
        return meta, stream

    def get_or_build(self, key, build):
        """(meta, open file, outcome) for key; outcome is "hit", "built" or "followed". `build(path)` writes the
        answer to path and returns its meta dict ({"status", "headers"}), raising when it could not. Only one build
        per key runs at a time: identical requests that arrive meanwhile wait for it."""
        found = self.lookup(key)
        if found:
            return found + ("hit",)
        with self.lock:
            pending = self.inflight.get(key)
            owner = pending is None
            if owner:
                pending = self.inflight[key] = concurrent.futures.Future()
            else:
                self.followers += 1
                self.lock.notify_all()
        if not owner:
            pending.result(timeout=self.wait)  # the owner's failure is ours too: the caller serves without the cache
            found = self.lookup(key)
            if not found:
                raise MirrorError("pack cache entry was evicted before it was read")
            return found + ("followed",)
        try:
            data, meta_path = self._paths(key)
            temporary = "%s.%d.%d.tmp" % (data, os.getpid(), threading.get_ident())
            try:
                meta = build(temporary)
                meta["bytes"] = os.path.getsize(temporary)
                with open(meta_path + ".tmp", "w") as handle:
                    json.dump(meta, handle)
                os.replace(meta_path + ".tmp", meta_path)
                os.replace(temporary, data)
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
            stream = open(data, "rb")  # held open: eviction may unlink it, the reader keeps its copy
            self.evict(keep=key if meta["bytes"] <= self.max_bytes else None)
            pending.set_result(None)
            return meta, stream, "built"
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self.lock:
                self.inflight.pop(key, None)

    def entries(self):
        """[(last use, bytes, key)] of the complete entries."""
        found = []
        for entry in os.listdir(self.root):
            if entry.endswith(".pack"):
                with contextlib.suppress(OSError):
                    status = os.stat(os.path.join(self.root, entry))
                    found.append((status.st_mtime, status.st_size, entry[: -len(".pack")]))
        return sorted(found)

    def remove(self, key):
        for path in self._paths(key):
            with contextlib.suppress(OSError):
                os.unlink(path)

    def evict(self, keep=None):
        """Drop expired entries, then the least recently used until the total fits max_bytes. `keep` (the entry just
        built) goes last; an entry larger than the whole cache is dropped once its reader has it open."""
        now = self.clock()
        live = []
        removed = 0
        for used, size, key in self.entries():
            if now - used > self.ttl:
                self.remove(key)
                removed += 1
            else:
                live.append((key == keep, used, size, key))
        live.sort()
        total = sum(size for _, _, size, _ in live)
        for _, _, size, key in live:
            if total <= self.max_bytes:
                break
            self.remove(key)
            removed += 1
            total -= size
        if removed:
            log("mirror_pack_cache_evicted", entries=removed, bytes=total)
        return total


class BodyTooLarge(Exception):
    """A request body, as sent or as inflated, past its cap: answered 413."""


class BadBody(Exception):
    """A request body whose framing cannot be read (a malformed length or chunk size): answered 400."""


def inflate(body, limit=None):
    """The gzip body inflated, refusing (BodyTooLarge) once it passes `limit` bytes instead of inflating it whole."""
    limit = MAX_INFLATED_BYTES if limit is None else limit
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        raw = inflater.decompress(body, limit + 1)
    except zlib.error as error:
        raise ValueError("invalid gzip body: %s" % error) from None
    if len(raw) > limit or inflater.unconsumed_tail:
        raise BodyTooLarge("gzip body inflates past %d bytes" % limit)
    if not inflater.eof:
        raise EOFError("Compressed file ended before the end-of-stream marker was reached")
    return raw


class MirrorError(Exception):
    pass


# A fetch by id from upstream gets these many seconds per try, each try on a new connection: a hung connection, not a
# slow answer, is what makes one take long. Together with the stops they stay under the 90 s after which a CI job drops
# a silent mirror.
FETCH_BY_ID_SECONDS = (30.0, 45.0)
# All of it, with the stops and the wait for a login token, which can be slow when GitHub is: a try gets less, or is not
# made, when that much is gone.
FETCH_BY_ID_TOTAL_SECONDS = 85.0
# A command cut off at its limit gets this long to stop by itself (git removes its lock files), then it is killed.
STOP_SECONDS = 3.0
KILL_WAIT_SECONDS = 1.0

# What git says when upstream answered and refused (an unknown commit, no access, an HTTP error): never tried again.
UPSTREAM_ANSWERED = re.compile(r"remote error: |not our ref|returned error: \d|RPC failed; HTTP \d|Authentication failed|could not read Username")
# What it says when the connection could not be made or broke.
CONNECTION_FAILED = re.compile(r"unable to access 'https?://|RPC failed; curl \d|early EOF|unexpected disconnect|hung up unexpectedly|expected flush after")


def connection_failed(stderr):
    """True when a failed fetch never got a whole answer from upstream, so a new connection may work."""
    return bool(CONNECTION_FAILED.search(stderr)) and not UPSTREAM_ANSWERED.search(stderr)


def safe_group(pid):
    """True when pid can only be a command started here; otherwise it is logged, and must not be signalled.

    Never convert it: a MagicMock turns into 1, and killpg(1) is kill(-1), which reaches every process of this user."""
    if type(pid) is int and pid > 1 and pid not in (os.getpid(), os.getpgrp()):
        return True
    log("mirror_signal_refused", pid=repr(pid))
    return False


def temporary_packs(group):
    """The half-written packs and indexes (objects/pack/tmp_*) the processes of this group have open, from /proc."""
    found = set()
    if not safe_group(group):
        return found
    with contextlib.suppress(OSError):
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with contextlib.suppress(OSError):  # a process that has just ended
                if os.getpgid(int(pid)) != group:
                    continue
                for fd in os.listdir("/proc/%s/fd" % pid):
                    with contextlib.suppress(OSError):
                        target = os.readlink("/proc/%s/fd/%s" % (pid, fd))
                        if "/objects/" in target and os.path.basename(target).startswith("tmp_"):
                            found.add(target)
    return found


class ProcessTrees:
    """Commands that are ended with everything they started.

    `git fetch` runs git-remote-https and git index-pack; ending only git leaves those running. Each command here leads
    a process group of its own, which is signalled as a whole. serve() signals only its own group when the service
    stops, so it also calls stop() here."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = set()
        self.stopping = False

    def run(self, argv, locks=(), timeout=None, **kwargs):
        """(exit code, stdout, stderr). Past `timeout` the whole group is ended and subprocess.TimeoutExpired raised,
        with the bytes of pack it had received as `pack_bytes`. `locks`: lock files to remove if it had to be killed."""
        with self.lock:
            if self.stopping:
                raise MirrorError("the mirror is stopping")
            process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **kwargs)
            self.running.add(process)
        try:
            out, err = process.communicate(timeout=timeout)
            return process.returncode, out, err
        except BaseException as error:
            error.pack_bytes = self._end(process, locks)
            raise
        finally:
            with self.lock:
                self.running.discard(process)

    def _end(self, process, locks):
        """End the group: SIGTERM, then SIGKILL for what is left. Returns the bytes of the temporary packs removed."""
        packs = temporary_packs(process.pid)  # git index-pack leaves its temporary pack behind on a signal
        if not self._signal(process, signal.SIGTERM, STOP_SECONDS):
            packs |= temporary_packs(process.pid)
            self._signal(process, signal.SIGKILL, KILL_WAIT_SECONDS)
            for path in locks:  # a killed git leaves the locks it held, and the next fetch would fail on them
                with contextlib.suppress(OSError):
                    os.unlink(path)
        size = 0
        for path in packs:
            with contextlib.suppress(OSError):
                size += os.path.getsize(path)
                os.unlink(path)
        process.stdout.close()
        process.stderr.close()
        return size

    @staticmethod
    def _signal(process, number, wait):
        """Signal the group; True once none of it is left (or it must not be signalled), False if some is after
        `wait` seconds."""
        deadline = time.monotonic() + wait
        group = process.pid
        if not safe_group(group):
            return True
        try:
            os.killpg(group, number)
            while True:
                process.poll()  # reaps the leader; the group lives on while a child does
                os.killpg(group, 0)
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)
        except ProcessLookupError:
            return True

    def stop(self):
        """The service is stopping: signal every running group, and start no more. Waits for nothing."""
        with self.lock:
            self.stopping = True
            for process in self.running:
                group = process.pid
                if process.returncode is None and safe_group(group):
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(group, signal.SIGTERM)


TREES = ProcessTrees()


def parse_callers(data):
    """(written_at, {address: entry}) of a callers.json document, or None when it is not one. Entries without a
    usable repository are dropped."""
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    written_at, listed = data.get("written_at"), data.get("callers")
    if type(written_at) not in (int, float) or not isinstance(listed, dict):
        return None
    callers = {}
    for address, entry in listed.items():
        if isinstance(address, str) and isinstance(entry, dict) and isinstance(entry.get("repository"), str) \
                and REPOSITORY_NAME.match(entry["repository"]):
            callers[address] = entry
    return float(written_at), callers


class Callers:
    """Which job's repository a guest address belongs to, from the scheduler's callers.json.

    Read afresh for every request (a few kilobytes): a cache keyed on the file's stat could keep an old parse when
    two rewrites share a timestamp, size and recycled inode. It answers (entry, why): `why` is "caller" with an
    entry, else "no_lookup" (no file, or not a callers document), "stale_lookup" (written more than max_age seconds
    ago, as while the scheduler is stopped) or "unknown_caller" (a fresh lookup without this address: a warm VM before
    its runner is minted, a torn-down VM's address, the host itself)."""

    def __init__(self, path, max_age=CALLERS_MAX_AGE_SECONDS, clock=time.time):
        self.path, self.max_age, self.clock = path, max_age, clock

    def _load(self):
        try:
            with open(self.path) as handle:
                return parse_callers(json.load(handle))
        except (OSError, ValueError, TypeError):
            return None

    def lookup(self, address):
        parsed = self._load() if self.path else None
        if parsed is None:
            return None, "no_lookup"
        written_at, callers = parsed
        if abs(self.clock() - written_at) > self.max_age:
            return None, "stale_lookup"
        entry = callers.get(address)
        return (entry, "caller") if entry is not None else (None, "unknown_caller")


class Mirror:
    """The on-disk mirrors and the single-flight upstream work around them."""

    def __init__(self, root, repos, refresh_seconds=3.0, token=None, git="git", clock=time.monotonic, run=None,
                 repo_pattern=None, upstream_template="https://github.com/{name}.git", refresh_wait=8.0, first_refresh_wait=900.0,
                 callers=None):
        self.callers = callers  # Callers, or None: no lookup, every caller is unknown
        self.refresh_wait = refresh_wait
        self.first_refresh_wait = first_refresh_wait
        self.fetch_by_id_seconds = FETCH_BY_ID_SECONDS
        self.root = os.path.abspath(root)
        self.repos = dict(repos)
        self.repo_pattern = re.compile(repo_pattern) if repo_pattern else None
        self.upstream_template = upstream_template
        self.refresh_seconds = refresh_seconds
        self.token = token  # () -> str | None; only used for https://github.com upstreams
        self.git = git
        self.clock = clock
        self.run = run or self._run
        self.locks = {name: threading.Lock() for name in self.repos}
        self.admit_lock = threading.Lock()
        self.configured = {}
        self.fetched_at = {}
        self.fetch_lock = threading.Lock()
        self.inflight = {}
        self.waiting = {}  # fetch-by-id key -> callers waiting for its owner's fetch, logged as its followers
        os.makedirs(os.path.join(self.root, "repos"), exist_ok=True)

    def known(self, name):
        """True for a configured repository, or one matching the pattern (which is then configured)."""
        if name in self.repos:
            return True
        if self.repo_pattern is None or not self.repo_pattern.fullmatch(name):
            return False
        with self.admit_lock:
            if name not in self.repos:
                self.locks[name] = threading.Lock()
                self.repos[name] = self.upstream_template.format(name=name)
        return True

    # -- who may read what

    def single_repository(self):
        """Exactly one repository can be served: the compatibility rule serves a caller the lookup does not name."""
        return len(self.repos) == 1 and self.repo_pattern is None

    def caller(self, address):
        return self.callers.lookup(address) if self.callers is not None else (None, "no_lookup")

    def authorize(self, name, address):
        """(may this address read repository `name`, why). Its own repository only, when the lookup names it; with
        no answer for it, every repository when exactly one is mirrored and none when two or more are."""
        entry, why = self.caller(address)
        if entry is not None:
            own = entry["repository"].lower() == name.lower()
            return own, why if own else "other_repository"
        if self.single_repository():
            return True, why + "_single_repository"
        return False, why

    def visible(self, address):
        """The mirrored repositories this address may read, for /repositories.json (the guest writes rules for them)."""
        return sorted(name for name in self.repos if self.authorize(name, address)[0])

    # -- paths and plumbing

    def path(self, name):
        if name not in self.repos:
            raise MirrorError("unknown repository")
        return os.path.join(self.root, "repos", name + ".git")

    def _run(self, argv, cwd=None, input=None, timeout=900, env=None, tree_locks=None):
        """env: extra variables for this one child (the upstream auth header), on top of the fixed environment.
        tree_locks: not None ends a command past its timeout with everything it started (ProcessTrees), and removes
        these lock files if that took a SIGKILL. Such a command gets no input."""
        extra = env or {}
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": self.root, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        env.update(extra)
        if tree_locks is not None:
            return TREES.run(argv, locks=tree_locks, timeout=timeout, cwd=cwd, env=env)
        done = subprocess.run(argv, cwd=cwd, input=input, capture_output=True, timeout=timeout, env=env)
        return done.returncode, done.stdout, done.stderr

    def _git(self, name, *args, input=None, timeout=900, auth=False, env=None, tree_locks=None):
        """auth: log in to the upstream. env: the variables of _auth_env, from a caller that has them already."""
        argv = [self.git, "--git-dir", self.path(name)] + list(args)
        env = self._auth_env(self.repos[name]) if auth else env
        extra = {"env": env} if env else {}
        if tree_locks is not None:
            extra["tree_locks"] = tree_locks
        return self.run(argv, input=input, timeout=timeout, **extra)

    def _auth_env(self, upstream):
        """The upstream auth header as GIT_CONFIG_* variables: never in argv, where /proc/<pid>/cmdline shows it to
        every local account."""
        if not (self.token and upstream.startswith("https://github.com/")):
            return {}
        token = self.token()
        if not token:
            return {}
        header = "AUTHORIZATION: basic " + base64.b64encode(("x-access-token:" + token).encode()).decode()
        return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader", "GIT_CONFIG_VALUE_0": header}

    # -- lifecycle

    SETTINGS = (
        ("uploadpack.allowFilter", "true"),
        ("uploadpack.allowAnySHA1InWant", "true"),
        ("http.receivepack", "false"),
        ("gc.auto", "0"),
        ("core.logAllRefUpdates", "false"),
        ("repack.writeBitmaps", "true"),
        ("pack.writeReverseIndex", "true"),
        ("fetch.unpackLimit", "1"),
    )

    def ensure(self, name):
        directory = self.path(name)
        with self.locks[name]:
            if self.configured.get(name):
                return
            if not os.path.isdir(os.path.join(directory, "objects")):
                os.makedirs(directory, exist_ok=True)
                code, _, err = self.run([self.git, "init", "--bare", "--quiet", "--initial-branch=main", directory])
                if code:
                    raise MirrorError("init failed: " + err.decode(errors="replace")[:200])
                log("mirror_created", repo=name)
            # Applied on every start, so a mirror made by an older version picks up settings changes.
            for key, value in (*self.SETTINGS, ("remote.origin.url", self.repos[name])):
                self.run([self.git, "--git-dir", directory, "config", key, value])
            # Never advertise ref-in-want: git 2.43's upload-pack answers a shallow fetch that uses it with its
            # `wanted-refs` and `shallow-info` sections in the wrong order, which every 2.43 client rejects
            # (CI's `git fetch --unshallow origin <sha> +refs/heads/main:...`). GitHub does not advertise it.
            self.run([self.git, "--git-dir", directory, "config", "--unset-all", "uploadpack.allowRefInWant"])
            self.configured[name] = True

    # -- freshness

    def refresh(self, name, max_age=None, wait=None):
        """Fetch branches and tags from upstream unless the mirror is younger than max_age.

        Concurrent callers share the fetch already under way. A caller waits for it at most `wait` seconds
        (default `refresh_wait`) and then serves what the mirror has: a slow or failing upstream makes refs a
        little stale, never a request fail. The fetch itself carries on in the background."""
        max_age = self.refresh_seconds if max_age is None else max_age
        wait = self.refresh_wait if wait is None else wait
        self.ensure(name)
        with self.fetch_lock:
            last = self.fetched_at.get(name)
            if last is not None and self.clock() - last < max_age:
                return
            pending = self.inflight.get(("refresh", name))
            if pending is None:
                pending = self.inflight[("refresh", name)] = concurrent.futures.Future()
                threading.Thread(target=self._refresh_now, args=(name, pending), daemon=True).start()
        empty = not self.has_refs(name)
        try:
            pending.result(timeout=self.first_refresh_wait if empty else wait)
        except concurrent.futures.TimeoutError:
            log("mirror_refresh_slow", repo=name, waited=wait)
        except Exception as error:  # upstream trouble: serve the refs already here
            log("mirror_refresh_failed", repo=name, error=str(error)[:300])
        if empty and not self.has_refs(name):
            # Serving an empty repository would let `git clone --depth 1` succeed and the job break later.
            raise MirrorError("the mirror has no refs yet (first fetch from upstream did not finish)")

    def has_refs(self, name):
        code, out, _ = self._git(name, "for-each-ref", "--count=1", "refs/heads/")
        return code == 0 and bool(out.strip())

    def _refresh_now(self, name, pending):
        started = self.clock()
        try:
            code, _, err = self._git(name, "fetch", "--quiet", "--no-tags", "--prune", "origin", *REFSPECS, auth=True)
            if code:
                raise MirrorError("fetch failed: " + err.decode(errors="replace")[-300:])
            with self.fetch_lock:
                self.fetched_at[name] = started
            log("mirror_refreshed", repo=name, seconds=round(self.clock() - started, 3))
            pending.set_result(None)
        except BaseException as error:
            pending.set_exception(error)
        finally:
            with self.fetch_lock:
                self.inflight.pop(("refresh", name), None)

    def missing(self, name, oids):
        if not oids:
            return []
        code, out, _ = self._git(name, "cat-file", "--batch-check", input=("\n".join(oids) + "\n").encode())
        if code:
            raise MirrorError("cat-file failed while checking mirror objects")
        return [line.split()[0].decode() for line in out.splitlines() if line.endswith(b" missing")]

    def ensure_objects(self, name, oids):
        """Make every object id in oids present, fetching the missing ones from upstream by id."""
        self.ensure(name)
        absent = self.missing(name, sorted(set(oids)))
        if not absent:
            return
        key = ("objects", name, tuple(absent))
        with self.fetch_lock:
            pending = self.inflight.get(key)
            owner = pending is None
            if owner:
                pending = self.inflight[key] = concurrent.futures.Future()
                self.waiting[key] = 0
            else:
                self.waiting[key] += 1
        if not owner:
            pending.result()  # the owner's failure is ours too; the owner always settles it, so this never hangs
            return
        try:
            # Another owner may have filled the mirror and left inflight since our first check.
            absent = self.missing(name, absent)
            if not absent:
                pending.set_result(None)
                return
            started = self.clock()
            tries = self._fetch_by_id(name, absent)
            with self.fetch_lock:
                followers = self.waiting.get(key, 0)
            log("mirror_fetched_objects", repo=name, count=len(absent), followers=followers, tries=tries,
                seconds=round(self.clock() - started, 3))
            pending.set_result(None)
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self.fetch_lock:
                self.inflight.pop(key, None)
                self.waiting.pop(key, None)

    def _fetch_by_id(self, name, oids):
        """Fetch these object ids from upstream; the number of tries it took, or MirrorError.

        A try that runs out of time or loses its connection is given up and made once more on a new connection: when
        one hung, others to GitHub worked. An answer that refuses (no such commit, no access) is final."""
        # Anchoring refs keep the objects reachable, so a repack never prunes them.
        refspecs = ["+%s:%s%s" % (oid, ANCHOR_PREFIX, oid) for oid in oids]
        locks = [os.path.join(self.path(name), entry + ".lock") for entry in ["shallow"] + [ANCHOR_PREFIX + oid for oid in oids]]
        began = self.clock()
        for attempt, limit in enumerate(self.fetch_by_id_seconds, 1):
            env = self._auth_env(self.repos[name])  # may ask GitHub for a new token: before the time left is counted
            started = self.clock()
            left = FETCH_BY_ID_TOTAL_SECONDS - (started - began) - STOP_SECONDS - KILL_WAIT_SECONDS
            if left <= 0:
                raise MirrorError("fetch by id failed: no time left for try %d after %d s" % (attempt, started - began))
            limit = min(limit, left)
            pack_bytes = None
            try:
                code, _, err = self._git(name, "fetch", "--quiet", "--no-tags", "origin", *refspecs, env=env,
                                         timeout=limit, tree_locks=locks)
            except subprocess.TimeoutExpired as error:
                # pack_bytes tells a hung connection (0) from a large fetch that was still receiving.
                reason, detail, pack_bytes = "timeout", "not finished after %g s" % limit, getattr(error, "pack_bytes", None)
            else:
                if not code:
                    return attempt
                reason, detail = "connection", err.decode(errors="replace")
                if not connection_failed(detail):
                    raise MirrorError("fetch by id failed: " + detail[-300:])
            log("mirror_fetch_gave_up", repo=name, count=len(oids), attempt=attempt, reason=reason,
                seconds=round(self.clock() - started, 3), pack_bytes=pack_bytes, error=detail[-300:])
        raise MirrorError("fetch by id failed after %d tries: %s" % (attempt, detail[-300:]))

    def pack_count(self, name):
        directory = os.path.join(self.path(name), "objects", "pack")
        return sum(1 for entry in os.listdir(directory) if entry.endswith(".pack")) if os.path.isdir(directory) else 0

    def repack(self, name):
        """One bitmapped pack, so a full-history fetch reuses it instead of recomputing.

        Runs at the lowest CPU and disk priority on a few threads: the mirror keeps answering from the packs it
        has while this builds the replacement, and a repack must never take the host from the VMs."""
        self.ensure(name)
        started = self.clock()
        priority = [tool for tool in (["nice", "-n", "19"], ["ionice", "-c", "3"]) if shutil.which(tool[0])]
        argv = [part for tool in priority for part in tool] + [self.git, "--git-dir", self.path(name), "-c", "pack.threads=4", "repack", "-a", "-d", "-b", "--quiet"]
        code, _, err = self.run(argv)
        if code:
            raise MirrorError("repack failed: " + err.decode(errors="replace")[-300:])
        log("mirror_repacked", repo=name, seconds=round(self.clock() - started, 3))

    def expire_anchors(self, name, keep_seconds):
        """Drop anchors for objects fetched by id more than keep_seconds ago."""
        directory = os.path.join(self.path(name), ANCHOR_PREFIX)
        cutoff = time.time() - keep_seconds
        removed = 0
        if os.path.isdir(directory):
            for entry in os.listdir(directory):
                full = os.path.join(directory, entry)
                if os.path.getmtime(full) < cutoff:
                    os.unlink(full)
                    removed += 1
        return removed


# HOSTCACHE_GIT_SLOW_FIRST_BYTE_SECONDS (0: off): a fetch whose first byte comes later than this logs
# mirror_slow_first_byte. CI jobs give up on a silent mirror at 90 s; the longest silence seen was about 55 s.
SLOW_FIRST_BYTE_SECONDS = 70.0

# HOSTCACHE_GIT_FAST_PACK (on; 0: off, git's defaults): git settings for the packs built to answer a request. A job
# reads its pack once, on this host, so build time matters more than size: no search for new deltas and the fastest
# compression. Only `git http-backend` gets them. A repack with them would store new objects without deltas.
FAST_PACK_SETTINGS = (("pack.window", "0"), ("pack.compression", "1"))


def add_git_config(env, settings):
    """Add (key, value) git settings to a child's environment as GIT_CONFIG_* variables, after any already there."""
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    for index, (key, value) in enumerate(settings, count):
        env["GIT_CONFIG_KEY_%d" % index], env["GIT_CONFIG_VALUE_%d" % index] = key, value
    env["GIT_CONFIG_COUNT"] = str(count + len(settings))


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hostcache-gitmirror"
    mirror = None  # set on the subclass made by make_server
    slots = None
    pack_cache = None  # PackCache, or None: every pack is built for its request
    clock = staticmethod(time.monotonic)
    slow_first_byte_seconds = SLOW_FIRST_BYTE_SECONDS  # 0: no mirror_slow_first_byte line
    fast_pack = True  # False: packs are built with git's defaults

    def log_message(self, format, *args):  # structured log lines replace the default
        return

    def parse_request(self):
        self.request_started = self.clock()  # the request line has just been read
        return super().parse_request()

    def _client_gone(self):
        """True when the client has already closed its end: an EOF (or a reset) waiting with no data before it. Never
        blocks, and data waiting means the client is still there. A first write into a closed connection still succeeds
        locally, so without this check a client that gave up would count as served."""
        try:
            if not _readable([self.connection]):
                return False
            timeout = self.connection.gettimeout()
            self.connection.settimeout(0)
            try:
                return self.connection.recv(1, socket.MSG_PEEK) == b""
            finally:
                self.connection.settimeout(timeout)
        except ConnectionResetError:
            return True
        except OSError:  # nothing to read after all, or another error the send will meet: not proof the client left
            return False

    def _log_served(self, name, rest, status, sent, code, cache, started, first_byte, stderr, size=None):
        """The mirror_served line; for an upload-pack answer it carries first_byte_s, the seconds from the request line
        to the first body byte (None when no byte was sent), and a mirror_slow_first_byte line follows when the client
        waited past slow_first_byte_seconds for it (or for the whole answer, when no byte came). An answer from the pack
        cache also carries its whole size and ended_early, true when less than that was sent: a broken download."""
        seconds = round(self.clock() - started, 3)
        fields = {}
        if rest == "/" + SERVICE:
            # A first byte counts only once a body byte got out: a client gone before it leaves none sent.
            fields["first_byte_s"] = None if first_byte is None or not sent else round(first_byte - started, 3)
        if size is not None:
            fields.update(size=size, ended_early=sent < size)
        log("mirror_served", repo=name, path=rest, status=status, bytes=sent, exit=code, caller=self.client_address[0],
            authorized=getattr(self, "authorized", None), cache=cache, seconds=seconds, stderr=stderr, **fields)
        if "first_byte_s" not in fields:
            return
        silence = seconds if fields["first_byte_s"] is None else fields["first_byte_s"]
        threshold = self.slow_first_byte_seconds
        if threshold and threshold > 0 and silence > threshold:
            log("mirror_slow_first_byte", repo=name, caller=self.client_address[0], cache=cache, bytes=sent,
                first_byte_s=fields["first_byte_s"], seconds=seconds, threshold_s=threshold)

    def _reply(self, status, body=b"", content_type="text/plain", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_body(self, limit=None):
        """The request body, at most `limit` bytes (MAX_BODY_BYTES): BodyTooLarge past it, BadBody for broken framing.
        A declared length past the cap is refused before a byte of the body is read."""
        limit = MAX_BODY_BYTES if limit is None else limit
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks, total = [], 0
            while True:
                line = self.rfile.readline(1024)
                try:
                    size = int(line.split(b";")[0].strip() or b"0", 16)
                except ValueError:
                    raise BadBody("invalid chunk size") from None
                if size < 0:
                    raise BadBody("invalid chunk size")
                if size == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                total += size
                if total > limit:
                    raise BodyTooLarge("chunked body past %d bytes" % limit)
                chunks.append(self.rfile.read(size))
                self.rfile.readline(1024)
            return b"".join(chunks)
        declared = (self.headers.get("Content-Length") or "0").strip()
        if not declared.isdigit():
            raise BadBody("invalid Content-Length")
        length = int(declared)
        if length > limit:
            raise BodyTooLarge("Content-Length %d past %d bytes" % (length, limit))
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        self._serve(None)

    def do_HEAD(self):
        self._reply(405, b"read only\n")

    def do_POST(self):
        try:
            body = self._read_body()
        except (BodyTooLarge, BadBody) as error:
            # The rest of the body is never read, so this connection cannot carry another request.
            self.close_connection = True
            too_large = isinstance(error, BodyTooLarge)
            log("mirror_body_refused", caller=self.client_address[0], reason=str(error)[:200])
            return self._reply(413 if too_large else 400, b"request body too large\n" if too_large else b"bad request body\n",
                               headers=(("Connection", "close"),))
        self._serve(body)

    def _serve(self, body):
        started = getattr(self, "request_started", None)
        started = self.clock() if started is None else started
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/healthz":
            return self._reply(200, b"ok\n")
        address = self.client_address[0]
        if parsed.path == "/repositories.json":
            body = json.dumps({"repositories": self.mirror.visible(address)}).encode()
            return self._reply(200, body, "application/json")
        # The `..` check is on the decoded path: `%2e%2e` is a `..` once unquoted, and the name below is taken from it.
        decoded = urllib.parse.unquote(parsed.path)
        match = REPO_PATH.match(decoded)
        if not match or ".." in decoded or ".." in parsed.path:
            return self._reply(404, b"not found\n")
        name, rest = match.group(1), match.group(2)
        # Before known(): a pattern must not admit a repository for a caller that may not read it. The answer is the
        # same 404 as for an unknown repository, so a guest cannot tell which other repositories are mirrored.
        allowed, why = self.mirror.authorize(name, address)
        if not allowed:
            log("mirror_refused", repo=name, caller=address, reason=why)
            return self._reply(404, b"unknown repository\n")
        if not self.mirror.known(name):
            return self._reply(404, b"unknown repository\n")
        self.authorized = why
        is_refs = rest == "/info/refs"
        is_pack = rest == "/" + SERVICE
        if not (is_refs and self.command == "GET" and "service=" + SERVICE in parsed.query) and not (is_pack and self.command == "POST"):
            return self._reply(403, b"upload-pack only\n")
        raw = body
        try:
            command, wants = "ls-refs" if is_refs else None, []
            if is_pack:
                if self.headers.get("Content-Encoding", "").lower() == "gzip":
                    try:
                        raw = inflate(body)
                    except BodyTooLarge as error:
                        log("mirror_body_refused", repo=name, caller=address, reason=str(error)[:200])
                        return self._reply(413, b"request body too large\n")
                command, wants = request_wants(raw)
            if is_refs or command == "ls-refs":
                self.mirror.refresh(name)
            elif wants:
                self.mirror.ensure(name)
                self.mirror.ensure_objects(name, wants)
        except (MirrorError, OSError, subprocess.SubprocessError, EOFError, ValueError) as error:
            log("mirror_prepare_failed", repo=name, error=str(error)[:300])
            return self._reply(502, ("mirror could not prepare the request: %s\n" % error).encode()[:500])
        self.mirror.ensure(name)
        cache = self.pack_cache
        if is_pack and cache is not None and cache.enabled and cacheable_request(raw):
            if self._serve_cached(cache, name, rest, parsed.query, body, raw, started):
                return
        with self.slots:
            self._run_backend(name, rest, parsed.query, body, started)

    def _serve_cached(self, cache, name, rest, query, body, raw, started):
        """Answer from the pack cache; False when the cache could not produce the answer (a failed or unwritable
        build, an entry evicted before it was read) and nothing has been sent, so the caller serves it directly."""
        key = cache.key(name, query, self.headers.get("Git-Protocol"), raw)

        def build(path):
            with self.slots:
                return self._backend_to_file(name, rest, query, body, path)

        try:
            meta, stream, outcome = cache.get_or_build(key, build)
        except Exception as error:  # the cache is an optimization: any failure serves the request directly
            log("mirror_pack_cache_bypassed", repo=name, key=key[:16], error=str(error)[:300])
            return False
        sent, first_byte = 0, None
        try:
            size = os.fstat(stream.fileno()).st_size
            if self._client_gone():
                raise ConnectionResetError("client closed before the answer")
            self.send_response(meta["status"])
            for header, value in meta["headers"]:
                if header.lower() not in ("content-length", "transfer-encoding"):
                    self.send_header(header, value)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self.wfile.flush()
            if size:
                first_byte = self.clock()  # the body goes to the socket from here
                sent = self.connection.sendfile(stream)
        except (ConnectionError, TimeoutError) as error:
            self.close_connection = True
            # sendfile leaves the file at the bytes it sent, except when its first write fails: it then reads a block to
            # retry with send(), which fails too and leaves the file past bytes that never went out.
            retried = isinstance(error.__context__, socket._GiveupOnSendfile)
            sent = stream.tell() if first_byte is not None and not retried else 0
        finally:
            stream.close()
        self._log_served(name, rest, meta["status"], sent, 0, outcome, started, first_byte, "", size)
        return True

    def _start_backend(self, name, rest, query, body):
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "GIT_PROJECT_ROOT": os.path.join(self.mirror.root, "repos"),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": "/%s.git%s" % (name, rest),
            "REQUEST_METHOD": self.command,
            "QUERY_STRING": query,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "REMOTE_ADDR": self.client_address[0],
            "GIT_CONFIG_NOSYSTEM": "1",
            "HOME": self.mirror.root,
        }
        if body is not None:
            env["CONTENT_LENGTH"] = str(len(body))
        if self.headers.get("Content-Encoding"):
            env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
        if self.headers.get("Git-Protocol"):
            env["GIT_PROTOCOL"] = self.headers["Git-Protocol"]
            env["HTTP_GIT_PROTOCOL"] = self.headers["Git-Protocol"]
        if self.fast_pack:
            add_git_config(env, FAST_PACK_SETTINGS)
        process = subprocess.Popen([self.mirror.git, "http-backend"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        feeder = threading.Thread(target=self._feed, args=(process, body), daemon=True)
        feeder.start()
        status, headers = 200, []
        for line in iter(process.stdout.readline, b""):
            line = line.rstrip(b"\r\n")
            if not line:
                break
            key, _, value = line.decode("latin-1").partition(":")
            if key.lower() == "status":
                status = int(value.split()[0])
            else:
                headers.append((key, value.strip()))
        return process, feeder, status, headers

    def _backend_to_file(self, name, rest, query, body, path):
        """Run the backend into path; its meta, or MirrorError unless it answered 200 and exited 0 (so a pack cut
        short is never kept)."""
        process, feeder, status, headers = self._start_backend(name, rest, query, body)
        try:
            with open(path, "wb") as out:
                shutil.copyfileobj(process.stdout, out, 1 << 20)
        except BaseException:
            process.kill()
            raise
        finally:
            process.stdout.close()
            feeder.join(5)
            code = process.wait()
            stderr = process.stderr.read()[-300:]
            process.stderr.close()
        if code or status != 200:
            raise MirrorError("backend answered %d, exit %d: %s" % (status, code, stderr.decode(errors="replace")))
        return {"status": status, "headers": headers}

    def _run_backend(self, name, rest, query, body, started):
        process, feeder, status, headers = self._start_backend(name, rest, query, body)
        sent, first_byte = 0, None
        try:
            # Inside the try: a client gone before the headers stops the backend and still gets its mirror_served line.
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = process.stdout.read1(1 << 20)
                if not chunk:
                    break
                if first_byte is None:
                    if self._client_gone():
                        raise ConnectionResetError("client closed before the first byte")
                    first_byte = self.clock()
                self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                sent += len(chunk)
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            process.kill()
            self.close_connection = True
        finally:
            process.stdout.close()
            feeder.join(5)
            code = process.wait()
            stderr = process.stderr.read()[-300:]
            process.stderr.close()
        self._log_served(name, rest, status, sent, code, "none", started, first_byte,
                         stderr.decode(errors="replace") if code else "")

    @staticmethod
    def _feed(process, body):
        try:
            if body:
                process.stdin.write(body)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass



class QuietServerMixin:
    def handle_error(self, request, client_address):
        """A client that goes away mid-transfer (git and pnpm abort requests) is not an error worth a traceback."""
        error = sys.exc_info()[1]
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            super().handle_error(request, client_address)

DRAIN_SECONDS = 120.0  # HOSTCACHE_DRAIN_SECONDS; the unit's TimeoutStopSec must stay above it


class _CountsRequests:
    """Handler half of DrainingServerMixin: the connection is idle only while it waits for a request line.

    It goes idle only when nothing has arrived, and claims the connection again before it reads: until the claim, a
    request that arrives is still in the kernel, where drain() sees it."""

    def _sent(self):
        """True when the next request has begun to arrive (read ahead into rfile, or in the kernel); never blocks."""
        timeout = self.connection.gettimeout()
        self.connection.settimeout(0)
        try:
            return bool(self.rfile.peek(1))
        except OSError:
            return False
        finally:
            self.connection.settimeout(timeout)

    def handle_one_request(self):
        if not self._sent():
            self.server._connection_idle(self.request)
            if not _readable([self.request], self.connection.gettimeout()):
                self.close_connection = True  # what BaseHTTPRequestHandler does when its read times out
                return
            self.server._claim(self.request)
        self._counted = False
        try:
            super().handle_one_request()
        finally:
            if self._counted and self.server._request_finished():
                self.close_connection = True  # stopping: no further request on this connection

    def parse_request(self):
        self._counted = True
        return super().parse_request()


def _readable(sockets, timeout=0):
    """The sockets with data (or an EOF) waiting in the kernel, after up to `timeout` seconds (None: until one has).
    poll, unlike select, takes any descriptor number. A socket poll cannot take counts as readable: its read finds out."""
    poller, by_fd = select.poll(), {}
    for sock in sockets:
        try:
            poller.register(sock, select.POLLIN)
            by_fd[sock.fileno()] = sock
        except (OSError, ValueError, TypeError, AttributeError):
            return [sock]
    wait = -1 if timeout is None else int(timeout * 1000)
    return [by_fd[fd] for fd, events in poller.poll(wait) if fd in by_fd and events & (select.POLLIN | select.POLLHUP | select.POLLERR)]


class DrainingServerMixin:
    """Lets a stop finish the requests in flight instead of cutting them; every host service's Server uses it.

    A connection counts as in flight from its accept until its handler waits for a request line with nothing sent, and
    again from that request's line to its last byte. A keep-alive connection waiting with nothing sent is idle: the process
    exits without waiting for it, and the client's next request opens a new connection, which is refused, so the client
    uses its fallback."""

    def __init__(self, server_address, handler, *args, **kwargs):
        self._drain = threading.Condition()
        self._busy = 0  # connections in flight
        self._idle = set()  # connections whose handler waits for a request line
        self._draining = False
        self._finished_draining = 0
        super().__init__(server_address, type(handler.__name__, (_CountsRequests, handler), {}), *args, **kwargs)

    def process_request(self, request, client_address):
        with self._drain:
            self._busy += 1  # from the accept: a request may already be on its way to a thread that has not read it
        super().process_request(request, client_address)

    def _connection_idle(self, request):
        with self._drain:
            if request in self._idle or (self._draining and _readable([request])):
                return  # while draining, a connection whose next request has arrived stays in flight
            self._idle.add(request)
            self._busy -= 1
            self._drain.notify_all()

    def _claim(self, request):
        with self._drain:  # drain() may have claimed it already, on seeing its request arrive
            if request in self._idle:
                self._idle.discard(request)
                self._busy += 1

    def _request_finished(self):
        """True when the server is draining."""
        with self._drain:
            if self._draining:
                self._finished_draining += 1
            return self._draining

    def shutdown_request(self, request):
        with self._drain:  # every accepted connection ends here, whether its thread ran or not
            if request in self._idle:
                self._idle.discard(request)
            else:
                self._busy -= 1
            self._drain.notify_all()
        super().shutdown_request(request)

    def stop_accepting(self):
        """Close the listening socket, so a new connection is refused. Call after serve_forever returns.

        Connections the kernel accepted before that are answered rather than reset."""
        with self._drain:
            self._draining = True
        self.socket.setblocking(False)
        while True:
            try:
                request, address = self.get_request()
            except OSError:
                break
            request.setblocking(True)
            try:
                self.process_request(request, address)
            except Exception:  # a thread that cannot start must not end the drain of the others
                self.shutdown_request(request)
        self.socket.close()

    def drain(self, seconds):
        """Wait up to `seconds` for the requests in flight: (requests finished while draining, connections still in flight).

        An idle connection whose next request reaches the kernel before the end counts as in flight from then on."""
        deadline = time.monotonic() + seconds
        with self._drain:
            while True:
                for request in _readable(list(self._idle)):
                    self._idle.discard(request)
                    self._busy += 1
                left = deadline - time.monotonic()
                if not self._busy or left <= 0:
                    return self._finished_draining, self._busy
                self._drain.wait(min(left, 0.05))  # also looks at the idle connections again


def drain_seconds(env=None):
    return float((env or os.environ).get("HOSTCACHE_DRAIN_SECONDS", DRAIN_SECONDS))


def serve(server, name, stop, seconds=None, poll_interval=0.5):
    """Serve until SIGTERM (systemctl stop or restart), then drain the requests in flight and return 0.

    `stop` is set as serving ends, so background threads (maintain, housekeeping) stop at their next check."""
    seconds = drain_seconds() if seconds is None else seconds
    # The handler runs on this thread, inside serve_forever, which shutdown() waits for: shut down from another thread.
    signal.signal(signal.SIGTERM, lambda signum, frame: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever(poll_interval)  # shutdown() takes effect within one poll
    finally:
        stop.set()
    started = time.monotonic()
    server.stop_accepting()
    log(name + "_draining", drain_seconds=seconds)
    drained, cut = server.drain(seconds)
    log(name + "_stopped", drained=drained, cut=cut, seconds=round(time.monotonic() - started, 3))
    TREES.stop()  # a fetch by id runs in a group of its own, which the signal below does not reach
    if os.getpgrp() == os.getpid():  # systemd made this process its group leader: end the git commands it started
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a repack or fetch removes its temporary files on SIGTERM;
        os.killpg(0, signal.SIGTERM)                   # KillMode=mixed would SIGKILL them only at TimeoutStopSec
    return 0


class Server(DrainingServerMixin, QuietServerMixin, socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


def slow_first_byte_seconds(env=None):
    return float((env if env is not None else os.environ).get("HOSTCACHE_GIT_SLOW_FIRST_BYTE_SECONDS", SLOW_FIRST_BYTE_SECONDS))


def fast_pack_enabled(env=None):
    return int((env if env is not None else os.environ).get("HOSTCACHE_GIT_FAST_PACK", "1")) != 0


def make_server(address, mirror, concurrent_packs=32, pack_cache=None, slow_first_byte=None, fast_pack=None):
    handler = type("BoundHandler", (Handler,), {"mirror": mirror, "slots": threading.BoundedSemaphore(concurrent_packs),
                                                "pack_cache": pack_cache,
                                                "slow_first_byte_seconds": slow_first_byte_seconds() if slow_first_byte is None else slow_first_byte,
                                                "fast_pack": fast_pack_enabled() if fast_pack is None else fast_pack})
    return Server(address, handler)


def github_upstreams(repos):
    """owner/name of every mirrored repository whose upstream is GitHub: the only ones the token is sent to."""
    return sorted({match.group(1) for match in (GITHUB_UPSTREAM.match(url) for url in repos.values()) if match})


def github_app_token(github_app, repos, module=None):
    """Installation tokens minted from the CI pool's GitHub App, each limited to the mirrored GitHub repositories and
    `contents: read` (the App needs its Contents: read permission). The installation is the first repository's, so
    the mirrored repositories must share one installation (one owner)."""
    module = module or _sibling("github_app")
    names = github_upstreams(repos)
    minted = module.AppToken(github_app, names[0] if names else sorted(repos)[0], repositories=names,
                             permissions={"contents": "read"})
    return minted.get


def app_settings(config_path):
    """The config.json's `github_app` block, or (None, why) when the mirror cannot use it."""
    if not config_path:
        return None, "no_app_config"
    try:
        with open(config_path) as handle:
            app = json.load(handle).get("github_app")
    except (OSError, ValueError, AttributeError):
        return None, "app_config_unreadable"
    if not isinstance(app, dict) or not app.get("app_id") or not app.get("private_key_path"):
        return None, "no_github_app"
    return app, None


class NoRepositories(ValueError):
    """Nothing names a repository to mirror. There is no default one."""

    code = "no_repositories"


def configured_repos(explicit, app_config):
    """{owner/name: upstream}: explicit JSON when given, else the config.json's git_mirror.repositories (or its
    repositories, from GitHub). Raises NoRepositories when neither names one: there is no default repository.

    The config is read for repository names only: a per-repository key this copy of ci_runtime_config.py does not
    know, or a policy value the scheduler would refuse, is the scheduler's to refuse; the mirror serves and logs the
    unknown keys once, at start."""
    if explicit:
        repos = json.loads(explicit)
        if not isinstance(repos, dict) or not repos:
            raise NoRepositories("--repos (HOSTCACHE_GIT_REPOS) must be a nonempty JSON object {owner/name: upstream url}")
        return repos
    if app_config:
        raw = runtime_config.read(app_config)
        ignored = runtime_config.unknown_repository_keys(raw)
        if ignored:
            log("config_repository_keys_ignored", keys=ignored, app_config=app_config,
                detail="per-repository keys this mirror does not know; it reads only the repository names")
        return runtime_config.git_mirror(raw, lenient=True)
    raise NoRepositories("no repositories to mirror: give --repos (HOSTCACHE_GIT_REPOS) or --app-config "
                         "(HOSTCACHE_GITHUB_APP_CONFIG) with a config.json that lists repositories")


def maintain(mirror, stop, idle_refresh, repack_seconds, anchor_seconds, pack_limit=12):
    """Keep the mirrors warm while no guest is asking, and compact them when fetches have left many packs.

    A fresh start repacks nothing: the mirror serves from the packs it has, and a repack is only worth its
    cost once `pack_limit` packs have piled up and `repack_seconds` have passed since the last one."""
    last_repack = {}
    while not stop.wait(idle_refresh):
        for name in list(mirror.repos):
            if stop.is_set():  # the service is stopping; a refresh or repack already running finishes or is ended by serve()
                break
            try:
                mirror.refresh(name, max_age=idle_refresh, wait=idle_refresh)
                now = time.monotonic()
                last_repack.setdefault(name, now)
                if now - last_repack[name] >= repack_seconds and mirror.pack_count(name) > pack_limit:
                    mirror.repack(name)
                    mirror.expire_anchors(name, anchor_seconds)
                    last_repack[name] = time.monotonic()
            except Exception as error:  # upstream trouble must not stop the server
                log("mirror_maintenance_failed", repo=name, error=str(error)[:300])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=os.environ.get("HOSTCACHE_GIT_ROOT", "/var/lib/ci-hostcache/git"))
    parser.add_argument("--listen", default=os.environ.get("HOSTCACHE_GIT_LISTEN", "172.31.250.1:8801"))
    parser.add_argument("--repos", default=os.environ.get("HOSTCACHE_GIT_REPOS", ""), help="JSON {owner/name: upstream url} (default: --app-config's git_mirror.repositories, else its repositories; there is no default repository)")
    parser.add_argument("--repo-pattern", default=os.environ.get("HOSTCACHE_GIT_REPO_PATTERN", ""), help="regular expression for further owner/name repositories to mirror on first use (default: none)")
    parser.add_argument("--refresh-seconds", type=float, default=float(os.environ.get("HOSTCACHE_GIT_REFRESH_SECONDS", "3")))
    parser.add_argument("--refresh-wait-seconds", type=float, default=float(os.environ.get("HOSTCACHE_GIT_REFRESH_WAIT_SECONDS", "8")))
    parser.add_argument("--idle-refresh-seconds", type=float, default=float(os.environ.get("HOSTCACHE_GIT_IDLE_REFRESH_SECONDS", "30")))
    parser.add_argument("--repack-seconds", type=float, default=float(os.environ.get("HOSTCACHE_GIT_REPACK_SECONDS", "21600")))
    parser.add_argument("--anchor-days", type=float, default=float(os.environ.get("HOSTCACHE_GIT_ANCHOR_DAYS", "14")))
    parser.add_argument("--pack-cache-max-gib", type=float, default=float(os.environ.get("HOSTCACHE_GIT_PACK_CACHE_MAX_GIB", "10")), help="disk for cached upload-pack answers to identical fetches (0: no cache)")
    parser.add_argument("--pack-cache-ttl-seconds", type=float, default=float(os.environ.get("HOSTCACHE_GIT_PACK_CACHE_TTL_SECONDS", "7200")), help="a cached answer unused this long is dropped (0: no cache)")
    parser.add_argument("--app-config", default=os.environ.get("HOSTCACHE_GITHUB_APP_CONFIG", ""), help="the pool's config.json (required): upstream fetches use its GitHub App, with a token limited to the mirrored repositories and contents:read")
    parser.add_argument("--callers", default=os.environ.get("HOSTCACHE_GIT_CALLERS_FILE", ""), help="the scheduler's callers.json (default: sched/callers.json beside --app-config)")
    parser.add_argument("--callers-max-age-seconds", type=float, default=float(os.environ.get("HOSTCACHE_GIT_CALLERS_MAX_AGE_SECONDS", str(CALLERS_MAX_AGE_SECONDS))))
    args = parser.parse_args(argv)
    host, _, port = args.listen.rpartition(":")
    app, why = app_settings(args.app_config)
    if app is None:
        # Never fall back to a person's credential (`gh auth token`): its reach is everything that person can read.
        log("gitmirror_refused_start", reason=why, app_config=args.app_config or None,
            fix="set HOSTCACHE_GITHUB_APP_CONFIG in %s to the pool's config.json, which needs a github_app block" % NAMES.hostcache_env_file)
        print("gitmirror: refusing to start (%s): set HOSTCACHE_GITHUB_APP_CONFIG to the pool's config.json with a github_app block; "
              "the mirror fetches only with the CI GitHub App's contents:read token" % why, file=sys.stderr, flush=True)
        return 2
    try:
        repos = configured_repos(args.repos, args.app_config)
    except ValueError as error:  # NoRepositories, the config's own refusals (RuntimeConfigError) and bad --repos JSON
        reason = getattr(error, "code", "invalid_repos")
        log("gitmirror_refused_start", reason=reason, error=str(error),
            fix="list the repositories in the config.json HOSTCACHE_GITHUB_APP_CONFIG names (repositories or "
                "git_mirror.repositories), or set HOSTCACHE_GIT_REPOS in %s" % NAMES.hostcache_env_file)
        print("gitmirror: refusing to start (%s): %s" % (reason, error), file=sys.stderr, flush=True)
        return 2
    token = github_app_token(app, repos)
    callers_path = args.callers or os.path.join(os.path.dirname(os.path.abspath(args.app_config)), "sched", "callers.json")
    callers = Callers(callers_path, max_age=args.callers_max_age_seconds)
    mirror = Mirror(args.root, repos, args.refresh_seconds, token=token, repo_pattern=args.repo_pattern, refresh_wait=args.refresh_wait_seconds,
                    callers=callers)
    if args.repo_pattern:
        log("gitmirror_pattern_counts_as_many", pattern=args.repo_pattern,
            detail="a caller the lookup does not name gets 404; repositories the pattern admits are outside the App token's scope")
    pack_cache = PackCache(mirror.root, int(args.pack_cache_max_gib * (1 << 30)), args.pack_cache_ttl_seconds)
    server = make_server((host, int(port)), mirror, pack_cache=pack_cache)
    stop = threading.Event()
    threading.Thread(target=maintain, args=(mirror, stop, args.idle_refresh_seconds, args.repack_seconds, args.anchor_days * 86400), daemon=True).start()
    log("gitmirror_listening", listen=args.listen, root=mirror.root, repos=sorted(mirror.repos), callers=callers_path,
        token_repositories=github_upstreams(repos), single_repository=mirror.single_repository(),
        pack_cache_max_bytes=pack_cache.max_bytes, pack_cache_ttl_seconds=pack_cache.ttl)
    return serve(server, "gitmirror", stop)


if __name__ == "__main__":
    sys.exit(main())
