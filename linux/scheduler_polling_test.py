"""Polling mode: the scheduler runs without a webhook or a public URL.

The real GitHub client runs behind the scheduler against scheduler_repositories_test's fake network, so the requests
asserted are the ones GitHub would get; fcd, the host and the clock are scheduler_test's fakes (synthetic time).
"""

import collections
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request

import github_app
import scheduler
import scheduler_test
from scheduler_repositories_test import TEMPLATE, FakeNetwork, RepositoriesCase
from scheduler_test import REPO, T0, FakeResponse, iso, payload

# The requests the webhook-mode scenario below made on main before polling mode existed: [method, path, how many times],
# sorted (a runs listing reads its statuses in parallel). Recorded by running the same scenario on main's scheduler.py.
WEBHOOK_CALLS = Path(__file__).with_name("scheduler.webhook-calls.json")
RECORD_ENV = "SCHED_RECORD_WEBHOOK_CALLS"  # set to a path to write this scenario's calls there instead of comparing


RELEASE = ".github/workflows/release.yml"  # a workflow whose runs the demand poll has seen no server job in


class LimitingNetwork(FakeNetwork):
    """The fake network, with run listings of any status, run `updated_at`s, and rate-limit answers."""

    def __init__(self):
        super().__init__()
        self.limit = None  # (status, headers) every request gets while set
        self.clock = None
        self.times = []  # when each request was sent, on self.clock

    def __call__(self, request, timeout):
        self.times.append(self.clock() if self.clock else None)
        if self.limit is not None:
            path = request.full_url.split("api.github.com", 1)[1]
            self.sent.append((request.get_method(), path, None))
            status, headers = self.limit
            raise urllib.error.HTTPError(request.full_url, status, "rate limited", headers,
                                         io.BytesIO(b'{"message": "API rate limit exceeded"}'))
        return super().__call__(request, timeout)


def a_run(run_id, repository, created=0, updated="a", path=".github/workflows/ci.yml"):
    return {"id": run_id, "run_attempt": 1, "status": "queued", "path": path, "name": "CI",
            "created_at": iso(created), "updated_at": updated, "event": "push", "head_branch": "main",
            "head_repository": {"full_name": repository}, "repository": {"full_name": repository}}


def server_job(job_id, run_id, created=0):
    return payload(job_id, "queued", run_id=run_id, created_at=iso(created))["workflow_job"]


def hosted_job(job_id, run_id):
    return payload(job_id, "in_progress", labels=["ubuntu-24.04"], run_id=run_id)["workflow_job"]


class Scenario(RepositoriesCase):
    """Two repositories, one served job each, then a late second-stage job in an old run of a workflow no poll
    knows: the job webhook mode learns of by its delivery, and polling mode only by reading the run's jobs."""

    async def quietly(self, coroutine):
        out = []

        async def run():
            out.append(await coroutine)
        await self.logged(run())
        return out[0]

    async def run_scenario(self, deliver):
        net = self.network
        net.queued_runs[REPO] = [(a_run(7, REPO), [server_job(1, 7)])]
        net.queued_runs[TEMPLATE] = [(a_run(70, TEMPLATE, path=RELEASE), [hosted_job(2, 70)])]
        self.sched.reconcile_at = 0.0
        if deliver:
            self.send(1, "queued", run_id=7)
        for second in range(240):
            if second == 150:
                # Stage two of the old run: a server job, with no change a poll would read the run again for.
                net.queued_runs[TEMPLATE] = [(a_run(70, TEMPLATE, updated="b", path=RELEASE),
                                              [hosted_job(2, 70), server_job(3, 70, 150)])]
                if deliver:
                    self.send(3, "queued", repository=TEMPLATE, run_id=70)
            self.sched.step()
            await self.sched.idle()
            self.clock.advance(1.0)
        counted = collections.Counter((method, path) for method, path, _body in net.sent)
        return sorted([method, path, count] for (method, path), count in counted.items())


class WebhookModeTests(Scenario):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.network = LimitingNetwork()

    async def test_webhook_mode_makes_exactly_the_requests_it_made_before_polling_mode(self):
        calls = await self.quietly(self.run_scenario(deliver=True))
        if os.environ.get(RECORD_ENV):  # main's Config has no `polling`: record before asking for it
            Path(os.environ[RECORD_ENV]).write_text("[\n" + ",\n".join(json.dumps(call) for call in calls) + "\n]\n")
            self.skipTest("recorded")
        self.assertFalse(self.sched.cfg.polling)
        self.assertEqual(calls, json.loads(WEBHOOK_CALLS.read_text()))
        self.assertEqual({job.id for job in self.sched.jobs.values()}, {1, 3})
        self.assertNotIn("queued_polls", self.sched.counters)

    async def test_without_a_delivery_webhook_mode_learns_of_the_late_job_only_at_the_next_reconcile(self):
        # What polling mode fixes: the demand poll does not read an old run of a workflow it does not know.
        await self.quietly(self.run_scenario(deliver=False))
        self.assertEqual({job.id for job in self.sched.jobs.values()}, {1})


class PollingCase(Scenario):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.network = LimitingNetwork()
        self.sched = self.make(repositories=self.repositories, secret_path=None)
        self.sched.callers_path = self.tmp / "callers.json"

    def make(self, **overrides):
        sched = super().make(**overrides)
        sched.github.now = self.clock  # the rate limit's reset is read on the scheduler's (synthetic) clock
        return sched

    async def second(self):
        self.sched.step()
        await self.sched.idle()
        self.clock.advance(1.0)


class PollingModeTests(PollingCase):
    async def test_a_job_queued_in_any_configured_repository_gets_a_runner_within_one_interval(self):
        self.assertTrue(self.sched.cfg.polling)
        self.assertEqual(self.sched.cfg.queued_poll_s, 15.0)
        net = self.network
        net.queued_runs[TEMPLATE] = [(a_run(70, TEMPLATE, created=-600), [hosted_job(2, 70)])]
        self.sched.reconcile_at = float("inf")  # no reconcile: the queued poll alone must find it

        async def run():
            for _ in range(30):
                await self.second()
            # Stage two of a ten-minute-old run of a workflow the demand poll does not know: no webhook says it.
            net.queued_runs[TEMPLATE] = [(a_run(70, TEMPLATE, created=-600, updated="b"),
                                          [hosted_job(2, 70), server_job(3, 70, self.clock() - T0)])]
            queued_at = self.clock()
            while 3 not in self.sched.jobs or not any(vm.job_id == 3 or vm.repository == TEMPLATE
                                                      for vm in self.sched.vms if vm.state == "assigned"):
                self.assertLessEqual(self.clock() - queued_at, self.sched.cfg.queued_poll_s, "not served in one interval")
                await self.second()
        await self.logged(run())
        self.assertEqual(self.sched.jobs[3].repository, TEMPLATE)
        self.assertEqual([path for path, _body in self.mints()], [f"/repos/{TEMPLATE}/actions/runners/generate-jitconfig"])
        self.assertGreaterEqual(self.sched.counters["queued_polls"], 2)

    async def test_polling_adds_only_job_reads_to_the_webhook_requests_and_finds_the_late_job(self):
        calls = await self.quietly(self.run_scenario(deliver=False))
        self.assertEqual({job.id for job in self.sched.jobs.values()}, {1, 3})
        before = {(method, path): count for method, path, count in json.loads(WEBHOOK_CALLS.read_text())}
        after = {(method, path): count for method, path, count in calls}
        extra = {key for key in after if after[key] > before.get(key, 0)}
        self.assertTrue(extra)
        for method, path in extra:  # runs listings and job listings, nothing else
            self.assertEqual(method, "GET")
            self.assertRegex(path, r"/actions/runs(\?status=|/\d+/jobs\?|/\d+$)")

    async def test_a_rate_limit_answer_holds_every_read_until_its_reset_and_is_logged_once(self):
        net = self.network
        net.clock = self.clock
        net.queued_runs[REPO] = [(a_run(7, REPO), [server_job(1, 7)])]
        self.sched.reconcile_at = 0.0
        limited_at, reset = None, None

        async def run():
            nonlocal limited_at, reset
            for second in range(250):  # before the fork-setting read at 300 s, which the fake network does not serve
                if second == 10:
                    limited_at, reset = self.clock(), self.clock() + 120
                    net.limit = (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(reset))})
                if reset is not None and self.clock() >= reset:
                    net.limit = None
                await self.second()
        events = await self.logged(run())
        limited = [e for e in events if e["event"] == "github_rate_limited"]
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["until"], reset)
        self.assertEqual([e["event"] for e in events if e["event"].endswith("_failed")], [])
        during = [t for t in net.times if limited_at <= t < reset]
        self.assertEqual(len(during), 1, "only the request GitHub refused is sent before the reset")
        self.assertTrue([t for t in net.times if t >= reset], "reading resumes after the reset")
        self.assertEqual(self.sched.counters["github_rate_limited"], 1)

    async def test_a_secondary_limit_holds_for_its_retry_after(self):
        github = self.sched.github
        self.network.limit = (429, {"retry-after": "30"})
        with self.assertRaises(scheduler.GithubError) as caught:
            github.request("GET", f"/repos/{REPO}/actions/runners")
        self.assertEqual((caught.exception.status, caught.exception.reset_at), (429, self.clock() + 30))
        self.network.limit = None
        sent = len(self.network.sent)
        with self.assertRaises(scheduler.GithubError):
            github.for_repository(TEMPLATE).request("GET", f"/repos/{TEMPLATE}/actions/runners")  # one limit for all
        self.assertEqual(len(self.network.sent), sent)
        self.clock.advance(30)
        github.request("GET", f"/repos/{REPO}/actions/runners?per_page=100&page=1")
        self.assertEqual(len(self.network.sent), sent + 1)

    async def test_a_hold_that_begins_and_ends_between_two_steps_is_still_logged_once(self):
        self.network.queued_runs[REPO] = [(a_run(7, REPO), [server_job(1, 7)])]
        self.sched.reconcile_at = 0.0

        async def run():
            self.network.limit = (403, {"retry-after": "1"})
            self.sched.step()  # its first read is refused and starts a one-second hold
            await self.sched.idle()
            self.network.limit = None
            self.clock.advance(2.0)  # the hold is over before the scheduler looks again
            for _ in range(3):
                await self.second()
        events = await self.logged(run())
        self.assertEqual([e["event"] for e in events if e["event"] == "github_rate_limited"], ["github_rate_limited"])
        self.assertEqual([e["event"] for e in events if e["event"].endswith("_failed")], [])

    async def test_the_next_queued_read_starts_one_interval_after_the_last_one_started_however_long_it_took(self):
        net = self.network
        net.clock = self.clock
        for repository, first in ((REPO, 10), (TEMPLATE, 100)):
            net.queued_runs[repository] = [(a_run(first + n, repository), [hosted_job(first * 10 + n, first + n)])
                                           for n in range(10)]
        slow = net.__call__

        def answer(request, timeout):
            self.clock.advance(0.2)  # each request takes 0.2 s
            return slow(request, timeout)
        net.__call__ = answer
        self.sched.github.opener = self.sched.client(TEMPLATE).opener = answer
        started = self.clock()
        await self.logged(self.sched.poll_queued())
        self.assertGreater(self.clock() - started, 5.0)  # 2 x (4 listings + 10 job reads) x 0.2 s
        self.assertEqual(self.sched.queued_poll_at, started + self.sched.cfg.queued_poll_s)


class HoldCheckTests(PollingCase):
    """The hold is checked just before a request is sent: one that begins meanwhile (another reader's answer) stops it."""

    def test_a_hold_that_begins_while_the_token_is_minted_stops_the_request(self):
        github = self.sched.github

        def mint():
            github.limit.note(self.clock() + 60, self.clock())  # another reader's 403 lands meanwhile
            return "ghs_TEST"
        github.token = type("Token", (), {"get": staticmethod(mint), "expires_at": float("inf")})()
        with self.assertRaises(scheduler.GithubError) as caught:
            github.request("GET", f"/repos/{REPO}/actions/runners")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(self.network.sent, [])

    def test_a_hold_that_begins_before_a_401_retry_stops_the_retry(self):
        github, sent = self.sched.github, []

        def opener(request, timeout):
            sent.append(request.full_url)
            github.limit.note(self.clock() + 60, self.clock())  # another reader's 403 lands meanwhile
            raise urllib.error.HTTPError(request.full_url, 401, "expired", {}, io.BytesIO(b"{}"))
        github.opener = opener
        github.token.expires_at = 0
        with self.assertRaises(scheduler.GithubError) as caught:
            github.request("GET", f"/repos/{REPO}/actions/runners")
        self.assertEqual((caught.exception.status, len(sent)), (429, 1))

    def test_a_hold_that_begins_while_the_token_is_signed_stops_its_mint_requests(self):
        sent = []

        def opener(request, timeout=None):
            sent.append(request.full_url)
            raise AssertionError("no request may reach GitHub during the hold")
        github = scheduler.GitHub(self.sched.cfg, opener=opener, now=self.clock, sleep=lambda _s: None)

        def signed(*_args):
            github.limit.note(self.clock() + 60, self.clock())  # another reader's 403 lands while the JWT is signed
            return "jwt"
        with unittest.mock.patch.object(github_app, "app_jwt", signed):
            with self.assertRaises(scheduler.GithubError) as caught:
                github.request("GET", f"/repos/{REPO}/actions/runners")
        self.assertEqual((caught.exception.status, sent), (429, []))

    def test_a_hold_is_recorded_reset_first_so_a_reader_between_the_writes_never_sees_a_hold_without_one(self):
        writes = []

        class Recorded(scheduler.RateLimit):
            def __setattr__(self, name, value):
                if name in ("until", "holds") and "lock" in self.__dict__:
                    writes.append(name)
                super().__setattr__(name, value)
        Recorded().note(1060.0, 1000.0)
        self.assertEqual(writes, ["until", "holds"])

    async def test_the_scheduler_reads_the_hold_under_its_lock(self):
        limit = self.sched.github.limit
        limit.lock.acquire()  # a reader thread is recording a hold
        limit.holds, limit.until = 1, None  # half-way, in any order
        done = []
        thread = threading.Thread(target=lambda: done.append(self.sched.rate_limited(self.clock())))
        thread.start()
        thread.join(0.05)
        self.assertEqual(done, [])  # it waits for the record to finish
        limit.until = self.clock() + 60
        limit.lock.release()
        thread.join()
        self.assertEqual(done, [True])

    def test_updates_to_the_reset_are_serialised_and_keep_the_latest(self):
        limit = scheduler.RateLimit()
        now = 1000.0
        limit.lock.acquire()
        threads = [threading.Thread(target=limit.note, args=(reset, now)) for reset in (now + 2400, now + 60)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(0.05)
        self.assertIsNone(limit.until)  # both wait for the lock: neither checks while the other sets
        limit.lock.release()
        for thread in threads:
            thread.join()
        self.assertEqual((limit.until, limit.holds), (now + 2400, 1))
        limit.note(now + 30, now)  # a shorter reset never shortens the hold
        self.assertEqual(limit.until, now + 2400)


class ListenerTests(unittest.TestCase):
    """The listener a config without `webhook` or `public_url` starts: local /status and /health only."""

    def start(self, **overrides):
        tmp = Path(tempfile.mkdtemp(prefix="sched-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        cfg = scheduler_test.config(tmp, **{"port": 0, **overrides})
        self.delivered, self.placed = [], []
        intake = type("Intake", (), {"apply": lambda _self, event, body: self.delivered.append(event) or True})()
        sched = type("Sched", (), {
            "place_from_http": lambda _self, body, auth: self.placed.append(body) or (200, {"placement": "server"}),
            "listener_options": lambda _self: {},
        })()
        server = scheduler.start_listener(cfg, sched, intake, status=lambda: {"v": 1}, page=lambda public: "<p>",
                                          health=lambda: {"ok": True})
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def ask(self, url, body=None, headers=None):
        request = urllib.request.Request(url, data=body, headers=headers or {}, method="POST" if body else "GET")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            error.close()
            return error.code

    def test_polling_mode_serves_status_and_health_and_takes_no_delivery_and_no_place(self):
        base = self.start(secret_path=None)
        self.assertEqual([self.ask(base + path) for path in ("/health", "/status.json", "/status")], [200, 200, 200])
        signed = {"X-GitHub-Event": "workflow_job", "X-Hub-Signature-256": "sha256=0"}
        self.assertEqual(self.ask(base + "/", b"{}", signed), 404)
        self.assertEqual(self.ask(base + "/place", b"{}"), 404)
        self.assertEqual((self.delivered, self.placed), ([], []))

    def test_polling_mode_serves_place_once_public_url_is_set(self):
        base = self.start(secret_path=None, public_url="https://ci.example.com")
        self.assertEqual(self.ask(base + "/place", b"{}"), 200)
        self.assertEqual(self.placed, [{}])

    def test_webhook_mode_takes_signed_deliveries_and_place_as_before(self):
        secret = Path(tempfile.mkdtemp(prefix="sched-test-")) / "secret"
        secret.write_bytes(b"s3cret\n")
        self.addCleanup(lambda: __import__("shutil").rmtree(secret.parent, ignore_errors=True))
        base = self.start(secret_path=str(secret))
        body = b'{"action": "queued"}'
        signature = "sha256=" + __import__("hmac").new(b"s3cret", body, "sha256").hexdigest()
        self.assertEqual(self.ask(base + "/", body, {"X-GitHub-Event": "workflow_job", "X-Hub-Signature-256": signature}), 202)
        self.assertEqual(self.ask(base + "/place", b"{}"), 200)
        self.assertEqual(self.delivered, ["workflow_job"])


class PollingConfigTests(unittest.TestCase):
    def load(self, raw, env=None):
        with tempfile.TemporaryDirectory(prefix="sched-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"repositories": [REPO, TEMPLATE], "github_app": {}, **raw}))
            return scheduler.load_config(path, env=env or {}, root=tmp)

    def test_a_config_without_webhook_or_public_url_starts_in_polling_mode(self):
        cfg = self.load({})
        self.assertEqual((cfg.polling, cfg.secret_path, cfg.public_url, cfg.port, cfg.queued_poll_s),
                         (True, None, None, 8787, 15.0))
        self.assertEqual(cfg.repositories, (REPO, TEMPLATE))
        self.assertEqual(self.load({"scheduler": {"queued_poll_s": 30}}).queued_poll_s, 30)
        self.assertEqual(self.load({}, env={"SCHED_QUEUED_POLL_S": "5"}).queued_poll_s, 5.0)
        self.assertEqual(self.load({"public_url": "https://ci.example.com/"}).public_url, "https://ci.example.com")
        with self.assertRaisesRegex(ValueError, "invalid_public_url"):
            self.load({"public_url": "ci.example.com"})

    def test_the_workflows_to_poll_are_optional_in_both_modes(self):
        self.assertEqual(self.load({}).poll_workflows, [])  # polling mode: the queued poll reads every workflow
        self.assertEqual(self.load({"webhook": {"secret_path": "/s"}}).poll_workflows, [])
        cfg = self.load({}, env={"SCHED_POLL_WORKFLOWS": '["ci.yml"]'})
        self.assertEqual((cfg.polling, cfg.poll_workflows), (True, ["ci.yml"]))
        self.assertEqual(self.load({"scheduler": {"poll_workflows": ["ci.yml"]}}).poll_workflows, ["ci.yml"])

    def test_the_workflows_to_poll_must_be_a_list_of_names(self):
        for value in ("ci.yml", [""], ["ci.yml", 3], None):
            for raw in ({"scheduler": {"poll_workflows": value}},
                        {"scheduler": {"poll_workflows": value}, "webhook": {"secret_path": "/s"}}):
                with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "^invalid_poll_workflows:"):
                    self.load(raw)
        with self.assertRaisesRegex(ValueError, "^invalid_poll_workflows:"):
            self.load({}, env={"SCHED_POLL_WORKFLOWS": '"ci.yml"'})

    def test_the_defaults_carry_no_deployment_workflow(self):
        # The package names no workflow of any deployment: with nothing set, nothing is polled by name.
        self.assertEqual(scheduler.Config(repo=REPO, app={}, secret_path=None, root=Path(".")).poll_workflows, [])
        self.assertEqual(self.load({}).poll_workflows, [])

    def test_webhook_mode_loads_as_before(self):
        cfg = self.load({"webhook": {"secret_path": "/s", "port": 9999}, "public_url": "not a url"})
        self.assertEqual((cfg.polling, cfg.secret_path, cfg.port, cfg.public_url), (False, "/s", 9999, None))
        with self.assertRaisesRegex(ValueError, "invalid_webhook"):
            self.load({"webhook": {"port": 9999}})


if __name__ == "__main__":
    unittest.main()
