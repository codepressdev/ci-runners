"""Restore settling through the real shell driver, with a fixture host and clock."""

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("live_restore", HERE / "live_restore.py")
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)


def driver_tree(root, **names):
    """live_test.sh copied into a source-tree layout under `root` (fcd/ beside ci_names.py), with the root check off, and
    a config.json for the "acme" names with `names` overriding host paths. Returns (shell, its CI_RUNNERS_CONFIG)."""
    tree = root / "src"
    (tree / "fcd").mkdir(parents=True)
    (tree / "ci_names.py").write_text((HERE.parent / "ci_names.py").read_text())
    shell = tree / "fcd" / "live_test.sh"
    shell.write_text((HERE / "live_test.sh").read_text().replace('[[ ${EUID} -eq 0 ]]', "true"))
    config = root / "config.json"
    config.write_text(json.dumps({"repositories": ["acme/widgets"], "name_prefix": "acme",
                                  "names": {key: str(value) for key, value in names.items()}}))
    return shell, config


class GenerationProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        restore.results.clear()
        restore.created.clear()
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(restore, "rpc", AsyncMock(side_effect=AssertionError("unexpected socket call"))))
        self.enterContext(patch.object(restore.subprocess, "run", side_effect=AssertionError("unexpected host command")))
        self.enterContext(patch.object(restore.asyncio, "create_subprocess_exec", AsyncMock(side_effect=AssertionError("unexpected host process"))))

    async def test_waits_for_only_selected_staged_generation_and_class(self):
        now = 0.0

        async def advance(interval):
            nonlocal now
            now += interval

        def health(state):
            return {"restore": {"classes": {"medium": {"state": "ready"}}, "staged": {
                "other": {"classes": {"medium": {"state": "ready"}}},
                "build": {"classes": {"medium": {"state": state}, "small": {"state": "verifying"}}},
            }}}

        with patch.object(restore, "time", SimpleNamespace(monotonic=lambda: now)), patch.object(
            restore.asyncio, "sleep", advance
        ):
            restore.rpc.side_effect = [health("verifying"), health("ready")]
            ready = await restore.settled("fake.sock", 10, "medium", "build")
            self.assertEqual(now, 2)
            self.assertEqual(ready["restore"]["staged"]["build"]["classes"]["medium"]["state"], "ready")
            restore.rpc.side_effect = None
            restore.rpc.return_value = health("verifying")
            self.assertIsNone(await restore.settled("fake.sock", 4, "medium", "build"))
            self.assertEqual(now, 6)

    async def test_staged_and_real_class_probes_keep_checks_and_destroy_only_owned_vms(self):
        for generation in ("build", None):
            with self.subTest(generation=generation), tempfile.TemporaryDirectory(prefix="live-probe-") as tmp:
                restore.results.clear()
                restore.created.clear()
                args = restore.parse_args(["load", "--out", tmp, "--class", "medium", "--vms", "2"] + (
                    ["--generation", generation] if generation else []
                ))
                calls, owned = [], []

                async def fake_rpc(sock, op, **fields):
                    calls.append((op, fields))
                    if op == "health":
                        classes = {"medium": {"state": "ready"}, "small": {"state": "verifying"}}
                        return {"ok": True, "restore": {
                            "classes": {"medium": {"state": "verifying"}} if generation else classes,
                            "pool": {"medium": 2}, "staged": {"build": {"classes": classes}},
                        }}
                    if op in ("create", "snapshot_test_create"):
                        self.assertEqual(op, "snapshot_test_create" if generation else "create")
                        self.assertEqual(fields, {"class": "medium", **({"gen": generation} if generation else {})})
                        vm = "probe-" + str(len(owned))
                        owned.append(vm)
                        return {"ok": True, "vm": vm, "boot": "restore", "warm": len(owned) == 1, "slot": len(owned), "guest_ip": "10.0.0." + str(len(owned)), "phases_ms": {}}
                    if op == "metrics":
                        return {"vms": [{"vm": "production-job"}] + [
                            {"vm": vm, "identity": {key: vm + key for key in restore.checks.IDENTITY_KEYS}}
                            for vm in owned
                        ], "slice": {"memory_current": 0}}
                    if op == "destroy":
                        self.assertIn(fields["vm"], owned)
                        return {"ok": True}
                    self.fail("unexpected RPC " + op)

                network = AsyncMock(return_value={"ok": True})
                with patch.object(restore, "rpc", fake_rpc), patch.object(restore, "arp_check", network), patch.object(
                    restore, "time", SimpleNamespace(monotonic=lambda: 1)
                ):
                    self.assertEqual(await restore.main(args), 0)
                network.assert_awaited_once()
                self.assertEqual(len(network.await_args.args[0]), 2)
                self.assertEqual([fields["vm"] for op, fields in calls if op == "destroy"], owned)
                self.assertFalse(restore.created)
                self.assertTrue(all(row["pass"] for row in restore.results))
                # what rebuild-plan.sh's drained_restore_test reads from the saved report
                saved = json.loads((Path(tmp) / "fcd-live-load.json").read_text())
                (load,) = [row for row in saved if row["check"].startswith("load: ")]
                self.assertEqual(load["vms"], [{"vm": vm, "boot": "restore", "warm": vm == owned[0]} for vm in owned])
                self.assertEqual(len([row for row in saved if row["check"].startswith("preflight: ")]), 1)
                self.assertTrue(any(row["check"].startswith("identity:") for row in restore.results))
                self.assertTrue(any(row["check"].startswith("network:") for row in restore.results))

    async def test_failed_staged_verify_never_creates_or_activates(self):
        with tempfile.TemporaryDirectory(prefix="live-probe-") as tmp:
            args = restore.parse_args(["load", "--out", tmp, "--class", "medium", "--generation", "build"])
            restore.rpc.side_effect = None
            restore.rpc.return_value = {"restore": {"classes": {"medium": {"state": "ready"}}, "staged": {
                "build": {"classes": {"medium": {"state": "failed", "error": "bad_hash"}}},
            }}}
            self.assertEqual(await restore.main(args), 1)
            self.assertEqual([call.args[1] for call in restore.rpc.await_args_list], ["health"])

    async def test_probe_failure_still_destroys_owned_vms(self):
        for failure in ("network", "metrics"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory(prefix="live-probe-") as tmp:
                restore.results.clear()
                restore.created.clear()
                args = restore.parse_args(["load", "--out", tmp, "--vms", "1", "--generation", "build"])
                calls = []

                async def fake_rpc(sock, op, **fields):
                    calls.append((op, fields))
                    if op == "health":
                        return {"restore": {"staged": {"build": {"classes": {"small": {"state": "ready"}}}}}}
                    if op == "snapshot_test_create":
                        return {"ok": True, "vm": "owned", "boot": "restore", "phases_ms": {}}
                    if op == "metrics":
                        if failure == "metrics":
                            raise RuntimeError("probe readback failed")
                        return {"vms": [{"vm": "owned", "identity": {key: key for key in restore.checks.IDENTITY_KEYS}}], "slice": {"memory_current": 0}}
                    if op == "destroy":
                        self.assertEqual(fields["vm"], "owned")
                        return {"ok": True}
                    self.fail("unexpected RPC " + op)

                with patch.object(restore, "rpc", fake_rpc), patch.object(
                    restore, "arp_check", AsyncMock(return_value={"ok": False, "problems": ["guest did not answer"]})
                ), patch.object(restore, "time", SimpleNamespace(monotonic=lambda: 1)):
                    self.assertEqual(await restore.main(args), 1)
                self.assertEqual([fields["vm"] for op, fields in calls if op == "destroy"], ["owned"])
                self.assertFalse(restore.created)

    def test_staged_default_is_ten_and_real_class_postcheck_is_configurable(self):
        self.assertEqual(restore.parse_args(["load", "--out", "unused", "--generation", "build"]).vms, 10)
        for klass in ("medium", "large"):
            self.assertEqual(restore.parse_args(["load", "--out", "unused", "--generation", "build", "--class", klass]).vms, 1)
            self.assertEqual(restore.parse_args(["load", "--out", "unused", "--generation", "build", "--class", klass, "--vms", "3"]).vms, 3)
        self.assertEqual(restore.parse_args(["load", "--out", "unused"]).vms, 70)
        args = restore.parse_args(["load", "--out", "unused", "--class", "large", "--vms", "1"])
        self.assertEqual((args.klass, args.vms, args.generation), ("large", 1, None))


def burst(*seconds, **fields):
    return [{"ok": True, "boot": "restore", "_client_s": s, "phases_ms": {}, **fields} for s in seconds]


class LatencyGateTest(unittest.TestCase):
    """The staged-load latency gate judges the image, not the host's load."""

    def judge(self, new_s, serving=None, **knobs):
        baseline = None if serving is None else restore.checks.create_report(serving, len(serving), "restore", float("inf"))
        return restore.checks.create_report(burst(*[new_s] * 10), 10, "restore", 1.0, baseline, **knobs)

    def test_busy_host_passes_by_the_relative_rule(self):
        report = self.judge(3.6, burst(*[3.0] * 10))
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["latency"], {
            "p95_s": 3.6, "limit_s": 1.0, "rule": "relative", "serving_p95_s": 3.0, "baseline": "ok",
            "relative_limit_s": 5.0, "ratio": 1.5, "slack_s": 0.5,
        })

    def test_fast_image_passes_by_the_absolute_rule(self):
        for serving in (None, burst(*[3.0] * 10), burst(3.0, ok=False, error="capacity")):
            with self.subTest(serving=serving is not None):
                report = self.judge(0.8, serving)
                self.assertTrue(report["ok"], report["problems"])
                self.assertEqual(report["latency"]["rule"], "absolute")

    def test_a_genuinely_slower_image_still_fails_under_load(self):
        report = self.judge(3.6, burst(*[0.7] * 10))
        self.assertFalse(report["ok"])
        self.assertIsNone(report["latency"]["rule"])
        self.assertEqual(report["latency"]["relative_limit_s"], 1.55)
        self.assertEqual(report["problems"], ["create-to-ready p95 3.6 s exceeds 1.0 s and 1.5 x serving p95 0.7 s + 0.5 s = 1.55 s"])

    def test_a_broken_baseline_falls_back_to_the_absolute_limit(self):
        failed = burst(*[3.0] * 9) + [{"ok": False, "error": "capacity", "detail": "no free slot", "_client_s": 0.1}]
        cold = burst(*[3.0] * 9) + burst(3.0, boot="cold")
        unavailable = {"ok": False, "problems": ["serving class small is not a staged generation (current null, staged state none)"]}
        for name, serving in (("errors", failed), ("cold", cold), ("unavailable", unavailable)):
            with self.subTest(baseline=name):
                baseline = serving if isinstance(serving, dict) else restore.checks.create_report(serving, 10, "restore", float("inf"))
                report = restore.checks.create_report(burst(*[3.6] * 10), 10, "restore", 1.0, baseline)
                self.assertFalse(report["ok"])
                self.assertIsNone(report["latency"]["serving_p95_s"])
                self.assertTrue(report["latency"]["baseline"].startswith("baseline unavailable: "))
                self.assertTrue(report["latency"]["baseline"].endswith("; absolute limit applies"))
                self.assertTrue(report["problems"][0].startswith("create-to-ready p95 3.6 s exceeds 1.0 s; baseline unavailable: "))

    def test_knobs_move_the_limits(self):
        self.assertTrue(restore.checks.create_report(burst(3.6), 1, "restore", 4.0)["ok"])
        self.assertFalse(self.judge(3.6, burst(*[3.0] * 10), ratio=1.0, slack_s=0.5)["ok"])
        self.assertTrue(self.judge(3.6, burst(*[3.0] * 10), ratio=1.0, slack_s=0.6)["ok"])
        args = restore.parse_args(["load", "--out", "x", "--generation", "g", "--p95-seconds", "2", "--p95-ratio", "1.2", "--p95-slack-seconds", "0"])
        self.assertEqual((args.p95_seconds, args.p95_ratio, args.p95_slack_seconds), (2.0, 1.2, 0.0))
        self.assertEqual((restore.parse_args(["load", "--out", "x"]).p95_ratio, restore.parse_args(["load", "--out", "x"]).p95_slack_seconds), (1.5, 0.5))
        for bad in (["--p95-seconds", "0"], ["--p95-ratio", "-1"], ["--p95-slack-seconds", "nan"], ["--p95-ratio", "inf"]):
            with self.subTest(bad=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                restore.parse_args(["load", "--out", "x", *bad])


class ServingBaselineDriverTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        restore.results.clear()
        restore.created.clear()
        self.enterContext(redirect_stdout(io.StringIO()))

    async def run_load(self, serving, delays, generations=None):
        """Drive phase_load for a staged `build` with a fixture daemon; `delays` maps a
        generation to the create-to-ready seconds its snapshot_test_create takes."""
        now, live, calls = 0.0, {}, []

        async def fake_rpc(sock, op, **fields):
            nonlocal now
            calls.append((op, fields))
            if op == "health":
                ready = {"classes": {"small": {"state": "ready"}}}
                return {"ok": True, "restore": {
                    "classes": {"small": {"state": "ready"}},
                    "staged": {"build": ready, "old": ready},
                    "generations": {"small": {"current": serving}} if generations is None else generations,
                }}
            if op == "snapshot_test_create":
                now += delays[fields["gen"]]
                vm = f"{fields['gen']}-{len(calls)}"
                live[vm] = fields["gen"]
                return {"ok": True, "vm": vm, "boot": "restore", "slot": len(calls), "guest_ip": f"10.0.0.{len(calls)}", "phases_ms": {}}
            if op == "metrics":
                return {"vms": [{"vm": vm, "identity": {key: vm + key for key in restore.checks.IDENTITY_KEYS}} for vm in live],
                        "slice": {"memory_current": 0}}
            if op == "destroy":
                live.pop(fields["vm"])
                return {"ok": True}
            self.fail("unexpected RPC " + op)

        with tempfile.TemporaryDirectory(prefix="live-baseline-") as tmp, patch.object(restore, "rpc", fake_rpc), patch.object(
            restore, "arp_check", AsyncMock(return_value={"ok": True})
        ), patch.object(restore, "time", SimpleNamespace(monotonic=lambda: now)):
            code = await restore.main(restore.parse_args(["load", "--out", tmp, "--vms", "3", "--generation", "build"]))
        load = next(row for row in restore.results if row["check"].startswith("load:"))
        return code, load, calls, live

    async def test_serving_burst_runs_first_and_a_busy_host_passes_by_the_relative_rule(self):
        code, load, calls, live = await self.run_load("old", {"old": 3.0, "build": 3.6})
        self.assertEqual(code, 0, restore.results)
        self.assertEqual((load["latency"]["rule"], load["latency"]["serving_p95_s"], load["latency"]["p95_s"]), ("relative", 3.0, 3.6))
        self.assertIn("or <= 1.5 x serving p95 + 0.5 s", load["check"])
        creates = [fields["gen"] for op, fields in calls if op == "snapshot_test_create"]
        self.assertEqual(creates, ["old"] * 3 + ["build"] * 3)
        first_build = next(i for i, (op, fields) in enumerate(calls) if fields.get("gen") == "build")
        self.assertEqual(sum(1 for op, _ in calls[:first_build] if op == "destroy"), 3)  # baseline gone before the staged burst
        self.assertEqual(live, {})
        identity = next(row for row in restore.results if row["check"].startswith("identity:"))
        self.assertEqual(identity["checked"], 3)  # only the staged VMs

    async def test_a_genuinely_slower_image_fails_beside_a_fast_serving_one(self):
        code, load, _, live = await self.run_load("old", {"old": 0.7, "build": 3.6})
        self.assertEqual((code, load["pass"], load["latency"]["rule"]), (1, False, None))
        self.assertEqual(live, {})

    async def test_a_serving_class_that_is_not_a_staged_generation_says_so_and_leaves_the_absolute_limit(self):
        # Legacy serving snapshots (current null, generations {}), a startup-* id, or a
        # generation from before an fcd restart: fcd cannot test-create any of them.
        for serving, generations, current in (
            (None, {}, "null"), (None, None, "null"), ("startup-1", None, "startup-1"),
        ):
            with self.subTest(serving=serving, generations=generations):
                restore.results.clear()
                output = io.StringIO()
                with redirect_stdout(output):
                    code, load, calls, _ = await self.run_load(serving, {"build": 3.6}, generations)
                message = (
                    f"baseline unavailable: serving class small is not a staged generation"
                    f" (current {current}, staged state none); absolute limit applies"
                )
                self.assertEqual((code, load["pass"], load["latency"]["serving_p95_s"]), (1, False, None))
                self.assertEqual(load["latency"]["baseline"], message)
                self.assertIn("serving baseline: " + message, output.getvalue())
                self.assertIn("create-to-ready p95 3.6 s exceeds 1.0 s; " + message, load["problems"])
                self.assertEqual({fields["gen"] for op, fields in calls if op == "snapshot_test_create"}, {"build"})


class RestoreSettleTest(unittest.TestCase):
    def test_staged_shell_selects_classes_and_load_without_host_mutations(self):
        with tempfile.TemporaryDirectory(prefix="live-staged-") as tmp:
            root = Path(tmp)
            env_file = root / "default-fcd"
            original_env = "FCD_RESTORE=0\nFCD_WARM_POOL=1\n"
            env_file.write_text(original_env)
            shell, config = driver_tree(root, fcd_env_file=env_file)
            bindir = root / "bin"
            bindir.mkdir()
            denied = root / "denied"
            for name in ("systemctl", "journalctl", "systemd-run", "sudo", "kill"):
                path = bindir / name
                path.write_text('#!/bin/sh\necho "$0 $*" >> "$DENIED"\nexit 97\n')
                path.chmod(0o755)
            python = bindir / "python3"
            python.write_text('''#!/bin/sh
case "${2:-}" in
  */live_restore.py) exec "$REAL_PYTHON" -I "$PROBE" "$@" ;;
  */ci_names.py) exec "$REAL_PYTHON" "$@" ;;
  *) echo "unexpected python $*" >> "$DENIED"; exit 97 ;;
esac
''')
            python.chmod(0o755)
            probe = root / "probe.py"
            probe.write_text('''import json, os, sys
args = sys.argv[1:]
with open(os.environ["PROBE_RESULTS"], "a") as stream:
    stream.write(json.dumps(args) + "\\n")
sys.exit(1 if args[args.index("--class") + 1] == os.environ.get("FAIL_CLASS") else 0)
''')
            for extra, expected, count, failing in (
                ([], ["small", "medium", "large"], 10, ""),
                (["--classes", "small,large", "--vms", "3"], ["small", "large"], 3, ""),
                ([], ["small", "medium"], 10, "medium"),
            ):
                with self.subTest(extra=extra, failing=failing):
                    results = root / "results"
                    results.write_text("")
                    run = subprocess.run(
                        ["bash", str(shell), "--restore", "--generation", "build", "--out", str(root / "out"), *extra],
                        env={**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
                             "REAL_PYTHON": sys.executable, "PROBE": str(probe), "PROBE_RESULTS": str(results),
                             "DENIED": str(denied), "FCD_SETTLE_S": "1234", "FAIL_CLASS": failing,
                             "CI_RUNNERS_CONFIG": str(config)},
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(run.returncode, 1 if failing else 0, run.stdout + run.stderr)
                    calls = [json.loads(line) for line in results.read_text().splitlines()]
                    self.assertEqual([args[args.index("--class") + 1] for args in calls], expected)
                    for args in calls:
                        self.assertEqual(args[2], "load")
                        class_count = count if args[args.index("--class") + 1] == "small" else 1
                        for option, value in (("--generation", "build"), ("--vms", str(class_count)), ("--settle-seconds", "1234"),
                                              ("--p95-seconds", "1.0"), ("--p95-ratio", "1.5"), ("--p95-slack-seconds", "0.5")):
                            self.assertEqual(args[args.index(option) + 1], value)
                    self.assertEqual(env_file.read_text(), original_env)
                    self.assertFalse(denied.exists(), denied.read_text() if denied.exists() else "")
            # The latency knobs reach every class's live_restore.py from the environment.
            results = root / "results"
            results.write_text("")
            run = subprocess.run(
                ["bash", str(shell), "--restore", "--generation", "build", "--out", str(root / "out")],
                env={**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
                     "REAL_PYTHON": sys.executable, "PROBE": str(probe), "PROBE_RESULTS": str(results),
                     "DENIED": str(denied), "LIVE_P95_S": "2.5", "LIVE_P95_RATIO": "1.25", "LIVE_P95_SLACK_S": "0",
                     "CI_RUNNERS_CONFIG": str(config)},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("LIVE_P95_S=2.5 LIVE_P95_RATIO=1.25 LIVE_P95_SLACK_S=0", run.stdout)
            calls = [json.loads(line) for line in results.read_text().splitlines()]
            self.assertEqual(len(calls), 3)
            for args in calls:
                self.assertEqual([args[args.index(o) + 1] for o in ("--p95-seconds", "--p95-ratio", "--p95-slack-seconds")], ["2.5", "1.25", "0"])

    def test_slow_ssd_verification_settles_in_both_phases_and_honors_override(self):
        with tempfile.TemporaryDirectory(prefix="live-restore-") as tmp:
            root = Path(tmp)
            env_file = root / "default-fcd"
            original_env = "# operator settings\nFCD_RESTORE=0\n"
            env_file.write_text(original_env)
            libexec = root / "libexec"
            libexec.mkdir()
            (libexec / "fcd.py").write_text('print(\'{"vms": []}\')\n')
            (libexec / "firecracker").write_text("#!/bin/sh\necho Firecracker-fixture\n")
            (libexec / "firecracker").chmod(0o755)
            snapshots = root / "store/snapshots/small"
            snapshots.mkdir(parents=True)
            (snapshots / "manifest.json").write_text("{}")

            # Only host paths (through the names) and the root prerequisite are remapped. Run all of the
            # production shell's phases, restart flow, argument passing and trap.
            shell, config = driver_tree(root, fcd_env_file=env_file, fcd_libexec=libexec)
            bindir = root / "bin"
            bindir.mkdir()

            def shim(name, body):
                path = bindir / name
                path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
                path.chmod(0o755)

            shim("systemctl", 'echo "$*" >> "$RESTARTS"')
            shim("journalctl", "exit 0")
            for name in ("systemd-run", "sudo", "kill"):
                shim(name, 'echo "unexpected command $0 $*" >&2; exit 97')
            shim("python3", '''
case "${2:-}" in
  */live_restore.py) exec "$REAL_PYTHON" -I "$PROBE" "$@" ;;
  *) exec "$REAL_PYTHON" "$@" ;;
esac''')
            # The intercepted invocation uses the real live_restore.settled,
            # including its timeout logic, with the bound received from Bash.
            # 2700 virtual seconds models 318 GB at ~118 MB/s: slower than the
            # SSD's current ~250 MB/s and well beyond the old 900-second limit.
            probe = root / "settle_probe.py"
            probe.write_text('''
import asyncio
import importlib.util
import json
import os
import sys
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location("live_restore", os.environ["RESTORE_SOURCE"])
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)
seconds = float(sys.argv[sys.argv.index("--settle-seconds") + 1])
phase = sys.argv[3]
now = 0.0

async def advance(interval):
    global now
    now += interval

async def health(sock, op):
    assert op == "health"
    return {"restore": {"classes": {"small": {
        "state": "ready" if now >= 2700 else "verifying"
    }}}}

restore.time = SimpleNamespace(monotonic=lambda: now)
restore.asyncio = SimpleNamespace(sleep=advance)
restore.rpc = health
ready = asyncio.run(restore.settled("fixture.sock", seconds))
with open(os.environ["PROBE_RESULTS"], "a") as stream:
    stream.write(json.dumps([phase, seconds, now, bool(ready)]) + "\\n")
sys.exit(0 if ready else 1)
''')
            environment = {
                **os.environ,
                "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
                "REAL_PYTHON": sys.executable,
                "PROBE": str(probe),
                "RESTORE_SOURCE": str(HERE / "live_restore.py"),
                "FCD_ROOT": str(root / "store"),
                "RESTARTS": str(root / "restarts"),
                "CI_RUNNERS_CONFIG": str(config),
            }
            environment.pop("FCD_SETTLE_S", None)
            # Direct shell default, rebuild-plan's derived default, and an
            # explicit short override that must fail preflight in both phases.
            for value, bound, passes in ((None, 3600, True), ("3480", 3480, True), ("900", 900, False)):
                with self.subTest(settle=value):
                    results = root / "results"
                    results.write_text("")
                    (root / "restarts").write_text("")
                    env = {**environment, "PROBE_RESULTS": str(results)}
                    if value is not None:
                        env["FCD_SETTLE_S"] = value
                    run = subprocess.run(
                        ["bash", str(shell), "--restore", "--out", str(root / "report")],
                        env=env, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(run.returncode, 0 if passes else 1, run.stdout + run.stderr)
                    self.assertEqual(
                        [json.loads(line) for line in results.read_text().splitlines()],
                        [[phase, bound, 2700 if passes else 900, passes] for phase in ("load", "warm")],
                    )
                    self.assertEqual(env_file.read_text(), original_env)
                    self.assertEqual((root / "restarts").read_text().splitlines(), [
                        "stop acme-fcd.service", "start acme-fcd.service",
                        "stop acme-fcd.service", "start acme-fcd.service",
                        "restart acme-fcd.service",
                    ])

    def test_without_a_readable_accepted_config_it_refuses_before_changing_anything(self):
        with tempfile.TemporaryDirectory(prefix="live-names-") as tmp:
            root = Path(tmp)
            shell, config = driver_tree(root)
            refused = root / "refused.json"
            refused.write_text(json.dumps({"name_prefix": "Not A Prefix"}))
            bindir = root / "bin"
            bindir.mkdir()
            for name in ("systemctl", "journalctl", "systemd-run", "sudo", "kill"):
                (bindir / name).write_text('#!/bin/sh\necho "$0 $*" >> "$DENIED"\nexit 97\n')
                (bindir / name).chmod(0o755)
            denied = root / "denied"
            for value, message in ((None, "set CI_RUNNERS_CONFIG"), (str(root / "missing.json"), "set CI_RUNNERS_CONFIG"),
                                   (str(refused), "are refused")):
                with self.subTest(config=value):
                    env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"], "DENIED": str(denied)}
                    env.pop("CI_RUNNERS_CONFIG", None)
                    if value is not None:
                        env["CI_RUNNERS_CONFIG"] = value
                    out = root / "out"
                    run = subprocess.run(["bash", str(shell), "--restore", "--out", str(out)],
                                         env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                    self.assertIn(message, run.stderr)
                    self.assertIn("nothing was changed", run.stderr)
                    self.assertFalse(out.exists())
                    self.assertFalse(denied.exists(), denied.read_text() if denied.exists() else "")


if __name__ == "__main__":
    unittest.main()
