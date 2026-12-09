"""SIMULATED host-side image tooling: fake Firecracker, vsock and VM objects. Never boots KVM."""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import socketserver
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

import firecracker_image_vm as vm_tools

ID = "ab" * 16


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class FakeSocketServer:
    """A one-purpose server on a Unix socket, run in a thread until closed."""

    def __init__(self, directory, name, handler):
        self.path = Path(directory) / name
        self.server = UnixServer(str(self.path), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class SIMULATEDVmToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fcvm-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def spec(self, **extra):
        disk = self.root / "disk.img"
        disk.write_bytes(b"disk")
        return {**vm_tools.vm_spec("small", disk, "/k/vmlinux", "/k/initrd", "/k/firecracker", fc_id=ID), **extra}

    def test_percentiles_use_nearest_rank_over_twenty_boots(self):
        values = [float(x) for x in range(20, 0, -1)]
        self.assertEqual(vm_tools.percentile(values, 0.95), 19.0)
        self.assertEqual(vm_tools.percentile(values, 0.5), 10.0)
        self.assertEqual(vm_tools.summarize(values), {"count": 20, "min": 1.0, "p50": 10.0, "p95": 19.0, "max": 20.0})
        self.assertEqual(vm_tools.percentile([4.0], 0.95), 4.0)

    def test_config_carries_the_balloon_and_relative_snapshot_paths(self):
        config, tap = vm_tools.vm_configuration(self.spec())
        self.assertEqual(config["balloon"], {"amount_mib": 0, "deflate_on_oom": True, "free_page_reporting": True, "stats_polling_interval_s": 5})
        self.assertEqual(config["drives"][0]["path_on_host"], "disk.ext4")
        self.assertEqual(config["vsock"]["uds_path"], "vsock.sock")
        self.assertEqual(config["machine-config"], {"vcpu_count": 2, "mem_size_mib": 8192, "smt": False})
        self.assertEqual(config["boot-source"]["initrd_path"], "/k/initrd")
        self.assertEqual(config["network-interfaces"][0]["host_dev_name"], tap)
        self.assertLessEqual(len(tap), 15)
        args = config["boot-source"]["boot_args"].split()
        self.assertIn("ci.fc_id=" + ID, args)
        self.assertIn("ci.fc_ip=172.31.254.2/30", args)
        for fast in vm_tools.BOOT_ARGS.split():
            self.assertIn(fast, args)

    def test_the_config_is_built_here_whole_without_the_pool_core(self):
        """The image VM's config is this module's own (it once came from firecracker.py's configuration()); this is the
        whole of it, as that function built it, so a snapshot taken here still restores in the pool."""
        spec = vm_tools.vm_spec("medium", "/d", "/k/vmlinux", "/k/initrd", "/f", fc_id="ab" * 16)
        self.assertEqual(vm_tools.vm_configuration(spec), ({
            "boot-source": {"kernel_image_path": "/k/vmlinux", "initrd_path": "/k/initrd",
                            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda rw rootfstype=ext4 net.ifnames=0"
                                         " ci.fc_id=" + "ab" * 16 + " ci.fc_ip=172.31.254.2/30 ci.fc_gateway=172.31.254.1"
                                         " ci.fc_dns=1.1.1.1,9.9.9.9 ci.fc_job_seconds=21600 " + vm_tools.BOOT_ARGS},
            "drives": [{"drive_id": "rootfs", "path_on_host": "disk.ext4", "is_root_device": True, "is_read_only": False}],
            "machine-config": {"vcpu_count": 4, "mem_size_mib": 16384, "smt": False},
            "network-interfaces": [{"iface_id": "eth0", "host_dev_name": "fciababababab", "guest_mac": "02:fc:ab:ab:ab:ab"}],
            "vsock": {"guest_cid": 2000 + 0xaba % 1000, "uds_path": "vsock.sock"},
            "balloon": {"amount_mib": 0, "deflate_on_oom": True, "free_page_reporting": True, "stats_polling_interval_s": 5},
        }, "fciababababab"))

    def test_a_guest_without_docker_is_ready_when_its_agent_says_so(self):
        """An image whose profile carries no Docker answers docker_required false: ready without a daemon. An agent
        that does not say so (an older image) still needs Docker."""
        answers = iter([{"ready": True, "docker_ready": False}, {"ready": True, "docker_ready": False, "docker_required": False}])
        clock = iter(range(100))
        vm = vm_tools.FirecrackerVm(self.spec(), run_root=self.root / "run", clock=lambda: next(clock), wait=lambda s: None)
        vm.started = 0
        vm.request = lambda op, timeout: next(answers)
        vm.process = type("P", (), {"poll": lambda self: None})()
        seconds, ready = vm.wait_docker()
        self.assertEqual(ready["docker_required"], False)

    def test_idle_config_has_no_network_device_or_address_parameters(self):
        config, _ = vm_tools.vm_configuration(self.spec(network=False))
        self.assertNotIn("network-interfaces", config)
        args = config["boot-source"]["boot_args"]
        self.assertIn("ci.fc_id=" + ID, args)
        for gone in ("ci.fc_ip", "ci.fc_gateway", "ci.fc_dns"):
            self.assertNotIn(gone, args)

    def test_a_template_has_one_drive_unless_a_scratch_drive_is_asked_for(self):
        config, _ = vm_tools.vm_configuration(self.spec())
        self.assertEqual([d["drive_id"] for d in config["drives"]], ["rootfs"])
        self.assertEqual(self.spec()["scratch_bytes"], 0)

    def test_a_scratch_drive_is_second_empty_and_at_the_relative_path_fcd_recognises(self):
        config, _ = vm_tools.vm_configuration(self.spec(scratch_bytes=6 << 30))
        self.assertEqual([d["drive_id"] for d in config["drives"]], ["rootfs", "scratch"])
        self.assertEqual(config["drives"][1], {"drive_id": "scratch", "path_on_host": "scratch.img",
                                               "is_root_device": False, "is_read_only": False})
        self.assertTrue(config["drives"][0]["is_root_device"])  # the root device stays vda
        self.assertEqual(vm_tools.vm_spec("small", "/d", "/k", "/i", "/f", scratch_bytes=1 << 30)["scratch_bytes"], 1 << 30)

    def test_the_run_directory_gets_a_sparse_file_of_that_size_for_the_drive(self):
        vm = vm_tools.FirecrackerVm(self.spec(scratch_bytes=6 << 30), run_root=self.root / "run")
        vm.prepare_directory()
        scratch = vm.dir / vm_tools.SCRATCH_DRIVE
        self.assertEqual(scratch.stat().st_size, 6 << 30)
        self.assertLess(scratch.stat().st_blocks * 512, 1 << 20)  # sparse: no space until the guest writes
        plain = vm_tools.FirecrackerVm({**self.spec(), "id": "cd" * 16}, run_root=self.root / "run")
        plain.prepare_directory()
        self.assertFalse((plain.dir / vm_tools.SCRATCH_DRIVE).exists())

    def test_each_class_uses_its_blacksmith_parity_size(self):
        for name, (vcpu, gib) in {"small": (2, 8), "medium": (4, 16), "large": (8, 32)}.items():
            config, _ = vm_tools.vm_configuration(vm_tools.vm_spec(name, "/d", "/k", "/i", "/f", fc_id=ID))
            self.assertEqual((config["machine-config"]["vcpu_count"], config["machine-config"]["mem_size_mib"]), (vcpu, gib * 1024))

    def test_api_request_sends_json_and_reports_firecracker_faults(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, json.loads(body)))
                refused = self.path == "/snapshot/load"
                payload = json.dumps({"fault_message": "cannot open drive"}).encode() if refused else b""
                self.send_response(400 if refused else 204)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

            def address_string(self):
                return "unix"

        server = FakeSocketServer(self.root, "api.sock", Handler)
        self.addCleanup(server.close)
        self.assertEqual(vm_tools.api_request(server.path, "PUT", "/snapshot/create", {"snapshot_type": "Full"}), {})
        with self.assertRaisesRegex(RuntimeError, "400: cannot open drive"):
            vm_tools.api_request(server.path, "PUT", "/snapshot/load", {"resume_vm": True})
        self.assertEqual(seen, [("/snapshot/create", {"snapshot_type": "Full"}), ("/snapshot/load", {"resume_vm": True})])

    def vsock_server(self, reply):
        import socketserver as ss

        class Handler(ss.StreamRequestHandler):
            def handle(self):
                if not self.rfile.readline(64).startswith(b"CONNECT 9000"):
                    return
                if reply == "no-handshake":
                    return
                self.wfile.write(b"OK 1073741824\n")
                request = json.loads(self.rfile.readline(70000))
                answer = {"v": 1, "id": request["id"], "request_id": request["request_id"], "op": request["op"],
                          "ok": True, "result": {"echo": request["op"], **{k: v for k, v in request.items() if k == "mib"}}}
                if reply == "refuse":
                    answer.update(ok=False, error="job_not_terminal")
                if reply == "wrong-request":
                    answer["request_id"] = "0" * 32
                self.wfile.write(json.dumps(answer).encode() + b"\n")

        server = FakeSocketServer(self.root, "vsock.sock", Handler)
        self.addCleanup(server.close)
        return server

    def test_vsock_request_does_the_firecracker_handshake_and_checks_identity(self):
        server = self.vsock_server("ok")
        self.assertEqual(vm_tools.vsock_request(server.path, ID, "memory_probe", mib=6144), {"echo": "memory_probe", "mib": 6144})

    def test_vsock_refusals_wrong_replies_and_missing_agents_raise(self):
        for mode, error in (("refuse", RuntimeError), ("wrong-request", RuntimeError), ("no-handshake", OSError)):
            with self.subTest(mode=mode):
                directory = self.root / mode
                directory.mkdir()
                server = FakeSocketServer(directory, "vsock.sock", self.vsock_server_handler(mode))
                self.addCleanup(server.close)
                with self.assertRaises(error):
                    vm_tools.vsock_request(server.path, ID, "status")
        with self.assertRaises(OSError):
            vm_tools.vsock_request(self.root / "absent.sock", ID, "status")

    def vsock_server_handler(self, reply):
        import socketserver as ss

        class Handler(ss.StreamRequestHandler):
            def handle(self):
                self.rfile.readline(64)
                if reply == "no-handshake":
                    return
                self.wfile.write(b"OK 1\n")
                request = json.loads(self.rfile.readline(70000))
                answer = {"v": 1, "id": request["id"], "request_id": "0" * 32 if reply == "wrong-request" else request["request_id"],
                          "op": request["op"], "ok": reply != "refuse", "result": {}, "error": "job_not_terminal"}
                self.wfile.write(json.dumps(answer).encode() + b"\n")

        return Handler


class FakeProcess:
    def __init__(self, lines=(b"Linux version 6.8\n",)):
        self.pid, self.stdout, self.terminated, self.code = 4242, iter(lines), False, None

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated, self.code = True, -15

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.code = -9


class SIMULATEDVmLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fcvm-life-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.commands = []
        self.now = 0.0
        disk = self.root / "disk.img"
        disk.write_bytes(b"disk")
        self.spec = vm_tools.vm_spec("small", disk, "/k/vmlinux", "/k/initrd", "/k/firecracker", fc_id=ID)

    def make(self, **kwargs):
        def run(argv, timeout=120):
            self.commands.append([str(x) for x in argv])

        def clock():
            return self.now

        def wait(seconds):
            self.now += seconds

        return vm_tools.FirecrackerVm(self.spec, run=run, clock=clock, wait=wait, run_root=self.root / "run", **kwargs)

    def start(self, vm, process=None):
        process = process or FakeProcess()

        def spawn(argv, **kwargs):
            self.spawned = (argv, kwargs)
            (vm.dir / "api.sock").touch()
            return process

        with patch.object(vm_tools.subprocess, "Popen", side_effect=spawn):
            vm.start()
        return process

    def test_start_runs_in_an_owned_directory_with_an_unaddressed_tap(self):
        with self.make() as vm:
            process = self.start(vm)
            argv, kwargs = self.spawned
            self.assertEqual(argv, ["/k/firecracker", "--api-sock", "api.sock", "--config-file", "config.json"])
            self.assertEqual(Path(kwargs["cwd"]), self.root/"run"/ID)
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(os.readlink(vm.dir/"disk.ext4"), self.spec["disk"])
            self.assertEqual(stat.S_IMODE(vm.dir.stat().st_mode), 0o700)
            tap = "fci" + ID[:10]
            self.assertEqual(self.commands, [["ip", "tuntap", "add", "dev", tap, "mode", "tap"],
                                             ["ip", "link", "set", "dev", tap, "alias", vm_tools.TAP_ALIAS + ID],
                                             ["ip", "link", "set", "dev", tap, "up"]])
            self.assertEqual(json.loads((vm.dir/"config.json").read_text())["balloon"]["free_page_reporting"], True)
        self.assertTrue(process.terminated)
        self.assertEqual(self.commands[-1], ["ip", "link", "del", "dev", tap])
        self.assertEqual(sum(c[:3] == ["ip", "link", "del"] for c in self.commands), 1)
        self.assertFalse((self.root/"run"/ID).exists())

    def test_failure_inside_the_block_still_removes_process_tap_and_directory(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with self.make() as vm:
                process = self.start(vm)
                raise RuntimeError("boom")
        self.assertTrue(process.terminated)
        self.assertEqual(self.commands[-1][:3], ["ip", "link", "del"])
        self.assertFalse((self.root/"run"/ID).exists())

    def test_idle_vm_creates_no_tap(self):
        self.spec["network"] = False
        with self.make() as vm:
            self.start(vm)
        self.assertEqual(self.commands, [])

    def test_logs_are_kept_before_the_directory_is_removed(self):
        with self.make(keep_logs=(self.root/"logs", "boot")) as vm:
            self.start(vm, FakeProcess(lines=()))
            vm.reader.join()
            (vm.dir/"console.log").write_text("console")
        self.assertEqual((self.root/"logs"/"boot-console.log").read_text(), "console")
        self.assertFalse((self.root/"run"/ID).exists())

    def test_agent_ready_is_the_first_answer_measured_from_process_start(self):
        with self.make() as vm:
            process = self.start(vm)
            answers = iter([OSError("no listener"), OSError("no listener"), {"state": "not_launched"}])

            def request(op, timeout=30, **fields):
                self.assertEqual(op, "status")
                value = next(answers)
                if isinstance(value, Exception):
                    raise value
                return value

            vm.request = request
            self.assertAlmostEqual(vm.wait_agent(), 0.02)
            vm.process = process

    def test_waits_fail_loudly_on_timeout_or_a_dead_vmm(self):
        with self.make() as vm:
            self.start(vm)
            vm.request = lambda *a, **k: (_ for _ in ()).throw(OSError("no listener"))
            with self.assertRaisesRegex(RuntimeError, "timeout_agent_ready"):
                vm.wait_agent(1)
            vm.process.code = 1
            with self.assertRaisesRegex(RuntimeError, "firecracker_exited_before_agent"):
                vm.wait_agent(1)

    def test_docker_ready_waits_for_docker_not_just_the_agent(self):
        with self.make() as vm:
            self.start(vm)
            answers = iter([{"docker_ready": False}, {"docker_ready": True, "ready": True}])
            vm.request = lambda op, timeout=30, **f: next(answers)
            seconds, ready = vm.wait_docker()
            self.assertAlmostEqual(seconds, 0.05)
            self.assertTrue(ready["ready"])

    def test_rss_is_read_from_the_vmm_process(self):
        with self.make() as vm:
            self.start(vm)
            with patch.object(vm_tools.Path, "read_text", autospec=True, return_value="Name:\tfirecracker\nVmRSS:\t  2048000 kB\n") as read:
                self.assertEqual(vm.rss_kib(), 2048000)
            self.assertEqual(str(read.call_args.args[0]), "/proc/4242/status")


class ImageNamesTests(unittest.TestCase):
    """The image VM's run directory and TAP alias, and the image tool's build root and helper, come from ci_names:
    the defaults in the source tree, the names.json an installer writes beside an installed copy otherwise."""

    def load_copy(self, name, names_json):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for source in ("ci_names.py", "image_profile.py", name + ".py"):
            shutil.copy(Path(vm_tools.__file__).with_name(source), directory / source)
        (directory / "names.json").write_text(names_json)
        spec = importlib.util.spec_from_file_location("copy_" + name, directory / (name + ".py"))
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)
        return loaded

    def test_defaults_without_a_names_file(self):
        import firecracker_image

        self.assertEqual(vm_tools.RUN_ROOT, Path("/run/ci-runners-fc-image"))
        self.assertEqual(vm_tools.TAP_ALIAS + ID, "ci-runners-fc-image:" + ID)
        self.assertEqual(firecracker_image.BUILD_ROOT, Path("/var/lib/ci-runners-firecracker-build"))
        self.assertEqual(firecracker_image.HELPER, "/usr/local/libexec/ci-runners-firecracker/firecracker_host.py")

    def test_an_installed_names_file_names_the_run_root_tap_build_root_and_helper(self):
        names = vm_tools._ci_names().derive("acme")
        vm = self.load_copy("firecracker_image_vm", json.dumps(names.dump()))
        self.assertEqual(vm.RUN_ROOT, Path("/run/acme-fc-image"))
        self.assertEqual(vm.TAP_ALIAS + ID, "acme-fc-image:" + ID)
        image = self.load_copy("firecracker_image", json.dumps(names.dump()))
        self.assertEqual(image.BUILD_ROOT, Path("/var/lib/acme-firecracker-build"))
        self.assertEqual(image.HELPER, "/usr/local/libexec/acme-firecracker/firecracker_host.py")


if __name__ == "__main__":
    unittest.main()
