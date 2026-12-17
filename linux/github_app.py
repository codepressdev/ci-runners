#!/usr/bin/env python3
"""GitHub App identity and workflow_job webhook demand for the CI pool. Stdlib only.

The controller authenticates its `gh` calls with short-lived installation tokens
minted from the App's private key, so CI never spends a person's API quota.
Demand arrives as signed `workflow_job` webhooks on a loopback listener; the
pool still runs a slow full reconcile so a missed delivery cannot strand a job.
"""

import base64
import calendar
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.request

API = "https://api.github.com"
# Completed jobs are kept briefly so a slot can still bind its finished job.
COMPLETED_TTL_SECONDS = 3600


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id, key_path, now=None):
    now = int(time.time() if now is None else now)
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64(
        json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}).encode()
    )
    signing_input = f"{header}.{claims}".encode()
    signature = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout
    return f"{header}.{claims}.{_b64(signature)}"


class AppToken:
    """Installation token cache; refreshed well before GitHub's one-hour expiry.

    `repositories` (owner/name or name; GitHub takes the name, within the installation) and `permissions`
    ({"contents": "read"}) narrow every token minted. Left out, a token carries every permission the App has on
    every repository of its installation, which is what the scheduler and route guard use."""

    def __init__(self, cfg, repo, opener=urllib.request.urlopen, now=time.time, repositories=None, permissions=None):
        self.app_id = cfg["app_id"]
        self.key_path = Path(cfg["private_key_path"])
        self.installation_id = cfg.get("installation_id")
        self.repo, self.opener, self.now = repo, opener, now
        self.scope = {}
        if repositories is not None:
            self.scope["repositories"] = sorted({name.rsplit("/", 1)[-1] for name in repositories})
        if permissions is not None:
            self.scope["permissions"] = dict(permissions)
        self.token, self.expires_at = None, 0
        self.lock = threading.Lock()

    def _request(self, method, path, bearer, body=None):
        request = urllib.request.Request(
            API + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {bearer}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                **({} if body is None else {"Content-Type": "application/json"}),
            },
        )
        with self.opener(request, timeout=30) as response:
            return json.loads(response.read())

    def get(self):
        with self.lock:
            if self.token and self.expires_at - self.now() > 600:
                return self.token
            jwt = app_jwt(self.app_id, self.key_path, self.now())
            if not self.installation_id:
                self.installation_id = self._request(
                    "GET", f"/repos/{self.repo}/installation", jwt
                )["id"]
            value = self._request(
                "POST",
                f"/app/installations/{self.installation_id}/access_tokens",
                jwt,
                self.scope or None,
            )
            self.token = value["token"]
            # GitHub returns ISO-8601 UTC; tokens live one hour.
            self.expires_at = calendar.timegm(
                time.strptime(value["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
            )
            return self.token

    def env(self):
        return {**os.environ, "GH_TOKEN": self.get()}


def verify_signature(secret, body, header):
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256=") :])


def job_record(job, workflow_run_name=None, repository=None):
    started = job.get("started_at") if job.get("status") != "queued" else None
    return {
        "job_id": job["id"],
        "repository": repository,  # owner/name of the delivery's repository (None: not said)
        "run_id": job.get("run_id"),
        "head_sha": job.get("head_sha"),
        "job_name": job.get("name"),
        "workflow_name": job.get("workflow_name") or workflow_run_name,
        "labels": [str(v) for v in job.get("labels") or []],
        "runner_id": job.get("runner_id"),
        "status": job.get("status"),
        "queued_at": job.get("created_at"),
        "first_step_at": started,
    }


class WebhookJobs:
    """Thread-safe view of the served repositories' jobs, fed by workflow_job deliveries. `repo` is one owner/name
    or several (config.json `repositories`); a delivery from any other repository is dropped. Each record names
    its repository."""

    def __init__(self, repo, now=time.time):
        self.repositories = (repo,) if isinstance(repo, str) else tuple(repo)
        self.repo, self.now = self.repositories[0], now
        self.served = {name.lower(): name for name in self.repositories}
        self.jobs = {}
        self.completed_at = {}
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.deliveries = 0

    def apply(self, event, payload):
        if event != "workflow_job":
            return False
        name = (payload.get("repository") or {}).get("full_name")
        repository = self.served.get(name.lower()) if isinstance(name, str) else None
        if repository is None:
            return False
        job = payload.get("workflow_job") or {}
        if type(job.get("id")) is not int:
            return False
        record = job_record(job, repository=repository)
        with self.lock:
            current = self.jobs.get(record["job_id"])
            order = {"queued": 0, "waiting": 0, "in_progress": 1, "completed": 2}
            # Deliveries can arrive out of order; never move a job backwards.
            if current and order.get(current["status"], 0) > order.get(
                record["status"], 0
            ):
                return False
            self.jobs[record["job_id"]] = record
            if record["status"] == "completed":
                self.completed_at[record["job_id"]] = self.now()
            self.deliveries += 1
        self.wake.set()
        return True

    def replace(self, jobs):
        """Adopt a full reconcile; keep deliveries newer than the listed state."""
        with self.lock:
            listed = {job["job_id"]: dict(job) for job in jobs}
            for job_id, record in self.jobs.items():
                if record["status"] == "completed" and job_id not in listed:
                    listed[job_id] = record
            self.jobs = listed

    def snapshot(self):
        with self.lock:
            cutoff = self.now() - COMPLETED_TTL_SECONDS
            for job_id, at in list(self.completed_at.items()):
                if at < cutoff:
                    self.completed_at.pop(job_id, None)
                    self.jobs.pop(job_id, None)
            return [dict(job) for job in self.jobs.values()]


def via_tunnel(headers):
    """True for a request that came through the Cloudflare tunnel, not from this host."""
    return any(
        name.lower().startswith("cf-")
        or name.lower() in ("x-forwarded-for", "x-real-ip", "forwarded")
        for name in headers.keys()
    )


HOST_PREFIX = "/host/"  # every path a capacity provider plugin may route (providers.py)
PLACE_MAX_BYTES = 64 * 1024
WEBHOOK_MAX_BYTES = 5 * 1024 * 1024


def serve(
    store, secret, host="127.0.0.1", port=8787, status=None, page=None, health=None, place=None,
    routes=None, timeout=None,
):
    """`status`, if given, is served at /status.json to local callers only: the
    tunnel carries this port to the internet, and job names are not for it.
    `page(public)`, if given, returns the HTML of /status; `public` is true for a
    request that came through the tunnel, which the page must keep names out of
    (the tunnel's ingress decides whether /status is forwarded at all).
    `health()`, if given, is served at /health to anyone, tunnel included: a small
    JSON object that must reveal nothing about jobs (the off-host guard reads it), answered
    200, or a (status, JSON object) pair (the scheduler answers 503 while its fleet is stalled).
    `place(payload, authorization)`, if given, handles POST /place and returns
    (status, JSON object); it authenticates independently of webhook HMACs.
    `store` and `secret` None (polling mode, no webhook configured): every delivery POST answers 404, unread.
    `routes`, if given, is {path: fn(payload, authorization)} for a capacity provider plugin's own
    endpoints (providers.py), each handled the same way as /place: a JSON object body of at most
    PLACE_MAX_BYTES, answered with the (status, JSON object) it returns. Every path must be under
    HOST_PREFIX (anything else is refused with ValueError), and a POST to a path under it that no
    route names answers 404, so without a plugin every /host/* request is 404. `timeout`, if given,
    closes a client socket that stalls for that many seconds, so a slow client cannot hold a
    listener thread for ever."""
    routes = dict(routes or {})
    for path, handler in routes.items():
        if not isinstance(path, str) or not path.startswith(HOST_PREFIX) or path == HOST_PREFIX or not callable(handler):
            raise ValueError(f"a listener route must be a callable under {HOST_PREFIX}, not {path!r}")

    class Handler(BaseHTTPRequestHandler):
        def place_response(self, code, value):
            body = json.dumps(value).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            # /place and every plugin route take a JSON object and answer one; anything else is a webhook.
            api = place if self.path == "/place" else routes.get(self.path)
            if api is None and (self.path == "/place" or self.path.startswith(HOST_PREFIX)):
                self.place_response(404, {"error": "not_found"})
                return
            is_place = api is not None
            if not is_place and store is None:
                self.send_response(404)  # no webhook configured: nothing takes deliveries here
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            max_length = PLACE_MAX_BYTES if is_place else WEBHOOK_MAX_BYTES
            if length <= 0 or length > max_length:
                if is_place:
                    self.place_response(413, {"error": "invalid_body_size"})
                    return
                self.send_response(413)
                self.end_headers()
                return
            body = self.rfile.read(length)
            if is_place:
                def invalid_constant(_value):
                    raise ValueError("Invalid JSON number")

                try:
                    payload = json.loads(body, parse_constant=invalid_constant)
                except (ValueError, UnicodeError, RecursionError):
                    self.place_response(400, {"error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self.place_response(400, {"error": "invalid_json"})
                    return
                try:
                    code, value = api(payload, self.headers.get("Authorization"))
                    self.place_response(code, value)
                except Exception:  # noqa: BLE001 - preserve the listener and hide request details
                    self.place_response(500, {"error": "internal_error"})
                return
            if not verify_signature(
                secret, body, self.headers.get("X-Hub-Signature-256")
            ):
                self.send_response(401)
                self.end_headers()
                return
            event = self.headers.get("X-GitHub-Event", "")
            try:
                payload = json.loads(body)
            except ValueError:
                self.send_response(400)
                self.end_headers()
                return
            store.apply(event, payload)
            self.send_response(202 if event != "ping" else 200)
            self.end_headers()

        def do_GET(self):
            if self.path == "/status.json" and status and not via_tunnel(self.headers):
                try:
                    body = json.dumps(status(), default=str).encode()
                except Exception:  # noqa: BLE001 - the listener must outlive a bad view
                    self.send_response(500)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/health" and health:
                try:
                    answer = health()
                    code, value = answer if isinstance(answer, tuple) else (200, answer)
                    body = json.dumps(value).encode()
                except Exception:  # noqa: BLE001 - a stuck scheduler answers 500, not 200
                    self.send_response(500)
                    self.end_headers()
                    return
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?", 1)[0] == "/status" and page:
                try:
                    body = page(via_tunnel(self.headers)).encode()
                except Exception:  # noqa: BLE001 - the listener must outlive a bad view
                    self.send_response(500)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                # The page has no script; job names come from pull requests.
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'",
                )
                self.end_headers()
                self.wfile.write(body)
                return
            # Liveness for the tunnel; reveals nothing about jobs.
            self.send_response(200 if self.path == "/healthz" else 404)
            self.end_headers()

        def log_message(self, *_args):
            return

    Handler.timeout = timeout

    class Server(ThreadingHTTPServer):
        # GitHub delivers bursts when a workflow fans out; a short accept
        # queue makes Cloudflare answer 502 for deliveries that would succeed.
        request_queue_size = 256
        daemon_threads = True

    server = Server((host, port), Handler)
    thread = threading.Thread(
        target=server.serve_forever, name="ci-pool-webhook", daemon=True
    )
    thread.start()
    return server
