"""The instance agent (agent.py) against a fake IMDSv2 and a fake controller, both real HTTP servers on 127.0.0.1,
with a fake runner. The reclaim poll's pause is a pair of semaphores the fake runner drives: no real waiting."""

import http.client
import http.server
import json
import threading
import unittest

from ec2_spot.agent import agent

TOKEN = "instance-token"
INSTANCE = "i-0123456789abcdef0"
DEADLOCK_GUARD_S = 10  # only ever reached when the agent is broken


class Server:
    """A tiny HTTP server: `answer(method, path, headers, body)` -> (status, body bytes)."""

    def __init__(self, answer):
        self.requests = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.requests.append((self.command, self.path, dict(self.headers), body))
                status, raw = answer(self.command, self.path, self.headers, body)
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_PUT = do_POST = handle_one

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeImds:
    def __init__(self, user_data):
        self.user_data = user_data
        self.action = None  # the spot notice, once AWS schedules a reclaim
        self.server = Server(self.answer)

    def answer(self, method, path, headers, body):
        if method == "PUT" and path == "/latest/api/token":
            return 200, b"imds-session"
        if headers.get("X-aws-ec2-metadata-token") != "imds-session":
            return 401, b""
        if path == "/latest/user-data":
            return 200, json.dumps(self.user_data).encode()
        if path == "/latest/meta-data/instance-id":
            return 200, INSTANCE.encode()
        if path == agent.SPOT_ACTION and self.action is not None:
            return 200, json.dumps(self.action).encode()
        return 404, b""


class FakeController:
    def __init__(self, hello=((200, {"jitconfig": "jit-config"}),)):
        self.hello = list(hello)
        self.posts = []
        self.interrupted = threading.Event()
        self.server = Server(self.answer)

    def answer(self, method, path, headers, body):
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return 403, b'{"error": "forbidden"}'
        payload = json.loads(body)
        self.posts.append((path, payload))
        if path == "/host/hello":
            if callable(self.hello):
                status, answer = self.hello()
            else:
                status, answer = self.hello.pop(0) if len(self.hello) > 1 else self.hello[0]
            return status, json.dumps(answer).encode()
        if path == "/host/interrupt":
            self.interrupted.set()
        return 200, b'{"recorded": true}'

    def paths(self):
        return [path for path, _ in self.posts]


class AgentCase(unittest.TestCase):
    def setUp(self):
        self.controller = FakeController()
        self.addCleanup(self.controller.server.close)
        self.imds = FakeImds({"v": 1, "controller_url": self.controller.server.url, "token": TOKEN, "class": "x",
                              "job_user": "ci-job"})
        self.addCleanup(self.imds.server.close)
        self.commands, self.poweroffs, self.sleeps, self.waits = [], [], [], []
        # The reclaim poll pauses in wait(): it says "checked" and waits for the runner's next "tick".
        self.checked, self.tick = threading.Semaphore(0), threading.Semaphore(0)
        self.addCleanup(lambda: [self.tick.release() for _ in range(10)])

    def wait(self, stop, seconds):
        self.waits.append(seconds)
        self.checked.release()
        self.tick.acquire(timeout=DEADLOCK_GUARD_S)
        return stop.is_set()

    def make(self, runner, command=lambda argv: 0):
        def record(argv):
            self.commands.append(argv)
            return command(argv)

        return agent.Agent(imds_url=self.imds.server.url, command=record, runner=runner,
                           poweroff=lambda: self.poweroffs.append(True), clock=lambda: 0.0,
                           sleep=self.sleeps.append, wait=self.wait)

    def poll(self):
        """Let the reclaim poll run once more, and wait until it has."""
        self.tick.release()
        self.assertTrue(self.checked.acquire(timeout=DEADLOCK_GUARD_S))


class AgentTests(AgentCase):
    def test_a_spot_notice_is_posted_once_and_the_instance_powers_off_after_the_exit(self):
        seen = {}

        def runner(jit, config):
            seen["jit"], seen["user"] = jit, config["job_user"]
            self.assertTrue(self.checked.acquire(timeout=DEADLOCK_GUARD_S))  # the first poll: no notice
            self.assertEqual(self.controller.paths(), ["/host/hello"])
            self.imds.action = {"action": "terminate", "time": "2027-01-15T08:00:00Z"}
            self.poll()  # the notice: posted
            self.assertTrue(self.controller.interrupted.is_set())
            self.poll()
            self.poll()  # still the notice: never posted again
            self.assertEqual(self.poweroffs, [])  # not before the exit
            return 143

        self.assertEqual(self.make(runner).run(), 0)
        self.assertEqual(seen, {"jit": "jit-config", "user": "ci-job"})
        self.assertEqual(self.controller.paths(), ["/host/hello", "/host/interrupt", "/host/exit"])
        self.assertEqual(self.controller.posts[1][1], {"instance": INSTANCE, "action": "terminate",
                                                       "time": "2027-01-15T08:00:00Z"})
        self.assertEqual(self.controller.posts[2][1], {"instance": INSTANCE, "exit": {"code": 143}})
        self.assertEqual(self.poweroffs, [True])
        self.assertEqual(set(self.waits), {5})  # polled every 5 s

    def test_setup_drops_the_metadata_service_for_the_job_user_before_any_runner_config(self):
        def runner(jit, config):
            self.assertTrue(self.checked.acquire(timeout=DEADLOCK_GUARD_S))
            return 0

        self.make(runner, command=lambda argv: 1 if "-C" in argv else 0).run()
        rule = ["OUTPUT", "-d", agent.IMDS_V4, "-m", "owner", "--uid-owner", "ci-job", "-j", "REJECT"]
        self.assertEqual(self.commands[:2], [["iptables", "-C", *rule], ["iptables", "-I", *rule]])
        self.assertEqual(self.commands[3][:4], ["ip6tables", "-I", "OUTPUT", "-d"])
        self.assertEqual(self.controller.paths(), ["/host/hello", "/host/exit"])

    def test_a_firewall_that_cannot_be_set_gets_no_runner_config_and_powers_off(self):
        self.assertEqual(self.make(lambda jit, config: self.fail("ran"), command=lambda argv: 1).run(), 1)
        self.assertEqual(self.controller.posts, [])
        self.assertEqual(self.poweroffs, [True])

    def test_hello_waits_while_the_runner_is_minted_and_a_refusal_powers_off(self):
        self.controller.hello = [(202, {"retry_after_s": 3}), (200, {"jitconfig": "jit-late"})]

        def runner(jit, config):
            self.assertTrue(self.checked.acquire(timeout=DEADLOCK_GUARD_S))
            self.assertEqual(jit, "jit-late")
            return 0

        self.make(runner).run()
        self.assertEqual(self.sleeps, [3])
        self.controller.posts.clear()
        self.poweroffs.clear()
        self.controller.hello = [(403, {"error": "no_runner"})]
        self.assertEqual(self.make(lambda jit, config: self.fail("ran")).run(), 1)
        self.assertEqual((self.controller.paths(), self.poweroffs), (["/host/hello"], [True]))

    def test_a_reclaim_scheduled_while_hello_waits_is_posted_before_the_next_hello_and_the_refusal_powers_off(self):
        # The config is not minted yet (202). AWS schedules the reclaim during that wait; once the notice is posted,
        # the controller refuses the config, as the provider does.
        hellos = []

        def hello():
            hellos.append(True)
            if self.controller.interrupted.is_set():
                return 403, {"error": "interrupted"}
            if len(hellos) > 2:  # an agent that never reports the notice gets a config: ends the test, failing it
                return 200, {"jitconfig": "jit-config"}
            self.imds.action = {"action": "terminate", "time": "2027-01-15T08:00:00Z"}
            return 202, {"retry_after_s": 3}

        self.controller.hello = hello
        self.assertEqual(self.make(lambda jit, config: self.fail("ran")).run(), 1)
        self.assertEqual(self.controller.paths(), ["/host/hello", "/host/interrupt", "/host/hello"])
        self.assertEqual(self.controller.posts[1][1], {"instance": INSTANCE, "action": "terminate",
                                                       "time": "2027-01-15T08:00:00Z"})
        self.assertEqual(self.poweroffs, [True])

    def test_a_spot_poll_that_fails_while_hello_waits_does_not_stop_the_agent(self):
        self.controller.hello = [(202, {"retry_after_s": 3}), (200, {"jitconfig": "jit-late"})]
        def runner(jit, config):
            self.assertTrue(self.checked.acquire(timeout=DEADLOCK_GUARD_S))  # the watcher's poll failed too, and went on
            return 0

        instance = self.make(runner)
        read = instance.imds

        def imds(path):
            if path == agent.SPOT_ACTION:
                raise http.client.IncompleteRead(b"")  # an HTTPException, not an OSError
            return read(path)

        instance.imds = imds
        self.assertEqual(instance.run(), 0)
        self.assertEqual(self.controller.paths(), ["/host/hello", "/host/hello", "/host/exit"])
        self.assertEqual(self.poweroffs, [True])


if __name__ == "__main__":
    unittest.main()
