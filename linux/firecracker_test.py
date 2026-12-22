#!/usr/bin/env python3
"""Cheap simulated pilot ownership/protocol tests; never KVM, sudo or network."""

import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def module(name):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(name + ".py")
    )
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


fc, helper = module("firecracker"), module("firecracker_host")
ID, REQUEST, BOOT = "a" * 32, "b" * 32, "host-boot-one"
IMAGE = {"parent_image": "c" * 64, "rootfs": {"sha256": "d" * 64}}


def fixture_getpwnam(name):
    if name != helper.NAMES.user:
        raise KeyError(name)
    return SimpleNamespace(pw_uid=1000, pw_gid=1000)


def state(root=Path("/fixture")):
    return fc.new_state(root, ID, "e" * 64, IMAGE, 1000, 1000, 21600, BOOT, 100)


class FakeSocket:
    def __init__(self, reply):
        self.stream = io.BytesIO(b"OK 1234\n" + reply)
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def settimeout(self, value):
        self.timeout = value

    def connect(self, path):
        self.path = path

    def sendall(self, raw):
        self.sent.append(raw)

    def makefile(self, mode):
        return self.stream


def by_name(sock, path):
    """A FakeSocket has no file to open: these tests are about the frames, not the connect."""
    sock.connect(path)


class ProtocolTests(unittest.TestCase):
    def test_private_launch_frame_and_exact_reply_identity(self):
        response = {
            "v": 1,
            "id": ID,
            "request_id": REQUEST,
            "op": "launch",
            "ok": True,
            "result": {"state": "starting", "launch_request_id": REQUEST},
        }
        sock = FakeSocket(json.dumps(response).encode() + b"\n")
        client = fc.Client(
            "/private/vsock.sock", ID, connector=lambda: sock, connect=by_name
        )
        result = client.request(
            "launch", REQUEST, jit_config="test-private-jit", runner_name="fc-ci-" + ID
        )
        self.assertEqual(result["launch_request_id"], REQUEST)
        self.assertEqual(sock.sent[0], b"CONNECT 9000\n")
        self.assertEqual(json.loads(sock.sent[1])["jit_config"], "test-private-jit")
        self.assertEqual(len(sock.sent), 2)

    def test_mismatched_identity_truncated_oversized_or_refused_reply_fails(self):
        good = {
            "v": 1,
            "id": ID,
            "request_id": REQUEST,
            "op": "status",
            "ok": True,
            "result": {},
        }
        cases = [
            json.dumps({**good, key: value}).encode() + b"\n"
            for key, value in (
                ("id", "c" * 32),
                ("request_id", "c" * 32),
                ("op", "launch"),
                ("ok", False),
            )
        ]
        cases += [b"{}", b"x" * (fc.MAX_FRAME + 1) + b"\n", b"[]\n"]
        for reply in cases:
            with self.subTest(reply=reply[:30]):
                sock = FakeSocket(reply)
                with self.assertRaises(RuntimeError):
                    fc.Client(
                        "/unused", ID, connector=lambda: sock, connect=by_name
                    ).request(
                        "status", REQUEST
                    )
                self.assertEqual(len(sock.sent), 2, "no automatic retry")

    def test_arbitrary_operation_or_envelope_override_never_connects(self):
        def connect():
            self.fail("invalid RPC must not connect")

        client = fc.Client("/unused", ID, connector=connect)
        for operation, fields in (
            ("shell", {"command": "true"}),
            ("info", {"id": "c" * 32}),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(RuntimeError):
                    client.request(operation, REQUEST, **fields)


    @unittest.skipUnless(hasattr(os, "O_PATH"), "O_PATH and /proc/self/fd are Linux")
    def test_the_vsock_is_never_reached_through_a_link(self):
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / "other.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(server.close)
            server.bind(str(other))
            server.listen(4)
            server.setblocking(False)
            link = Path(directory) / "vsock.sock"
            link.symlink_to(other)
            with self.assertRaisesRegex(RuntimeError, "guest_reply_uncertain"):
                fc.Client(link, ID).request("status", REQUEST, timeout=1)
            with self.assertRaises(BlockingIOError):
                server.accept()  # nothing connected through the link
            plain = Path(directory) / "plain"
            plain.write_bytes(b"")
            with self.assertRaises(ConnectionRefusedError):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    fc.connect_no_follow(sock, plain)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                fc.connect_no_follow(sock, other)  # the socket itself, by its own name
                accepted, _ = server.accept()
                accepted.close()


class FakeHost:
    def __init__(self):
        self.calls = []
        self.changed = False

    def verify(self, value):
        if self.changed:
            raise RuntimeError("changed_generation")
        self.calls.append("verify")

    def stop(self, value):
        self.verify(value)
        self.calls.append("stop")

    def cleanup(self, value):
        self.calls.append("cleanup")


class FakeClient:
    def __init__(self):
        self.calls = []
        self.launch_id = None
        self.lost = False
        self.status = "not_launched"

    def request(self, op, request_id, **kwargs):
        self.calls.append((op, request_id, kwargs))
        if op == "launch":
            self.launch_id, self.status = request_id, "running"
            if self.lost:
                raise RuntimeError("lost_reply")
        return {
            "state": self.status,
            "launch_request_id": self.launch_id,
            "result": "success" if self.status == "terminal" else None,
            "exit_code": 0,
        }


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.value, self.saved = state(), []
        self.host, self.client = FakeHost(), FakeClient()
        self.pilot = fc.Pilot(
            self.value,
            lambda value: self.saved.append(copy.deepcopy(value)),
            self.host,
            self.client,
            monotonic=lambda: 110,
            boot_id=BOOT,
        )
        self.pilot.prepare()

    def launch(self):
        return self.pilot.launch("test-private-jit", 17, "fc-ci-" + ID)

    def receipt(self):
        return {
            "id": ID,
            "runner_id": 17,
            "runner_name": "fc-ci-" + ID,
            "registration_absent": True,
        }

    def test_launch_intent_precedes_private_send_and_secret_is_not_persisted(self):
        original = self.client.request

        def request(op, request_id, **kwargs):
            if op == "launch":
                self.assertEqual(self.saved[-1]["launch_request_id"], request_id)
                self.assertEqual(self.saved[-1]["phase"], "launching")
                self.assertEqual(self.saved[-1]["runner_id"], 17)
            return original(op, request_id, **kwargs)

        self.client.request = request
        self.launch()
        self.assertNotIn("test-private-jit", json.dumps(self.saved))
        with self.assertRaisesRegex(RuntimeError, "launch_not_admissible"):
            self.launch()
        self.assertEqual(
            len([call for call in self.client.calls if call[0] == "launch"]), 1
        )

    def test_lost_launch_reply_restart_observes_same_generation_without_relaunch(self):
        self.client.lost = True
        with self.assertRaises(RuntimeError):
            self.launch()
        persisted = self.saved[-1]
        recovered = fc.Pilot(
            persisted,
            lambda value: None,
            self.host,
            self.client,
            monotonic=lambda: 110,
            boot_id=BOOT,
        )
        self.assertEqual(
            recovered.status()["launch_request_id"], persisted["launch_request_id"]
        )
        with self.assertRaises(RuntimeError):
            recovered.launch("other-jit", 17, "fc-ci-" + ID)
        with self.assertRaisesRegex(RuntimeError, "job_not_terminal"):
            recovered.cleanup(self.receipt())
        self.assertNotIn("stop", self.host.calls)

    def test_busy_uncertain_changed_guest_or_host_generation_refuses_cleanup(self):
        self.launch()
        for mode in ("running", "starting", "uncertain", "wrong_guest", "wrong_host"):
            with self.subTest(mode=mode):
                self.client.status = (
                    mode if mode in ("running", "starting", "uncertain") else "terminal"
                )
                self.client.launch_id = (
                    "c" * 32
                    if mode == "wrong_guest"
                    else self.value["launch_request_id"]
                )
                self.host.changed = mode == "wrong_host"
                self.value.pop("guest", None)
                with self.assertRaises(RuntimeError):
                    self.pilot.cleanup(self.receipt())
                self.assertNotIn("stop", self.host.calls)
                self.assertNotIn("cleanup", self.host.calls)

    def test_terminal_requires_registration_readback_then_exact_order_cleanup(self):
        self.launch()
        self.client.status = "terminal"
        for bad in (
            None,
            {**self.receipt(), "runner_id": 99},
            {**self.receipt(), "registration_absent": False},
        ):
            with self.assertRaises(RuntimeError):
                self.pilot.cleanup(bad)
        self.assertNotIn("stop", self.host.calls)
        self.pilot.cleanup(self.receipt())
        self.assertEqual(self.host.calls[-2:], ["stop", "cleanup"])
        self.assertEqual(self.value["phase"], "cleaned")

    def test_never_launched_vmm_can_be_cleaned_without_unavailable_guest(self):
        self.client.request = lambda *_args, **_kwargs: self.fail(
            "no JIT intent: no guest required"
        )
        self.pilot.cleanup()
        self.assertEqual(self.value["phase"], "cleaned")

    def test_boot_change_or_expired_budget_prevents_launch_but_does_not_kill(self):
        for boot_id, now in (
            ("other-boot", 110),
            (BOOT, self.value["deadline_monotonic"]),
        ):
            with self.subTest(boot_id=boot_id, now=now):
                self.pilot.boot_id, self.pilot.monotonic = boot_id, lambda: now
                with self.assertRaises(RuntimeError):
                    self.launch()
                self.assertFalse(any(call[0] == "launch" for call in self.client.calls))
                self.assertNotIn("stop", self.host.calls)


class HostIdentityTests(unittest.TestCase):
    def setUp(self):
        self.state = state(helper.ROOT)
        self.state["vmm_requested"] = True
        self.state["process"] = {
            "pid": 501,
            "start_ticks": "123",
            "invocation": "f" * 32,
        }
        self.props = {
            "LoadState": "loaded",
            "MainPID": "501",
            "ControlGroup": self.state["cgroup"],
            "InvocationID": "f" * 32,
            "Description": helper.DESCRIPTION + ID,
            "User": helper.NAMES.user,
            "Transient": "yes",
            "ActiveState": "active",
            "SubState": "running",
        }
        self.host = helper.Host(fc)

    def test_real_identity_guard_rejects_pid_cgroup_unit_and_command_drift(self):
        argv = [
            str(helper.ROOT / "assets/firecracker"),
            "--id",
            ID,
            "--api-sock",
            self.state["api"],
        ]
        for changed in (
            None,
            "start",
            "uid",
            "argv",
            "ControlGroup",
            "InvocationID",
            "Description",
        ):
            with self.subTest(changed=changed):
                props = dict(self.props)
                if changed in props:
                    props[changed] = "different"
                args = list(argv)
                if changed == "argv":
                    args[2] = "c" * 32
                with (
                    patch.object(self.host, "show_unit", return_value=props),
                    patch.object(
                        helper,
                        "start_ticks",
                        return_value="999" if changed == "start" else "123",
                    ),
                    patch.object(
                        Path,
                        "read_bytes",
                        return_value=("\0".join(args) + "\0").encode(),
                    ),
                    patch.object(
                        Path,
                        "stat",
                        return_value=SimpleNamespace(
                            st_uid=0 if changed == "uid" else 1000
                        ),
                    ),
                    patch.object(Path, "exists", return_value=False),
                    patch.object(Path, "is_symlink", return_value=False),
                ):
                    if changed is None:
                        self.host.verify(self.state)
                    else:
                        with self.assertRaises(RuntimeError):
                            self.host.verify(self.state)

    def test_original_pid_must_be_absent_before_endpoint_cleanup(self):
        self.props.update(MainPID="0", ActiveState="inactive", SubState="dead")
        with (
            patch.object(self.host, "show_unit", return_value=self.props),
            patch.object(Path, "exists", return_value=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "original_pid_not_absent"):
                self.host.identity(self.state, allow_exited=True)

    def test_stop_intent_allows_unit_gc_only_with_original_pid_and_cgroup_absent(self):
        argv = [str(helper.ROOT / "assets/firecracker"), "--id", ID]
        for remaining in (None, "pid", "cgroup"):
            with self.subTest(remaining=remaining):
                value = copy.deepcopy(self.state)
                saved = []
                views = [
                    self.props,
                    {"LoadState": "not-found"},
                    {"LoadState": "not-found"},
                ]

                def exists(path):
                    return (remaining == "pid" and str(path) == "/proc/501") or (
                        remaining == "cgroup"
                        and str(path).startswith("/sys/fs/cgroup/")
                    )

                with (
                    patch.object(self.host, "show_unit", side_effect=views),
                    patch.object(
                        self.host,
                        "persist",
                        side_effect=lambda value: saved.append(copy.deepcopy(value)),
                    ),
                    patch.object(helper, "start_ticks", return_value="123"),
                    patch.object(
                        Path,
                        "read_bytes",
                        return_value=("\0".join(argv) + "\0").encode(),
                    ),
                    patch.object(
                        Path, "stat", return_value=SimpleNamespace(st_uid=1000)
                    ),
                    patch.object(Path, "exists", autospec=True, side_effect=exists),
                    patch.object(Path, "is_symlink", return_value=False),
                    patch.object(
                        helper, "command", return_value=SimpleNamespace(returncode=0)
                    ) as commands,
                ):
                    if remaining is None:
                        self.host.stop(value)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "not_absent"):
                            self.host.stop(value)
                    self.assertEqual(
                        saved[-1]["stop_intent"]["process"], self.state["process"]
                    )
                    self.assertEqual(
                        saved[-1]["stop_intent"]["cgroup"], self.state["cgroup"]
                    )
                    self.assertEqual(
                        commands.call_args.args[0],
                        ["systemctl", "stop", self.state["unit"]],
                    )

    def test_missing_unit_without_original_stop_intent_retains(self):
        with patch.object(
            self.host, "show_unit", return_value={"LoadState": "not-found"}
        ):
            with self.assertRaisesRegex(RuntimeError, "unit_absence_unproved"):
                self.host.identity(self.state, allow_exited=True)

    def test_unstarted_reservation_inventory_is_readonly_and_does_not_invent_a_process(
        self,
    ):
        value = copy.deepcopy(self.state)
        value.update(vmm_requested=False, process=None, phase="reserved")
        before = copy.deepcopy(value)
        with (
            patch.object(
                self.host, "show_unit", return_value={"LoadState": "not-found"}
            ),
            patch.object(Path, "exists", return_value=False),
            patch.object(Path, "is_symlink", return_value=False),
            patch.object(self.host, "persist") as persist,
        ):
            self.assertEqual(
                self.host.identity(value, allow_exited=True, readonly=True)["MainPID"],
                "0",
            )
            persist.assert_not_called()
        self.assertEqual(value, before)

    def test_unstarted_reservation_does_not_accept_launch_or_endpoint_uncertainty(self):
        for change in (
            {"phase": "booting"},
            {"launch_request_id": "a" * 32},
            {"runner_id": 7},
            {"remaining": "cgroup"},
            {"remaining": "api"},
            {"remaining": "vsock"},
        ):
            with self.subTest(change=change):
                value = copy.deepcopy(self.state)
                value.update(vmm_requested=False, process=None, phase="reserved")
                value.update({k: v for k, v in change.items() if k != "remaining"})
                remaining = change.get("remaining")
                target = (
                    "/sys/fs/cgroup" + value["cgroup"]
                    if remaining == "cgroup"
                    else value.get(remaining)
                )
                with (
                    patch.object(
                        self.host, "show_unit", return_value={"LoadState": "not-found"}
                    ),
                    patch.object(
                        Path,
                        "exists",
                        autospec=True,
                        side_effect=lambda p: str(p) == target,
                    ),
                    patch.object(Path, "is_symlink", return_value=False),
                ):
                    with self.assertRaises(RuntimeError):
                        self.host.identity(value, allow_exited=True, readonly=True)


class CleanupTests(unittest.TestCase):
    def test_foreign_chain_collision_precedes_mutations_and_cannot_be_cleaned(self):
        value = state()
        value["network_rules"] = fc.network_rules(value, [], "eth2")
        host = helper.Host(fc)
        foreign = SimpleNamespace(returncode=0, stdout="-N " + value["chain"] + "\n")
        with patch.object(helper, "command", return_value=foreign) as commands:
            with self.assertRaisesRegex(RuntimeError, "chain_not_proved_absent"):
                host.create(value, IMAGE)
            self.assertEqual(commands.call_count, 1)
        with (
            patch.object(host, "tap", return_value=None),
            patch.object(helper, "command", return_value=foreign) as commands,
        ):
            with self.assertRaisesRegex(RuntimeError, "chain_ownership_uncertain"):
                host.cleanup(value)
            self.assertEqual(commands.call_count, 1)
            self.assertIn("-S", commands.call_args.args[0])

    def test_real_cleanup_preflights_generations_then_removes_only_exact_rules_and_files(
        self,
    ):
        for changed in (False, True):
            with (
                self.subTest(changed_disk=changed),
                tempfile.TemporaryDirectory() as directory,
            ):
                value = state(Path(directory))
                value["uid"] = os.getuid()
                disk = Path(value["disk"])
                disk.parent.mkdir(parents=True)
                disk.write_bytes(b"private fixture disk")
                value["disk_identity"] = [disk.stat().st_dev, disk.stat().st_ino]
                if changed:
                    value["disk_identity"][1] += 1
                rules = fc.network_rules(value, ["203.0.113.141/32"], "eth2")
                value["network_rules"] = rules
                value["chain_owned"] = True
                present = {
                    (binary, table, chain, *rule)
                    for binary, table, chain, rule in rules
                }
                mutations = []

                def command(args, **kwargs):
                    table = args[args.index("-t") + 1] if "-t" in args else "filter"
                    for action in ("-C", "-D"):
                        if action in args:
                            key = (args[0], table, *args[args.index(action) + 1 :])
                            if action == "-C":
                                return SimpleNamespace(
                                    returncode=0 if key in present else 1, stdout=""
                                )
                            self.assertIn(key, present)
                            present.remove(key)
                            mutations.append(args)
                            return SimpleNamespace(returncode=0, stdout="")
                    if "-S" in args:
                        return SimpleNamespace(
                            returncode=0, stdout="-N " + value["chain"] + "\n"
                        )
                    self.assertIn("-X", args)
                    mutations.append(args)
                    return SimpleNamespace(returncode=0, stdout="")

                with (
                    socket.socket(socket.AF_UNIX) as api,
                    socket.socket(socket.AF_UNIX) as vsock,
                ):
                    api.bind(value["api"])
                    vsock.bind(value["vsock"])
                    value["socket_identities"] = {
                        path: [Path(path).stat().st_dev, Path(path).stat().st_ino]
                        for path in (value["api"], value["vsock"])
                    }
                    host = helper.Host(fc)
                    with (
                        patch.object(host, "tap", return_value=None),
                        patch.object(helper, "command", side_effect=command),
                    ):
                        if changed:
                            with self.assertRaisesRegex(
                                RuntimeError, "disk_generation_changed"
                            ):
                                host.cleanup(value)
                            self.assertTrue(disk.exists())
                            self.assertEqual(mutations, [])
                        else:
                            host.cleanup(value)
                            self.assertEqual(present, set())
                            self.assertFalse(disk.exists())
                            self.assertFalse(Path(value["api"]).exists())
                            self.assertFalse(Path(value["vsock"]).exists())
                            self.assertEqual(len(mutations), len(rules) + 1)

    def test_tap_alias_or_generation_drift_is_retained(self):
        value = state()
        value["tap_ifindex"] = 19
        for alias, index in (
            ("another-owner", 19),
            (helper.TAP_ALIAS + ID, 20),
        ):
            result = SimpleNamespace(
                returncode=0, stdout=json.dumps([{"ifalias": alias, "ifindex": index}])
            )
            with (
                self.subTest(alias=alias, index=index),
                patch.object(helper, "command", return_value=result) as commands,
            ):
                with self.assertRaises(RuntimeError):
                    helper.Host(fc).tap(value)
                self.assertEqual(commands.call_count, 1)
                self.assertEqual(
                    commands.call_args.args[0][1:4], ["-j", "link", "show"]
                )


class RunDirectoryTests(unittest.TestCase):
    def test_builder_cli_restores_group_traversal_under_restrictive_umask(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "runs").mkdir()

            def persist(value):
                fc.save(Path(value["run"]) / "state.json", value)

            def create(value, image):
                run = Path(value["run"])
                self.assertEqual(run.stat().st_mode & 0o777, 0o750)
                self.assertEqual((run / "state.json").stat().st_mode & 0o777, 0o600)

            host = SimpleNamespace(
                preflight=lambda: (
                    {"cpu": 2, "memory_gib": 10, "disk_gib": 80},
                    [],
                    "eth2",
                ),
                persist=persist,
                create=create,
                # What preflight reads from host-policy.json; a policy without the options means these.
                rootfs_gib=80,
                vm_memory_gib=8,
            )
            with (
                patch.object(helper, "ROOT", root),
                patch.object(helper, "BUILD_ROOT", root),
                patch.object(
                    helper, "trusted", side_effect=lambda path, **kwargs: Path(path)
                ),
                patch.object(helper, "load_core", return_value=fc),
                patch.object(helper, "Host", return_value=host),
                patch.object(helper, "pwd", SimpleNamespace(getpwnam=fixture_getpwnam)),
                patch.object(
                    helper,
                    "manifest",
                    return_value=({**IMAGE, "purpose": "image-builder"}, "e" * 64),
                ),
                patch.object(helper.os, "geteuid", return_value=0),
                patch.object(helper.os, "chown"),
                patch.object(fc.os, "fsync"),
                patch.object(
                    helper.sys,
                    "argv",
                    ["firecracker_host.py", "create", "--builder", "--id", ID],
                ),
                patch.object(helper.sys, "stdout", io.StringIO()),
            ):
                old_mask = os.umask(0o077)
                try:
                    helper.main()
                finally:
                    os.umask(old_mask)

    def test_guest_private_paths_stay_private_under_restrictive_umask(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = state(root)
            run = Path(value["run"])
            run.parent.mkdir(parents=True)
            host = helper.Host(fc)

            def command(args, **kwargs):
                if args[0] == "cp":
                    with open(args[-1], "wb") as stream:
                        stream.truncate(80 * fc.GIB)
                elif args[:2] == ["ip", "tuntap"]:
                    raise RuntimeError("fixture_boundary")
                else:
                    self.assertEqual(args[:3], ["iptables", "-w", "-S"])
                return SimpleNamespace(
                    returncode=1 if args[0] == "iptables" else 0, stdout=""
                )

            handed_over, chowned = {}, []
            disk = Path(value["disk"])
            sentinel = root / "root-only"
            sentinel.write_bytes(b"root\n")

            def chown(path, uid, gid, follow_symlinks=True):
                # The modes are set while root still owns the folder, never by path after the handover.
                if Path(path) == run:
                    return
                chowned.append((Path(path), os.path.islink(path), follow_symlinks))
                handed_over[Path(path)] = {
                    name: os.stat(run / name).st_mode & 0o777
                    for name in ("vm/config.json", disk.relative_to(run))
                }
                if Path(path) == run / "vm" and disk.exists():
                    # The folder's new owner puts a link where the disk was.
                    disk.rename(run / "disk.kept")
                    disk.symlink_to(sentinel)

            with (
                patch.object(helper.os, "chown", side_effect=chown),
                patch.object(fc.os, "fsync"),
                patch.object(helper, "command", side_effect=command),
                patch.object(host, "tap", return_value=None),
                patch.object(
                    host, "show_unit", return_value={"LoadState": "not-found"}
                ),
            ):
                old_mask = os.umask(0o077)
                try:
                    helper.make_run_directory(run, os.getgid())
                    with self.assertRaisesRegex(RuntimeError, "fixture_boundary"):
                        host.create(value, IMAGE)
                finally:
                    os.umask(old_mask)
            if disk.is_symlink():
                disk.unlink()
                (run / "disk.kept").rename(disk)
            # The disk first, then its folder: nothing is chowned after the handover, and never through a link.
            self.assertEqual(chowned, [(disk, False, False), (run / "vm", False, False)])
            self.assertEqual(sentinel.read_bytes(), b"root\n")
            for path, mode in (
                (run, 0o750),
                (run / "state.json", 0o600),
                (run / "vm", 0o700),
                (Path(value["disk"]), 0o600),
                (run / "vm/config.json", 0o444),
            ):
                self.assertEqual(path.stat().st_mode & 0o777, mode)
            self.assertEqual(set(handed_over), {run / "vm", disk})
            for modes in handed_over.values():
                self.assertEqual(sorted(modes.values()), [0o444, 0o600])


class BuilderSealTests(unittest.TestCase):
    def test_stopped_before_agent_builder_is_exact_diagnostic_export_not_publishable(
        self,
    ):
        for changed in (False, True):
            with (
                self.subTest(changed_invocation=changed),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                value = state(root)
                value.update(
                    purpose="image-builder",
                    jit_prohibited=True,
                    vmm_requested=True,
                    network_rules=[],
                    process=None,
                )
                if changed:
                    value["process"] = {
                        "pid": 0,
                        "start_ticks": None,
                        "invocation": "c" * 32,
                    }
                disk = Path(value["disk"])
                disk.parent.mkdir(parents=True)
                disk.write_bytes(b"failed installer disk and logs")
                value["disk_identity"] = [disk.stat().st_dev, disk.stat().st_ino]
                host = helper.Host(fc)
                stopped = []

                def show(state):
                    if stopped:
                        return {"LoadState": "not-found"}
                    return {
                        "LoadState": "loaded",
                        "MainPID": "0",
                        "ActiveState": "failed",
                        "SubState": "failed",
                        "Description": helper.DESCRIPTION + ID,
                        "User": helper.NAMES.user,
                        "Transient": "yes",
                        "InvocationID": REQUEST,
                    }

                def command(args, **kwargs):
                    if args[0] == "systemctl":
                        self.assertEqual(args, ["systemctl", "stop", value["unit"]])
                        stopped.append(True)
                    elif args[0] == "cp":
                        self.assertTrue(stopped)
                        shutil.copyfile(args[-2], args[-1])
                    else:
                        self.assertEqual(args[:3], ["iptables", "-w", "-S"])
                    return SimpleNamespace(
                        returncode=1 if args[0] == "iptables" else 0, stdout=""
                    )

                with (
                    patch.object(helper, "ROOT", root),
                    patch.object(helper, "BUILD_ROOT", root),
                    patch.object(
                        helper, "trusted", side_effect=lambda path, **kwargs: Path(path)
                    ),
                    patch.object(helper.os, "chown"),
                    patch.object(fc.os, "fsync"),
                    patch.object(host, "show_unit", side_effect=show),
                    patch.object(host, "tap", return_value=None),
                    patch.object(helper, "command", side_effect=command) as commands,
                    patch.object(
                        fc,
                        "Client",
                        return_value=SimpleNamespace(
                            request=lambda *args, **kwargs: (_ for _ in ()).throw(
                                RuntimeError("agent_unreachable")
                            )
                        ),
                    ),
                ):
                    if changed:
                        with self.assertRaisesRegex(
                            RuntimeError, "unit_generation_changed"
                        ):
                            host.seal_image(value)
                        commands.assert_not_called()
                        self.assertTrue(disk.exists())
                    else:
                        receipt = host.seal_image(value)
                        self.assertTrue(receipt["diagnostic_only"])
                        self.assertFalse(receipt["normal_shutdown"])
                        self.assertTrue(receipt["cleanup_complete"])
                        self.assertTrue(value["builder_stopped_before_seal"])
                        self.assertEqual(
                            value["process"],
                            {"pid": 0, "start_ticks": None, "invocation": REQUEST},
                        )
                        self.assertEqual(
                            Path(receipt["artifact"]).read_bytes(),
                            b"failed installer disk and logs",
                        )
                        self.assertFalse(disk.exists())

    def test_seal_stops_before_copy_and_retains_verified_artifact_even_if_agent_unreachable(
        self,
    ):
        for unreachable, graceful_result in (
            (False, True),
            (True, False),
            (False, False),
        ):
            with (
                self.subTest(unreachable=unreachable),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                value = state(root)
                value.update(
                    purpose="image-builder",
                    jit_prohibited=True,
                    process={"pid": 123, "start_ticks": "9", "invocation": REQUEST},
                )
                disk = Path(value["disk"])
                disk.parent.mkdir(parents=True)
                disk.write_bytes(b"built guest filesystem and installer evidence")
                value["disk_identity"] = [disk.stat().st_dev, disk.stat().st_ino]
                host = helper.Host(fc)
                events = []
                saved = []

                def request(op, *args, **kwargs):
                    events.append(op)
                    if unreachable:
                        raise RuntimeError("agent_unreachable")
                    return {"state": "not_launched", "launch_request_id": None}

                def copy_disk(args, **kwargs):
                    self.assertIn("stop", events)
                    shutil.copyfile(args[-2], args[-1])
                    events.append("copy")

                def cleanup(state):
                    self.assertIn("copy", events)
                    self.assertTrue(Path(state["seal_artifact"]).is_file())
                    disk.unlink()
                    events.append("cleanup")

                with (
                    patch.object(helper, "ROOT", root),
                    patch.object(helper, "BUILD_ROOT", root),
                    patch.object(
                        helper, "trusted", side_effect=lambda path, **kw: Path(path)
                    ),
                    patch.object(helper.os, "chown"),
                    patch.object(helper, "command", side_effect=copy_disk),
                    patch.object(
                        host,
                        "identity",
                        side_effect=lambda value, **kwargs: (
                            events.append("verify") or {"MainPID": "123"}
                        ),
                    ),
                    patch.object(
                        host, "stop", side_effect=lambda value: events.append("stop")
                    ),
                    patch.object(
                        host, "wait_shutdown", return_value=graceful_result
                    ) as graceful,
                    patch.object(host, "cleanup", side_effect=cleanup),
                    patch.object(
                        host,
                        "persist",
                        side_effect=lambda value: saved.append(copy.deepcopy(value)),
                    ),
                    patch.object(
                        fc, "Client", return_value=SimpleNamespace(request=request)
                    ),
                ):
                    receipt = host.seal_image(value)
                artifact = root / "builds" / ID / "rootfs.ext4"
                self.assertEqual(receipt["artifact"], str(artifact))
                self.assertEqual(receipt["sha256"], fc.sha256(artifact))
                self.assertTrue(receipt["cleanup_complete"])
                self.assertEqual(receipt["diagnostic_only"], not graceful_result)
                self.assertEqual(receipt["normal_shutdown"], graceful_result)
                self.assertEqual(graceful.call_count, 0 if unreachable else 1)
                self.assertEqual(artifact.stat().st_mode & 0o777, 0o444)
                self.assertEqual(saved[0]["stop_intent"]["process"], value["process"])
                self.assertEqual(saved[-1]["phase"], "cleaned")

    def test_graceful_shutdown_observes_original_process_exit_or_expires_without_claim(
        self,
    ):
        for exits in (True, False):
            with self.subTest(exits=exits):
                clock = [0.0]
                observations = []
                host = helper.Host(fc)

                def identity(value, **kwargs):
                    observations.append(clock[0])
                    self.assertTrue(kwargs["readonly"])
                    return {"MainPID": "0" if exits and clock[0] >= 0.2 else "123"}

                def advance(seconds):
                    clock[0] += seconds

                with patch.object(host, "identity", side_effect=identity):
                    self.assertEqual(
                        host.wait_shutdown(
                            state(),
                            timeout=0.3,
                            monotonic=lambda: clock[0],
                            wait=advance,
                        ),
                        exits,
                    )
                self.assertGreaterEqual(len(observations), 3)
                self.assertLessEqual(clock[0], 0.3)

    def test_graceful_shutdown_retries_readbacks_taken_mid_vmm_exit(self):
        # One refresh: the guest rebooted on the seal's shutdown request
        # and a poll caught the exiting VMM with an empty /proc cmdline while
        # systemd still reported its MainPID, so seal-image failed and the
        # retry could only preserve a diagnostic disk.
        mid_exit = [
            RuntimeError("vmm_identity_changed"),
            ProcessLookupError(3, "No such process"),
            FileNotFoundError(2, "cgroup.events"),
            RuntimeError("original_cgroup_not_absent"),
            RuntimeError("vmm_exit_unproved"),
        ]
        readbacks = [{"MainPID": "123"}, *mid_exit, {"MainPID": "0"}]
        clock = [0.0]
        host = helper.Host(fc)

        def identity(value, **kwargs):
            self.assertTrue(kwargs["readonly"])
            item = readbacks.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        def advance(seconds):
            clock[0] += seconds

        with (
            patch.object(host, "identity", side_effect=identity),
            patch.object(
                helper, "process_exiting", return_value=True, create=True
            ) as exiting,
        ):
            self.assertTrue(
                host.wait_shutdown(
                    state(), timeout=5, monotonic=lambda: clock[0], wait=advance
                )
            )
        self.assertEqual(readbacks, [])
        exiting.assert_called_once()

    def test_graceful_shutdown_never_accepts_or_hides_a_changed_vmm(self):
        for code, exiting in (
            ("vmm_identity_changed", False),
            ("unit_owner_changed", True),
            ("unit_generation_changed", True),
            ("vmm_generation_changed", True),
            ("cgroup_changed", True),
        ):
            with self.subTest(code=code, exiting=exiting):
                host = helper.Host(fc)
                with (
                    patch.object(host, "identity", side_effect=RuntimeError(code)),
                    patch.object(
                        helper, "process_exiting", return_value=exiting, create=True
                    ),
                ):
                    with self.assertRaisesRegex(RuntimeError, code):
                        host.wait_shutdown(state(), timeout=5, wait=lambda s: None)
        # Readbacks that never settle expire without a normal-shutdown claim.
        clock = [0.0]
        host = helper.Host(fc)
        with patch.object(
            host, "identity", side_effect=RuntimeError("original_cgroup_not_absent")
        ):
            self.assertFalse(
                host.wait_shutdown(
                    state(),
                    timeout=0.3,
                    monotonic=lambda: clock[0],
                    wait=lambda s: clock.__setitem__(0, clock[0] + s),
                )
            )

    def test_process_exiting_requires_the_recorded_process_tearing_down(self):
        def stat_line(state, flags, ticks):
            fields = [state, "1", "1", "1", "0", "-1", str(flags)]
            fields += ["0"] * 12 + [ticks] + ["0"] * 30
            return "123 (fire cracker) " + " ".join(fields) + "\n"

        recorded = {"pid": 123, "start_ticks": "9", "invocation": REQUEST}
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            self.assertTrue(helper.process_exiting(recorded, proc))  # reaped
            (proc / "123").mkdir()
            for line, expected in (
                (stat_line("R", 0x400100, "9"), False),  # running, intact
                (stat_line("R", 0x400104, "9"), True),  # PF_EXITING
                (stat_line("Z", 0x400104, "9"), True),  # zombie, unreaped
                (stat_line("Z", 0x400104, "10"), False),  # a different process
                (stat_line("S", 0x400104, "10"), False),
            ):
                with self.subTest(line=line[:24]):
                    (proc / "123" / "stat").write_text(line)
                    self.assertEqual(helper.process_exiting(recorded, proc), expected)
            self.assertFalse(helper.process_exiting({"pid": 0}, proc))
            self.assertFalse(helper.process_exiting(None, proc))

    def test_seal_refuses_launch_history_changed_disk_foreign_root_or_existing_destination(
        self,
    ):
        for mode in ("launch", "disk", "root", "destination", "purpose"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                value = state(root)
                value.update(purpose="image-builder", jit_prohibited=True)
                disk = Path(value["disk"])
                disk.parent.mkdir(parents=True)
                disk.write_bytes(b"retained")
                value["disk_identity"] = [disk.stat().st_dev, disk.stat().st_ino]
                if mode == "launch":
                    value["launch_request_id"] = REQUEST
                elif mode == "disk":
                    value["disk_identity"][1] += 1
                elif mode == "purpose":
                    value["purpose"] = "ci-runner"
                elif mode == "destination":
                    (root / "builds" / ID).mkdir(parents=True)
                host = helper.Host(fc)
                with (
                    patch.object(helper, "ROOT", root),
                    patch.object(
                        helper,
                        "BUILD_ROOT",
                        root / "foreign" if mode == "root" else root,
                    ),
                    patch.object(host, "identity") as verify,
                    patch.object(helper, "command") as commands,
                ):
                    with self.assertRaises(RuntimeError):
                        host.seal_image(value)
                    verify.assert_not_called()
                    commands.assert_not_called()
                self.assertEqual(disk.read_bytes(), b"retained")

    def test_builder_cannot_launch_even_after_prepare(self):
        value = state()
        value.update(phase="prepared", prepared=True, jit_prohibited=True)
        client = SimpleNamespace(
            request=lambda *args, **kwargs: self.fail("JIT transmitted")
        )
        pilot = fc.Pilot(
            value,
            lambda value: None,
            SimpleNamespace(verify=lambda value: None),
            client,
            boot_id=BOOT,
            monotonic=lambda: 101,
        )
        with self.assertRaises(RuntimeError):
            pilot.launch("private-jit", 17, "fc-ci-" + ID)


class PlansTests(unittest.TestCase):
    def test_manifest_optional_initrd_verifies_regular_asset_and_hash(self):
        for mode in ("legacy", "valid", "missing", "mismatch"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                assets = root / "assets"
                assets.mkdir()
                image = {
                    "schema": 1,
                    "backend": "firecracker",
                    "parent_image": "c" * 64,
                }
                for field, name in (
                    ("rootfs", "rootfs.ext4"),
                    ("kernel", "vmlinux"),
                    ("firecracker", "firecracker"),
                    ("initrd", "initrd"),
                ):
                    path = assets / name
                    path.write_bytes(name.encode())
                    if field != "initrd" or mode != "legacy":
                        image[field] = {"file": str(path), "sha256": fc.sha256(path)}
                image["rootfs"]["logical_bytes"] = 80 * fc.GIB
                if mode == "missing":
                    (assets / "initrd").unlink()
                elif mode == "mismatch":
                    (assets / "initrd").write_bytes(b"different initrd")
                (assets / "manifest.json").write_text(json.dumps(image))
                with (
                    patch.object(helper, "ROOT", root),
                    patch.object(helper, "trusted", side_effect=Path) as trust,
                ):
                    if mode in ("missing", "mismatch"):
                        with self.assertRaises((OSError, RuntimeError)):
                            helper.manifest(fc)
                    else:
                        verified, _ = helper.manifest(fc)
                        self.assertEqual(verified, image)
                    paths = [call.args[0] for call in trust.call_args_list]
                    self.assertEqual(assets / "initrd" in paths, mode != "legacy")

    def test_rootfs_receipt_skips_only_exact_readonly_install_and_never_falls_back(
        self,
    ):
        for mode in ("valid", "absent", "changed-stat", "changed-hash", "writable"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                assets = root / "assets"
                assets.mkdir()
                image = {
                    "schema": 1,
                    "backend": "firecracker",
                    "parent_image": "c" * 64,
                }
                for field, name in (
                    ("rootfs", "rootfs.ext4"),
                    ("kernel", "vmlinux"),
                    ("firecracker", "firecracker"),
                ):
                    path = assets / name
                    path.write_bytes(name.encode())
                    image[field] = {"file": str(path), "sha256": fc.sha256(path)}
                image["rootfs"]["logical_bytes"] = 80 * fc.GIB
                disk = assets / "rootfs.ext4"
                disk.chmod(0o444)
                info = disk.stat()
                receipt = {
                    key: getattr(info, key)
                    for key in (
                        "st_dev",
                        "st_ino",
                        "st_size",
                        "st_mtime_ns",
                        "st_ctime_ns",
                    )
                }
                receipt["sha256"] = image["rootfs"]["sha256"]
                if mode == "changed-hash":
                    receipt["sha256"] = "f" * 64
                if mode != "absent":
                    (assets / "rootfs-receipt.json").write_text(json.dumps(receipt))
                if mode == "changed-stat":
                    os.utime(disk, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
                elif mode == "writable":
                    disk.chmod(0o644)
                (assets / "manifest.json").write_text(json.dumps(image))
                original = fc.sha256
                hashes = []

                def hash_asset(path):
                    hashes.append(Path(path))
                    return original(path)

                with (
                    patch.object(helper, "ROOT", root),
                    patch.object(helper, "trusted", side_effect=Path),
                    patch.object(fc, "sha256", side_effect=hash_asset),
                ):
                    if mode in ("valid", "absent"):
                        helper.manifest(fc)
                    else:
                        with self.assertRaisesRegex(
                            RuntimeError, "rootfs_receipt_mismatch"
                        ):
                            helper.manifest(fc)
                    self.assertEqual(disk in hashes, mode == "absent")
                    if mode == "valid":
                        self.assertIn(assets / "vmlinux", hashes)
                        self.assertIn(assets / "firecracker", hashes)

    def test_full_pool_caps_plus_pilot_and_reserves_are_required(self):
        self.assertEqual(
            fc.capacity(192, 314.7, 100, 1800, 1000),
            {"cpu": 2, "memory_gib": 10, "disk_gib": 80},
        )
        for values in (
            (121, 314.7, 100, 1800, 1000),
            (192, 249, 100, 1800, 1000),
            (192, 314.7, 57, 1800, 1000),
            (192, 314.7, 100, 1179, 1000),
            (192, 314.7, 100, 1800, 279),
        ):
            with self.subTest(values=values), self.assertRaises(RuntimeError):
                fc.capacity(*values)

    def test_balloon_is_opt_in_so_the_serving_pool_config_is_unchanged(self):
        value = state()
        self.assertNotIn("balloon", fc.configuration(value, "/owned/kernel"))
        elastic = fc.configuration({**value, "balloon": True}, "/owned/kernel")
        self.assertEqual(
            elastic["balloon"],
            {
                "amount_mib": 0,
                "deflate_on_oom": True,
                "free_page_reporting": True,
                "stats_polling_interval_s": 5,
            },
        )
        del elastic["balloon"]
        self.assertEqual(elastic, fc.configuration(value, "/owned/kernel"))

    def test_config_binds_private_disk_network_cid_and_keeps_ipv6(self):
        value = state()
        config = fc.configuration(value, "/owned/kernel")
        self.assertEqual(config["drives"][0]["path_on_host"], value["disk"])
        self.assertEqual(
            config["machine-config"],
            {"vcpu_count": 2, "mem_size_mib": 8192, "smt": False},
        )
        self.assertEqual(
            config["vsock"], {"guest_cid": value["cid"], "uds_path": value["vsock"]}
        )
        args = dict(
            arg.split("=", 1)
            for arg in config["boot-source"]["boot_args"].split()
            if "=" in arg
        )
        self.assertEqual(args["ci.fc_id"], ID)
        self.assertEqual(args["ci.fc_job_seconds"], "21600")
        self.assertEqual(args["net.ifnames"], "0")
        self.assertNotIn("ipv6.disable", args)
        self.assertNotIn("initrd_path", config["boot-source"])
        with_initrd = fc.configuration(value, "/owned/kernel", "/owned/initrd")
        self.assertEqual(with_initrd["boot-source"].pop("initrd_path"), "/owned/initrd")
        self.assertEqual(with_initrd, config)
        image = {
            **IMAGE,
            "kernel": {"sha256": "1" * 64},
            "firecracker": {"sha256": "2" * 64},
            "initrd": {"sha256": "3" * 64},
        }
        bound = fc.new_state(
            Path("/fixture"), ID, "e" * 64, image, 1000, 1000, 21600, BOOT, 100
        )
        self.assertEqual(
            bound["boot_assets"],
            {key: image[key]["sha256"] for key in ("kernel", "firecracker", "initrd")},
        )

    def test_network_policy_denies_spoof_private_host_and_peer_before_public_allow(
        self,
    ):
        value = state()
        rules = fc.network_rules(
            value, ["203.0.113.141/32", "198.51.100.0/24"], "eth2"
        )
        chain = [rule for binary, table, name, rule in rules if name == value["chain"]]
        public_allow = next(i for i, rule in enumerate(chain) if "80,443" in rule)
        self.assertEqual(chain[0], ["!", "-s", "172.31.254.2/32", "-j", "DROP"])
        for blocked in (
            "203.0.113.141/32",
            "10.0.0.0/8",
            "169.254.0.0/16",
            "172.16.0.0/12",
        ):
            self.assertLess(chain.index(["-d", blocked, "-j", "DROP"]), public_allow)
        self.assertEqual(chain[-1], ["-j", "DROP"])
        self.assertTrue(
            all("-F" not in rule and "-P" not in rule for *_, rule in rules)
        )
        self.assertEqual(len([r for r in rules if r[0] == "ip6tables"]), 3)

    def test_atomic_intent_retains_full_identity_and_charge_without_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            value = state(Path(directory))
            fc.save(path, value)
            saved = json.loads(path.read_text())
            self.assertEqual(
                saved["reservation"], {"cpu": 2, "memory_gib": 10, "disk_gib": 80}
            )
            self.assertEqual(saved["parent_image"], IMAGE["parent_image"])
            self.assertEqual(saved["host_boot_id"], BOOT)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class HostNamesTests(unittest.TestCase):
    """The unit, cgroup, tap alias, firewall tag, state roots, user and Description come from ci_names: the defaults
    in the source tree, the names.json an installer writes beside an installed copy otherwise."""

    def installed_copy(self, names_json):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("ci_names.py", "firecracker.py", "firecracker_host.py"):
            shutil.copy(Path(__file__).with_name(name), directory / name)
        if names_json is not None:
            (directory / "names.json").write_text(names_json)

        def load(name):
            spec = importlib.util.spec_from_file_location("copy_" + name, directory / (name + ".py"))
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)
            return loaded

        return load

    def test_an_installed_names_file_names_every_host_resource(self):
        names = module("ci_names").derive("acme", {"title": "Acme"})
        load = self.installed_copy(json.dumps(names.dump()))
        core, host = load("firecracker"), load("firecracker_host")
        self.assertEqual(core.HELPER, "/usr/local/libexec/acme-firecracker/firecracker_host.py")
        value = core.new_state(Path("/fixture"), ID, "e" * 64, IMAGE, 1000, 1000, 21600, BOOT, 100)
        self.assertEqual(value["unit"], "acme-fc-" + ID + ".service")
        self.assertEqual(value["cgroup"], "/system.slice/acme-fc-" + ID + ".service")
        rules = core.network_rules({**value, "chain": "CFC1", "tap": "fc1"}, ["10.0.0.0/8"], "eth0")
        tags = {rule[3][rule[3].index("--comment") + 1] for rule in rules if "--comment" in rule[3]}
        self.assertEqual(tags, {"acme-fc-" + ID})
        self.assertEqual(host.ROOT, Path("/var/lib/acme-firecracker-pilot"))
        self.assertEqual(host.BUILD_ROOT, Path("/var/lib/acme-firecracker-build"))
        self.assertEqual(host.TAP_ALIAS + ID, "acme-firecracker:" + ID)
        self.assertEqual(host.DESCRIPTION + ID, "Acme Firecracker pilot " + ID)
        self.assertEqual((host.NAMES.user, host.NAMES.group), ("acme", "acme"))

    def test_a_refused_names_file_refuses_to_load(self):
        load = self.installed_copy('{"prefix": "acme"}')
        for name in ("firecracker", "firecracker_host"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "invalid_names_file"):
                load(name)

    def test_the_builder_root_is_its_own_name_and_an_older_names_file_derives_it(self):
        names = module("ci_names").derive("acme", {"firecracker_build": "/var/lib/fcd/image-builder"})
        load = self.installed_copy(json.dumps(names.dump()))
        self.assertEqual(load("firecracker_host").BUILD_ROOT, Path("/var/lib/fcd/image-builder"))
        older = {k: v for k, v in module("ci_names").derive("acme").dump().items() if k != "firecracker_build"}
        load = self.installed_copy(json.dumps(older))
        self.assertEqual(load("firecracker_host").BUILD_ROOT, Path("/var/lib/acme-firecracker-build"))


class StoreReflinkTests(unittest.TestCase):
    """#31463: a builder root on fcd's store clones the run disk and the sealed export by FICLONE only; elsewhere it copies as before."""

    def clone_into(self, size=None):
        calls = []

        def clone(src, dst):
            calls.append((src, dst))
            if size is None:
                os.write(dst, os.read(src, 1 << 20))
            else:
                os.ftruncate(dst, size)

        return calls, clone

    def refuse(self, code):
        def clone(src, dst):
            raise OSError(code, os.strerror(code))

        return clone

    def sealed(self, root, clone_file):
        value = state(root)
        value.update(purpose="image-builder", jit_prohibited=True, vmm_requested=True, network_rules=[], process=None)
        disk = Path(value["disk"])
        disk.parent.mkdir(parents=True)
        disk.write_bytes(b"sealed builder disk")
        value["disk_identity"] = [disk.stat().st_dev, disk.stat().st_ino]
        host, stopped, commands = helper.Host(fc), [], []

        def show(state):
            if stopped:
                return {"LoadState": "not-found"}
            return {"LoadState": "loaded", "MainPID": "0", "ActiveState": "failed", "SubState": "failed",
                    "Description": helper.DESCRIPTION + ID, "User": helper.NAMES.user, "Transient": "yes", "InvocationID": REQUEST}

        def command(args, **kwargs):
            commands.append(args)
            if args[0] == "systemctl":
                stopped.append(True)
            return SimpleNamespace(returncode=1 if args[0] == "iptables" else 0, stdout="")

        unreachable = SimpleNamespace(request=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("agent_unreachable")))
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for patcher in (
            patch.object(helper, "ROOT", root), patch.object(helper, "BUILD_ROOT", root), patch.object(helper, "STORE", root.parent),
            patch.object(helper, "trusted", side_effect=lambda path, **kwargs: Path(path)),
            patch.object(helper.os, "chown"), patch.object(fc.os, "fsync"),
            patch.object(host, "show_unit", side_effect=show), patch.object(host, "tap", return_value=None),
            patch.object(helper, "command", side_effect=command), patch.object(helper, "clone_file", side_effect=clone_file),
            patch.object(fc, "Client", return_value=unreachable),
        ):
            stack.enter_context(patcher)
        return value, disk, commands, lambda: host.seal_image(value)

    def test_a_store_builder_seals_by_reflink_and_never_runs_cp(self):
        with tempfile.TemporaryDirectory() as directory:
            calls, clone = self.clone_into()
            value, disk, commands, seal = self.sealed(Path(directory) / "image-builder", clone)
            receipt = seal()
            self.assertEqual(len(calls), 1)
            self.assertEqual([args for args in commands if args[0] == "cp"], [], "no cp, --reflink=auto or otherwise")
            self.assertEqual(Path(receipt["artifact"]).read_bytes(), b"sealed builder disk")
            self.assertEqual(Path(receipt["artifact"]).stat().st_mode & 0o777, 0o444)

    def test_a_refused_seal_clone_names_its_errno_and_leaves_no_artifact(self):
        for code, name in ((helper.errno.EXDEV, "exdev"), (helper.errno.EOPNOTSUPP, "eopnotsupp")):
            with self.subTest(errno=name), tempfile.TemporaryDirectory() as directory:
                value, disk, commands, seal = self.sealed(Path(directory) / "image-builder", self.refuse(code))
                with self.assertRaisesRegex(RuntimeError, "^seal_reflink_refused_" + name + "$"):
                    seal()
                self.assertFalse(Path(value["seal_artifact"]).exists())
                self.assertEqual([args for args in commands if args[0] == "cp"], [])
                self.assertEqual(disk.read_bytes(), b"sealed builder disk")

    def create(self, root, clone_file, store):
        value = state(root)
        run = Path(value["run"])
        run.parent.mkdir(parents=True)
        (root / "assets").mkdir()
        (root / "assets/rootfs.ext4").write_bytes(b"")
        host, commands = helper.Host(fc), []
        host.rootfs_gib = 80

        def command(args, **kwargs):
            commands.append(args)
            if args[0] == "cp":
                with open(args[-1], "wb") as stream:
                    stream.truncate(80 * fc.GIB)
            elif args[:2] == ["ip", "tuntap"]:
                raise RuntimeError("fixture_boundary")
            return SimpleNamespace(returncode=1 if args[0] == "iptables" else 0, stdout="")

        with (
            patch.object(helper, "ROOT", root), patch.object(helper, "STORE", root.parent if store else Path("/var/lib/fcd")),
            patch.object(helper.os, "chown"), patch.object(fc.os, "fsync"),
            patch.object(helper, "command", side_effect=command), patch.object(helper, "clone_file", side_effect=clone_file),
            patch.object(host, "tap", return_value=None), patch.object(host, "show_unit", return_value={"LoadState": "not-found"}),
        ):
            helper.make_run_directory(run, os.getgid())
            try:
                host.create(value, IMAGE)
            except RuntimeError as error:
                return value, commands, str(error)
        self.fail("create passed the fixture boundary")

    def test_a_store_builder_creates_its_run_disk_by_reflink_and_a_root_one_by_cp_as_before(self):
        with tempfile.TemporaryDirectory() as directory:
            calls, clone = self.clone_into(80 * fc.GIB)
            value, commands, error = self.create(Path(directory) / "image-builder", clone, store=True)
            self.assertEqual(error, "fixture_boundary")
            self.assertEqual(len(calls), 1)
            self.assertEqual([args for args in commands if args[0] == "cp"], [])
            self.assertEqual(Path(value["disk"]).stat().st_size, 80 * fc.GIB)
        with tempfile.TemporaryDirectory() as directory:
            calls, clone = self.clone_into(80 * fc.GIB)
            value, commands, error = self.create(Path(directory) / "build", clone, store=False)
            self.assertEqual((error, calls), ("fixture_boundary", []))
            self.assertEqual([args[:4] for args in commands if args[0] == "cp"], [["cp", "--reflink=auto", "--sparse=always", "--no-clobber"]])

    def test_a_refused_run_disk_clone_stops_create_with_no_disk(self):
        for code, name in ((helper.errno.EXDEV, "exdev"), (helper.errno.EOPNOTSUPP, "eopnotsupp")):
            with self.subTest(errno=name), tempfile.TemporaryDirectory() as directory:
                value, commands, error = self.create(Path(directory) / "image-builder", self.refuse(code), store=True)
                self.assertEqual(error, "run_disk_reflink_refused_" + name)
                self.assertFalse(Path(value["disk"]).exists())
                self.assertFalse(any(args[0] in ("cp", "ip") for args in commands), "no byte copy, and create stops")

    def test_the_builder_vm_unit_gets_the_store_write_cap_only_when_asked(self):
        value = {**state(), "reservation": {"memory_gib": 8}}
        run = Path(value["run"])
        with patch.object(helper, "ROOT", Path("/var/lib/fcd/image-builder")):
            self.assertNotIn("IOWriteBandwidthMax", " ".join(helper.unit_properties(value, run / "vm", run, "kvm")))
            value["write_bps"] = 80_000_000
            self.assertIn("IOWriteBandwidthMax=/var/lib/fcd/image-builder 80000000", helper.unit_properties(value, run / "vm", run, "kvm"))

    def test_write_bps_is_refused_outside_a_builder_create(self):
        for argv in (["create", "--write-bps", "1"], ["info", "--builder", "--write-bps", "1"], ["create", "--builder", "--write-bps", "0"]):
            with self.subTest(argv=argv), \
                    patch.object(helper.sys, "argv", ["firecracker_host.py", *argv, "--id", ID]), \
                    patch.object(helper.os, "geteuid", return_value=0), patch.object(helper, "load_core", return_value=fc), \
                    patch.object(helper, "ROOT", helper.ROOT), \
                    patch.object(helper, "trusted", side_effect=AssertionError("reached the root")):
                with self.assertRaisesRegex(RuntimeError, "write_bps_only_for_builder_create"):
                    helper.main()


if __name__ == "__main__":
    unittest.main()
