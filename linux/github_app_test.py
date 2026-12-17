import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import urllib.request

import github_app

REPO = "acme/widgets"
SMALL = ["self-hosted", "Linux", "X64", "ci-runners-small"]


def delivery(job_id, status, labels=SMALL, repo=REPO, runner_id=None):
    return {
        "repository": {"full_name": repo},
        "workflow_job": {
            "id": job_id,
            "run_id": 7,
            "head_sha": "a" * 40,
            "name": "lint",
            "workflow_name": "CI",
            "labels": labels,
            "runner_id": runner_id,
            "status": status,
            "created_at": "2026-10-21T06:00:00Z",
            "started_at": "2026-10-21T06:00:05Z",
        },
    }


class SignatureTests(unittest.TestCase):
    def test_only_the_exact_hmac_is_accepted(self):
        body = b'{"a":1}'
        good = "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()
        self.assertTrue(github_app.verify_signature(b"s", body, good))
        self.assertFalse(github_app.verify_signature(b"other", body, good))
        self.assertFalse(github_app.verify_signature(b"s", body + b" ", good))
        self.assertFalse(github_app.verify_signature(b"s", body, None))
        self.assertFalse(github_app.verify_signature(b"s", body, "sha1=abc"))


class WebhookJobsTests(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        self.store = github_app.WebhookJobs(REPO, now=lambda: self.clock[0])

    def test_lifecycle_and_out_of_order_deliveries_never_move_backwards(self):
        self.assertTrue(self.store.apply("workflow_job", delivery(1, "queued")))
        self.assertTrue(self.store.wake.is_set())
        self.store.apply("workflow_job", delivery(1, "completed", runner_id=5))
        self.assertFalse(self.store.apply("workflow_job", delivery(1, "in_progress")))
        [job] = self.store.snapshot()
        self.assertEqual((job["status"], job["runner_id"]), ("completed", 5))

    def test_other_repositories_events_and_malformed_jobs_are_ignored(self):
        self.assertFalse(self.store.apply("workflow_job", delivery(1, "queued", repo="x/y")))
        self.assertFalse(self.store.apply("push", delivery(2, "queued")))
        self.assertFalse(self.store.apply("workflow_job", {"repository": {"full_name": REPO}}))
        self.assertEqual(self.store.snapshot(), [])

    def test_every_configured_repository_is_tracked_and_each_record_names_its_own(self):
        # config.json `repositories`; the first stays `repo` for the pool's older readers.
        store = github_app.WebhookJobs([REPO, "acme/gadgets"])
        self.assertEqual(store.repo, REPO)
        self.assertTrue(store.apply("workflow_job", delivery(1, "queued")))
        self.assertTrue(store.apply("workflow_job", delivery(2, "queued", repo="acme/gadgets")))
        self.assertFalse(store.apply("workflow_job", delivery(3, "queued", repo="acme/other")))
        self.assertEqual(sorted((job["job_id"], job["repository"]) for job in store.snapshot()),
                         [(1, REPO), (2, "acme/gadgets")])

    def test_completed_jobs_expire_and_reconcile_keeps_recent_completions(self):
        self.store.apply("workflow_job", delivery(1, "completed"))
        self.store.replace([github_app.job_record(delivery(2, "queued")["workflow_job"])])
        self.assertEqual({j["job_id"] for j in self.store.snapshot()}, {1, 2})
        self.clock[0] += github_app.COMPLETED_TTL_SECONDS + 1
        self.assertEqual({j["job_id"] for j in self.store.snapshot()}, {2})


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class AppTokenTests(unittest.TestCase):
    def test_token_is_minted_once_and_refreshed_before_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key.pem"
            subprocess.run(
                ["openssl", "genrsa", "-out", str(key), "2048"],
                check=True,
                capture_output=True,
            )
            calls = []
            now = [time.mktime((2026, 10, 21, 6, 0, 0, 0, 0, 0)) - time.timezone]

            def opener(request, timeout):
                calls.append((request.get_method(), request.full_url))
                self.assertTrue(request.headers["Authorization"].startswith("Bearer "))
                if request.full_url.endswith("/installation"):
                    return FakeResponse(json.dumps({"id": 42}).encode())
                n = len([c for c in calls if c[0] == "POST"])
                return FakeResponse(
                    json.dumps(
                        {"token": f"t{n}", "expires_at": f"2026-10-21T0{6 + n}:00:00Z"}
                    ).encode()
                )

            token = github_app.AppToken(
                {"app_id": 1, "private_key_path": str(key)},
                REPO,
                opener=opener,
                now=lambda: now[0],
            )
            self.assertEqual(token.get(), "t1")
            self.assertEqual(token.get(), "t1")
            now[0] += 3600 - 599
            self.assertEqual(token.get(), "t2")
            self.assertEqual(
                calls[0], ("GET", "https://api.github.com/repos/acme/widgets/installation")
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(token.env()["GH_TOKEN"], "t2")


    def test_a_scoped_token_request_carries_its_repositories_and_permissions(self):
        # The git mirror's token reads contents only, and only from the mirrored repositories.
        bodies = []

        def opener(request, timeout):
            bodies.append((request.get_method(), request.full_url, request.data, request.headers.get("Content-type")))
            return FakeResponse(json.dumps({"token": "t", "expires_at": "2026-10-21T07:00:00Z"}).encode())

        original = github_app.app_jwt
        self.addCleanup(setattr, github_app, "app_jwt", original)
        github_app.app_jwt = lambda *args: "jwt"
        now = lambda: time.mktime((2026, 10, 21, 6, 0, 0, 0, 0, 0)) - time.timezone
        scoped = github_app.AppToken({"app_id": 1, "private_key_path": "/k", "installation_id": 42}, REPO, opener=opener, now=now,
                                     repositories=["acme/gadgets", "acme/widgets"],
                                     permissions={"contents": "read"})
        self.assertEqual(scoped.get(), "t")
        method, url, data, content_type = bodies[0]
        self.assertEqual((method, url), ("POST", "https://api.github.com/app/installations/42/access_tokens"))
        self.assertEqual(json.loads(data), {"repositories": ["gadgets", "widgets"], "permissions": {"contents": "read"}})
        self.assertEqual(content_type, "application/json")
        # Without a scope the request is as before: no body, every permission the App has (scheduler, route guard).
        bodies.clear()
        github_app.AppToken({"app_id": 1, "private_key_path": "/k", "installation_id": 42}, REPO, opener=opener, now=now).get()
        self.assertEqual(bodies[0][2], None)


    def test_minting_writes_nothing_under_home_and_works_when_home_is_read_only(self):
        # The git mirror's unit has ProtectHome=read-only; config.json and the key are 0600 in 0700 directories
        # under the service user's home. Minting signs with openssl through pipes and keeps the token in memory.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            keys = home / "ci-server" / "github-app"
            keys.mkdir(parents=True)
            key = keys / "private-key.pem"
            subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
            key.chmod(0o400)
            original = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            self.addCleanup(lambda: os.environ.__setitem__("HOME", original) if original is not None else os.environ.pop("HOME", None))
            before = sorted(str(p) for p in Path(tmp).rglob("*"))
            self.assertEqual(self.mint(key), "t")  # writable: a write would show in the listing
            self.assertEqual(sorted(str(p) for p in Path(tmp).rglob("*")), before)
            for directory in (keys, keys.parent, home):
                directory.chmod(0o500)
            try:
                self.assertEqual(self.mint(key), "t")  # read-only, as ProtectHome makes it: still mints
            finally:
                for directory in (home, keys.parent, keys):
                    directory.chmod(0o700)

    def mint(self, key):
        def opener(request, timeout):
            return FakeResponse(json.dumps({"token": "t", "expires_at": "2026-10-21T07:00:00Z"}).encode())

        now = lambda: time.mktime((2026, 10, 21, 6, 0, 0, 0, 0, 0)) - time.timezone
        token = github_app.AppToken({"app_id": 1, "private_key_path": str(key), "installation_id": 42}, REPO, opener=opener,
                                    now=now, repositories=[REPO], permissions={"contents": "read"})
        return token.get()


class ServeTests(unittest.TestCase):
    def test_listener_rejects_unsigned_and_applies_signed_deliveries(self):
        store = github_app.WebhookJobs(REPO)
        server = github_app.serve(store, b"secret", port=0)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            body = json.dumps(delivery(9, "queued")).encode()

            def post(signature):
                request = urllib.request.Request(
                    url,
                    data=body,
                    method="POST",
                    headers={
                        "X-GitHub-Event": "workflow_job",
                        "X-Hub-Signature-256": signature,
                        "Content-Type": "application/json",
                    },
                )
                try:
                    return urllib.request.urlopen(request, timeout=10).status
                except urllib.error.HTTPError as error:
                    return error.code

            self.assertEqual(post("sha256=" + "0" * 64), 401)
            self.assertEqual(store.snapshot(), [])
            good = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
            self.assertEqual(post(good), 202)
            self.assertEqual([j["job_id"] for j in store.snapshot()], [9])
        finally:
            server.shutdown()
            server.server_close()

    def test_status_is_served_locally_and_never_through_the_tunnel(self):
        server = github_app.serve(
            github_app.WebhookJobs(REPO),
            b"secret",
            port=0,
            status=lambda: {"jobs": {"queued": {"small": 2}}},
        )
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/status.json"

            def get(headers):
                try:
                    with urllib.request.urlopen(
                        urllib.request.Request(url, headers=headers), timeout=10
                    ) as response:
                        return response.status, json.loads(response.read())
                except urllib.error.HTTPError as error:
                    return error.code, None

            self.assertEqual(get({}), (200, {"jobs": {"queued": {"small": 2}}}))
            # Cloudflare adds these to everything it forwards; a caller cannot drop them.
            for header in ("Cf-Ray", "Cf-Connecting-Ip", "X-Forwarded-For"):
                self.assertEqual(get({header: "1"}), (404, None), header)
        finally:
            server.shutdown()
            server.server_close()

    def test_status_is_absent_unless_the_caller_supplies_it(self):
        server = github_app.serve(github_app.WebhookJobs(REPO), b"secret", port=0)
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/status.json"
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(url, timeout=10)
            self.assertEqual(caught.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()


class PlacementHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.callback = None

        def place(payload, authorization):
            return cls.callback(payload, authorization)

        cls.store = github_app.WebhookJobs(REPO)
        cls.server = github_app.serve(cls.store, b"secret", port=0, place=place)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def post(self, body=b"{}", headers=None, path="/place", server=None):
        server = server or self.server
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}{path}",
            data=body,
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            return response.status, dict(response.headers), json.loads(raw) if raw else None

    def test_dispatches_exact_route_without_webhook_signature_including_tunnel_headers(self):
        seen = []

        def place(payload, authorization):
            seen.append((payload, authorization))
            return 200, {"placement": "server", "lease_id": "lease-1"}

        type(self).callback = place
        body = b'{"run_id":"100","run_attempt":"1"}'
        code, headers, value = self.post(
            body, {"Authorization": "Bearer test-token", "Cf-Ray": "tunnel", "X-Forwarded-For": "203.0.113.9"}
        )
        self.assertEqual((code, value), (200, {"placement": "server", "lease_id": "lease-1"}))
        self.assertEqual(seen, [({"run_id": "100", "run_attempt": "1"}, "Bearer test-token")])
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        for path in ("/place/", "/place?run=1"):
            self.assertEqual(self.post(path=path)[0], 401)
        self.assertEqual(len(seen), 1)

    def test_forwards_authentication_and_authorization_responses_without_leaking_tokens(self):
        for code in (401, 403, 409):
            with self.subTest(code=code):
                type(self).callback = lambda payload, authorization: (code, {"error": "denied"})
                actual, headers, value = self.post(headers={"Authorization": "Bearer private-token"})
                self.assertEqual((actual, value), (code, {"error": "denied"}))
                self.assertEqual(headers["Cache-Control"], "no-store")
        seen = []
        type(self).callback = lambda payload, authorization: (seen.append(authorization) or 401, {"error": "missing"})
        self.assertEqual(self.post()[0], 401)
        self.assertEqual(seen, [None])

    def test_invalid_json_nonobject_and_body_sizes_do_not_reach_callback(self):
        seen = []
        type(self).callback = lambda payload, authorization: (seen.append(payload) or 200, {})
        for body in (b"{", b"[]", b"null", b"1", b'"text"', b"\xff", b'{"run_id":NaN}'):
            with self.subTest(body=body):
                code, headers, _ = self.post(body)
                self.assertEqual(code, 400)
                self.assertEqual(headers["Cache-Control"], "no-store")
        for length in ("0", "-1", "invalid", str(64 * 1024 + 1)):
            with self.subTest(length=length):
                code, headers, _ = self.post(headers={"Content-Length": length})
                self.assertEqual(code, 413)
                self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(seen, [])

    def test_place_accepts_exact_64k_json_boundary_and_rejects_one_byte_over(self):
        seen = []
        type(self).callback = lambda payload, authorization: (seen.append(payload) or 200, {"ok": True})
        prefix, suffix = b'{"padding":"', b'"}'
        padding = b"x" * (64 * 1024 - len(prefix) - len(suffix))
        body = prefix + padding + suffix
        code, _, value = self.post(body, {"Content-Length": str(len(body))})
        self.assertEqual((code, value), (200, {"ok": True}))
        self.assertEqual(seen, [{"padding": padding.decode()}])
        oversized = prefix + padding + b"x" + suffix
        code, headers, value = self.post(oversized, {"Content-Length": str(len(oversized))})
        self.assertEqual((code, value), (413, {"error": "invalid_body_size"}))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(len(seen), 1)

    def test_signed_webhook_above_64k_retains_its_5mb_limit(self):
        payload = delivery(9999, "queued")
        payload["padding"] = "x" * (64 * 1024)
        body = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        code, _, _ = self.post(body, {
            "Content-Length": str(len(body)),
            "X-GitHub-Event": "workflow_job",
            "X-Hub-Signature-256": signature,
        }, path="/")
        self.assertEqual(code, 202)
        self.assertIn(9999, [job["job_id"] for job in self.store.snapshot()])
        self.assertEqual(self.post(headers={"Content-Length": str(5 * 1024 * 1024 + 1)}, path="/")[0], 413)

    def test_callback_errors_are_generic_json_500_and_the_listener_survives(self):
        def broken(payload, authorization):
            raise RuntimeError("private-token")

        type(self).callback = broken
        code, headers, value = self.post(headers={"Authorization": "Bearer private-token"})
        self.assertEqual((code, value), (500, {"error": "internal_error"}))
        self.assertEqual(headers["Cache-Control"], "no-store")
        type(self).callback = lambda payload, authorization: (200, {"value": object()})
        self.assertEqual(self.post()[0], 500)
        type(self).callback = lambda payload, authorization: (200, {"ok": True})
        self.assertEqual(self.post()[2], {"ok": True})

    def test_route_without_callback_is_404(self):
        server = github_app.serve(github_app.WebhookJobs(REPO), b"secret", port=0)
        try:
            code, headers, value = self.post(server=server)
            self.assertEqual((code, value), (404, {"error": "not_found"}))
            self.assertEqual(headers["Cache-Control"], "no-store")
        finally:
            server.shutdown()
            server.server_close()

    def test_plugin_routes_answer_their_own_paths_and_every_other_host_path_is_404(self):
        seen = []

        def hello(payload, authorization):
            seen.append((payload, authorization))
            return 200, {"ok": True}

        server = github_app.serve(github_app.WebhookJobs(REPO), b"secret", port=0, routes={"/host/hello": hello})
        try:
            code, headers, value = self.post(b'{"host_id":"h1"}', {"Authorization": "Bearer t"}, path="/host/hello",
                                             server=server)
            self.assertEqual((code, value), (200, {"ok": True}))
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(seen, [({"host_id": "h1"}, "Bearer t")])
            for path in ("/host/poll", "/host/anything", "/host/", "/host/hello/"):
                with self.subTest(path=path):
                    self.assertEqual(self.post(path=path, server=server)[::2], (404, {"error": "not_found"}))
            # A plugin route takes the same JSON object body as /place, within the same size.
            self.assertEqual(self.post(b"[]", path="/host/hello", server=server)[0], 400)
            self.assertEqual(self.post(headers={"Content-Length": str(64 * 1024 + 1)}, path="/host/hello",
                                       server=server)[0], 413)
            self.assertEqual(len(seen), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_without_routes_every_host_path_is_404(self):
        server = github_app.serve(github_app.WebhookJobs(REPO), b"secret", port=0)
        try:
            for path in ("/host/hello", "/host/poll", "/host/exit", "/host/anything"):
                with self.subTest(path=path):
                    self.assertEqual(self.post(path=path, server=server)[::2], (404, {"error": "not_found"}))
        finally:
            server.shutdown()
            server.server_close()

    def test_a_route_outside_the_host_paths_is_refused(self):
        for routes in ({"/place": lambda payload, auth: (200, {})}, {"/": lambda payload, auth: (200, {})},
                       {"/host/": lambda payload, auth: (200, {})}, {"/host/hello": "not callable"}):
            with self.subTest(routes=list(routes)), self.assertRaises(ValueError):
                github_app.serve(github_app.WebhookJobs(REPO), b"secret", port=0, routes=routes)


class StatusPageAndHealthTests(unittest.TestCase):
    def get(self, server, path, headers=None):
        url = f"http://127.0.0.1:{server.server_address[1]}{path}"
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers or {}), timeout=10
            ) as response:
                return response.status, dict(response.headers), response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), ""

    def serve(self, **kwargs):
        server = github_app.serve(github_app.WebhookJobs(REPO), b"secret", port=0, **kwargs)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_status_page_is_html_with_a_script_free_policy_and_is_told_when_it_is_public(self):
        seen = []

        def page(public):
            seen.append(public)
            return "<!doctype html><p>pool</p>"

        server = self.serve(page=page)
        code, headers, body = self.get(server, "/status")
        self.assertEqual((code, body), (200, "<!doctype html><p>pool</p>"))
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "no-store")
        # Cloudflare adds these to everything it forwards; a caller cannot drop them.
        for header in ("Cf-Ray", "X-Forwarded-For"):
            self.assertEqual(self.get(server, "/status?x=1", {header: "1"})[0], 200)
        self.assertEqual(seen, [False, True, True])

    def test_status_page_is_absent_unless_the_caller_supplies_it_and_a_bad_page_is_a_500(self):
        self.assertEqual(self.get(self.serve(), "/status")[0], 404)

        def broken(public):
            raise RuntimeError("boom")

        server = self.serve(page=broken)
        self.assertEqual(self.get(server, "/status")[0], 500)
        self.assertEqual(self.get(server, "/healthz")[0], 200)  # the listener lives on

    def test_health_is_served_to_the_tunnel_too_and_a_stuck_scheduler_answers_500(self):
        server = self.serve(health=lambda: {"v": 1, "heartbeat_age_s": 0.4})
        code, headers, body = self.get(server, "/health")
        self.assertEqual((code, json.loads(body)), (200, {"v": 1, "heartbeat_age_s": 0.4}))
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(self.get(server, "/health", {"Cf-Ray": "1"})[0], 200)

        def stuck():
            raise TimeoutError()

        self.assertEqual(self.get(self.serve(health=stuck), "/health")[0], 500)
        self.assertEqual(self.get(self.serve(), "/health")[0], 404)
        # A (status, body) answer: the scheduler's 503 while its fleet is stalled.
        code, headers, _ = self.get(self.serve(health=lambda: (503, {"v": 1, "stalled": True})), "/health")
        self.assertEqual((code, headers["Content-Type"]), (503, "application/json"))


if __name__ == "__main__":
    unittest.main()
