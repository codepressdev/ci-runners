"""uplink_watch.py against a fake command runner and a fake clock: no networkd, no ip, no DNS, no sleeping.

The fake host answers `ip -j`, `systemctl is-active`, `networkctl status` and `getent` from a mutable dict and
records every argv, so each test states the host it fakes and asserts the exact commands the check ran.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import uplink_watch as uw

HERE = Path(__file__).resolve().parent
IFACE = "eth0"
HOUR = 3600


class FakeHost:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.setup = "configured"
        self.networkd_active = True
        self.v4_default = True
        self.v6_default = True
        self.valid_lft = 85000
        self.dns_ok = True
        self.link_exists = True
        self.reconfigure_rc = 0

    def v4_routes(self) -> list[dict]:
        routes = [
            # VM bridges and TAPs with their own default routes in other tables are never the uplink.
            {"dst": "default", "dev": "fcdt003", "metric": 10},
            {"dst": "default", "dev": "br-1234", "metric": 5},
        ]
        if self.v4_default:
            routes.append({"dst": "default", "gateway": "192.0.2.254", "dev": IFACE, "protocol": "dhcp", "metric": 200})
        return routes

    def __call__(self, argv, timeout):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:3] == ["ip", "-j", "-4"]:
            return uw.Result(0, json.dumps(self.v4_routes()))
        if argv[:3] == ["ip", "-j", "-6"]:
            routes = [{"dst": "default", "dev": IFACE, "protocol": "ra"}] if self.v6_default else []
            routes.append({"dst": "default", "dev": "fcdt007"})
            return uw.Result(0, json.dumps(routes))
        if argv[:4] == ["ip", "-j", "addr", "show"]:
            if not self.link_exists or argv[-1] != IFACE:
                return uw.Result(1, "", f'Device "{argv[-1]}" does not exist.')
            info = [
                {"family": "inet", "local": "192.0.2.102", "scope": "global", "valid_life_time": self.valid_lft},
                {"family": "inet6", "local": "fe80::1", "scope": "link", "valid_life_time": uw.FOREVER},
            ]
            return uw.Result(0, json.dumps([{"ifname": IFACE, "addr_info": info}]))
        if argv[:2] == ["systemctl", "is-active"]:
            return uw.Result(0 if self.networkd_active else 3)
        if argv[:2] == ["networkctl", "status"]:
            return uw.Result(0, json.dumps({"Name": argv[2], "AdministrativeState": self.setup, "OperationalState": "routable"}))
        if argv[:2] == ["networkctl", "reconfigure"]:
            return uw.Result(self.reconfigure_rc, "", "" if self.reconfigure_rc == 0 else "Failed to reconfigure")
        if argv[:2] == ["getent", "ahosts"]:
            return uw.Result(0, "203.0.113.6 STREAM api.github.com\n") if self.dns_ok else uw.Result(2)
        raise AssertionError(f"unexpected command {argv}")

    def mutating(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["networkctl", "reconfigure"]]


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.wall_offset = 1_764_600_000.0
        self.boot = "boot-a"

    def clock(self) -> uw.Clock:
        return uw.Clock(wall=lambda: self.wall_offset + self.now, mono=lambda: self.now, boot_id=lambda: self.boot)


class UplinkWatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="uplink-watch-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state_path = os.path.join(self.tmp, "state", "state.json")
        self.cfg = uw.Config(state_path=self.state_path)
        self.host = FakeHost()
        self.time = FakeClock()
        self.lines: list[str] = []

    def run_check(self, advance: float = 0.0, **kw):
        self.time.now += advance
        return uw.check(self.cfg, self.host, self.time.clock(), log=self.lines.append, **kw)

    def test_failed_link_runs_exactly_one_reconfigure_of_the_uplink(self):
        self.host.setup = "failed"
        rec = self.run_check()
        self.assertEqual(rec["event"], "repair")
        self.assertIn("link_failed", rec["unhealthy"])
        self.assertEqual(self.host.mutating(), [["networkctl", "reconfigure", IFACE]])
        # One JSON line per check, and the state file holds the same record.
        self.assertEqual(json.loads(self.lines[-1])["event"], "repair")
        saved = json.loads(Path(self.state_path).read_text())
        self.assertEqual(saved["last"]["event"], "repair")
        self.assertEqual(saved["repair_count"], 1)

    def test_short_lease_warns_and_does_not_repair(self):
        self.host.valid_lft = 4 * HOUR
        rec = self.run_check()
        self.assertEqual(rec["event"], "warn")
        self.assertEqual(rec["warnings"], ["v4_lease_short"])
        self.assertEqual(self.host.mutating(), [])

    def test_other_early_warnings(self):
        for attr, value, warning in [
            ("v6_default", False, "no_v6_default_route"),
            ("setup", "degraded", "link_not_configured:degraded"),
        ]:
            with self.subTest(warning=warning):
                self.setUp()
                setattr(self.host, attr, value)
                rec = self.run_check()
                self.assertEqual((rec["event"], rec["warnings"]), ("warn", [warning]))
                self.assertEqual(self.host.mutating(), [])

    def test_healthy_host_is_ok_with_no_warning_and_no_repair(self):
        rec = self.run_check()
        self.assertEqual(rec["event"], "ok")
        self.assertEqual((rec["unhealthy"], rec["warnings"]), ([], []))
        self.assertEqual(self.host.mutating(), [])

    def test_dns_must_fail_twice_in_a_row_before_a_repair(self):
        self.host.dns_ok = False
        first = self.run_check()
        self.assertEqual(first["event"], "warn")
        self.assertEqual(first["warnings"], ["dns_failed_once"])
        self.assertEqual(self.host.mutating(), [])
        # A success in between resets the count.
        self.host.dns_ok = True
        self.assertEqual(self.run_check(60)["event"], "ok")
        self.host.dns_ok = False
        self.run_check(60)
        self.assertEqual(self.host.mutating(), [])
        second = self.run_check(60)
        self.assertEqual(second["event"], "repair")
        self.assertEqual(second["unhealthy"], ["dns_failing"])
        self.assertEqual(self.host.mutating(), [["networkctl", "reconfigure", IFACE]])

    def test_repairs_follow_the_backoff_and_never_two_per_step(self):
        self.host.setup = "failed"
        repairs_at: list[float] = []
        for _ in range(60):  # one check a minute for an hour
            rec = self.run_check(60)
            if rec["event"] == "repair":
                repairs_at.append(self.time.now)
            else:
                self.assertEqual(rec["event"], "warn")
                self.assertIn("repair_backoff", rec["warnings"])
        gaps = [b - a for a, b in zip(repairs_at, repairs_at[1:])]
        self.assertEqual(gaps[:5], [60, 120, 240, 480, 900])
        self.assertTrue(all(g == 900 for g in gaps[4:]), gaps)
        self.assertEqual(len(self.host.mutating()), len(repairs_at))

    def test_backoff_resets_after_ten_minutes_of_health(self):
        self.host.setup = "failed"
        for _ in range(4):
            self.run_check(60)  # repairs at +1, +2 and +4 min (1 then 2 min apart)
        self.host.setup = "configured"
        self.run_check(60)
        self.run_check(9 * 60)
        self.assertEqual(json.loads(Path(self.state_path).read_text())["repair_count"], 3)
        self.run_check(60)  # 10 min healthy
        self.assertEqual(json.loads(Path(self.state_path).read_text())["repair_count"], 0)
        self.host.setup = "failed"
        self.assertEqual(self.run_check(60)["event"], "repair")

    def test_configuring_is_unhealthy_only_after_two_minutes(self):
        self.host.setup = "configuring"
        self.assertEqual(self.run_check()["unhealthy"], [])
        self.assertEqual(self.run_check(60)["unhealthy"], [])
        self.assertEqual(self.run_check(60)["unhealthy"], [])  # exactly 120 s
        rec = self.run_check(30)
        self.assertEqual((rec["event"], rec["unhealthy"]), ("repair", ["link_configuring"]))

    def test_unmanaged_or_no_default_route_is_unhealthy(self):
        for attr, value, reason in [("setup", "unmanaged", "link_unmanaged"), ("v4_default", False, "no_v4_default_route")]:
            with self.subTest(reason=reason):
                self.setUp()
                self.cfg = uw.Config(state_path=self.state_path, iface=IFACE)
                setattr(self.host, attr, value)
                rec = self.run_check()
                self.assertEqual(rec["event"], "repair")
                self.assertIn(reason, rec["unhealthy"])

    def test_only_the_uplink_is_ever_named(self):
        self.host.setup = "failed"
        self.host.v4_default = False  # only fcdt*/br-* defaults remain: they are not candidates
        rec = self.run_check()
        self.assertEqual(rec["iface"], IFACE)
        for call in self.host.calls:
            for word in call:
                self.assertFalse(word.startswith(("fcdt", "br-")), call)
        self.assertEqual(self.host.mutating(), [["networkctl", "reconfigure", IFACE]])

    def test_missing_uplink_warns_and_does_nothing(self):
        self.host.link_exists = False
        rec = self.run_check()
        self.assertEqual((rec["event"], rec["warnings"]), ("warn", ["uplink_missing"]))
        self.assertFalse(any(c[0] == "networkctl" for c in self.host.calls))

    def test_networkd_not_running_is_repair_failed_and_never_started(self):
        self.host.networkd_active = False
        rec = self.run_check()
        self.assertEqual(rec["event"], "repair_failed")
        self.assertEqual(rec["error"], "networkd_not_running")
        self.assertFalse(any(c[0] == "networkctl" for c in self.host.calls))
        self.assertFalse(any("start" in c or "restart" in c for c in self.host.calls))

    def test_failed_reconfigure_is_repair_failed_and_still_backs_off(self):
        self.host.setup = "failed"
        self.host.reconfigure_rc = 1
        self.assertEqual(self.run_check()["event"], "repair_failed")
        self.assertEqual(self.run_check(30)["event"], "warn")
        self.assertEqual(len(self.host.mutating()), 1)

    def test_dry_run_reports_and_runs_and_writes_nothing(self):
        self.host.setup = "failed"
        rec = self.run_check(dry_run=True)
        self.assertEqual((rec["event"], rec["would_run"], rec["dry_run"]), ("repair", f"networkctl reconfigure {IFACE}", True))
        self.assertEqual(self.host.mutating(), [])
        self.assertFalse(os.path.exists(self.state_path))

    def test_corrupt_state_starts_fresh(self):
        os.makedirs(os.path.dirname(self.state_path))
        Path(self.state_path).write_text("{not json")
        rec = self.run_check()
        self.assertEqual((rec["event"], rec["warnings"]), ("warn", ["state_corrupt"]))
        self.assertEqual(self.run_check(60)["event"], "ok")

    def test_reboot_or_clock_jump_mid_backoff(self):
        self.host.setup = "failed"
        self.run_check()
        # Wall clock jumps forward an hour: intervals use the monotonic clock, so still backing off.
        self.time.wall_offset += HOUR
        self.assertEqual(self.run_check(30)["event"], "warn")
        # A new boot invalidates monotonic times: start fresh and repair at once.
        self.time.boot = "boot-b"
        self.time.now = 5.0
        self.assertEqual(self.run_check()["event"], "repair")
        self.assertEqual(len(self.host.mutating()), 2)

    def test_env_knobs(self):
        cfg = uw.Config.from_env({"UPLINK_WATCH_IFACE": "eth9", "UPLINK_WATCH_BACKOFF_S": "1,2", "UPLINK_WATCH_LEASE_WARN_S": "60"})
        self.assertEqual((cfg.iface, cfg.backoff_s, cfg.lease_warn_s), ("eth9", (1.0, 2.0), 60.0))

    def test_malformed_knob_falls_back_to_its_default_and_warns(self):
        cfg = uw.Config.from_env({"UPLINK_WATCH_BACKOFF_S": "abc", "UPLINK_WATCH_LEASE_WARN_S": "-1"})
        self.assertEqual((cfg.backoff_s, cfg.lease_warn_s), (uw.Config().backoff_s, uw.Config().lease_warn_s))
        self.cfg = uw.Config(state_path=self.state_path, bad_knobs=cfg.bad_knobs)
        rec = self.run_check()
        self.assertEqual(rec["event"], "warn")
        self.assertEqual(rec["warnings"], ["bad_knob:UPLINK_WATCH_BACKOFF_S", "bad_knob:UPLINK_WATCH_LEASE_WARN_S"])


class UnitFilesTest(unittest.TestCase):
    def units(self) -> dict[str, str]:
        return {n: (HERE / n).read_text() for n in ("ci-server-uplink-watch.service", "ci-server-uplink-watch.timer")}

    def test_service_survives_memory_pressure_and_timer_is_60s(self):
        units = self.units()
        service = units["ci-server-uplink-watch.service"].splitlines()
        for line in ("MemoryMin=32M", "OOMScoreAdjust=-900", "TimeoutStartSec=60", "Nice=-5", "Type=oneshot"):
            self.assertIn(line, service)
        self.assertFalse(any(l.startswith("User=") for l in service), "networkctl reconfigure needs root")
        timer = units["ci-server-uplink-watch.timer"].splitlines()
        self.assertIn("OnUnitActiveSec=60", timer)

    def install(self, *args, config=None):
        """Runs the installer under a scratch root with a fake systemctl: (result, scratch root, systemctl calls)."""
        tmp = tempfile.mkdtemp(prefix="uplink-install-")
        self.addCleanup(shutil.rmtree, tmp, True)
        calls = Path(tmp, "calls")
        fake = Path(tmp, "systemctl")
        fake.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
        fake.chmod(0o755)
        dest = Path(tmp, "root")
        env = {**os.environ, "UPLINK_WATCH_DESTDIR": str(dest), "UPLINK_WATCH_SYSTEMCTL": str(fake)}
        env.pop("CI_RUNNERS_CONFIG", None)
        if config is not None:
            path = Path(tmp, "config.json")
            path.write_text(json.dumps(config))
            env["CI_RUNNERS_CONFIG"] = str(path)
        result = subprocess.run(["bash", str(HERE / "install-uplink-watch.sh"), *args],
                                env=env, capture_output=True, text=True)
        return result, dest, env, calls

    def test_installer_writes_units_that_systemd_analyze_verifies(self):
        result, dest, env, calls = self.install("install", "--enable", "--start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls.read_text().splitlines(),
                         ["daemon-reload", "enable ci-server-uplink-watch.timer", "start ci-server-uplink-watch.timer"])
        unit_dir = dest / "etc/systemd/system"
        service = (unit_dir / "ci-server-uplink-watch.service").read_text()
        # Under the test seam without a config: the default names.
        libdir = "/usr/local/lib/ci-runners-uplink-watch"
        self.assertIn(f"ExecStart=/usr/bin/python3 -I {libdir}/uplink_watch.py run", service.splitlines())
        self.assertTrue((dest / libdir.lstrip("/") / "uplink_watch.py").is_file())
        analyze = shutil.which("systemd-analyze")
        if analyze:
            # Point ExecStart at the installed copy so verify can stat it.
            installed = dest / libdir.lstrip("/")
            (unit_dir / "ci-server-uplink-watch.service").write_text(service.replace(libdir, str(installed)))
            out = subprocess.run([analyze, "verify", "--man=no",
                                  str(unit_dir / "ci-server-uplink-watch.service"),
                                  str(unit_dir / "ci-server-uplink-watch.timer")],
                                 capture_output=True, text=True, cwd=unit_dir)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertNotIn("ci-server-uplink-watch", out.stderr)
        subprocess.run(["bash", str(HERE / "install-uplink-watch.sh"), "uninstall"],
                       check=True, env=env, capture_output=True, text=True)
        self.assertFalse((unit_dir / "ci-server-uplink-watch.service").exists())
        self.assertFalse((dest / libdir.lstrip("/")).exists())

    def test_installer_takes_the_names_from_the_config_and_the_installed_watch_reads_them(self):
        result, dest, env, _ = self.install("install", config={"repositories": ["acme/widgets"], "name_prefix": "acme",
                                                               "names": {"title": "Acme"}})
        self.assertEqual(result.returncode, 0, result.stderr)
        libdir = dest / "usr/local/lib/acme-uplink-watch"
        service = (dest / "etc/systemd/system/ci-server-uplink-watch.service").read_text().splitlines()
        for line in ("ExecStart=/usr/bin/python3 -I /usr/local/lib/acme-uplink-watch/uplink_watch.py run",
                     "StateDirectory=acme-uplink-watch", "EnvironmentFile=-/etc/default/acme-uplink-watch"):
            self.assertIn(line, service)
        self.assertTrue(service[1].startswith("Description=Acme CI uplink watch"))
        self.assertFalse(any("{{" in line or "@LIBDIR@" in line for line in service))
        # The installed copy finds its names beside itself.
        probe = subprocess.run([sys.executable, "-I", "-c",
                                "import sys; sys.path.insert(0, sys.argv[1]); import uplink_watch; print(uplink_watch.DEFAULT_STATE)",
                                str(libdir)], capture_output=True, text=True)
        self.assertEqual(probe.stdout.strip(), "/var/lib/acme-uplink-watch/state.json", probe.stderr)
        uninstalled = subprocess.run(["bash", str(HERE / "install-uplink-watch.sh"), "uninstall"],
                                     env=env, capture_output=True, text=True)
        self.assertEqual(uninstalled.returncode, 0, uninstalled.stderr)
        self.assertFalse(libdir.exists())

    def test_installer_refuses_a_refused_config_before_writing_anything(self):
        result, dest, _, calls = self.install("install", config={"repositories": ["acme/widgets"], "name_prefix": "Not Valid"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid_name_prefix", result.stderr)
        self.assertFalse(dest.exists())
        self.assertFalse(calls.exists())

    def test_a_bad_names_file_beside_the_watch_stops_it(self):
        tmp = Path(tempfile.mkdtemp(prefix="uplink-names-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        for name in ("uplink_watch.py", "ci_names.py"):
            shutil.copy(HERE / name, tmp / name)
        (tmp / "names.json").write_text(json.dumps({"prefix": "acme"}))
        out = subprocess.run([sys.executable, "-I", str(tmp / "uplink_watch.py"), "run", "--dry-run"],
                             capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("invalid_names_file", out.stderr)

if __name__ == "__main__":
    unittest.main()
