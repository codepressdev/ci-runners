#!/usr/bin/env python3
"""Host-local GitHub Actions cache service for the CI server's guests. Stdlib only.

`actions/cache` (and everything built on it: setup-node `cache:`, setup-uv, rust-cache) talks to
GitHub's cache service v2 (Twirp over HTTP, blobs in Azure). Across the host's one internet link
that is the largest load CI puts on it. This serves the same protocol from the host's disk:

  CreateCacheEntry / FinalizeCacheEntryUpload / GetCacheEntryDownloadURL   (Twirp JSON)
  PUT  /_blob/<upload>   Azure "Put Blob", "Put Block" and "Put Block List" (what the toolkit's
                         BlockBlobClient.uploadFile sends)
  GET  /_blob/<entry>    ranged, sendfile-backed download

and keeps GitHub's rules: an entry is immutable, belongs to one repository and one ref scope, and
is readable by the scopes in the job's runtime token (`ac` claim: the job's ref with write, the
default branch with read). The runtime token is verified, not trusted: RS256 against GitHub's JWKS,
issuer, repository id.

Caching is never needed for correctness. A lookup this service cannot answer is passed to GitHub's
real service (so entries that only GitHub has still hit), any other Twirp service (artifacts) is
forwarded untouched, and a client that cannot reach this service uses GitHub directly.

Entries that only GitHub has are pulled through: GitHub decides, per token, whether the job may read the
entry and hands back its blob URL; this service downloads that blob once (concurrent jobs share the
download, each following it as it arrives) and serves every later job that GitHub also authorizes from
disk. Authorization stays GitHub's, never a guess about which scope the entry lives in.
"""

import argparse
import base64
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

CACHE_SERVICE = "github.actions.results.api.v1.CacheService"
TWIRP = re.compile(r"^/twirp/([A-Za-z0-9_.]+)/([A-Za-z0-9_]+)$")
JWKS_URL = "https://token.actions.githubusercontent.com/.well-known/jwks"
ISSUER = "https://token.actions.githubusercontent.com"
UPSTREAM = "https://results-receiver.actions.githubusercontent.com/"
SHA256_DIGESTINFO = bytes.fromhex("3031300d060960864801650304020105000420")
READ, WRITE = 1, 2
MAX_JSON = 1 << 20
CHUNK = 1 << 20
# Upload caps: one guest must not fill the host's disk or memory through the cache. An entry, however it is
# uploaded (one Put Blob, or blocks and a block list), never holds more than MAX_ENTRY_BYTES: GitHub's own per-entry
# limit, which actions/cache already enforces before it uploads. A request past a cap is answered 413 before anything is
# written. A block list is a few ids per block: MAX_BLOCK_LIST bounds its XML.
MAX_ENTRY_BYTES = 10 << 30
MAX_BLOCK_LIST = 4 << 20
# How far ahead of the bytes being sent a download asks the kernel to read a blob. sendfile alone reads a cold file in the
# device's readahead windows (128 KiB here), one disk round trip at a time, so a blob that left the page cache is served at
# window / latency: 8 MB/s measured on the busy NVMe, against 100 MB/s when the same read has many windows in flight.
READAHEAD = 32 << 20
SEGMENT = 4 << 20


def log(event, **fields):
    print(json.dumps({"event": event, "t": round(time.time(), 3), **fields}, sort_keys=True), flush=True)


# ------------------------------------------------------------------------- tokens


class TooLarge(Exception):
    """A request or an upload past its cap: answered 413, with nothing written."""


def declared_length(value):
    """A Content-Length header's value as an int: absent is 0; negative or not a number is ValueError."""
    value = (value or "0").strip()
    if not value.isdigit():
        raise ValueError("invalid Content-Length")
    return int(value)


class TokenError(Exception):
    pass


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def rsa_verify_rs256(modulus, exponent, message, signature):
    """RSASSA-PKCS1-v1_5 with SHA-256: the signature raised to e must be the padded digest."""
    n, e = int.from_bytes(modulus, "big"), int.from_bytes(exponent, "big")
    size = (n.bit_length() + 7) // 8
    if len(signature) != size or size < 64:
        return False
    padded = pow(int.from_bytes(signature, "big"), e, n).to_bytes(size, "big")
    digest = hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(SHA256_DIGESTINFO) - len(digest) - 3) + b"\x00" + SHA256_DIGESTINFO + digest
    return hmac.compare_digest(padded, expected)


def fetch_jwks(url=JWKS_URL, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


class TokenVerifier:
    """Verifies the Actions runtime token (a JWT GitHub signs) and returns its claims.

    A token's repository is served when its id is in `repositories` (--repository-ids), or when the scheduler's
    caller lookup (`callers`, a gitmirror.Callers of sched/callers.json) gives the calling guest address that
    repository id: the scheduler mints runners only for config.json's `repositories`, so every configured
    repository's jobs are served without a list of ids kept by hand, each from its own guest only."""

    def __init__(self, repositories, jwks=fetch_jwks, clock=time.time, exp_leeway=6 * 3600, jwks_ttl=3600, refresh_gap=60,
                 callers=None):
        self.repositories = {str(item) for item in repositories}
        self.callers = callers
        self.jwks, self.clock = jwks, clock
        self.exp_leeway, self.jwks_ttl, self.refresh_gap = exp_leeway, jwks_ttl, refresh_gap
        self.keys, self.loaded, self.attempted = {}, None, None
        self.lock = threading.Lock()
        self.verified = {}

    def _key(self, kid):
        with self.lock:
            now = self.clock()
            stale = self.loaded is None or now - self.loaded > self.jwks_ttl
            if (kid not in self.keys or stale) and (self.attempted is None or now - self.attempted >= self.refresh_gap):
                self.attempted = now
                try:
                    document = self.jwks()
                    self.keys = {key["kid"]: key for key in document["keys"] if key.get("kty") == "RSA" and "kid" in key}
                    self.loaded = now
                except Exception as error:  # keep serving with the keys already known
                    log("jwks_refresh_failed", error=str(error)[:200])
            return self.keys.get(kid)

    def served(self, repository_id, address):
        """(is this repository id served for this caller, whether only through the caller lookup)."""
        if repository_id in self.repositories:
            return True, False
        if self.callers is None or address is None:
            return False, False
        entry, _why = self.callers.lookup(address)
        return entry is not None and str(entry.get("repository_id")) == repository_id, True

    def claims(self, token, address=None):
        now = self.clock()
        cached = self.verified.get(token)
        if cached and cached[1] > now and cached[2] in (None, address):
            return cached[0]
        try:
            header_b64, payload_b64, signature_b64 = token.split(".")
            header = json.loads(b64url_decode(header_b64))
            claims = json.loads(b64url_decode(payload_b64))
            signature = b64url_decode(signature_b64)
        except (ValueError, TypeError):
            raise TokenError("malformed token") from None
        if header.get("alg") != "RS256":
            raise TokenError("unsupported algorithm")
        key = self._key(header.get("kid"))
        if key is None:
            raise TokenError("unknown signing key")
        if not rsa_verify_rs256(b64url_decode(key["n"]), b64url_decode(key["e"]), (header_b64 + "." + payload_b64).encode(), signature):
            raise TokenError("bad signature")
        if claims.get("iss") != ISSUER:
            raise TokenError("wrong issuer")
        if now > float(claims.get("exp", 0)) + self.exp_leeway or now < float(claims.get("nbf", 0)) - 600:
            raise TokenError("token not valid now")
        served, by_caller = self.served(str(claims.get("repository_id")), address)
        if not served:
            raise TokenError("repository not served")
        try:
            scopes = [(item["Scope"], int(item["Permission"])) for item in json.loads(claims["ac"])]
        except (KeyError, ValueError, TypeError):
            raise TokenError("no cache scopes") from None
        claims = {"repository": str(claims["repository_id"]), "scopes": scopes, "run": claims.get("run_id"),
                  "workflow": str(claims.get("job_workflow_ref", ""))[:120]}
        if len(self.verified) > 4096:
            self.verified.clear()
        # A token served only through the caller lookup is remembered for its own guest address alone.
        self.verified[token] = (claims, now + 300, address if by_caller else None)
        return claims


# ------------------------------------------------------------------------- store


class Store:
    """Entries in SQLite, blobs as files; immutable once ready, evicted by least recent use."""

    def __init__(self, root, max_bytes=150 << 30, ttl_seconds=7 * 86400, reserve_seconds=3600, clock=time.time):
        self.root = os.path.abspath(root)
        self.max_bytes, self.ttl, self.reserve_seconds, self.clock = max_bytes, ttl_seconds, reserve_seconds, clock
        for sub in ("blobs", "uploads"):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)
        self.db = sqlite3.connect(os.path.join(self.root, "index.sqlite3"), check_same_thread=False, isolation_level=None)
        self.lock = threading.RLock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS entries (id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, scope TEXT NOT NULL,"
                " key TEXT NOT NULL, version TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,"
                " upload TEXT UNIQUE, created REAL NOT NULL, accessed REAL NOT NULL, UNIQUE(repo, scope, key, version))"
            )
        secret_path = os.path.join(self.root, "secret")
        if not os.path.exists(secret_path):
            fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(secrets.token_hex(32))
        with open(secret_path) as handle:
            self.secret = handle.read().strip().encode()

    def blob_path(self, entry_id):
        return os.path.join(self.root, "blobs", str(entry_id))

    def upload_dir(self, upload):
        return os.path.join(self.root, "uploads", upload)

    # -- writing

    def reserve(self, repo, scope, key, version):
        """A new, unfinished entry (its upload token), or None when this scope already has the entry."""
        now = self.clock()
        with self.lock:
            row = self.db.execute("SELECT state, created FROM entries WHERE repo=? AND scope=? AND key=? AND version=?", (repo, scope, key, version)).fetchone()
            if row is not None:
                if row[0] == "reserved" and now - row[1] > self.reserve_seconds:
                    self.drop_where("repo=? AND scope=? AND key=? AND version=?", (repo, scope, key, version))
                else:
                    return None
            upload = secrets.token_hex(16)
            self.db.execute("INSERT INTO entries (repo, scope, key, version, state, upload, created, accessed) VALUES (?,?,?,?,?,?,?,?)",
                            (repo, scope, key, version, "reserved", upload, now, now))
            os.makedirs(self.upload_dir(upload), exist_ok=True)
            return upload

    def reserved(self, upload):
        with self.lock:
            return self.db.execute("SELECT id FROM entries WHERE upload=? AND state='reserved'", (upload,)).fetchone()

    def put_blob(self, upload, stream, length, limit=MAX_ENTRY_BYTES):
        """Azure Put Blob: the whole archive in one request. TooLarge, before anything is written, past `limit`."""
        row = self.reserved(upload)
        if row is None:
            raise KeyError(upload)
        if length < 0 or length > limit:
            raise TooLarge("blob of %d bytes past the entry cap of %d" % (length, limit))
        path = self.blob_path(row[0]) + ".partial"
        with open(path, "wb") as handle:
            copy_exact(stream, handle, length)
        return path

    def put_block(self, upload, block_id, stream, length, limit=MAX_ENTRY_BYTES):
        """Azure Put Block. TooLarge, before anything is written, when the entry's blocks would pass `limit`."""
        if self.reserved(upload) is None:
            raise KeyError(upload)
        path = os.path.join(self.upload_dir(upload), hashlib.sha1(block_id.encode()).hexdigest())
        if length < 0 or self.uploaded_bytes(upload, besides=path) + length > limit:
            raise TooLarge("block of %d bytes would take the entry past its cap of %d" % (length, limit))
        with open(path, "wb") as handle:
            copy_exact(stream, handle, length)

    def uploaded_bytes(self, upload, besides=None):
        """The bytes of the upload's blocks on disk, leaving out `besides` (a block about to be replaced)."""
        total = 0
        with os.scandir(self.upload_dir(upload)) as entries:
            for entry in entries:
                if entry.path != besides and entry.is_file():
                    total += entry.stat().st_size
        return total

    def put_block_list(self, upload, block_ids, limit=MAX_ENTRY_BYTES):
        """Azure Put Block List: concatenate the listed blocks, in order, into the partial blob. A list may name a block
        more than once, so its total is checked against `limit` (TooLarge) before the partial blob is written."""
        row = self.reserved(upload)
        if row is None:
            raise KeyError(upload)
        blocks, total = [], 0
        for block_id in block_ids:
            block = os.path.join(self.upload_dir(upload), hashlib.sha1(block_id.encode()).hexdigest())
            if not os.path.exists(block):
                raise ValueError("unknown block " + block_id)
            total += os.path.getsize(block)
            if total > limit:
                raise TooLarge("block list past the entry cap of %d bytes" % limit)
            blocks.append(block)
        partial = self.blob_path(row[0]) + ".partial"
        with open(partial, "wb") as target:
            for block in blocks:
                with open(block, "rb") as source:
                    shutil.copyfileobj(source, target, CHUNK)
        shutil.rmtree(self.upload_dir(upload), ignore_errors=True)

    def finalize(self, repo, scope, key, version, size):
        """Mark the reserved entry ready if its uploaded bytes are exactly `size`; returns the entry id."""
        with self.lock:
            row = self.db.execute("SELECT id, upload FROM entries WHERE repo=? AND scope=? AND key=? AND version=? AND state='reserved'", (repo, scope, key, version)).fetchone()
            if row is None:
                return None
            partial = self.blob_path(row[0]) + ".partial"
            if not os.path.exists(partial) or os.path.getsize(partial) != size:
                return None
            os.replace(partial, self.blob_path(row[0]))
            self.db.execute("UPDATE entries SET state='ready', size=?, upload=NULL, accessed=? WHERE id=?", (size, self.clock(), row[0]))
            shutil.rmtree(self.upload_dir(row[1]), ignore_errors=True)
            return row[0]

    # -- reading

    def lookup(self, repo, scopes, key, restore_keys, version):
        """GitHub's rule: the exact key in the readable scopes (job's own ref first), then each restore
        key as a prefix, newest first. Returns (entry id, matched key) or None."""
        readable = [scope for scope, permission in scopes if permission & READ]
        if not readable:
            return None
        with self.lock:
            for index, candidate in enumerate([key] + list(restore_keys)):
                rows = self.db.execute(
                    "SELECT id, key, scope, created FROM entries WHERE repo=? AND version=? AND state='ready' AND scope IN (%s) AND %s"
                    % (",".join("?" * len(readable)), "key=?" if index == 0 else "substr(key,1,?)=?"),
                    (repo, version, *readable, *((candidate,) if index == 0 else (len(candidate), candidate))),
                ).fetchall()
                if rows:
                    rows.sort(key=lambda row: (readable.index(row[2]), -row[3]))
                    self.db.execute("UPDATE entries SET accessed=? WHERE id=?", (self.clock(), rows[0][0]))
                    return rows[0][0], rows[0][1]
        return None

    POOL_REPO, POOL_SCOPE = "-", "upstream"

    def pool_claim(self, ident):
        """(entry id, state, created) for a blob GitHub holds, creating a 'filling' entry when new."""
        now = self.clock()
        with self.lock:
            row = self.db.execute("SELECT id, state FROM entries WHERE repo=? AND scope=? AND key=? AND version=''", (self.POOL_REPO, self.POOL_SCOPE, ident)).fetchone()
            if row is not None:
                self.db.execute("UPDATE entries SET accessed=? WHERE id=?", (now, row[0]))
                return row[0], row[1], False
            self.db.execute("INSERT INTO entries (repo, scope, key, version, state, created, accessed) VALUES (?,?,?,'','filling',?,?)", (self.POOL_REPO, self.POOL_SCOPE, ident, now, now))
            return self.db.execute("SELECT last_insert_rowid()").fetchone()[0], "filling", True

    def pool_ready(self, entry_id, size):
        with self.lock:
            os.replace(self.blob_path(entry_id) + ".partial", self.blob_path(entry_id))
            self.db.execute("UPDATE entries SET state='ready', size=?, accessed=? WHERE id=?", (size, self.clock(), entry_id))

    def pool_fail(self, entry_id):
        self.drop_where("id=?", (entry_id,))

    def entry_state(self, entry_id):
        with self.lock:
            row = self.db.execute("SELECT state FROM entries WHERE id=?", (entry_id,)).fetchone()
        return row[0] if row else None

    def sign_download(self, entry_id, lifetime=3600):
        expires = int(self.clock()) + lifetime
        mac = hmac.new(self.secret, ("get:%d:%d" % (entry_id, expires)).encode(), hashlib.sha256).hexdigest()[:40]
        return "%d.%d.%s" % (entry_id, expires, mac)

    def verify_download(self, token):
        """The entry id a genuine, unexpired download link names, else None."""
        try:
            entry_id, expires, mac = token.split(".")
            wanted = hmac.new(self.secret, ("get:%s:%s" % (entry_id, expires)).encode(), hashlib.sha256).hexdigest()[:40]
            if not hmac.compare_digest(mac, wanted) or int(expires) < self.clock():
                return None
            return int(entry_id)
        except ValueError:
            return None

    def open_download(self, token):
        entry_id = self.verify_download(token)
        if entry_id is None:
            return None
        path = self.blob_path(entry_id)
        return path if os.path.exists(path) else None

    # -- housekeeping

    def drop_where(self, clause, params):
        with self.lock:
            for entry_id, upload in self.db.execute("SELECT id, upload FROM entries WHERE " + clause, params).fetchall():
                for path in (self.blob_path(entry_id), self.blob_path(entry_id) + ".partial"):
                    if os.path.exists(path):
                        os.unlink(path)
                if upload:
                    shutil.rmtree(self.upload_dir(upload), ignore_errors=True)
            self.db.execute("DELETE FROM entries WHERE " + clause, params)

    def total_bytes(self):
        with self.lock:
            return self.db.execute("SELECT COALESCE(SUM(size),0) FROM entries WHERE state='ready'").fetchone()[0]

    def evict(self):
        """Unfinished entries past their reservation, unused entries past the ttl, then least recently used until under 90% of the cap."""
        now = self.clock()
        with self.lock:
            self.drop_where("state IN ('reserved','filling') AND created<?", (now - self.reserve_seconds,))
            self.drop_where("state='ready' AND accessed<?", (now - self.ttl,))
            total = self.total_bytes()
            if total <= self.max_bytes:
                return 0
            removed = 0
            for entry_id, size in self.db.execute("SELECT id, size FROM entries WHERE state='ready' ORDER BY accessed ASC").fetchall():
                if total <= self.max_bytes * 0.9:
                    break
                self.drop_where("id=?", (entry_id,))
                total -= size
                removed += 1
            return removed


def copy_exact(source, target, length):
    remaining = length
    while remaining:
        chunk = source.read(min(CHUNK, remaining))
        if not chunk:
            raise EOFError("client closed before the declared length")
        target.write(chunk)
        remaining -= len(chunk)


# ------------------------------------------------------------------------- service


class Fill:
    """A blob being downloaded from GitHub that jobs are already following."""

    def __init__(self):
        self.total = None
        self.written = 0
        self.finished = False
        self.failed = False
        self.started = threading.Event()
        self.cond = threading.Condition()


class Service:
    def __init__(self, store, verifier, upstream=UPSTREAM, forward_misses=True, forward_other=True, upstream_open=urllib.request.urlopen, max_entry_bytes=MAX_ENTRY_BYTES,
                 pull_through=True, fill_slots=4, fill_start_seconds=15.0, readahead_bytes=READAHEAD):
        self.pull_through, self.fill_start_seconds, self.readahead_bytes = pull_through, fill_start_seconds, readahead_bytes
        self.fills, self.fills_lock = {}, threading.Lock()
        self.fill_slots = threading.BoundedSemaphore(fill_slots)
        self.store, self.verifier = store, verifier
        self.upstream = upstream.rstrip("/")
        self.forward_misses, self.forward_other = forward_misses, forward_other
        self.upstream_open = upstream_open
        self.max_entry_bytes = max_entry_bytes

    def forward(self, path, body, headers):
        """The same Twirp call to GitHub's service. Returns (status, body bytes, content type)."""
        request = urllib.request.Request(self.upstream + path, data=body, method="POST", headers={
            "Content-Type": headers.get("Content-Type", "application/json"),
            "Authorization": headers.get("Authorization", ""),
            "User-Agent": headers.get("User-Agent", "hostcache"),
        })
        try:
            with self.upstream_open(request, timeout=60) as response:
                return response.status, response.read(), response.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers.get("Content-Type", "application/json")

    # Twirp methods. Request fields arrive camelCase (the toolkit) or snake_case (the proto names).

    @staticmethod
    def field(request, camel, snake, default=None):
        return request.get(camel, request.get(snake, default))

    def create(self, claims, request):
        key, version = request.get("key", ""), request.get("version", "")
        scope = next((scope for scope, permission in claims["scopes"] if permission & WRITE), None)
        if scope is None:
            return {"ok": False, "message": "cache write denied: the token has no writable scope"}
        if not key or not version or len(key) > 512:
            return {"ok": False, "message": "invalid key or version"}
        free = shutil.disk_usage(self.store.root).free
        if free < 20 << 30:
            return {"ok": False, "message": "cache disk is nearly full"}
        upload = self.store.reserve(claims["repository"], scope, key, version)
        if upload is None:
            return {"ok": False, "message": "cache entry already exists or is being created"}
        return {"ok": True, "signedUploadUrl": "__BASE__/_blob/u" + upload}

    def finalize(self, claims, request):
        key, version = request.get("key", ""), request.get("version", "")
        size = int(self.field(request, "sizeBytes", "size_bytes", 0))
        if size < 0 or size > self.max_entry_bytes:
            return {"ok": False, "message": "cache entry too large"}
        for scope, permission in claims["scopes"]:
            if permission & WRITE:
                entry = self.store.finalize(claims["repository"], scope, key, version, size)
                if entry is not None:
                    return {"ok": True, "entryId": str(entry)}
        return {"ok": False, "message": "no matching upload to finalize"}

    def download_url(self, claims, request, raw_body, headers):
        key, version = request.get("key", ""), request.get("version", "")
        restore = self.field(request, "restoreKeys", "restore_keys", []) or []
        found = self.store.lookup(claims["repository"], claims["scopes"], key, restore, version)
        if found is not None:
            entry_id, matched = found
            return {"ok": True, "signedDownloadUrl": "__BASE__/_blob/d" + self.store.sign_download(entry_id), "matchedKey": matched}
        if self.forward_misses:
            try:
                status, body, _ = self.forward(CACHE_SERVICE_PATH + "GetCacheEntryDownloadURL", raw_body, headers)
                if status == 200:
                    reply = json.loads(body)
                    return (self.pulled_through(reply) or reply) if reply.get("ok") and self.pull_through else reply
            except (OSError, ValueError, urllib.error.URLError) as error:
                log("upstream_lookup_failed", error=str(error)[:200])
        return {"ok": False}

    def pulled_through(self, reply):
        """GitHub's answer rewritten to a local link for the same blob, or None to use GitHub's link as it is."""
        url = reply.get("signedDownloadUrl", "")
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or not parts.hostname.endswith((".blob.core.windows.net", ".githubusercontent.com")):
            return None
        ident = parts.hostname + parts.path
        with self.fills_lock:
            entry_id, state, new = self.store.pool_claim(ident)
            fill = self.fills.get(entry_id)
            if new:
                if not self.fill_slots.acquire(blocking=False):
                    self.store.pool_fail(entry_id)
                    return None
                fill = self.fills[entry_id] = Fill()
                threading.Thread(target=self.run_fill, args=(entry_id, url, fill), daemon=True).start()
        if state == "ready":
            return {**reply, "signedDownloadUrl": "__BASE__/_blob/d" + self.store.sign_download(entry_id)}
        if fill is None or not fill.started.wait(self.fill_start_seconds) or fill.failed:
            return None
        return {**reply, "signedDownloadUrl": "__BASE__/_blob/d" + self.store.sign_download(entry_id)}

    def run_fill(self, entry_id, url, fill):
        """Download GitHub's blob into the pool, publishing progress for the jobs following it."""
        partial = self.store.blob_path(entry_id) + ".partial"
        try:
            with self.upstream_open(urllib.request.Request(url, headers={"User-Agent": "hostcache"}), timeout=60) as response:
                fill.total = int(response.headers.get("Content-Length") or -1)
                if fill.total < 0:
                    raise ValueError("no content length")
                with open(partial, "wb", buffering=0) as out:
                    # Announce the download only once the file a follower reads from exists: a job that arrives
                    # between the two finds no `.partial`, is cut short, and never sees this fill fail.
                    fill.started.set()
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        with fill.cond:
                            fill.written += len(chunk)
                            fill.cond.notify_all()
            if fill.written != fill.total:
                raise ValueError("short download")
            self.store.pool_ready(entry_id, fill.total)
            log("pulled_through", entry=entry_id, bytes=fill.total)
        except Exception as error:  # any failure leaves the jobs on GitHub's own link next time
            log("pull_through_failed", entry=entry_id, error=str(error)[:200])
            with fill.cond:
                fill.failed = True
            self.store.pool_fail(entry_id)
        finally:
            with fill.cond:
                fill.finished = True
                fill.cond.notify_all()
            fill.started.set()
            self.fill_slots.release()
            with self.fills_lock:
                self.fills.pop(entry_id, None)


CACHE_SERVICE_PATH = "/twirp/%s/" % CACHE_SERVICE


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hostcache-actions-cache"
    service = None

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
        base = "http://" + (self.headers.get("Host") or "%s:%d" % self.server.server_address[:2])
        self._send(status, json.dumps(document).replace("__BASE__", base).encode())

    def _twirp_error(self, status, code, message):
        self._json(status, {"code": code, "msg": message})

    def _body(self, limit=MAX_JSON):
        length = declared_length(self.headers.get("Content-Length"))
        if length > limit:
            raise TooLarge("body of %d bytes past %d" % (length, limit))
        return self.rfile.read(length) if length else b""

    # -- routes

    def do_POST(self):
        match = TWIRP.match(self.path.split("?")[0])
        if not match:
            return self._send(404, b"not found\n", "text/plain")
        try:
            raw = self._body()
        except TooLarge:
            self.close_connection = True  # the body is never read
            return self._twirp_error(413, "resource_exhausted", "body too large")
        except (ValueError, OSError):
            self.close_connection = True
            return self._twirp_error(400, "malformed", "bad body")
        service, method = match.groups()
        auth = self.headers.get("Authorization", "")
        if service != CACHE_SERVICE:
            return self._forward_other(raw)
        try:
            claims = self.service.verifier.claims(auth.split(" ", 1)[1] if auth.lower().startswith("bearer ") else "",
                                                  self.client_address[0])
        except TokenError as error:
            return self._twirp_error(403, "permission_denied", "cache read denied: %s" % error)
        try:
            request = json.loads(raw or b"{}")
            if method == "CreateCacheEntry":
                reply = self.service.create(claims, request)
            elif method == "FinalizeCacheEntryUpload":
                reply = self.service.finalize(claims, request)
            elif method == "GetCacheEntryDownloadURL":
                reply = self.service.download_url(claims, request, raw, self.headers)
            else:
                return self._twirp_error(404, "bad_route", "unknown method")
        except (ValueError, TypeError, KeyError) as error:
            return self._twirp_error(400, "malformed", str(error)[:200])
        log("cache_rpc", method=method, ok=reply.get("ok"), key=str(request.get("key", ""))[:80], run=claims.get("run"))
        self._json(200, reply)

    def _forward_other(self, raw):
        """Artifacts and every other Twirp service: GitHub's, untouched."""
        if not self.service.forward_other:
            return self._twirp_error(404, "bad_route", "not served here")
        try:
            status, body, content_type = self.service.forward(self.path, raw, self.headers)
        except (OSError, urllib.error.URLError) as error:
            return self._twirp_error(502, "unavailable", "upstream: %s" % str(error)[:120])
        self._send(status, body, content_type)

    def do_PUT(self):
        parsed = urllib.parse.urlsplit(self.path)
        if not parsed.path.startswith("/_blob/u"):
            return self._send(404, b"not found\n", "text/plain")
        upload = parsed.path[len("/_blob/u"):]
        query = urllib.parse.parse_qs(parsed.query)
        comp = (query.get("comp") or [""])[0]
        store, limit = self.service.store, self.service.max_entry_bytes
        try:
            length = declared_length(self.headers.get("Content-Length"))
            if comp == "block":
                store.put_block(upload, (query.get("blockid") or [""])[0], self.rfile, length, limit=limit)
            elif comp == "blocklist":
                if length > MAX_BLOCK_LIST:
                    raise TooLarge("block list of %d bytes past %d" % (length, MAX_BLOCK_LIST))
                document = ElementTree.fromstring(self.rfile.read(length))
                store.put_block_list(upload, [item.text or "" for item in document], limit=limit)
            elif comp == "":
                store.put_blob(upload, self.rfile, length, limit=limit)
            else:
                return self._send(400, b"unsupported comp\n", "text/plain")
        except TooLarge as error:
            self.close_connection = True  # the body is not read
            log("cache_upload_refused", reason=str(error)[:200])
            return self._send(413, b"upload too large\n", "text/plain")
        except KeyError:
            self.close_connection = True
            return self._send(404, b"unknown or finished upload\n", "text/plain")
        except (ValueError, ElementTree.ParseError, EOFError, OSError) as error:
            self.close_connection = True
            return self._send(400, ("bad upload: %s\n" % error).encode()[:200], "text/plain")
        now = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
        self._send(201, b"", "text/plain", [("ETag", '"0x%s"' % secrets.token_hex(8).upper()), ("Last-Modified", now),
                                             ("x-ms-request-id", secrets.token_hex(16)), ("x-ms-version", self.headers.get("x-ms-version", "2021-08-06")),
                                             ("x-ms-request-server-encrypted", "true"), ("Date", now)])

    def do_GET(self):
        self._download(head=False)

    def do_HEAD(self):
        self._download(head=True)

    def _download(self, head):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/healthz":
            return self._json(200, {"ok": True, "bytes": self.service.store.total_bytes()})
        if not parsed.path.startswith("/_blob/d"):
            return self._send(404, b"not found\n", "text/plain")
        token = parsed.path[len("/_blob/d"):]
        store = self.service.store
        entry_id = store.verify_download(token)
        if entry_id is None:
            return self._send(404, b"expired or unknown\n", "text/plain")
        fill = self.service.fills.get(entry_id)
        if fill is not None and not fill.finished:
            return self._follow(entry_id, fill, head)
        path = store.open_download(token)
        if path is None:
            return self._send(404, b"expired or unknown\n", "text/plain")
        size = os.path.getsize(path)
        start, end, status = 0, size - 1, 200
        wanted = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if wanted and (wanted.group(1) or wanted.group(2)):
            if wanted.group(1):
                start = int(wanted.group(1))
                end = int(wanted.group(2)) if wanted.group(2) else size - 1
            else:
                start = max(size - int(wanted.group(2)), 0)
            end = min(end, size - 1)
            if start > end:
                return self._send(416, b"", "text/plain", [("Content-Range", "bytes */%d" % size)])
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head:
            return
        self.wfile.flush()
        try:
            with open(path, "rb") as handle:
                self._send_ahead(handle, start, end - start + 1)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_ahead(self, handle, start, count):
        """`count` bytes of the file from `start`, with the next `readahead_bytes` of it already being read from the disk."""
        window, end = self.service.readahead_bytes, start + count
        if not window:
            return self.connection.sendfile(handle, start, count)
        ahead = start
        while start < end:
            if ahead < min(end, start + window):  # ask for what is not yet asked for, up to the window past the send position
                wanted = min(end, start + window) - ahead
                try:
                    os.posix_fadvise(handle.fileno(), ahead, wanted, os.POSIX_FADV_WILLNEED)
                except OSError:  # a hint: the file system may not take it
                    window = 0
                ahead += wanted
            piece = min(SEGMENT, end - start)
            self.connection.sendfile(handle, start, piece)
            start += piece

    def _follow(self, entry_id, fill, head):
        """Serve a blob that is still being downloaded from GitHub, as the bytes arrive."""
        partial = self.service.store.blob_path(entry_id) + ".partial"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(fill.total))
        self.end_headers()
        if head:
            return
        self.wfile.flush()
        sent = 0
        try:
            try:
                handle = open(partial, "rb")
            except FileNotFoundError:  # the download finished, and the file was renamed, since the caller looked
                handle = open(self.service.store.blob_path(entry_id), "rb")
            with handle:
                while sent < fill.total:
                    with fill.cond:
                        while fill.written <= sent and not fill.failed and not fill.finished:
                            if not fill.cond.wait(30):
                                raise TimeoutError("download stalled")
                        available = fill.written
                    if available <= sent:
                        raise ConnectionError("download failed")
                    count = min(available - sent, 8 * CHUNK)
                    self.connection.sendfile(handle, sent, count)
                    sent += count
        except (BrokenPipeError, ConnectionResetError, ConnectionError, TimeoutError, OSError):
            self.close_connection = True  # short of Content-Length: the client sees a failed download, never a wrong one



def _sibling(name):
    """A module installed beside this file (libexec: the installer copies gitmirror.py there) or beside it in the source
    tree. The unit runs `python3 -I`, which keeps this directory off sys.path."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    spec = importlib.util.spec_from_file_location("hostcache_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gitmirror = _sibling("gitmirror")  # Callers (the scheduler's callers.json) and the drain on stop, shared by every host service


class QuietServerMixin:
    def handle_error(self, request, client_address):
        """A client that goes away mid-transfer (git and pnpm abort requests) is not an error worth a traceback."""
        error = sys.exc_info()[1]
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            super().handle_error(request, client_address)

class Server(gitmirror.DrainingServerMixin, QuietServerMixin, socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


def make_server(address, service):
    return Server(address, type("BoundHandler", (Handler,), {"service": service}))


# The scheduler's callers.json under the host's ci-server root, from the names the installer wrote beside these
# services (gitmirror.NAMES).
DEFAULT_CALLERS = gitmirror.NAMES.root + "/sched/callers.json"


def default_callers_path(env):
    """The scheduler's callers.json, found as the other host services find it (turbo_cache.default_callers_path)."""
    explicit = env.get("HOSTCACHE_CACHE_CALLERS_FILE") or env.get("HOSTCACHE_GIT_CALLERS_FILE")
    if explicit:
        return explicit
    app_config = env.get("HOSTCACHE_GITHUB_APP_CONFIG")
    if app_config:
        return os.path.join(os.path.dirname(os.path.abspath(app_config)), "sched", "callers.json")
    return DEFAULT_CALLERS


def housekeeping(store, stop, interval):
    while not stop.wait(interval):
        try:
            removed = store.evict()
            if removed:
                log("cache_evicted", entries=removed, bytes=store.total_bytes())
        except Exception as error:  # a failed sweep must not stop the service
            log("cache_evict_failed", error=str(error)[:200])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    env = os.environ.get
    parser.add_argument("--root", default=env("HOSTCACHE_CACHE_ROOT", "/var/lib/ci-hostcache/cache"))
    parser.add_argument("--listen", default=env("HOSTCACHE_CACHE_LISTEN", "172.31.250.1:8802"))
    parser.add_argument("--repository-ids", default=env("HOSTCACHE_CACHE_REPOSITORY_IDS"),
                        required=not env("HOSTCACHE_CACHE_REPOSITORY_IDS"),
                        help="required (or HOSTCACHE_CACHE_REPOSITORY_IDS): comma separated GitHub repository ids this "
                             "service caches for from any guest; a configured repository's id is also served to its own "
                             "guests through --callers")
    parser.add_argument("--callers", default=default_callers_path(os.environ),
                        help="the scheduler's callers.json (default: HOSTCACHE_CACHE_CALLERS_FILE, else the git mirror's, else "
                             "sched/callers.json beside HOSTCACHE_GITHUB_APP_CONFIG, else %s)" % DEFAULT_CALLERS)
    parser.add_argument("--max-gib", type=float, default=float(env("HOSTCACHE_CACHE_MAX_GIB", "150")))
    parser.add_argument("--max-entry-gib", type=float, default=float(env("HOSTCACHE_CACHE_MAX_ENTRY_GIB", str(MAX_ENTRY_BYTES >> 30))),
                        help="the most one cache entry may hold; a larger upload is answered 413 before it is written")
    parser.add_argument("--ttl-days", type=float, default=float(env("HOSTCACHE_CACHE_TTL_DAYS", "7")))
    parser.add_argument("--upstream", default=env("HOSTCACHE_CACHE_UPSTREAM", UPSTREAM))
    parser.add_argument("--jwks-url", default=env("HOSTCACHE_CACHE_JWKS_URL", JWKS_URL), help="where GitHub's token signing keys are (a file: URL works for a local test key)")
    parser.add_argument("--sweep-seconds", type=float, default=float(env("HOSTCACHE_CACHE_SWEEP_SECONDS", "300")))
    parser.add_argument("--readahead-mib", type=float, default=float(env("HOSTCACHE_CACHE_READAHEAD_MIB", str(READAHEAD >> 20))), help="how far ahead of a download the kernel is asked to read the blob; 0 leaves it to sendfile")
    args = parser.parse_args(argv)
    store = Store(args.root, max_bytes=int(args.max_gib * (1 << 30)), ttl_seconds=args.ttl_days * 86400)
    callers = gitmirror.Callers(args.callers) if args.callers else None
    verifier = TokenVerifier([item for item in args.repository_ids.split(",") if item.strip()], jwks=lambda: fetch_jwks(args.jwks_url), callers=callers)
    service = Service(store, verifier, upstream=args.upstream, max_entry_bytes=int(args.max_entry_gib * (1 << 30)),
                      readahead_bytes=int(args.readahead_mib * (1 << 20)))
    host, _, port = args.listen.rpartition(":")
    server = make_server((host, int(port)), service)
    stop = threading.Event()
    threading.Thread(target=housekeeping, args=(store, stop, args.sweep_seconds), daemon=True).start()
    log("actions_cache_listening", listen=args.listen, root=store.root, repositories=args.repository_ids, callers=args.callers)
    return gitmirror.serve(server, "actions_cache", stop)


if __name__ == "__main__":
    sys.exit(main())
