#!/usr/bin/env python3
"""The EC2 spot instance agent: runs one GitHub Actions job on this instance, then powers it off.

Installed on the instance image with ci-spot-agent.service (a systemd unit that starts it once at boot, as root).
One file, stdlib only, Linux only (it needs iptables, systemd and EC2's metadata service). It never imports the
rest of the package, so the image needs only this file.

1. Setup. Reads its user data from IMDSv2 (JSON written by the provider's user_data hook: controller_url, token,
   class, and the settings' `agent` keys) and its instance id. Then it drops metadata service access for the job
   user: an iptables (and ip6tables) OUTPUT rule with an owner match rejects that user's packets to the metadata
   address, so a job can read neither the token in the user data nor the instance role's credentials.
2. Run. Posts /host/hello with the token until the controller answers with the runner's JIT config (202 means
   "not minted yet"; 403 means this instance will never get one, and it powers off). Then it runs the Actions
   runner (`run.sh --jitconfig ...`) as the unprivileged job user, with that user's own groups (whether it is in
   the docker group is the image profile's choice).
3. Reclaim notice. Before each /host/hello, and every poll_s seconds (5) while the runner runs, it reads
   spot/instance-action and posts /host/interrupt once when AWS schedules the reclaim. A notice posted before the
   config is handed out makes the controller refuse it (403), and the agent powers off.
4. Finish. Posts /host/exit with the runner's exit status, then powers off. The launch sets
   InstanceInitiatedShutdownBehavior=terminate, so powering off terminates the instance.

The user data keys it reads beyond the provider's: job_user (runner), runner_dir (/opt/actions-runner),
hello_deadline_s (900), poll_s (5), post_attempts (30).
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

IMDS_URL = "http://169.254.169.254"  # leak-check: allow the EC2 instance metadata service's fixed link-local address
IMDS_V4 = "169.254.169.254/32"  # leak-check: allow the same address, as the firewall rule's destination
IMDS_V6 = "fd00:ec2::254/128"
DEFAULTS = {"job_user": "runner", "runner_dir": "/opt/actions-runner", "hello_deadline_s": 900, "poll_s": 5,
            "post_attempts": 30}
SPOT_ACTION = "/latest/meta-data/spot/instance-action"


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), file=sys.stderr, flush=True)


class Refused(Exception):
    """The controller will never give this instance a runner."""


class Agent:
    """Every outside effect is injectable: `opener` (HTTP), `command` (iptables), `runner(jit, config)` -> exit
    status, `poweroff()`, `clock`/`sleep`, and `wait(stop, seconds)` -> stop is set (the reclaim poll's pause)."""

    def __init__(self, imds_url=IMDS_URL, opener=urllib.request.urlopen, command=None, runner=None, poweroff=None,
                 clock=time.monotonic, sleep=time.sleep, wait=None):
        self.imds_url, self.opener = imds_url.rstrip("/"), opener
        self.command = command or (lambda argv: subprocess.run(argv, check=False).returncode)
        self.runner = runner or run_runner
        self.poweroff = poweroff or (lambda: subprocess.run(["systemctl", "poweroff"], check=False))
        self.clock, self.sleep = clock, sleep
        self.wait = wait or (lambda stop, seconds: stop.wait(seconds))
        self.imds_token = None
        self.config = None
        self.instance_id = None
        self.interrupt_posted = False

    # ------------------------------------------------------------------ IMDS

    def imds(self, path):
        """GET `path` from IMDSv2: the body, or None for 404."""
        for _ in range(2):
            if self.imds_token is None:
                request = urllib.request.Request(self.imds_url + "/latest/api/token", method="PUT",
                                                 headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"})
                with self.opener(request, timeout=2) as response:
                    self.imds_token = response.read().decode().strip()
            request = urllib.request.Request(self.imds_url + path,
                                             headers={"X-aws-ec2-metadata-token": self.imds_token})
            try:
                with self.opener(request, timeout=2) as response:
                    return response.read().decode()
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return None
                if error.code != 401:
                    raise
                self.imds_token = None  # expired: one new session
        raise OSError("IMDS refused the session token twice")

    # ------------------------------------------------------------- controller

    def post(self, path, body, attempts=None):
        """POST `body` to the controller with the token: (status, JSON). Network errors, 5xx and 503 not_ready are
        tried again; any other answer is returned."""
        attempts = attempts or self.config["post_attempts"]
        data = json.dumps({"instance": self.instance_id, **body}).encode()
        for attempt in range(attempts):
            request = urllib.request.Request(self.config["controller_url"].rstrip("/") + path, data=data,
                                             method="POST", headers={"Content-Type": "application/json",
                                                                     "Authorization": f"Bearer {self.config['token']}"})
            try:
                with self.opener(request, timeout=30) as response:
                    status, raw = response.status, response.read()
            except urllib.error.HTTPError as error:
                status, raw = error.code, error.read()
            except OSError as error:
                log("post_failed", path=path, error=f"{type(error).__name__}: {error}")
                self.sleep(min(30, 2 ** attempt))
                continue
            try:
                answer = json.loads(raw) if raw else {}
            except ValueError:
                answer = {}
            if status >= 500 and attempt < attempts - 1:
                self.sleep(answer.get("retry_after_s") or min(30, 2 ** attempt))
                continue
            return status, answer
        return None, {}

    # ------------------------------------------------------------------- steps

    def setup(self):
        """Read the user data and instance id, then drop IMDS for the job user."""
        user_data = json.loads(self.imds("/latest/user-data") or "{}")
        self.config = {**DEFAULTS, **user_data}
        if not self.config.get("controller_url") or not self.config.get("token"):
            raise Refused("user data names no controller_url or token")
        self.instance_id = (self.imds("/latest/meta-data/instance-id") or "").strip()
        user = self.config["job_user"]
        for tool, destination in (("iptables", IMDS_V4), ("ip6tables", IMDS_V6)):
            rule = ["OUTPUT", "-d", destination, "-m", "owner", "--uid-owner", user, "-j", "REJECT"]
            if self.command([tool, "-C", *rule]) != 0 and self.command([tool, "-I", *rule]) != 0:
                if tool == "iptables":
                    raise Refused("could not drop the metadata service for the job user")
                log("ip6tables_rule_failed", user=user)  # no IPv6 metadata endpoint on this instance
        log("setup", instance=self.instance_id, job_user=user, cls=self.config.get("class"))

    def hello(self):
        """The runner's JIT config. Raises Refused when the controller says never, or the deadline passes."""
        deadline = self.clock() + self.config["hello_deadline_s"]
        while self.clock() < deadline:
            # A reclaim scheduled while this waits is reported first: the controller then refuses the config (403),
            # so no runner registers on an instance EC2 is about to take back.
            self.check_interrupt()
            status, answer = self.post("/host/hello", {})
            if status == 200 and answer.get("jitconfig"):
                return answer["jitconfig"]
            if status == 403:
                raise Refused(f"hello refused: {answer.get('error')}")
            self.sleep(answer.get("retry_after_s") or 5)
        raise Refused("no runner config before hello_deadline_s")

    def check_interrupt(self):
        """One poll of the spot notice; posts /host/interrupt the first time AWS names an action."""
        if self.interrupt_posted:
            return
        try:
            body = self.imds(SPOT_ACTION)
        except Exception as error:  # noqa: BLE001 - a failed poll (a truncated IMDS answer, say) never stops the agent
            log("spot_poll_failed", error=f"{type(error).__name__}: {error}")
            return
        if body is None:
            return
        try:
            notice = json.loads(body)
        except ValueError:
            notice = {}
        self.interrupt_posted = True
        status, _ = self.post("/host/interrupt", {"action": notice.get("action"), "time": notice.get("time")})
        log("interrupt_posted", status=status, action=notice.get("action"), time=notice.get("time"))

    def watch(self, stop):
        while not stop.is_set():
            self.check_interrupt()
            if self.wait(stop, self.config["poll_s"]):
                return

    def run(self):
        """The whole life of the instance. Always ends in poweroff."""
        try:
            self.setup()
            jit = self.hello()
        except Refused as error:
            log("refused", reason=str(error))
            self.poweroff()
            return 1
        stop = threading.Event()
        watcher = threading.Thread(target=self.watch, args=(stop,), name="spot-notice", daemon=True)
        watcher.start()
        try:
            status = self.runner(jit, self.config)
        except Exception as error:  # noqa: BLE001 - the instance must still report and power off
            log("runner_failed", error=f"{type(error).__name__}: {error}")
            status = 1
        finally:
            del jit
            stop.set()
        exit_info = {"signal": -status} if status < 0 else {"code": status}
        code, _ = self.post("/host/exit", {"exit": exit_info})
        log("exit_posted", status=code, **exit_info)
        self.poweroff()
        return 0


def run_runner(jit, config):
    """The Actions runner as the job user, with that user's own groups. Its exit status (negative: a signal)."""
    import pwd  # Linux only: imported here so the module loads anywhere for its tests

    user = pwd.getpwnam(config["job_user"])
    runner_dir = config["runner_dir"]
    env = {"HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name, "LANG": "C.UTF-8",
           "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
    process = subprocess.Popen([os.path.join(runner_dir, "run.sh"), "--jitconfig", jit], cwd=runner_dir, env=env,
                               user=user.pw_uid, group=user.pw_gid,
                               extra_groups=os.getgrouplist(user.pw_name, user.pw_gid))
    return process.wait()


if __name__ == "__main__":
    sys.exit(Agent().run())
