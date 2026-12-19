"""SIMULATED guest boundaries only; no KVM, Docker, systemd or registration."""
import base64
import errno
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import tempfile
import signal
import socket
import stat
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error

spec = importlib.util.spec_from_file_location("fc_guest", Path(__file__).with_name("firecracker_guest_agent.py"))
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)
# Never look at the surrounding CI job's diagnostic directory.
agent._DIAG_ROOT = None
ID, REQUEST = "a" * 32, "b" * 32
CMDLINE = f"ci.fc_id={ID} ci.fc_ip=172.31.254.2/30 ci.fc_gateway=172.31.254.1 ci.fc_dns=1.1.1.1,9.9.9.9 ci.fc_job_seconds=1200"
JIT = base64.b64encode(b"SIMULATED_JIT_CONFIGURATION_ONLY").decode()


class SIMULATEDGuestTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="fc-guest-simulated-")
        self.addCleanup(self.scratch.cleanup)
        root = Path(self.scratch.name)
        self.state, self.runtime = root / "state", root / "runtime"
        self.state.mkdir()
        self.runtime.mkdir()
        self.calls = []
        self.unit_fields = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running",
                            "MainPID": "456", "ExecMainStartTimestampMonotonic": "100", "ExecMainExitTimestampMonotonic": "0"}
        self.fail_launch = False
        self.chown = patch.object(agent.os, "fchown")
        self.chown.start()
        self.addCleanup(self.chown.stop)
        self.owners = []
        self.guest = agent.Guest(agent.boot_config(CMDLINE), "SIMULATED_BOOT", self.state, self.runtime, self.fake_run,
                                 etc_dir=root, user_runtime_dir=root / "run/user/1001",
                                 chown=lambda path, uid, gid: self.owners.append((str(path), uid, gid)))
        self.user_runtime_dir = root / "run/user/1001"

    def fake_run(self, argv, timeout=30, data=None):
        self.calls.append(argv)
        self.assertNotIn(JIT, json.dumps(argv))
        if argv[0] == "systemd-run":
            self.assertTrue((self.state / "launch.json").is_file())
            self.assertEqual(json.loads((self.state / "launch.json").read_text())["launch_request_id"], REQUEST)
            if self.fail_launch:
                raise agent.GuestError("SIMULATED_LOST_RESPONSE")
        if argv[:2] == ["systemctl", "show"]:
            return "\n".join(f"{k}={v}" for k, v in {"Id": self.guest.unit, **self.unit_fields}.items())
        return "24.0"

    def request(self, op, **extra):
        return {"v": 1, "id": ID, "request_id": REQUEST, "op": op, **extra}

    def launch(self):
        self.guest.prepared = True
        return self.guest.dispatch(self.request("launch", jit_config=JIT, runner_name="fc-ci-" + ID))

    def test_boot_identity_and_network_are_exact(self):
        self.assertEqual(agent.boot_config(CMDLINE)["job_seconds"], 1200)
        for bad in [CMDLINE.replace(ID, "bad"), CMDLINE + " ci.fc_id=" + ID,
                    CMDLINE.replace("172.31.254.1", "198.51.100.1"), CMDLINE.replace("1200", "21601")]:
            with self.subTest(bad=bad), self.assertRaises(agent.GuestError):
                agent.boot_config(bad)

    def test_resolver_is_ci_readable_while_payload_directory_stays_private(self):
        control = Path(self.scratch.name) / "control"
        old_umask = os.umask(0o077)
        try:
            with patch.object(agent.os, "chown") as owner:
                private = agent.runtime_dirs(control)
                resolver = control / "resolv.conf"
                agent.configure_network(self.guest.cfg, run=self.fake_run, resolver=resolver)
                self.assertEqual(stat.S_IMODE(control.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(resolver.stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
                owner.assert_any_call(control, 0, 0)
                owner.assert_any_call(resolver, 0, 0)
                owner.assert_any_call(private, 1001, 1001)
                self.assertEqual(resolver.read_text(), "nameserver 1.1.1.1\nnameserver 9.9.9.9\noptions timeout:1 attempts:3 rotate\n")
        finally:
            os.umask(old_umask)

    def test_wrong_generation_arbitrary_rpc_and_oversize_refuse_without_command(self):
        for req in [self.request("prepare", command="arbitrary"), self.request("exec"),
                    {**self.request("prepare"), "id": "c"*32}]:
            with self.subTest(req=req):
                result = agent.handle_frame(json.dumps(req).encode()+b"\n", self.guest)
                self.assertFalse(result["ok"])
        self.assertFalse(agent.handle_frame(b"x"*(agent.MAX_FRAME+1), self.guest)["ok"])
        self.assertEqual(self.calls, [])

    def test_invalid_fields_never_echo_sensitive_text(self):
        result = agent.handle_frame(json.dumps({"v": 1, "id": ID, "request_id": JIT, "op": JIT}).encode()+b"\n", self.guest)
        self.assertNotIn(JIT, json.dumps(result))

    def test_prepare_requires_actual_ci_docker_ipv6_and_service_smoke(self):
        with patch.object(self.guest, "smoke", return_value={"service_network": True}) as smoke:
            result = self.guest.dispatch(self.request("prepare"))
        self.assertTrue(result["ready"])
        smoke.assert_called_once()
        self.assertEqual(self.calls[0], ["systemctl", "start", "docker.service"])
        self.assertIn("runuser", self.calls[1][0])
        self.assertTrue(any("socket.AF_INET6" in x for x in self.calls[-1]))

    def test_lost_launch_response_retains_one_attempt_and_safe_status(self):
        self.fail_launch = True
        with self.assertRaisesRegex(agent.GuestError, "launch_uncertain"):
            self.launch()
        self.assertTrue((self.state / "launch.json").is_file())
        for request_id in (REQUEST, "c"*32):
            with self.assertRaisesRegex(agent.GuestError, "already_attempted"):
                self.guest.dispatch({**self.request("launch", jit_config=JIT, runner_name="fc-ci-"+ID), "request_id": request_id})
        state = self.guest.dispatch(self.request("status"))
        self.assertEqual((state["state"], state["launch_request_id"]), ("running", REQUEST))
        self.assertEqual(sum(x[0] == "systemd-run" for x in self.calls), 1)
        self.assertNotIn(JIT, (self.state / "launch.json").read_text())

    def test_launch_environment_and_deadline_match_ci_contract(self):
        result = self.launch()
        argv = next(x for x in self.calls if x[0] == "systemd-run")
        self.assertEqual(result["launch_request_id"], REQUEST)
        for item in ("--uid=ci", "--gid=ci", "--setenv=HOME=/home/ci", "--setenv=PATH="+agent.JOB_PATH,
                     "--setenv=RUNNER_TOOL_CACHE=/opt/hostedtoolcache", "--property=RuntimeMaxSec=1200",
                     "--setenv=XDG_RUNTIME_DIR=" + str(self.user_runtime_dir)):
            self.assertIn(item, argv)
        self.assertEqual(argv[-3:], ["/usr/bin/python3", agent.AGENT, "--runner-child"])
        # The runtime directory exists for the job user before the runner starts, as a login session would leave it.
        self.assertEqual(self.user_runtime_dir.stat().st_mode & 0o777, 0o700)
        self.assertIn((str(self.user_runtime_dir), 1001, 1001), self.owners)

    def test_user_runtime_dir_is_private_and_never_blocks_a_launch(self):
        self.user_runtime_dir.mkdir(parents=True, mode=0o755)
        self.user_runtime_dir.chmod(0o755)
        self.assertTrue(self.guest.ensure_user_runtime_dir())
        self.assertEqual(self.user_runtime_dir.stat().st_mode & 0o777, 0o700)
        # Negative: a file where the directory should be is left alone and reported, and the launch still goes ahead.
        self.user_runtime_dir.chmod(0o700)
        self.user_runtime_dir.rmdir()
        self.user_runtime_dir.write_text("not a directory")
        self.assertFalse(self.guest.ensure_user_runtime_dir())
        self.assertEqual(self.launch()["launch_request_id"], REQUEST)
        self.assertEqual(self.user_runtime_dir.read_text(), "not a directory")

    def test_status_never_confuses_offline_or_missing_with_terminal(self):
        self.assertEqual(self.guest.status()["launch_request_id"], None)
        self.launch()
        for fields in ({"LoadState": "not-found"}, {"ActiveState": "inactive", "MainPID": "0"},
                       {"ActiveState": "failed", "MainPID": "0", "ExecMainExitTimestampMonotonic": "0"}):
            with self.subTest(fields=fields):
                self.unit_fields.update(fields)
                self.assertEqual(self.guest.status()["state"], "uncertain")
                with self.assertRaisesRegex(agent.GuestError, "job_not_terminal"):
                    self.guest.dispatch(self.request("shutdown"))
        self.unit_fields.update(LoadState="loaded", ActiveState="active", SubState="exited", MainPID="0",
                                Result="success", ExecMainStatus="0", ExecMainExitTimestampMonotonic="200")
        self.assertEqual(self.guest.status()["state"], "terminal")
        self.assertFalse(self.guest.dispatch(self.request("shutdown"))["host_cleanup_authorized"])

    def test_agent_restart_does_not_clear_launch_obligation(self):
        self.launch()
        restarted = agent.Guest(self.guest.cfg, "SIMULATED_BOOT", self.state, self.runtime, self.fake_run)
        with self.assertRaisesRegex(agent.GuestError, "already_attempted"):
            restarted.launch(self.request("launch", jit_config=JIT, runner_name="fc-ci-"+ID))
        with self.assertRaisesRegex(agent.GuestError, "foreign_launch_intent"):
            agent.Guest(self.guest.cfg, "OTHER_BOOT", self.state, self.runtime, self.fake_run)

    def test_payload_removed_before_standard_runner_exec(self):
        payload = self.runtime / "jit"
        payload.write_text(JIT)
        payload.chmod(0o600)
        real_stat = os.fstat
        def fstat(fd):
            st = real_stat(fd)
            return SimpleNamespace(st_mode=st.st_mode, st_uid=1001)
        def execute(path, argv, env):
            self.assertFalse(payload.exists())
            self.assertEqual(path, "/opt/runner/run.sh")
            self.assertEqual(argv, ["./run.sh", "--jitconfig", JIT])
        with patch.object(agent.os, "getuid", return_value=1001), patch.dict(os.environ, HOME="/home/ci"), \
             patch.object(agent.os, "fstat", side_effect=fstat), patch.object(agent.os, "chdir"), \
             patch.object(agent.os, "execve", side_effect=execute):
            agent.runner_child(payload)

    def test_lost_socket_response_does_not_relaunch_or_lose_control(self):
        self.guest.prepared = True
        class Connection:
            def __init__(self, req, lose=False):
                self.raw, self.lose, self.sent = json.dumps(req).encode()+b"\n", lose, None
            def makefile(self, mode):
                return io.BytesIO(self.raw)
            def sendall(self, data):
                if self.lose:
                    raise BrokenPipeError("SIMULATED")
                self.sent = data
        first = Connection(self.request("launch", jit_config=JIT, runner_name="fc-ci-"+ID), True)
        self.assertIsNone(agent.exchange(first, self.guest))
        second = Connection(self.request("status"))
        result = agent.exchange(second, self.guest)
        self.assertEqual(result["result"]["launch_request_id"], REQUEST)
        self.assertEqual(sum(x[0] == "systemd-run" for x in self.calls), 1)


def jit_blob(settings=None):
    """A JIT configuration shaped like GitHub's: file name -> base64 file content."""
    files = {".runner": settings if settings is not None else {"agentId": 7, "agentName": "fc-ci", "ephemeral": True},
             ".credentials": {"scheme": "OAuth"}, ".credentials_rsaparams": {"d": "SIMULATED"}}
    return base64.b64encode(json.dumps({k: base64.b64encode(json.dumps(v).encode()).decode() for k, v in files.items()}).encode()).decode()


class FakeProcess:
    """Stands in for the runner process; `outcome` is a return code or TimeoutExpired once."""
    def __init__(self, outcome=0, pid=789):
        self.pid, self.outcome, self.waits = pid, outcome, []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.outcome == "timeout" and timeout is not None:
            raise subprocess.TimeoutExpired("run.sh", timeout)
        return -signal.SIGKILL if self.outcome == "timeout" else self.outcome


JIT_CONFIG = jit_blob()


class SIMULATEDStartRunnerTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="fc-guest-runner-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        (self.root / "state").mkdir()
        self.spawned, self.deferred, self.commands = [], [], []
        self.fallbacks = []
        self.outcome = 0
        self.guest = self.make_guest(CMDLINE)

    wiring = {}

    def wire(self, fallback=()):
        self.fallbacks.append(fallback)
        return self.wiring

    def make_guest(self, cmdline, boot_id="SIMULATED_BOOT"):
        return agent.Guest(agent.boot_config(cmdline), boot_id, self.root / "state", self.root / "runtime", self.fake_run,
                           etc_dir=self.root, spawn=self.spawn, background=self.deferred.append,
                           user_runtime_dir=self.root / "run/user/1001", chown=lambda path, uid, gid: None,
                           sys_dir=self.root / "sys", proc_dir=self.root / "proc", hostcache=self.wire,
                           # Not the host's /run/ci-firecracker/resolv.conf: on a CI VM it exists and `ready` would read its mode.
                           resolver=self.root / "run/resolv.conf")

    def fake_run(self, argv, timeout=30, data=None):
        self.commands.append(argv)
        if argv[-1] == agent.LOOPBACK_PROBE:
            return json.dumps({"loopbackIPv4": True, "loopbackIPv6": True})
        if "docker" in argv and self.docker_down:
            raise agent.GuestError("guest_command_failed")
        return "29.0.0"

    docker_down = False

    def spawn(self, jit, extra_env=None):
        # The launch obligation is durable before a runner process can exist.
        self.assertEqual(json.loads((self.root / "state/launch.json").read_text())["mode"], "direct")
        process = FakeProcess(self.outcome)
        self.spawned.append((jit, process))
        self.spawn_env = extra_env
        return process

    spawn_env = None

    def request(self, op, **extra):
        return {"v": 1, "id": ID, "request_id": REQUEST, "op": op, **extra}

    def start(self, **extra):
        return self.guest.dispatch(self.request("start_runner", jit_config=JIT_CONFIG, **extra))

    def finish(self):
        self.deferred.pop()()

    def test_start_runner_needs_no_prepare_and_disables_update_in_the_jit_it_passes(self):
        result = self.start(runner_name="fc-ci-" + ID)
        self.assertEqual((result["state"], result["pid"], result["launch_request_id"]), ("running", 789, REQUEST))
        passed, _ = self.spawned[0]
        files = json.loads(base64.b64decode(passed))
        settings = json.loads(base64.b64decode(files[".runner"]))
        self.assertEqual(settings, {"agentId": 7, "agentName": "fc-ci", "ephemeral": True, "disableUpdate": True})
        original = json.loads(base64.b64decode(JIT_CONFIG))
        self.assertEqual({k: v for k, v in files.items() if k != ".runner"}, {k: v for k, v in original.items() if k != ".runner"})
        self.assertFalse(self.guest.prepared)
        self.assertNotIn(JIT_CONFIG, (self.root / "state/launch.json").read_text())

    def test_update_flag_keeps_the_settings_files_own_name_and_style(self):
        for settings, expected in (({"AgentId": 1, "DisableUpdate": False}, {"AgentId": 1, "DisableUpdate": True}),
                                   ({"agentId": 1, "disableupdate": False}, {"agentId": 1, "disableupdate": True}),
                                   ({"AgentId": 1}, {"AgentId": 1, "DisableUpdate": True})):
            with self.subTest(settings=settings):
                files = json.loads(base64.b64decode(agent.disable_runner_update(jit_blob(settings))))
                self.assertEqual(json.loads(base64.b64decode(files[".runner"])), expected)

    def test_invalid_start_requests_leave_no_launch_obligation(self):
        bad = (dict(jit_config=JIT), dict(jit_config="not base64!"), dict(jit_config=base64.b64encode(b"[]").decode()),
               dict(jit_config=JIT_CONFIG, runner_name="bad name"), dict(jit_config=JIT_CONFIG, job_seconds=0),
               dict(jit_config=JIT_CONFIG, job_seconds=True), dict(jit_config=JIT_CONFIG, job_seconds=21601),
               dict(jit_config=""), dict(jit_config=7))
        for fields in bad:
            with self.subTest(fields=fields), self.assertRaises(agent.GuestError):
                self.guest.dispatch(self.request("start_runner", **fields))
        self.assertFalse((self.root / "state/launch.json").exists())
        self.assertEqual(self.spawned, [])
        result = agent.handle_frame(json.dumps(self.request("start_runner", jit_config=JIT_CONFIG, command="x")).encode() + b"\n", self.guest)
        self.assertFalse(result["ok"])
        self.assertEqual(self.spawned, [])

    def test_second_start_is_refused_even_with_a_new_request_id(self):
        self.start()
        for request_id in (REQUEST, "c" * 32):
            with self.assertRaisesRegex(agent.GuestError, "already_attempted"):
                self.guest.dispatch({**self.request("start_runner", jit_config=JIT_CONFIG), "request_id": request_id})
        self.assertEqual(len(self.spawned), 1)

    def test_a_spawn_that_failed_is_a_definitive_terminal_result_not_uncertain(self):
        def explode(jit, extra_env=None):
            raise OSError("SIMULATED")
        self.guest.spawn = explode
        with self.assertRaisesRegex(agent.GuestError, "spawn_failed"):
            self.start()
        done = self.guest.status()
        self.assertEqual((done["state"], done["result"], done["pid"], done["exit_code"]), ("terminal", "spawn_failed", None, None))
        self.assertEqual(done["launch_request_id"], REQUEST)
        with self.assertRaisesRegex(agent.GuestError, "already_attempted"):
            self.start()
        self.assertTrue(self.guest.dispatch(self.request("shutdown"))["reboot_requested"])
        self.assertEqual(self.make_guest(CMDLINE).status()["state"], "uncertain")

    def test_status_names_the_runner_processes_alive_for_the_host(self):
        proc = self.root / "proc"
        for pid, comm in (("1", "systemd"), ("20", "Runner.Listener"), ("21", "run.sh")):
            (proc / pid).mkdir(parents=True)
            (proc / pid / "comm").write_text(comm + "\n")
        self.assertEqual(self.guest.dispatch(self.request("status"))["runner_comms"], ["Runner.Listener", "run.sh"])
        self.assertEqual(self.guest.runner_processes(), 2)

    def test_a_runner_whose_process_name_was_changed_is_still_found_by_its_executable(self):
        proc = self.root / "proc"
        (proc / "30").mkdir(parents=True)
        (proc / "30/comm").write_text(".NET ThreadPool\n")
        (proc / "30/exe").symlink_to("/opt/runner/bin/Runner.Listener")
        (proc / "31").mkdir()
        (proc / "31/comm").write_text("Runner.Worker\n")
        (proc / "31/exe").symlink_to("/opt/runner/bin/Runner.Worker")
        (proc / "32").mkdir()
        (proc / "32/comm").write_text("python3\n")
        (proc / "32/exe").symlink_to("/usr/bin/python3.12")
        self.assertEqual(self.guest.runner_comms(), ["Runner.Listener", "Runner.Worker"])

    # Synthetic v2.338.2 lines. The formatter pads ERR and writes whole UTC seconds.
    # https://github.com/actions/runner/blob/v2.338.2/src/Runner.Common/HostTraceListener.cs#L112-L138
    # https://github.com/actions/runner/blob/v2.338.2/src/Runner.Common/JobServerQueue.cs#L187-L228
    # https://github.com/actions/runner/blob/v2.338.2/src/Runner.Worker/JobRunner.cs#L325-L445
    # https://github.com/actions/runner/blob/v2.338.2/src/Runner.Listener/JobDispatcher.cs#L543-L548
    epoch = 1_704_067_200  # 2024-01-01 00:00:00Z
    guid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    finished = f"INFO JobDispatcher] Worker finished for job {guid}. Code: 100"
    stopped = "INFO JobServerQueue] All queue process task stopped."

    def diag(self, second, message):
        return f"[2024-01-01 00:00:{second:02d}Z {message}\n"

    def phase_fixture(self):
        self.assertNotIn("phases", self.start())
        self.guest.background = lambda read: read()  # complete each optional read before the reply
        os.utime(self.guest.intent_path, (self.epoch, self.epoch))
        directory = self.root / "opt/runner/_diag"
        directory.mkdir(parents=True)
        self.worker = directory / "Worker_20240101-000001-utc.log"
        self.listener = directory / "Runner_20240101-000000-utc.log"
        for p in (patch.object(agent, "_DIAG_ROOT", self.root),
                  patch.object(agent.time, "time", return_value=self.epoch + 50)):
            p.start()
            self.addCleanup(p.stop)
        if sys.platform == "linux":
            # Some test scratch volumes (e.g. tmpfs) lack RWF_NOWAIT. Exercise
            # the real flag where supported, with an ordinary read only in that fixture otherwise.
            with self.guest.intent_path.open("rb") as source:
                try:
                    os.preadv(source.fileno(), [bytearray(1)], 0, os.RWF_NOWAIT)
                except OSError as error:
                    if error.errno != errno.EOPNOTSUPP:
                        raise
                    p = patch.object(agent.os, "RWF_NOWAIT", 0)
                    p.start()
                    self.addCleanup(p.stop)
        else:
            # Stand in for Linux's openat2, O_PATH, procfs fd reopen and RWF_NOWAIT
            # on development machines. Linux exercises those calls directly.
            def open_beneath(parent, name, flags):
                fd = os.dup(parent)
                try:
                    for component in name.split("/"):
                        next_fd = os.open(component, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                        os.close(fd)
                        fd = next_fd
                    return os.dup(fd)
                finally:
                    os.close(fd)

            local_os = SimpleNamespace(**vars(os))
            local_os.O_PATH = os.O_RDONLY
            local_os.RWF_NOWAIT = 0
            local_os.open = lambda path, flags: (os.dup(int(path.split("/")[-1]))
                                                 if str(path).startswith("/proc/self/fd/") else os.open(path, flags))
            for p in (patch.object(agent, "_diag_open", open_beneath), patch.object(agent, "os", local_os)):
                p.start()
                self.addCleanup(p.stop)
        return directory

    def poll(self):
        reply = agent.handle_frame(json.dumps(self.request("status", runner_phases=True)).encode() + b"\n", self.guest)
        self.assertTrue(reply["ok"])
        return reply["result"]

    def test_only_explicit_status_opt_in_can_start_a_read_or_return_a_cached_trace(self):
        self.phase_fixture()
        self.worker.write_text(self.diag(3, self.stopped))
        plain = self.request("status")
        for previously_sampled in (False, True):
            if previously_sampled:
                self.assertIn("phases", self.poll())
            with patch.object(self.guest, "background") as schedule, \
                    patch.object(self.guest, "_read_runner_phases") as read, \
                    patch.object(Path, "lstat", side_effect=AssertionError) as metadata:
                for fields in ({}, *({"runner_phases": x} for x in (False, 0, 1, "true", None, [], {}))):
                    result = self.guest.dispatch({**plain, **fields})
                    self.assertEqual(result["state"], "running")
                    self.assertNotIn("phases", result)
                schedule.assert_not_called()
                read.assert_not_called()
                metadata.assert_not_called()
        for op in ("ready", "start_runner", "launch"):
            with self.assertRaisesRegex(agent.GuestError, "unknown_request_fields"):
                self.guest.dispatch(self.request(op, runner_phases=True))

    def test_status_only_collects_cumulative_queue_and_completion_markers(self):
        directory = self.phase_fixture()
        self.assertNotIn("phases", self.poll())
        rows = [
            (2, "INFO JobRunner] Shutting down the job server queue.", "queue_shutdown"),
            (2, "INFO JobServerQueue] Fire signal to shutdown all queues.", "queue_signal"),
            (4, self.stopped, "background_stopped"),
            (4, "VERB JobServerQueue] Draining web console line queue.", "console_draining"),
            (4, "INFO JobServerQueue] Web console line queue drained.", "console_drained"),
            (4, "VERB JobServerQueue] Draining file upload queue.", "files_draining"),
            (9, "INFO JobServerQueue] File upload queue drained.", "files_drained"),
            (9, "VERB JobServerQueue] Draining results upload queue.", "results_draining"),
            (10, "INFO JobServerQueue] Results upload queue drained.", "results_drained"),
            (10, "VERB JobServerQueue] Draining timeline update queue.", "timeline_draining"),
            (11, "INFO JobServerQueue] Timeline update queue drained.", "timeline_drained"),
            (11, "INFO JobServerQueue] All queue process tasks have been stopped, and all queues are drained.",
             "queues_drained"),
        ]
        self.worker.write_text("".join(self.diag(t, line) for t, line, _ in rows))
        expected = [[name, (self.epoch + t) * 1000] for t, _, name in rows]
        self.assertEqual(self.poll()["phases"], expected)
        self.assertEqual(self.poll()["phases"], expected)
        self.worker.unlink()
        rotated = directory / "Worker_20240101-000011-utc.log"
        error = f"ERR  JobRunner] Catch exception while attempting to complete job {self.guid}, job request 4."
        rotated.write_text(self.diag(11, "INFO JobRunner] Raising job completed against run service")
                           + self.diag(12, error) + self.diag(17, error))
        expected.extend([[name, (self.epoch + t) * 1000] for name, t in
                         (("completion_attempt", 11), ("completion_error", 12), ("completion_error", 17))])
        self.listener.write_text(self.diag(17, self.finished).rstrip("\n"))
        self.assertEqual(self.poll()["phases"], expected)
        rotated.write_bytes(b"")  # truncation retains observations, including across a missed write
        with self.listener.open("a") as out:
            out.write("\n")
        self.finish()
        result = self.poll()
        self.assertEqual(result["phases"], expected + [["worker_exit", (self.epoch + 17) * 1000]])
        self.assertNotIn(self.guid, json.dumps(result))
        # The old daemon's exact projection, and the other guest operations.
        self.assertEqual({k: result.get(k) for k in ("state", "exit_code", "signal", "result")},
                         {"state": "terminal", "exit_code": 0, "signal": None, "result": "success"})
        self.assertNotIn("phases", self.guest.dispatch(self.request("shutdown"))["job"])
        with self.assertRaisesRegex(agent.GuestError, "unknown_request_fields"):
            self.guest.dispatch(self.request("status", phases=[]))

    def test_recovered_inner_retry_has_no_outer_error_or_acknowledgement(self):
        # https://github.com/actions/runner/blob/v2.338.2/src/Runner.Common/RunServer.cs#L74-L93
        # https://github.com/actions/runner/blob/v2.338.2/src/Runner.Common/RunnerService.cs#L85-L108
        self.phase_fixture()
        retry = "ERR  RunServer] Catch exception during request"
        self.worker.write_text(self.diag(2, "INFO JobRunner] Raising job completed against run service")
                               + self.diag(3, retry)
                               + self.diag(3, "ERR  RunServer] Synthetic error https://example.com/secret")
                               + self.diag(3, "WARN RunServer] Back off 7 seconds before next retry. 4 attempt left.")
                               + self.diag(4, retry.replace("RunServer", "JobRunner"))
                               + self.diag(5, retry.replace("ERR ", "INFO"))
                               + self.diag(6, retry.replace("ERR  ", "ERR "))
                               + self.diag(7, retry + ".")
                               + self.diag(8, retry + " /fake/token"))
        self.listener.write_text(self.diag(9, retry) + self.diag(11, self.finished))
        self.finish()
        result = self.poll()
        self.assertEqual(result["result"], "success")
        self.assertEqual(result["phases"], [
            ["completion_attempt", (self.epoch + 2) * 1000],
            ["run_service_retry_error", (self.epoch + 3) * 1000],
            ["worker_exit", (self.epoch + 11) * 1000],
        ])

    def test_a_fast_read_can_finish_during_status_and_ride_that_reply(self):
        self.phase_fixture()
        self.worker.write_text(self.diag(3, self.stopped))
        pending = []
        self.guest.background = pending.append
        status = self.guest.status

        def status_during_read():
            self.assertEqual(len(pending), 1)
            pending.pop()()
            return status()

        with patch.object(self.guest, "status", status_during_read):
            self.assertEqual(self.poll()["phases"], [["background_stopped", (self.epoch + 3) * 1000]])
        self.worker.write_text(self.diag(5, "INFO JobServerQueue] File upload queue drained."))
        self.assertEqual(self.poll()["phases"], [["background_stopped", (self.epoch + 3) * 1000]])
        self.assertEqual(len(pending), 1)
        pending.pop()()
        self.assertEqual(self.poll()["phases"][-1], ["files_drained", (self.epoch + 5) * 1000])
        pending.pop()()

    def test_a_stalled_diagnostic_open_cannot_block_status_or_stack_readers(self):
        self.phase_fixture()
        self.worker.write_text(self.diag(3, self.stopped))
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        reads = []
        original = agent.os.open
        owner = threading.current_thread()

        def blocked(path, *args, **kwargs):
            if str(path).startswith("/proc/self/fd/"):
                if threading.current_thread() is owner:
                    raise OSError  # the assertion on reads below fails immediately
                entered.set()
                if not release.wait(5):
                    raise OSError
            return original(path, *args, **kwargs)

        def background(read):
            def run():
                try:
                    read()
                finally:
                    done.set()

            reads.append(read)
            agent.in_thread(run)

        self.guest.background = background
        with patch.object(agent.os, "open", blocked):
            try:
                self.assertEqual(self.poll()["state"], "running")
                self.assertEqual(len(reads), 1)
                self.assertTrue(entered.wait(5))
                self.finish()
                terminal = self.poll()
                self.assertEqual((terminal["state"], terminal["result"]), ("terminal", "success"))
                self.assertNotIn("phases", terminal)
                self.assertEqual(len(reads), 1)
                self.guest.intent["launch_request_id"] = "c" * 32
            finally:
                release.set()
                if reads:
                    self.assertTrue(done.wait(5))
        self.assertEqual(self.guest.phase_sample[2], ())
        # A stale read cannot supply another launch even if the next sample cannot start.
        with patch.object(self.guest, "background", side_effect=RuntimeError("fake-secret")):
            self.assertNotIn("phases", self.poll())
        self.guest.background = lambda read: read()
        self.worker.write_bytes(b"")
        self.assertNotIn("phases", self.poll())

    def test_phases_yield_frame_space_to_terminal_status(self):
        self.phase_fixture()
        self.finish()
        raw = json.dumps(self.request("status", runner_phases=True)).encode() + b"\n"
        empty = agent.handle_frame(raw, self.guest)
        room = agent.MAX_FRAME - 1 - len(json.dumps(empty).encode())
        names = ["run.sh"] * (room // len('"run.sh", '))
        with patch.object(self.guest, "runner_comms", return_value=names):
            before = agent.handle_frame(raw, self.guest)
            self.assertEqual(before["result"]["state"], "terminal")
            self.worker.write_text(self.diag(3, self.stopped))
            self.assertIn("phases", self.guest.dispatch(self.request("status", runner_phases=True)))
            self.assertEqual(agent.handle_frame(raw, self.guest), before)
            names.extend(["run.sh"] * 10)
            self.assertEqual(agent.handle_frame(raw, self.guest)["error"], "response_too_large")

    def test_phase_errors_and_legacy_plan_event(self):
        self.phase_fixture()
        self.worker.write_text(self.diag(3, "ERR  JobRunner] Caught exception from JobServerQueue.ShutdownAsync")
                               + self.diag(3, "INFO JobRunner] Raising job completed event")
                               + self.diag(4, "ERR  JobRunner] Catch exception while attempting to raise "
                                           f"JobCompletedEvent for job {self.guid}, job request 0.")
                               + self.diag(9, "ERR  JobRunner] TaskOrchestrationPlanTerminatedException received, "
                                           f"while attempting to raise JobCompletedEvent for job {self.guid}."))
        self.assertEqual([name for name, _ in self.poll()["phases"]],
                         ["queue_error", "completion_attempt", "completion_error", "completion_error"])

    def test_phases_reject_stale_and_malformed_input_and_reset_on_new_launch(self):
        directory = self.phase_fixture()
        valid = self.diag(3, self.stopped)
        (directory / "Worker_20231231-235959-utc.log").write_text(valid)
        (directory / "Runner_20240101-000000-utc.log.bak").write_text(self.diag(4, self.finished))
        self.listener.write_text(valid + self.diag(4, self.finished.replace(self.guid, "/secret"))
                                 + self.diag(4, self.finished + " https://example.com/token"))
        self.worker.write_bytes(b"\xff\xfe\n" + "".join((
            self.diag(0, self.stopped), self.diag(51, self.stopped), self.diag(60, self.stopped),
            valid.replace("01-01", "02-30"), valid.replace("03Z", "03.123Z"), "payload " + valid,
            valid.replace("INFO", "VERB"), valid.replace("JobServerQueue", "JobRunner"),
            valid.rstrip() + " /secret\n", self.diag(4, self.finished),
            self.diag(4, "ERR JobRunner] Caught exception from JobServerQueue.ShutdownAsync"),
            self.diag(4, "INFO JobRunner] Job completed HTTP 200"),
        )).encode())
        self.assertNotIn("phases", self.poll())
        self.worker.write_text(valid)
        os.utime(self.worker, (self.epoch - 1, self.epoch - 1))
        self.assertNotIn("phases", self.poll())
        self.worker.write_text(valid)
        self.assertEqual(self.poll()["phases"], [["background_stopped", (self.epoch + 3) * 1000]])
        os.utime(self.guest.intent_path, (self.epoch + 10, self.epoch + 10))
        self.guest.intent["launch_request_id"] = "c" * 32
        self.assertNotIn("phases", self.poll())
        self.guest.intent = None
        self.assertNotIn("phases", self.poll())

    def test_phase_paths_cannot_follow_links_or_read_special_files_even_on_swap(self):
        directory = self.phase_fixture()
        outside = self.root / "outside"
        outside.write_text(self.diag(3, self.stopped))
        self.worker.symlink_to(outside)
        os.mkfifo(self.listener)
        with patch.object(agent.os, "preadv", wraps=os.preadv) as read:
            self.assertNotIn("phases", self.poll())
            self.worker.unlink()
            os.link(outside, self.worker)
            self.assertNotIn("phases", self.poll())
            self.worker.unlink()
            self.worker.write_text(self.diag(3, self.stopped))
            directory.rename(self.root / "other")
            directory.symlink_to(self.root / "other", target_is_directory=True)
            self.assertNotIn("phases", self.poll())
            read.assert_not_called()
        directory.unlink()
        (self.root / "other").rename(directory)
        original = agent._diag_tail

        def swap(fd, name, launched):
            if name == self.worker.name:
                self.worker.unlink()
                os.mkfifo(self.worker)
            return original(fd, name, launched)

        with patch.object(agent, "_diag_tail", swap):
            self.assertNotIn("phases", self.poll())

    def test_bounded_diagnostic_work_and_failures_preserve_deadline_and_status(self):
        self.outcome = "timeout"
        directory = self.phase_fixture()
        for second in range(1, 5):
            with (directory / f"Worker_20240101-00000{second}-utc.log").open("wb") as out:
                out.seek(1 << 30)  # sparse, with an overlong line and more than 32 distinct observations
                out.write(b"x" * 9000 + b"\n")
                out.write("".join(self.diag(i, self.stopped) for i in range(5, 50)).encode())
        with patch.object(agent.os, "preadv", wraps=os.preadv) as read:
            self.assertEqual(len(self.poll()["phases"]), 32)
            self.assertEqual([len(call.args[1][0]) for call in read.call_args_list], [8192, 8192])
        self.listener.write_text(self.diag(50, self.finished))
        capped = self.poll()["phases"]
        self.assertEqual(len(capped), 32)
        self.assertEqual(capped[-1], ["worker_exit", (self.epoch + 50) * 1000])
        seen = []

        class HugeDirectory:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def __iter__(self):
                for i in range(10_000):
                    seen.append(i)
                    yield SimpleNamespace(name="irrelevant")

        with patch.object(agent.os, "scandir", return_value=HugeDirectory()):
            self.assertEqual(self.poll()["state"], "running")
        self.assertEqual(len(seen), 64)
        with patch.object(agent.os, "killpg") as killpg:
            self.finish()
        killpg.assert_called_once_with(789, signal.SIGKILL)
        self.assertEqual(self.spawned[0][1].waits, [1200, None])
        with patch.object(agent.os, "preadv", side_effect=BlockingIOError("/fake/token")):
            result = self.poll()
            self.assertEqual((result["state"], result["result"]), ("terminal", "timeout"))
            self.assertNotIn("token", json.dumps(result))
        with patch.object(agent, "_diagnostic_phases", side_effect=RuntimeError("secret")):
            self.assertEqual(self.poll()["result"], "timeout")

    def test_status_reports_pid_while_running_and_exit_code_afterwards(self):
        self.outcome = 3
        self.start()
        self.assertEqual(self.guest.status()["state"], "running")
        self.assertEqual(self.guest.status()["pid"], 789)
        with self.assertRaisesRegex(agent.GuestError, "job_not_terminal"):
            self.guest.dispatch(self.request("shutdown"))
        self.finish()
        done = self.guest.dispatch(self.request("status"))
        self.assertEqual((done["state"], done["pid"], done["exit_code"], done["signal"], done["result"]), ("terminal", 789, 3, None, "exit-code"))
        self.assertTrue(self.guest.dispatch(self.request("shutdown"))["reboot_requested"])

    def test_clean_exit_is_success_and_signal_death_is_reported(self):
        for outcome, expected in ((0, ("success", 0, None)), (-signal.SIGTERM, ("signal", None, signal.SIGTERM))):
            with self.subTest(outcome=outcome):
                guest = self.make_guest(CMDLINE)
                guest.intent_path.unlink(missing_ok=True)
                guest.intent = None
                self.outcome = outcome
                guest.dispatch(self.request("start_runner", jit_config=JIT_CONFIG))
                self.finish()
                done = guest.status()
                self.assertEqual((done["result"], done["exit_code"], done["signal"]), expected)

    def test_job_deadline_kills_the_runner_process_group(self):
        self.outcome = "timeout"
        with patch.object(agent.os, "killpg") as killpg:
            self.start(job_seconds=900)
            self.finish()
        killpg.assert_called_once_with(789, signal.SIGKILL)
        process = self.spawned[0][1]
        self.assertEqual(process.waits, [900, None])
        self.assertEqual(self.guest.status()["result"], "timeout")

    def test_default_deadline_comes_from_the_boot_parameters(self):
        self.outcome = "timeout"
        with patch.object(agent.os, "killpg"):
            self.start()
            self.finish()
        self.assertEqual(self.spawned[0][1].waits[0], 1200)

    def test_agent_restart_keeps_the_obligation_and_never_guesses_the_process(self):
        self.start()
        restarted = self.make_guest(CMDLINE)
        self.assertEqual(restarted.status()["state"], "uncertain")
        with self.assertRaisesRegex(agent.GuestError, "already_attempted"):
            restarted.dispatch(self.request("start_runner", jit_config=JIT_CONFIG))
        with self.assertRaises(agent.GuestError):
            restarted.dispatch(self.request("shutdown"))

    def test_host_services_that_answer_are_wired_into_the_runner_start(self):
        self.wiring = {"NODE_OPTIONS": "--import=file:///x.mjs"}
        self.start()
        self.assertEqual(self.spawn_env, {"NODE_OPTIONS": "--import=file:///x.mjs",
                                          "ACTIONS_RUNNER_HOOK_JOB_STARTED": str(self.guest.job_hook)})

    def test_a_start_with_no_host_services_spawns_with_the_job_start_hook_only(self):
        self.start()
        self.assertEqual(self.spawn_env, {"ACTIONS_RUNNER_HOOK_JOB_STARTED": str(self.guest.job_hook)})

    def test_every_runner_starts_with_the_fork_check_as_its_job_start_hook(self):
        # The hook runs before any step; it runs the agent's job-start-check as the job user.
        self.start()
        hook = self.guest.job_hook
        self.assertEqual(hook, self.root / "hooks/job-started.sh")  # beside the run directory, as /run/ci-firecracker/hooks
        self.assertEqual(hook.read_text(), "#!/bin/sh\nexec /usr/bin/python3 %s job-start-check\n" % agent.AGENT)
        self.assertEqual(stat.S_IMODE(hook.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(hook.parent.stat().st_mode), 0o755)

    def test_no_runner_starts_when_its_job_start_hook_cannot_be_written(self):
        self.guest.job_hook.parent.parent.mkdir(parents=True, exist_ok=True)
        self.guest.job_hook.parent.write_text("")  # a file where the hook directory goes
        with self.assertRaisesRegex(agent.GuestError, "spawn_failed"):
            self.start()
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.guest.status()["result"], "spawn_failed")

    def test_the_mirror_fallback_is_the_repository_the_runner_was_minted_for(self):
        # No repository is written into the agent; a mirror without a list serves the runner's own one.
        jit = jit_blob({"agentId": 7, "agentName": "fc-ci", "gitHubUrl": "https://github.com/acme/codepress-app-template"})
        self.guest.dispatch(self.request("start_runner", jit_config=jit))
        self.assertEqual(self.fallbacks, [("acme/codepress-app-template",)])

    def test_a_runner_config_that_names_no_repository_has_no_mirror_fallback(self):
        self.start()  # JIT_CONFIG's .runner has no gitHubUrl
        self.assertEqual(self.fallbacks, [()])

    def test_hostcache_wiring_follows_which_services_answer(self):
        config = {**agent.HOSTCACHE, "run_dir": str(self.root / "hostcache"), "preload": "/p.mjs"}
        registry = "http://172.31.250.1:8803/npm/"
        turbo = {"TURBO_API": "http://172.31.250.1:8804", "TURBO_TEAM": "ci-hostcache", "TURBO_TOKEN": "ci-hostcache"}
        for answering, git_text, node, npm, turbo_env in (
            ({8801, 8802, 8803, 8804}, True, "--import=file:///p.mjs", registry, turbo),
            ({8801}, True, None, None, {}),
            ({8802}, False, "--import=file:///p.mjs", None, {}),
            ({8803}, False, None, registry, {}),
            ({8804}, False, None, None, turbo),
            (set(), False, None, None, {}),
        ):
            with self.subTest(answering=answering):
                env = agent.hostcache_wiring(config, reachable=lambda address, port, answering=answering: port in answering,
                                             repositories=lambda address, port: ("acme/codepress",))
                self.assertEqual(env.get("NODE_OPTIONS"), node)
                self.assertEqual((env.get("pnpm_config_registry"), env.get("npm_config_registry")), (npm, npm))
                self.assertEqual({name: value for name, value in env.items() if name.startswith("TURBO_")}, turbo_env)
                text = (self.root / "hostcache/gitconfig").read_text()
                if git_text:
                    self.assertEqual(text, agent.git_mirror_rules("172.31.250.1", 8801, ["acme/codepress"]))
                else:
                    self.assertEqual(text, "")
                state = json.loads((self.root / "hostcache/state.json").read_text())
                self.assertEqual(state, {"git": git_text, "cache": node is not None, "npm": npm is not None, "turbo": bool(turbo_env)})

    def test_git_is_wired_only_to_the_repositories_the_mirror_lists(self):
        config = {**agent.HOSTCACHE, "run_dir": str(self.root / "hostcache"), "preload": "/p.mjs"}
        for listed in ((), ("acme/codepress", "acme/codepress-app-template")):
            with self.subTest(listed=listed):
                agent.hostcache_wiring(config, reachable=lambda address, port: port == 8801,
                                       repositories=lambda address, port, listed=listed: listed)
                text = (self.root / "hostcache/gitconfig").read_text()
                self.assertEqual(text, agent.git_mirror_rules("172.31.250.1", 8801, listed) if listed else "")
                self.assertEqual(json.loads((self.root / "hostcache/state.json").read_text())["git"], bool(listed))

    def test_runner_repository_reads_the_jit_configs_github_url(self):
        for settings, expected in (
            ({"gitHubUrl": "https://github.com/acme/codepress"}, "acme/codepress"),
            ({"GitHubUrl": "https://github.com/acme/codepress-app-template/"}, "acme/codepress-app-template"),
            ({"agentId": 7}, None),
            ({"gitHubUrl": "http://127.0.0.1:9/owner/repo"}, None),  # the image check's runner: not GitHub
            ({"gitHubUrl": "https://github.com/acme"}, None),  # an organization's runner names no repository
            ({"gitHubUrl": 7}, None),
        ):
            with self.subTest(settings=settings):
                self.assertEqual(agent.runner_repository(jit_blob(settings)), expected)
        self.assertIsNone(agent.runner_repository("not base64!"))

    def test_mirror_repositories_reads_the_mirror_list_and_falls_back_to_the_runners_without_one(self):
        class Reply(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        asked = []

        def opener(body):
            def open_(url, timeout):
                asked.append((url, timeout))
                if isinstance(body, Exception):
                    raise body
                return Reply(body)
            return open_

        listed = json.dumps({"repositories": ["acme/codepress", "acme/codepress-app-template", "bad name", 7]})
        self.assertEqual(agent.mirror_repositories("172.31.250.1", 8801, opener=opener(listed.encode())),
                         ("acme/codepress", "acme/codepress-app-template"))
        self.assertEqual(asked[0], ("http://172.31.250.1:8801/repositories.json", 0.4))
        not_found = urllib.error.HTTPError("http://172.31.250.1:8801/repositories.json", 404, "Not Found", {}, None)
        for body in (not_found, b"not json", b'{"repositories": "acme/codepress"}', b"{}",
                     b'{"repositories": ["bad name"]}', OSError("reset")):
            with self.subTest(body=body):
                self.assertEqual(agent.mirror_repositories("172.31.250.1", 8801, opener=opener(body),
                                                           fallback=("acme/codepress",)), ("acme/codepress",))
                # A runner whose configuration names no repository writes no rules: git uses GitHub.
                self.assertEqual(agent.mirror_repositories("172.31.250.1", 8801, opener=opener(body)), ())
        # A mirror of several repositories that does not know this job serves it none: no rules, GitHub.
        self.assertEqual(agent.mirror_repositories("172.31.250.1", 8801, opener=opener(b'{"repositories": []}')), ())

    def test_an_old_mirror_gets_todays_rules_a_listing_one_its_list_and_a_silent_one_none(self):
        # The image rebuilds from main every morning, so a guest with this agent can meet a mirror installed
        # before /repositories.json existed. It must wire exactly what it wired before, not drop the mirror.
        import http.server

        class Mirror(http.server.BaseHTTPRequestHandler):
            listing = None

            def do_GET(self):
                if self.path != "/repositories.json" or self.listing is None:
                    self.send_error(404)
                    return
                body = json.dumps({"repositories": self.listing}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mirror)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        silent = socket.socket()  # bound and never listening: a connection is refused, and no other test takes the port
        silent.bind(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        two = ["acme/codepress", "acme/codepress-app-template"]
        for case, port, listing, expected in (
            ("old mirror (404)", server.server_port, None, ["acme/codepress"]),
            ("listing mirror", server.server_port, two, two),
            ("mirror listing another repository only", server.server_port, ["acme/widgets"], ["acme/widgets"]),
            ("mirror that serves this job nothing", server.server_port, [], []),
            ("unreachable mirror", silent.getsockname()[1], None, None),
        ):
            with self.subTest(case=case):
                Mirror.listing = listing
                config = {**agent.HOSTCACHE, "address": "127.0.0.1", "git_port": port, "cache_port": silent.getsockname()[1],
                          "proxy_port": silent.getsockname()[1], "turbo_port": silent.getsockname()[1],
                          "run_dir": str(self.root / "hostcache"), "preload": "/p.mjs"}
                agent.hostcache_wiring(config, fallback=("acme/codepress",))  # a codepress runner
                text = (self.root / "hostcache/gitconfig").read_text()
                self.assertEqual(text, agent.git_mirror_rules("127.0.0.1", port, expected) if expected else "")
                self.assertEqual(json.loads((self.root / "hostcache/state.json").read_text())["git"], bool(expected))

    def test_a_second_repository_that_starts_the_same_reaches_its_own_mirror_path(self):
        # With both listed, owner/codepress's "<repo>-" rule must not keep codepress-app-template on GitHub,
        # and codepress-app-template must never be sent to owner/codepress's mirror.
        config = self.root / "mirror.gitconfig"
        config.write_text(agent.git_mirror_rules("172.31.250.1", 8801, ["acme/codepress", "acme/codepress-app-template"]))
        environment = {"PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
        base = "http://172.31.250.1:8801/acme/"
        for url, expected in (
            ("https://github.com/acme/codepress", base + "codepress"),
            ("https://github.com/acme/codepress.git", base + "codepress"),
            ("https://github.com/acme/codepress-app-template", base + "codepress-app-template"),
            ("https://github.com/acme/codepress-app-template.git", base + "codepress-app-template"),
            ("https://github.com/acme/codepress-app-template/info/refs", base + "codepress-app-template/info/refs"),
            ("https://github.com/acme/codepress-app-templates", "https://github.com/acme/codepress-app-templates"),
            ("https://github.com/acme/codepress-browser-extension", "https://github.com/acme/codepress-browser-extension"),
        ):
            with self.subTest(url=url):
                fetched = subprocess.run(["git", "ls-remote", "--get-url", url], capture_output=True, text=True,
                                         env=environment, check=True).stdout.strip()
                self.assertEqual(fetched, expected)

    def test_the_mirror_rules_cover_exactly_the_listed_repository_and_never_a_push(self):
        config = self.root / "mirror.gitconfig"
        config.write_text(agent.git_mirror_rules("172.31.250.1", 8801, ["acme/codepress"]))
        environment = {"PATH": os.environ["PATH"], "HOME": str(self.root), "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}

        def fetch_url(url):
            return subprocess.run(["git", "ls-remote", "--get-url", url], capture_output=True, text=True, env=environment, check=True).stdout.strip()

        def push_url(url):
            subprocess.run(["git", "init", "-q", str(self.root / "r")], check=True, env=environment)
            subprocess.run(["git", "-C", str(self.root / "r"), "remote", "remove", "o"], capture_output=True, env=environment)
            subprocess.run(["git", "-C", str(self.root / "r"), "remote", "add", "o", url], check=True, env=environment)
            return subprocess.run(["git", "-C", str(self.root / "r"), "remote", "get-url", "--push", "o"], capture_output=True, text=True, env=environment, check=True).stdout.strip()

        mirror = "http://172.31.250.1:8801/acme/codepress"
        for url, expected in (
            ("https://github.com/acme/codepress", mirror),
            ("https://github.com/acme/codepress.git", mirror),
            ("https://github.com/acme/codepress/info/refs", mirror + "/info/refs"),
            ("https://github.com/acme/codepress.git/info/refs", mirror + "/info/refs"),
            ("https://github.com/acme/codepress-browser-extension", "https://github.com/acme/codepress-browser-extension"),
            ("https://github.com/acme/codepress-browser-extension.git", "https://github.com/acme/codepress-browser-extension.git"),
            ("https://github.com/acme/codepress_x", "https://github.com/acme/codepress_x"),
            ("https://github.com/acme/codepress2", "https://github.com/acme/codepress2"),
            ("https://github.com/acme/codepress.github.io", "https://github.com/acme/codepress.github.io"),
            ("https://github.com/acme/codepress.gitx", "https://github.com/acme/codepress.gitx"),
            ("https://github.com/acme/other", "https://github.com/acme/other"),
        ):
            with self.subTest(url=url):
                self.assertEqual(fetch_url(url), expected)
        for url in ("https://github.com/acme/codepress", "https://github.com/acme/codepress.git"):
            with self.subTest(push=url):
                self.assertEqual(push_url(url), url)

    def test_hostcache_wiring_never_fails_the_job_when_it_cannot_write(self):
        (self.root / "blocked").write_text("a file where the directory should be")
        config = {**agent.HOSTCACHE, "run_dir": str(self.root / "blocked/hostcache")}
        self.assertEqual(agent.hostcache_wiring(config, reachable=lambda address, port: True), {})

    def test_runner_runs_as_the_job_user_with_job_environment_and_public_umask(self):
        with patch.object(agent.subprocess, "Popen") as popen, patch.object(agent.os, "getgrouplist", return_value=[1001, 998]):
            agent.spawn_runner("JIT")
        args, kwargs = popen.call_args
        self.assertEqual(args[0], ["/opt/runner/run.sh", "--jitconfig", "JIT"])
        self.assertEqual((kwargs["user"], kwargs["group"], kwargs["extra_groups"], kwargs["umask"], kwargs["cwd"]),
                         (1001, 1001, [1001, 998], 0o022, "/opt/runner"))
        self.assertTrue(kwargs["start_new_session"])
        for name, value in (("HOME", "/home/ci"), ("PATH", agent.JOB_PATH), ("RUNNER_TOOL_CACHE", "/opt/hostedtoolcache"),
                            ("AGENT_TOOLSDIRECTORY", "/opt/hostedtoolcache"), ("ImageOS", "ubuntu24"), ("USER", "ci"),
                            ("XDG_RUNTIME_DIR", "/run/user/1001")):
            self.assertEqual(kwargs["env"][name], value)
        self.assertEqual({kwargs[k] for k in ("stdin", "stdout", "stderr")}, {subprocess.DEVNULL})

    def test_ready_reports_docker_loopback_and_balloon_without_network_or_runner(self):
        (self.root / "sys/bus/virtio/drivers/virtio_balloon/virtio3").mkdir(parents=True)
        (self.root / "proc").mkdir()
        (self.root / "proc/uptime").write_text("3.50 12.0\n")
        result = self.guest.dispatch(self.request("ready"))
        self.assertIs(result["runner_phases"], True)
        raw = json.dumps(self.request("ready")).encode() + b"\n"
        ordinary = agent.handle_frame(raw, self.guest)
        self.assertIs(ordinary["result"].pop("runner_phases"), True)
        with patch.object(agent, "MAX_FRAME", len(json.dumps(ordinary).encode()) + 1):
            self.assertEqual(agent.handle_frame(raw, self.guest), ordinary)
        self.assertEqual((result["ready"], result["docker_ready"], result["balloon"], result["uptime_s"]), (True, True, True, 3.5))
        self.assertEqual(result["job"]["state"], "not_launched")
        self.docker_down = True
        self.assertFalse(self.guest.dispatch(self.request("ready"))["ready"])
        self.assertEqual(self.spawned, [])

    def test_ready_is_false_while_the_job_user_cannot_read_hosts_or_the_resolver(self):
        (self.root / "proc").mkdir()
        (self.root / "proc/uptime").write_text("1.0 1.0\n")
        for name in ("hosts", "resolv.conf"):
            path = self.root / ("etc" if name == "hosts" else "run") / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("x\n")
        self.guest.etc_dir, self.guest.resolver = self.root / "etc", self.root / "run/resolv.conf"
        for path in (self.guest.etc_dir / "hosts", self.guest.resolver):
            path.chmod(0o644)
        self.assertTrue(self.guest.ready()["lookup_files_readable"])
        for path in (self.guest.etc_dir / "hosts", self.guest.resolver):
            with self.subTest(path=path.name):
                path.chmod(0o600)
                result = self.guest.ready()
                self.assertEqual((result["lookup_files_readable"], result["ready"]), (False, False))
                path.chmod(0o644)

    def image_tree(self):
        """A miniature image under self.root/image: what RUNNER_WARM names, plus things it must leave alone."""
        image = self.root / "image"
        files = {"opt/runner/bin/Runner.Listener.dll": 3000, "opt/runner/bin/System.Private.CoreLib.dll": 9000, "opt/runner/bin/sub/libclrjit.so": 5000,
                 "opt/runner/run.sh": 100, "opt/runner/_work/job/big.bin": 99999, "usr/lib/x86_64-linux-gnu/libicudata.so.74": 7000,
                 "usr/lib/x86_64-linux-gnu/libicudata.so.74.2": 11, "usr/lib/x86_64-linux-gnu/libother.so.1": 77,
                 "usr/share/ca-certificates/mozilla/root.crt": 40, "usr/lib/ssl/openssl.cnf": 12}
        for name, size in files.items():
            (image / name).parent.mkdir(parents=True, exist_ok=True)
            (image / name).write_bytes(b"x" * size)
        (image / "etc/ssl/certs").mkdir(parents=True)
        (image / "etc/ssl/certs/root.pem").symlink_to("../../../usr/share/ca-certificates/mozilla/root.crt")
        (image / "etc/ssl/certs/dangling.pem").symlink_to("../../../nowhere")
        return image

    def test_the_warm_set_is_the_runner_install_the_libraries_it_maps_and_the_certificate_store_only(self):
        image = self.image_tree()
        found = {str(path.relative_to(image)) for path in agent.warm_paths(root=image)}
        self.assertEqual(found, {"opt/runner/bin/Runner.Listener.dll", "opt/runner/bin/System.Private.CoreLib.dll", "opt/runner/bin/sub/libclrjit.so",
                                 "opt/runner/run.sh", "usr/lib/x86_64-linux-gnu/libicudata.so.74", "usr/lib/x86_64-linux-gnu/libicudata.so.74.2",
                                 "etc/ssl/certs/root.pem", "usr/lib/ssl/openssl.cnf"})

    def test_warming_reads_every_byte_of_those_files_and_counts_a_unreadable_one_without_failing(self):
        image = self.image_tree()
        steps = iter(range(10))
        result = agent.warm_runner_files(root=image, clock=lambda: next(steps))
        self.assertEqual((result["state"], result["files"], result["unreadable"]), ("done", 8, 0))
        self.assertEqual(result["bytes"], 3000 + 9000 + 5000 + 100 + 7000 + 11 + 40 + 12)
        self.assertEqual(result["seconds"], 1)
        (image / "opt/runner/bin/Runner.Listener.dll").chmod(0)
        if os.geteuid() != 0:  # root reads anything
            again = agent.warm_runner_files(root=image)
            self.assertEqual((again["files"], again["unreadable"]), (7, 1))
        self.assertEqual(agent.warm_runner_files(root=self.root / "no-such-image")["files"], 0)

    def closure_tree(self):
        """An image holding the dependency closure: store files two levels down, virtual-store packages and their own trees."""
        image = self.image_tree()
        store = image / "opt/ci/pnpm-store/v11"
        for name in ("files/ab/hash-one", "files/ab/hash-one-index.json", "files/cd/hash-two",
                     "links/@/esbuild/0.25.12/h1/node_modules/esbuild/lib/main.js",
                     "links/@babel/core/7.29.0/h2/node_modules/@babel/core/lib/index.js"):
            (store / name).parent.mkdir(parents=True, exist_ok=True)
            (store / name).write_bytes(b"x" * 1000)
        (store / "links/@/esbuild/0.25.12/h1/node_modules/dep").symlink_to("../../../h9/node_modules/dep")
        return image, store

    def test_the_closure_is_looked_up_to_a_depth_and_never_read(self):
        image, _ = self.closure_tree()
        # files/<xx>/<hash>: 2 directories and 3 files. links, seven levels (scope, name, version, hash, node_modules, package,
        # and for a scoped package one more) are looked up and the seventh is not entered: esbuild/lib and @babel/core are
        # looked up, lib/main.js and core/lib are the package's own tree and stay out. 2 + 2 + 2 + 2 + 2 + 3 + 2 = 15.
        entries, complete = agent.warm_stat_trees(root=image)
        self.assertEqual((entries, complete), (5 + 15, True))
        steps = iter(range(100))
        result = agent.warm_runner_files(root=image, clock=lambda: next(steps))
        self.assertEqual((result["files"], result["bytes"]), (8, 3000 + 9000 + 5000 + 100 + 7000 + 11 + 40 + 12), "no byte of the closure is read")
        self.assertEqual((result["stat_entries"], result["stat_complete"]), (20, True))

    def test_the_lookups_stop_at_their_budget_and_say_so_and_a_missing_store_is_nothing(self):
        image, _ = self.closure_tree()
        ticks = iter(range(100))
        entries, complete = agent.warm_stat_trees(root=image, clock=lambda: next(ticks), seconds=3)
        self.assertFalse(complete)
        self.assertLess(entries, 20)
        self.assertEqual(agent.warm_stat_trees(root=self.root / "no-such-image"), (0, True))
        self.assertEqual(agent.warm_stat_trees((("/opt/ci/pnpm-store/v*/files", 2),), root=image)[1], True)

    def test_ready_reports_the_warm_outcome_and_a_warm_that_raises_is_only_reported(self):
        (self.root / "proc").mkdir()
        (self.root / "proc/uptime").write_text("1.0 1.0\n")
        self.assertEqual(self.guest.ready()["runner_warm"], {"state": "pending"})
        done = {"state": "done", "files": 2, "bytes": 5, "unreadable": 0, "seconds": 0.1}
        self.guest.warm = lambda: done
        self.guest.warm_runner()
        self.assertEqual(self.guest.ready()["runner_warm"], done)

        def broken():
            raise MemoryError
        self.guest.warm = broken
        self.guest.warm_runner()
        self.assertEqual(self.guest.ready()["runner_warm"], {"state": "failed", "error": "MemoryError"})

    def test_ready_reports_missing_balloon_driver(self):
        (self.root / "proc").mkdir()
        (self.root / "proc/uptime").write_text("1.0 1.0\n")
        self.assertFalse(self.guest.ready()["balloon"])

    def test_loopback_runs_only_the_fixed_probe_as_the_job_user(self):
        result = self.guest.dispatch(self.request("loopback"))
        self.assertTrue(result["loopbackIPv6"])
        self.assertEqual(self.commands[-1][-2:], ["/usr/bin/python3", agent.LOOPBACK_PROBE])
        self.assertIn("runuser", self.commands[-1][0])

    def test_boot_without_network_or_jit_idles_and_starts_no_runner(self):
        idle = self.make_guest("ci.fc_id=" + ID)
        self.assertEqual(idle.cfg["address"], None)
        calls = []
        agent.configure_network(idle.cfg, run=lambda *a, **k: calls.append(a), resolver=self.root / "resolv.conf")
        self.assertEqual(calls, [])
        self.assertFalse((self.root / "resolv.conf").exists())
        self.assertEqual(idle.dispatch(self.request("status"))["state"], "not_launched")
        self.assertIsNone(idle.dispatch(self.request("status"))["pid"])
        self.assertEqual(self.spawned, [])
        self.assertFalse((self.root / "state/launch.json").exists())

    def test_partial_network_parameters_are_refused(self):
        for drop in ("ci.fc_ip", "ci.fc_gateway", "ci.fc_dns"):
            partial = " ".join(x for x in CMDLINE.split() if not x.startswith(drop + "="))
            with self.subTest(drop=drop), self.assertRaisesRegex(agent.GuestError, "bad_boot_network"):
                agent.boot_config(partial)

    def test_ready_counts_runner_processes_so_an_idle_boot_can_prove_there_are_none(self):
        proc = self.root / "proc"
        for pid, comm in (("1", "systemd"), ("20", "Runner.Listener"), ("21", "run.sh"), ("22", "python3")):
            (proc / pid).mkdir(parents=True)
            (proc / pid / "comm").write_text(comm + "\n")
        (proc / "uptime").write_text("1.0 1.0\n")
        (proc / "self").mkdir()
        self.assertEqual(self.guest.ready()["runner_processes"], 2)
        for pid in ("20", "21"):
            (proc / pid / "comm").unlink()
        self.assertEqual(self.guest.ready()["runner_processes"], 0)

    def test_memory_probe_touches_a_bounded_amount_as_the_job_user(self):
        result = self.guest.dispatch(self.request("memory_probe", mib=6144))
        self.assertEqual(result, {"touched_mib": 6144})
        self.assertEqual(self.commands[-1][-4:-1], ["/usr/bin/python3", "-c", agent.MEMORY_PROBE])
        self.assertEqual(self.commands[-1][-1], "6144")
        self.assertIn("runuser", self.commands[-1][0])
        count = len(self.commands)
        for bad in (0, -1, 65537, "6144", True, None):
            with self.subTest(mib=bad), self.assertRaisesRegex(agent.GuestError, "invalid_memory_probe"):
                self.guest.dispatch(self.request("memory_probe", mib=bad))
        with self.assertRaises(agent.GuestError):
            self.guest.dispatch(self.request("memory_probe", mib=1, command="x"))
        self.assertEqual(len(self.commands), count)

    def test_new_ops_are_echoed_and_unknown_ops_are_not(self):
        for op, expected in (("ready", "ready"), ("start_runner", "start_runner"), ("loopback", "loopback"), ("exec", None)):
            reply = agent.handle_frame(json.dumps(self.request(op)).encode() + b"\n", self.guest)
            self.assertEqual(reply["op"], expected)


NEW_ID = "d" * 32
SEED = ("ab" * 48)


class SIMULATEDResolverTests(unittest.TestCase):
    """The guest's resolver file: public resolvers through the host's NAT, so a lost answer must cost 1 s, not glibc's 5 s."""

    NAMESERVERS = ["1.1.1.1", "9.9.9.9"]

    def parse(self, text):
        """What glibc's resolv.conf parser takes from it: nameservers in order, and the options as name -> value."""
        servers, options = [], {}
        for line in text.splitlines():
            fields = line.split()
            if fields[:1] == ["nameserver"]:
                servers.append(fields[1])
            elif fields[:1] == ["options"]:
                for option in fields[1:]:
                    name, _, value = option.partition(":")
                    options[name] = int(value) if value else True
        return servers, options

    def test_the_resolver_file_keeps_the_nameservers_and_carries_the_options(self):
        servers, options = self.parse(agent.resolver_text(self.NAMESERVERS))
        self.assertEqual(servers, self.NAMESERVERS)
        self.assertEqual(options, {"timeout": 1, "attempts": 3, "rotate": True})
        # glibc caps timeout at 30 and attempts at 5 and ignores a value outside them.
        self.assertTrue(1 <= options["timeout"] <= 30 and 1 <= options["attempts"] <= 5)

    def test_the_boot_writer_writes_exactly_the_text_the_reidentify_writer_is_given(self):
        # `reidentify` replaces the file with resolver_text(dns) (SIMULATEDReidentifyTests asserts its bytes); boot must agree.
        with tempfile.TemporaryDirectory(prefix="fc-resolver-") as directory, patch.object(agent.os, "chown"):
            boot = Path(directory) / "boot.conf"
            agent.configure_network(agent.boot_config(CMDLINE), run=lambda *a, **k: "", resolver=boot)
            self.assertEqual(boot.read_text(), agent.resolver_text(["1.1.1.1", "9.9.9.9"]))
            self.assertEqual(stat.S_IMODE(boot.stat().st_mode), 0o644)

    def test_a_single_options_line_does_not_name_single_request_reopen(self):
        # Not justified without the conntrack counters; the burst diagnostics measure it as its own arm.
        self.assertEqual(sum(line.startswith("options") for line in agent.resolver_text(self.NAMESERVERS).splitlines()), 1)
        self.assertNotIn("single-request", agent.resolver_text(self.NAMESERVERS))

    def test_the_file_the_image_links_etc_resolv_conf_to_is_the_one_both_writers_default_to(self):
        boot = inspect.signature(agent.configure_network).parameters["resolver"].default
        guest = inspect.signature(agent.Guest.__init__).parameters["resolver"].default
        self.assertEqual(boot, guest)
        self.assertEqual(boot, Path("/run/ci-firecracker/resolv.conf"))


class SIMULATEDReidentifyTests(unittest.TestCase):
    """A restored clone gets its own identity from the host, before any job."""

    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="fc-guest-reidentify-")
        self.addCleanup(self.scratch.cleanup)
        # The agent's own umask (main()): a file opened with mode 0644 under it is created 0600.
        self.addCleanup(os.umask, os.umask(0o077))
        self.root = Path(self.scratch.name)
        for name in ("state", "etc", "sys", "run"):
            (self.root / name).mkdir()
        (self.root / "etc/machine-id").write_text("0" * 32 + "\n")
        (self.root / "etc/hosts").write_text("127.0.0.1 localhost\n127.0.1.1 ci-firecracker\n")
        (self.root / "urandom").write_bytes(bytes(range(8)))
        self.commands, self.seeds, self.clock_steps, self.order = [], [], [], []
        self.fail = None
        self.guest = agent.Guest(agent.boot_config(CMDLINE), "SIMULATED_BOOT", self.root / "state", self.root / "runtime",
                                 self.fake_run, etc_dir=self.root / "etc", sys_dir=self.root / "sys", proc_dir=self.root / "proc", reseed=self.reseed,
                                 step=self.step, resolver=self.root / "run/resolv.conf", urandom=self.root / "urandom")

    def fake_run(self, argv, timeout=30, data=None):
        self.commands.append(argv)
        self.order.append(argv[0])
        if self.fail == argv[:2]:
            raise agent.GuestError("guest_command_failed")
        return ""

    def reseed(self, seed):
        self.order.append("reseed")
        self.seeds.append(seed)

    def step(self, time_ns):
        self.order.append("clock")
        self.clock_steps.append(time_ns)

    def values(self, **override):
        values = {"new_id": NEW_ID, "address": "172.31.241.6/30", "gateway": "172.31.241.5", "dns": ["1.1.1.1", "9.9.9.9"],
                  "mac": "02:fc:ac:1f:f1:06", "hostname": "fc-" + NEW_ID[:12], "machine_id": "e" * 32, "seed": SEED,
                  "time_ns": 1_800_000_000 * 10**9}
        return {**values, **override}

    def request(self, op="reidentify", id=ID, **fields):
        return {"v": 1, "id": id, "request_id": REQUEST, "op": op, **fields}

    def reidentify(self, **override):
        return self.guest.dispatch(self.request(**self.values(**override)))

    def test_applies_address_mac_hostname_machine_id_entropy_and_clock(self):
        result = self.reidentify()
        self.assertEqual(self.seeds, [bytes.fromhex(SEED)])
        self.assertEqual(self.clock_steps, [1_800_000_000 * 10**9])
        self.assertEqual((self.root / "etc/hostname").read_text(), "fc-" + NEW_ID[:12] + "\n")
        self.assertEqual((self.root / "etc/machine-id").read_text(), "e" * 32 + "\n")
        self.assertEqual(stat.S_IMODE((self.root / "etc/machine-id").stat().st_mode), 0o444)
        self.assertEqual((self.root / "etc/hosts").read_text(), "127.0.0.1 localhost\n127.0.1.1 fc-" + NEW_ID[:12] + "\n::1 localhost ip6-localhost ip6-loopback\n")
        self.assertEqual((self.root / "run/resolv.conf").read_text(), "nameserver 1.1.1.1\nnameserver 9.9.9.9\noptions timeout:1 attempts:3 rotate\n")
        self.assertEqual(self.commands, [
            ["hostname", "fc-" + NEW_ID[:12]],
            ["ip", "link", "set", "dev", "eth0", "address", "02:fc:ac:1f:f1:06"],
            ["ip", "address", "flush", "dev", "eth0"],
            ["ip", "address", "add", "172.31.241.6/30", "dev", "eth0"],
            ["ip", "route", "replace", "default", "via", "172.31.241.5", "dev", "eth0"],
            ["ip", "neigh", "flush", "dev", "eth0"]])
        self.assertEqual(result["urandom_first_8"], "0001020304050607")
        self.assertEqual((result["id"], result["address"], result["mac"], result["vmgenid"]), (NEW_ID, "172.31.241.6/30", "02:fc:ac:1f:f1:06", False))
        self.assertIn("clock_step_ms", result)

    def test_identity_files_keep_the_modes_the_job_user_needs_under_the_agents_umask(self):
        self.reidentify()
        modes = {name: stat.S_IMODE((self.root / name).stat().st_mode)
                 for name in ("etc/hostname", "etc/hosts", "etc/machine-id", "run/resolv.conf")}
        self.assertEqual(modes, {"etc/hostname": 0o644, "etc/hosts": 0o644, "etc/machine-id": 0o444, "run/resolv.conf": 0o644})

    def test_a_leftover_pending_file_with_a_stricter_mode_does_not_decide_the_mode(self):
        leftover = self.root / "run/resolv.conf.reidentify"
        leftover.write_text("stale\n")
        leftover.chmod(0o600)
        self.reidentify()
        self.assertEqual(stat.S_IMODE((self.root / "run/resolv.conf").stat().st_mode), 0o644)

    def test_entropy_is_reseeded_before_anything_that_could_use_it(self):
        self.reidentify()
        self.assertEqual(self.order[:2], ["reseed", "clock"])

    def test_the_guest_answers_to_the_new_id_and_a_lost_reply_can_be_retried_with_the_old_one(self):
        self.reidentify()
        self.assertEqual(self.guest.cfg["id"], NEW_ID)
        self.assertEqual(self.guest.unit, "ci-fc-job-" + NEW_ID + ".service")
        self.assertEqual(self.guest.dispatch(self.request("status", id=NEW_ID))["state"], "not_launched")
        with self.assertRaisesRegex(agent.GuestError, "wrong_request_identity"):
            self.guest.dispatch(self.request("status", id=ID))
        self.assertEqual(self.guest.dispatch(self.request(id=ID, **self.values()))["id"], NEW_ID)  # the retry
        with self.assertRaisesRegex(agent.GuestError, "wrong_request_identity"):
            self.guest.dispatch(self.request(id="c" * 32, **self.values()))

    def test_the_reply_carries_the_id_the_request_was_addressed_with(self):
        reply = agent.handle_frame(json.dumps(self.request(**self.values())).encode() + b"\n", self.guest)
        self.assertEqual((reply["ok"], reply["id"], reply["op"], reply["result"]["id"]), (True, ID, "reidentify", NEW_ID))
        refused = agent.handle_frame(json.dumps(self.request(**self.values(seed="zz"))).encode() + b"\n", self.guest)
        self.assertEqual((refused["ok"], refused["id"], refused["error"]), (False, NEW_ID, "invalid_reidentify"))

    def test_invalid_values_apply_nothing(self):
        bad = (dict(new_id="short"), dict(address="172.31.241.6/24"), dict(address="not an address"), dict(gateway="172.31.241.6"),
               dict(gateway="192.0.2.1"), dict(dns=["1.1.1.1", "9.9.9.9", "8.8.8.8"]), dict(dns="1.1.1.1"), dict(mac="02:FC:AC:1F:F1:06"),
               dict(mac="03:fc:ac:1f:f1:06"), dict(hostname="Has Space"), dict(hostname="-lead"), dict(hostname="a" * 64),
               dict(machine_id="e" * 31), dict(seed="ab" * 16 + "a"), dict(seed="ab" * 31), dict(seed="ab" * 129), dict(seed=7),
               dict(time_ns=0), dict(time_ns=True), dict(time_ns="1800000000"), dict(time_ns=10**20))
        for override in bad:
            with self.subTest(override=override), self.assertRaisesRegex(agent.GuestError, "invalid_reidentify"):
                self.reidentify(**override)
        for missing in self.values():
            if missing == "dns":
                continue
            values = self.values()
            del values[missing]
            with self.subTest(missing=missing), self.assertRaisesRegex(agent.GuestError, "invalid_reidentify"):
                self.guest.dispatch(self.request(**values))
        with self.assertRaises(agent.GuestError):
            self.guest.dispatch(self.request(command="x", **self.values()))
        self.assertEqual((self.commands, self.seeds, self.clock_steps), ([], [], []))
        self.assertEqual((self.root / "etc/machine-id").read_text(), "0" * 32 + "\n")
        self.assertEqual(self.guest.cfg["id"], ID)

    def test_dns_is_optional_and_leaves_the_boot_resolver_alone(self):
        values = self.values()
        del values["dns"]
        self.guest.dispatch(self.request(**values))
        self.assertFalse((self.root / "run/resolv.conf").exists())
        self.assertEqual(self.guest.cfg["dns"], ["1.1.1.1", "9.9.9.9"])

    def test_refused_once_a_job_has_started(self):
        self.guest.intent = {"id": ID, "boot_id": "SIMULATED_BOOT", "launch_request_id": REQUEST, "mode": "direct"}
        with self.assertRaisesRegex(agent.GuestError, "job_already_started"):
            self.reidentify()
        self.assertEqual((self.commands, self.seeds), ([], []))

    def test_a_failing_effect_is_an_error_not_a_half_adopted_id(self):
        self.fail = ["ip", "address"]
        with self.assertRaisesRegex(agent.GuestError, "guest_command_failed"):
            self.reidentify()
        self.assertEqual(self.guest.cfg["id"], ID)

    def test_an_unwritable_identity_file_is_an_error(self):
        (self.root / "etc/hosts").unlink()
        (self.root / "etc/hosts").mkdir()  # a directory cannot be replaced by a file
        with self.assertRaisesRegex(agent.GuestError, "identity_file_unwritable"):
            self.reidentify()
        self.assertFalse((self.root / "etc/hosts.reidentify").exists())

    def test_vmgenid_is_reported_when_the_kernel_has_the_driver(self):
        (self.root / "sys/bus/acpi/drivers/vmgenid").mkdir(parents=True)
        self.assertTrue(self.reidentify()["vmgenid"])

    def test_real_clock_and_entropy_helpers_use_the_documented_kernel_interfaces(self):
        with patch.object(agent.time, "clock_settime_ns") as settime:
            agent.step_clock(5)
        settime.assert_called_once_with(agent.time.CLOCK_REALTIME, 5)
        with patch.object(agent.time, "clock_settime_ns", side_effect=PermissionError):
            with self.assertRaisesRegex(agent.GuestError, "clock_step_failed"):
                agent.step_clock(5)
        with patch.object(agent.os, "open", return_value=99) as opened, patch.object(agent.os, "write") as write, \
                patch.object(agent.fcntl, "ioctl") as ioctl, patch.object(agent.os, "close") as close:
            agent.reseed_entropy(b"seed")
        opened.assert_called_once_with("/dev/urandom", agent.os.O_WRONLY)
        write.assert_called_once_with(99, b"seed")
        ioctl.assert_called_once_with(99, 0x5207, 0)
        close.assert_called_once_with(99)
        with patch.object(agent.os, "open", return_value=99), patch.object(agent.os, "write"), patch.object(agent.os, "close"), \
                patch.object(agent.fcntl, "ioctl", side_effect=OSError):
            with self.assertRaisesRegex(agent.GuestError, "entropy_reseed_failed"):
                agent.reseed_entropy(b"seed")

    def test_reidentify_is_an_echoed_op(self):
        reply = agent.handle_frame(json.dumps(self.request(**self.values(seed="no"))).encode() + b"\n", self.guest)
        self.assertEqual(reply["op"], "reidentify")


class JobStartCheckTests(unittest.TestCase):
    """#25505: the job-start hook fails a fork's job before any step; every other job runs as before."""

    BASE = "acme/app"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-guest-hook-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def event(self, payload):
        path = self.root / "event.json"
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
        return {"GITHUB_EVENT_PATH": str(path), "GITHUB_REPOSITORY": self.BASE}

    def check(self, payload, env=None):
        lines = []
        code = agent.job_start_check(env if env is not None else self.event(payload), out=lines.append)
        return code, lines

    @staticmethod
    def pull(head, base="acme/app"):
        return {"pull_request": {"head": {"repo": None if head is None else {"full_name": head}},
                                 "base": {"repo": {"full_name": base}}},
                "repository": {"full_name": base}}

    def test_a_fork_pull_request_job_fails_and_says_why(self):
        for name, payload in (
            ("fork", self.pull("mallory/app")),
            ("fork of the same name", self.pull("acme-fork/app")),
            ("deleted fork", self.pull(None)),
            ("pull_request_target from a fork", {**self.pull("mallory/app"), "action": "opened"}),
            ("head without a repo object", {"pull_request": {"head": {}, "base": {"repo": {"full_name": self.BASE}}}}),
            ("workflow_run from a fork", {"workflow_run": {"head_repository": {"full_name": "mallory/app"},
                                                           "repository": {"full_name": self.BASE}},
                                          "repository": {"full_name": self.BASE}}),
        ):
            with self.subTest(name):
                code, lines = self.check(payload)
                self.assertEqual(code, 1)
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("::error::This runner does not run jobs from forks"))

    def test_a_job_whose_event_cannot_be_read_fails(self):
        for name, env in (("no event path", {"GITHUB_REPOSITORY": self.BASE}),
                          ("missing file", {"GITHUB_EVENT_PATH": str(self.root / "absent.json")}),
                          ("not JSON", self.event("{")),
                          ("not an object", self.event("[]"))):
            with self.subTest(name):
                code, lines = self.check(None, env)
                self.assertEqual(code, 1)
                self.assertIn("cannot read", lines[0])
        with patch.object(agent, "EVENT_MAX_BYTES", 8):
            self.assertEqual(self.check({"ref": "refs/heads/main"})[0], 1)

    def test_same_repository_and_non_pull_request_jobs_run(self):
        for name, payload in (
            ("same-repository pull request", self.pull(self.BASE)),
            ("names differ only in case", self.pull("ACME/App")),
            ("push", {"ref": "refs/heads/main", "repository": {"full_name": self.BASE}}),
            ("schedule", {"schedule": "0 * * * *"}),
            ("workflow_dispatch", {"inputs": {}, "repository": {"full_name": self.BASE}}),
            ("workflow_run of a branch", {"workflow_run": {"head_repository": {"full_name": self.BASE},
                                                           "repository": {"full_name": self.BASE}}}),
        ):
            with self.subTest(name):
                self.assertEqual(self.check(payload), (0, []))

    def test_the_written_hook_fails_a_fork_job_and_passes_its_own(self):
        # The hook as start_runner writes it, run as the runner runs it before the job's first step.
        for name in ("state", "runtime"):
            (self.root / name).mkdir()
        guest = agent.Guest(agent.boot_config(CMDLINE), "SIMULATED_BOOT", self.root / "state", self.root / "runtime",
                            lambda argv, timeout=30, data=None: "", etc_dir=self.root, spawn=lambda jit, env=None: FakeProcess(),
                            background=lambda function: None, hostcache=lambda **_: {}, chown=lambda *_: None,
                            user_runtime_dir=self.root / "run/user/1001",
                            job_check=(sys.executable, "-I", agent.__file__, "job-start-check"))
        guest.dispatch({"v": 1, "id": ID, "request_id": REQUEST, "op": "start_runner", "jit_config": JIT_CONFIG})
        for payload, code in ((self.pull("mallory/app"), 1), (self.pull(self.BASE), 0)):
            with self.subTest(code=code):
                run = subprocess.run(["sh", str(guest.job_hook)], env={"PATH": os.environ["PATH"], **self.event(payload)},
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                self.assertEqual(run.returncode, code, run.stderr.decode())
                self.assertEqual(b"does not run jobs from forks" in run.stdout, code == 1)


class SIMULATEDScratchTests(unittest.TestCase):
    """The `scratch` op: format and mount the RAM-backed second drive at the work directory and /tmp, or say why not."""
    SIZE = 1 << 30

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-guest-scratch-")
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(os.umask, os.umask(0o077))  # the agent's own: a hook directory made with 0755 would be 0700
        self.root = Path(self.temp.name)
        for name in ("state", "etc", "sys/block/vdb", "proc"):
            (self.root / name).mkdir(parents=True)
        (self.root / "sys/block/vdb/size").write_text(str(self.SIZE // 512) + "\n")
        (self.root / "proc/cmdline").write_text("console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw ci.fc_id=" + ID + "\n")
        (self.root / "proc/uptime").write_text("12.5 40.0\n")
        self.commands, self.owners, self.breaks, self.spawned, self.deferred = [], [], lambda argv: False, [], []
        self.config = {
            "device": "vdb", "mount": str(self.root / "mnt/ci-scratch"),
            "targets": (("work", str(self.root / "opt/runner/_work"), 1001, 0o755), ("tmp", str(self.root / "tmp"), 0, 0o1777)),
        }  # fmt: skip
        self.guest = agent.Guest(agent.boot_config(CMDLINE), "SIMULATED_BOOT", self.root / "state", self.root / "runtime",
                                 self.fake_run, etc_dir=self.root / "etc", sys_dir=self.root / "sys", proc_dir=self.root / "proc",
                                 spawn=self.spawn, background=self.deferred.append, hostcache=lambda **_: {},
                                 scratch_config=self.config, chown=lambda path, uid, gid: self.owners.append((Path(path).name, uid, gid)),
                                 job_check=("true",))  # the fork check has its own tests (JobStartCheckTests)

    def fake_run(self, argv, timeout=30, data=None):
        self.commands.append(argv)
        if self.breaks(argv):
            raise agent.GuestError("guest_command_failed")
        return ""

    def spawn(self, jit, extra_env=None):
        self.spawn_env = extra_env
        self.spawned.append(jit)
        return FakeProcess()

    spawn_env = None

    def request(self, op="scratch", **fields):
        return {"v": 1, "id": ID, "request_id": REQUEST, "op": op, **fields}

    def scratch(self, size=None, **fields):
        return self.guest.dispatch(self.request(bytes=self.SIZE if size is None else size, **fields))

    @property
    def hook(self):
        return self.guest.job_hook

    def test_the_drive_is_formatted_mounted_and_bound_at_the_work_directory_then_tmp(self):
        result = self.scratch()
        node, mount = "/dev/vdb", self.config["mount"]
        work, tmp = (t[1] for t in self.config["targets"])
        self.assertEqual(self.commands, [
            [*agent.SCRATCH_MKFS, node],
            ["mount", "-t", "ext4", "-o", agent.SCRATCH_MOUNT_OPTIONS, node, mount],
            ["mount", "--bind", mount + "/work", work],
            ["mount", "--bind", mount + "/tmp", tmp],  # /tmp last, so nothing above it is hidden while it is made
        ])  # fmt: skip
        self.assertEqual((result["state"], result["bytes"], result["device"]), ("on", self.SIZE, "vdb"))
        self.assertEqual(result["mounts"], [work, tmp])
        self.assertEqual(self.owners, [("work", 1001, 1001), ("tmp", 0, 0)])
        self.assertEqual(stat.S_IMODE((Path(mount) / "work").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((Path(mount) / "tmp").stat().st_mode), 0o1777)
        self.assertTrue(Path(work).is_dir() and Path(tmp).is_dir())

    def test_the_filesystem_has_no_journal_no_reserve_no_barriers_and_no_background_zeroing(self):
        self.scratch()
        mkfs = " ".join(self.commands[0])
        self.assertIn("-O ^has_journal", mkfs)  # a job's VM is destroyed, never recovered
        self.assertIn("-m 0", mkfs)  # nothing reserved for root
        self.assertIn("lazy_itable_init=1", mkfs)
        self.assertIn("nodiscard", mkfs)
        options = agent.SCRATCH_MOUNT_OPTIONS.split(",")
        for wanted in ("barrier=0", "noatime", "noinit_itable"):  # the tables are zero already: do not write them out
            self.assertIn(wanted, options)

    def test_only_the_work_directory_and_tmp_move_docker_and_home_stay_on_the_image_disk(self):
        self.assertEqual([t[1] for t in agent.SCRATCH["targets"]], ["/opt/runner/_work", "/tmp"])
        self.assertEqual(agent.SCRATCH["device"], "vdb")  # the root drive is vda
        self.assertNotIn("/var/lib/docker", " ".join(t[1] for t in agent.SCRATCH["targets"]))

    def test_the_job_log_line_is_written_for_the_runners_first_step(self):
        self.scratch()
        self.assertEqual(stat.S_IMODE(self.hook.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.hook.parent.stat().st_mode), 0o755)  # the runner is not root
        line = subprocess.run(["sh", str(self.hook)], stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertEqual(line, "scratch: on (1.0 GiB of host RAM, ext4, at %s and %s)\n" % tuple(t[1] for t in self.config["targets"]))

    def test_the_runner_is_started_with_the_hook_and_nothing_else_changes_about_its_start(self):
        self.scratch()
        self.guest.dispatch(self.request("start_runner", jit_config=JIT_CONFIG))
        self.assertEqual(self.spawn_env, {"ACTIONS_RUNNER_HOOK_JOB_STARTED": str(self.hook), "CI_SCRATCH": "on"})
        self.assertEqual(self.hook.read_text().splitlines()[-1], "exec true")  # the scratch line, then the fork check

    def test_ready_reports_the_decision_only_once_there_is_one(self):
        self.assertNotIn("scratch", self.guest.ready())
        self.scratch()
        self.assertEqual(self.guest.ready()["scratch"]["state"], "on")

    def test_not_granted_mounts_nothing_and_says_so_in_the_log_and_the_environment(self):
        result = self.scratch(0, reason="available_memory")
        self.assertEqual(result, {"state": "off", "reason": "available_memory"})
        self.assertEqual(self.commands, [])
        line = subprocess.run(["sh", str(self.hook)], stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertEqual(line, "scratch: off (available_memory)\n")
        self.guest.dispatch(self.request("start_runner", jit_config=JIT_CONFIG))
        self.assertEqual(self.spawn_env["CI_SCRATCH"], "off")
        self.assertEqual(self.guest.scratch_state["reason"], "available_memory")

    def test_the_reason_defaults_when_the_host_gives_none(self):
        self.assertEqual(self.guest.dispatch(self.request(bytes=0))["reason"], "not_granted")

    def test_a_drive_that_is_not_there_or_not_the_size_asked_is_off_and_nothing_is_formatted(self):
        (self.root / "sys/block/vdb/size").write_text(str(self.SIZE // 512 + 8) + "\n")
        self.assertEqual(self.scratch()["reason"], "size_mismatch")
        self.guest.scratch_state = None
        (self.root / "sys/block/vdb/size").unlink()
        self.assertEqual(self.scratch()["reason"], "no_drive")
        self.guest.scratch_state = None
        (self.root / "sys/block/vdb/size").write_text("garbage\n")
        self.assertEqual(self.scratch()["reason"], "no_drive")
        self.guest.scratch_state = None
        (self.root / "sys/block/vdb/size").write_text(str(self.SIZE // 512) + "\n")
        (self.root / "proc/cmdline").write_text("root=/dev/vdb rw\n")  # never format the drive the system runs from
        self.assertEqual(self.scratch()["reason"], "is_root_device")
        self.guest.scratch_state = None
        (self.root / "proc/cmdline").unlink()
        self.assertEqual(self.scratch()["reason"], "cmdline_unreadable")
        self.assertEqual(self.commands, [])
        self.assertIn("scratch: off (cmdline_unreadable)", self.hook.read_text())

    def test_a_step_that_fails_is_undone_and_the_job_runs_on_the_image_disk(self):
        mount = self.config["mount"]
        work, tmp = (t[1] for t in self.config["targets"])
        for name, failing, undone in (
            ("mkfs", lambda argv: argv[0] == "mkfs.ext4", []),
            ("mount", lambda argv: argv[:2] == ["mount", "-t"], []),
            ("first bind", lambda argv: argv[:2] == ["mount", "--bind"] and argv[-1] == work, [mount]),
            ("second bind", lambda argv: argv[:2] == ["mount", "--bind"] and argv[-1] == tmp, [work, mount]),
        ):
            with self.subTest(name):
                self.commands.clear()
                self.guest.scratch_state = None
                self.breaks = failing
                result = self.scratch()
                self.assertEqual((result["state"], result["reason"]), ("off", "mount_failed"))
                self.assertEqual([c[1] for c in self.commands if c[0] == "umount"], undone)  # in reverse order
                self.assertIn("scratch: off (mount_failed)", self.hook.read_text())

    def test_an_unmount_that_fails_during_the_undo_does_not_hide_the_first_failure(self):
        self.breaks = lambda argv: argv[:2] == ["mount", "--bind"] or argv[0] == "umount"
        self.assertEqual(self.scratch()["reason"], "mount_failed")

    def test_the_decision_is_made_once_and_a_retry_of_it_is_answered_the_same(self):
        first = self.scratch()
        count = len(self.commands)
        self.assertEqual(self.scratch(), first)  # a lost reply, asked again
        self.assertEqual(len(self.commands), count)
        with self.assertRaisesRegex(agent.GuestError, "scratch_already_decided"):
            self.scratch(0, reason="late")
        off = self.guest_with_no_grant()
        self.assertEqual(off.dispatch(self.request(bytes=0, reason="x")), off.dispatch(self.request(bytes=0, reason="y")))

    def guest_with_no_grant(self):
        guest = agent.Guest(agent.boot_config(CMDLINE), "SIMULATED_BOOT", self.root / "state2", self.root / "runtime2", self.fake_run,
                            etc_dir=self.root / "etc", sys_dir=self.root / "sys", proc_dir=self.root / "proc", scratch_config=self.config)
        guest.dispatch(self.request(bytes=0, reason="x"))
        return guest

    def test_invalid_requests_decide_nothing_and_run_nothing(self):
        for fields in (
            {"bytes": -1}, {"bytes": "1G"}, {"bytes": True}, {"bytes": 1.5}, {"bytes": 1000}, {"bytes": 4096},
            {"bytes": 1 << 41}, {"bytes": self.SIZE, "reason": 5}, {"bytes": 0, "reason": "has space"},
            {"bytes": 0, "reason": "it's"}, {"bytes": 0, "reason": "X"}, {"bytes": 0, "reason": "a" * 49}, {},
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(agent.GuestError, "invalid_scratch"):
                self.guest.dispatch(self.request(**fields))
        self.assertEqual(self.commands, [])
        self.assertIsNone(self.guest.scratch_state)
        self.assertFalse(self.hook.exists())

    def test_nothing_about_the_scratch_is_decided_once_the_job_has_started(self):
        self.guest.dispatch(self.request("start_runner", jit_config=JIT_CONFIG))
        with self.assertRaisesRegex(agent.GuestError, "job_already_started"):
            self.scratch()
        self.assertEqual(self.commands, [])

    def test_a_hook_that_cannot_be_written_never_fails_the_decision(self):
        self.hook.parent.write_text("")  # a file where the hook directory goes
        result = self.scratch()
        self.assertEqual(result["state"], "on")  # the job still has its scratch; only its log line is lost
        self.assertFalse(self.hook.exists())

    def test_the_op_is_echoed_takes_only_its_fields_and_runs_nothing_else(self):
        reply = agent.handle_frame(json.dumps(self.request(bytes=0)).encode() + b"\n", self.guest)
        self.assertEqual((reply["ok"], reply["op"], reply["result"]["state"]), (True, "scratch", "off"))
        reply = agent.handle_frame(json.dumps(self.request(bytes=0, command="x")).encode() + b"\n", self.guest)
        self.assertEqual((reply["ok"], reply["error"]), (False, "unknown_request_fields"))
        self.assertEqual(self.commands, [])

    def test_a_guest_never_asked_starts_with_the_fork_check_alone(self):
        self.assertFalse(self.hook.exists())
        self.guest.dispatch(self.request("start_runner", jit_config=JIT_CONFIG))
        self.assertEqual(self.spawn_env, {"ACTIONS_RUNNER_HOOK_JOB_STARTED": str(self.hook)})  # no CI_SCRATCH
        self.assertEqual(self.hook.read_text(), "#!/bin/sh\nexec true\n")  # no scratch line
        self.assertEqual(self.guest.scratch_env(), {})
        self.assertEqual(self.commands, [])


class FakeStop:
    """Stands in for the loop's stop event: `wait` answers False (time for another drop) `ticks` times, then True."""
    def __init__(self, ticks=0):
        self.ticks, self.waited, self.stopped, self.observe = ticks, [], False, None

    def wait(self, timeout):
        self.waited.append(timeout)
        if self.observe:
            self.observe()  # the loop has just finished a step
        self.ticks -= 1
        return self.ticks < 0

    def set(self):
        self.stopped = True


class SIMULATEDCacheGivebackTests(unittest.TestCase):
    """The `cache_giveback` op: from the runner's start, keep the guest's file cache small (cap or drop), or do nothing at all."""
    GIB = 1 << 30
    CGROUP = "system.slice/ci-firecracker-agent.service"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fc-guest-cache-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("state", "etc", "proc/self", "cgroup/" + self.CGROUP):
            (self.root / name).mkdir(parents=True)
        (self.root / "proc/uptime").write_text("12.5 40.0\n")
        (self.root / "proc/self/cgroup").write_text("0::/" + self.CGROUP + "\n")
        self.drop = self.root / "drop_caches"
        self.cgroup = self.root / "cgroup" / self.CGROUP
        self.spawned, self.deferred = [], []
        self.stop = FakeStop()
        self.guest = self.make_guest()

    def make_cgroup(self, current=4 * GIB, anon_like=3 * GIB, cache=1 * GIB):
        """A job cgroup holding `current` bytes of which `cache` are on the file LRU lists."""
        (self.cgroup / "memory.high").write_text("max\n")
        (self.cgroup / "memory.current").write_text("%d\n" % current)
        (self.cgroup / "memory.stat").write_text("anon %d\nactive_file %d\ninactive_file %d\nslab 1\n" % (anon_like, cache // 4, cache - cache // 4))
        (self.cgroup / "memory.events").write_text("low 0\nhigh 7\nmax 0\noom 0\noom_kill 0\n")

    def make_guest(self, stop=None):
        clock = iter(x / 100 for x in range(10**6))  # every reading is 10 ms after the last
        return agent.Guest(agent.boot_config(CMDLINE), "SIMULATED_BOOT", self.root / "state", self.root / "runtime",
                           lambda argv, timeout=30, data=None: "", etc_dir=self.root / "etc", proc_dir=self.root / "proc",
                           sys_dir=self.root / "sys", spawn=self.spawn, background=self.deferred.append, hostcache=lambda **_: {},
                           clock=lambda: next(clock), cache_stop=stop or self.stop,
                           cache_config={"drop_caches": str(self.drop), "cgroup_root": str(self.root / "cgroup")})

    def spawn(self, jit, extra_env=None):
        self.spawn_env = extra_env
        self.spawned.append(jit)
        return FakeProcess()

    spawn_env = None

    def request(self, op="cache_giveback", **fields):
        return {"v": 1, "id": ID, "request_id": REQUEST, "op": op, **fields}

    def drop_it(self, interval=30, **fields):
        return self.guest.dispatch(self.request(mode="drop", interval_s=interval, **fields))

    def cap_it(self, interval=2, headroom=3 * GIB // 2, **fields):
        return self.guest.dispatch(self.request(mode="cap", interval_s=interval, headroom_bytes=headroom, **fields))

    def start(self):
        return self.guest.dispatch(self.request("start_runner", jit_config=JIT_CONFIG))

    def run_loop(self, ticks):
        self.stop.ticks = ticks
        self.deferred[1]()

    def high(self):
        return (self.cgroup / "memory.high").read_text()

    def test_the_decision_is_only_recorded_and_nothing_is_done_before_the_runner_starts(self):
        self.make_cgroup()
        self.assertEqual(self.cap_it(), {"state": "on", "mode": "cap", "interval_s": 2, "headroom_bytes": 3 * self.GIB // 2})
        self.assertEqual(self.deferred, [])  # a warm VM waiting for a job runs no loop
        self.assertFalse(self.drop.exists())
        self.assertEqual(self.high(), "max\n")  # and its snapshot's warmed runner files stay in the cache
        self.assertEqual(self.guest.ready()["cache_giveback"]["state"], "on")

    def test_drop_mode_drops_at_the_interval_after_the_first_wait_until_the_runner_exits(self):
        self.drop_it(45)
        self.start()
        self.assertEqual(len(self.deferred), 2)  # the runner's watcher and the loop
        self.run_loop(3)
        self.assertEqual(self.stop.waited, [45, 45, 45, 45])
        self.assertEqual(self.drop.read_text(), "1")  # only clean, unmapped pages go
        stats = self.guest.cache_stats
        self.assertEqual((stats["ticks"], stats["failed"], stats["last_ms"], stats["total_ms"]), (3, 0, 10.0, 30.0))

    def test_cap_mode_sets_memory_high_to_the_memory_that_is_not_cache_plus_the_headroom_at_once_and_every_interval(self):
        self.make_cgroup(current=4 * self.GIB, cache=1 * self.GIB)  # 3 GiB that cannot be given back
        self.cap_it(headroom=3 * self.GIB // 2)
        self.start()
        seen = []

        def observe():
            seen.append(self.high())
            if len(seen) == 1:
                self.make_cgroup(current=2 * self.GIB, cache=1 * self.GIB)  # the job released memory

        self.stop.observe = observe
        self.run_loop(1)
        self.assertEqual(seen, [str(3 * self.GIB + 3 * self.GIB // 2), str(1 * self.GIB + 3 * self.GIB // 2)])  # the first step is not after a wait
        self.assertEqual(self.stop.waited, [2, 2])
        self.assertFalse(self.drop.exists())  # a cap never drops

    def test_a_cap_is_lifted_when_the_runner_is_gone_and_only_memory_high_is_ever_written(self):
        self.make_cgroup()
        before = {p.name: p.read_text() for p in self.cgroup.iterdir() if p.name != "memory.high"}
        self.cap_it()
        self.start()
        self.run_loop(2)
        self.assertEqual(self.high(), "max")  # lifted when the loop ended
        self.assertEqual({p.name: p.read_text() for p in self.cgroup.iterdir() if p.name != "memory.high"}, before)  # no memory.max, nothing else

    def test_the_cap_is_adaptive_only_it_never_sits_below_the_jobs_own_memory_plus_the_headroom_and_memory_max_is_never_written(self):
        """A fixed memory.high under a job's own memory stalled a whole VM, the runner's heartbeat included, until GitHub dropped the
        job (2026-10-24). So at every step memory.high is at least the memory the job cannot give back plus the headroom,
        whatever that memory does, and memory.max is not a file this agent writes."""
        headroom = 3 * self.GIB // 2
        self.make_cgroup()
        (self.cgroup / "memory.max").write_text("max\n")
        self.cap_it(headroom=headroom)
        self.start()
        # (memory.current, file cache) at each step: a spike far above any earlier level, a collapse, a cache that fills up
        steps = [(1 * self.GIB, 0), (9 * self.GIB, 1 * self.GIB), (3 * self.GIB, 3 * self.GIB), (12 * self.GIB, 2 * self.GIB), (14 * self.GIB, 0)]
        seen = []

        def observe():
            written = int((self.cgroup / "memory.high").read_text())
            current, cache = steps[len(seen)]
            seen.append((written, current - cache + headroom))
            if len(seen) < len(steps):
                self.make_cgroup(current=steps[len(seen)][0], cache=steps[len(seen)][1])
                (self.cgroup / "memory.max").write_text("max\n")

        self.make_cgroup(current=steps[0][0], cache=steps[0][1])
        self.stop.observe = observe
        self.run_loop(len(steps) - 1)
        self.assertEqual(len(seen), len(steps))
        for written, floor in seen:
            self.assertGreaterEqual(written, floor)
            self.assertEqual(written, floor)  # and it is no higher than that, or the cache would not be held to the headroom
        self.assertEqual((self.cgroup / "memory.max").read_text(), "max\n")
        self.assertEqual(self.high(), "max")  # lifted, never lowered, once the runner is gone

    def test_cap_mode_reports_the_cap_and_how_often_the_kernel_answered_it(self):
        self.make_cgroup()
        self.cap_it()
        self.start()
        self.run_loop(1)
        stats = self.guest.dispatch(self.request("status"))["cache_giveback"]["stats"]
        self.assertEqual((stats["ticks"], stats["high_events"], stats["last_high_bytes"]), (2, 7, 3 * self.GIB + 3 * self.GIB // 2))

    def test_a_guest_that_cannot_set_memory_high_is_off_with_the_reason_and_the_job_runs_as_before(self):
        self.assertEqual(self.cap_it(), {"state": "off", "reason": "no_memory_high"})  # no cgroup files at all
        self.start()
        self.assertEqual(len(self.deferred), 1)
        (self.root / "proc/self/cgroup").write_text("1:name=systemd:/x\n")  # cgroup v1: no "0::" line
        self.make_cgroup()
        (self.root / "state/launch.json").unlink()  # a new boot
        self.assertEqual(self.make_guest().dispatch(self.request(mode="cap", interval_s=2, headroom_bytes=1 << 30)),
                         {"state": "off", "reason": "no_memory_high"})

    def test_a_step_that_fails_is_counted_and_never_fails_the_job_or_the_loop(self):
        self.make_cgroup()
        self.cap_it()
        (self.cgroup / "memory.stat").unlink()
        self.start()
        self.run_loop(2)
        self.assertEqual((self.guest.cache_stats["ticks"], self.guest.cache_stats["failed"]), (0, 3))
        self.drop, self.deferred = self.root / "no-such-directory/drop_caches", []
        (self.root / "state/launch.json").unlink()  # a new boot
        self.guest = self.make_guest()
        self.drop_it(30)
        self.start()
        self.run_loop(2)
        self.assertEqual((self.guest.cache_stats["ticks"], self.guest.cache_stats["failed"]), (0, 2))

    def test_the_runner_exiting_stops_the_loop(self):
        self.drop_it(30)
        self.start()
        self.assertFalse(self.stop.stopped)
        self.deferred[0]()  # the watcher reaps the runner
        self.assertTrue(self.stop.stopped)

    def test_a_guest_never_asked_behaves_exactly_as_before(self):
        self.make_cgroup()
        self.start()
        self.assertEqual(set(self.spawn_env), {"ACTIONS_RUNNER_HOOK_JOB_STARTED"})  # the fork check alone
        self.assertEqual(len(self.deferred), 1)  # only the runner's watcher
        self.deferred[0]()
        self.assertFalse(self.drop.exists())
        self.assertEqual(self.high(), "max\n")
        self.assertNotIn("cache_giveback", self.guest.ready())
        self.assertNotIn("cache_giveback", self.guest.dispatch(self.request("status")))
        self.assertEqual(self.guest.cache_stats["ticks"] + self.guest.cache_stats["failed"], 0)

    def test_zero_is_a_decision_not_to_and_starts_no_loop(self):
        self.assertEqual(self.guest.dispatch(self.request(interval_s=0, reason="class_disabled")), {"state": "off", "reason": "class_disabled"})
        self.start()
        self.assertEqual(len(self.deferred), 1)
        self.assertEqual(self.guest.ready()["cache_giveback"], {"state": "off", "reason": "class_disabled"})

    def test_bad_requests_are_refused_and_decide_nothing(self):
        bad = [
            dict(mode="drop", interval_s=True), dict(mode="drop", interval_s="30"), dict(mode="drop", interval_s=-1),
            dict(mode="drop", interval_s=0.01), dict(mode="drop", interval_s=3601), dict(mode="drop", interval_s=float("nan")),
            dict(mode="drop"), dict(interval_s=30), dict(mode="other", interval_s=30),
            dict(mode="drop", interval_s=30, headroom_bytes=1 << 30),  # a drop has no headroom
            dict(mode="cap", interval_s=2), dict(mode="cap", interval_s=2, headroom_bytes=1),
            dict(mode="cap", interval_s=2, headroom_bytes=1 << 40), dict(mode="cap", interval_s=2, headroom_bytes="1073741824"),
            dict(mode="cap", interval_s=2, headroom_bytes=True),
            dict(interval_s=0, mode="drop"), dict(interval_s=0, reason="Not Allowed!"), {},
        ]
        for fields in bad:
            with self.subTest(fields=fields), self.assertRaises(agent.GuestError) as caught:
                self.guest.dispatch(self.request(**fields))
            self.assertEqual(str(caught.exception), "invalid_cache_giveback")
        self.assertIsNone(self.guest.cache_state)

    def test_a_retry_gets_the_same_answer_a_changed_mind_and_a_late_ask_are_refused(self):
        first = self.drop_it(30)
        self.assertIs(self.drop_it(30), first)
        for change in (lambda: self.drop_it(60), lambda: self.cap_it()):
            with self.assertRaises(agent.GuestError) as caught:
                change()
            self.assertEqual(str(caught.exception), "cache_giveback_already_decided")
        self.start()
        with self.assertRaises(agent.GuestError) as caught:
            self.drop_it(30)
        self.assertEqual(str(caught.exception), "job_already_started")

    def test_a_retried_cap_that_could_not_be_set_gets_the_same_off_answer(self):
        first = self.cap_it()
        self.assertEqual(first["state"], "off")
        self.assertIs(self.cap_it(), first)

    def test_the_op_is_echoed_takes_only_its_fields_and_changes_nothing(self):
        self.make_cgroup()
        reply = agent.handle_frame(json.dumps(self.request(mode="cap", interval_s=2, headroom_bytes=1 << 30)).encode() + b"\n", self.guest)
        self.assertEqual((reply["ok"], reply["op"], reply["result"]["state"]), (True, "cache_giveback", "on"))
        reply = agent.handle_frame(json.dumps(self.request(mode="drop", interval_s=30, command="x")).encode() + b"\n", self.guest)
        self.assertEqual((reply["ok"], reply["error"]), (False, "unknown_request_fields"))
        self.assertFalse(self.drop.exists())
        self.assertEqual(self.high(), "max\n")


if __name__ == "__main__":
    print("SIMULATED_ONLY_NOT_FIRECRACKER_OR_CI_QUALIFICATION", flush=True)
    unittest.main()
