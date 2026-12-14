import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
import unittest.mock

import status_page

NOW = 1_800_000_000.0
HOSTILE = '<img src=x onerror=alert(1)> & "quoted"'


def status(**over):
    base = {
        "v": 1,
        "now": NOW,
        "uptime_s": 4000.0,
        "jobs": {"queued": {"small": 5}, "in_progress": {"small": 3, "medium": 1}},
        "vms": {"small.assigned": 4, "small.creating": 2, "medium.assigned": 1, "fast.assigned": 2},
        "idle_runners": {"small": 4, "medium": 1, "large": 0},
        "queue": {
            "small": {"queued": 5, "oldest_s": 42.0, "idle_runners": 4, "unserved": 1, "oldest_unserved_s": 12.5},
            "medium": {"queued": 0, "oldest_s": None, "idle_runners": 1, "unserved": 0, "oldest_unserved_s": None},
            "large": {"queued": 0, "oldest_s": None, "idle_runners": 0, "unserved": 0, "oldest_unserved_s": None},
            "fast": {"queued": 1, "oldest_s": 1.0, "idle_runners": 2, "unserved": 0, "oldest_unserved_s": None},
        },
        "latency_windows": {
            "600": {"count": 4, "p50": 6.0, "p95": 9.0, "max": 9.0},
            "900": {"count": 7, "p50": 7.0, "p95": 14.0, "max": 20.0},
            "86400": {"count": 900, "p50": 5.0, "p95": 12.0, "max": 130.0},
        },
        "admission": {"refusals": {"memory_pressure": 3}, "host": {"mem_available_gib": 120.5, "mem_psi": 1.5, "cpu_psi": 9.0}},
        "reconcile": {"last_at": NOW - 30},
        "fcd": {"slots": {"total": 128, "free": 120, "in_use": 8}},
    }
    base.update(over)
    return base


def timeline(n, **over):
    row = {
        "job_id": n,
        "workflow": "CI",
        "job_name": f"lint {n}",
        "class": "small",
        "conclusion": "success",
        "origin": "warm",
        "vm": "a" * 32,
        "runner": "fc-ci-" + "a" * 32,
        "t": {"done": NOW - 100 + n},
        "span_s": {
            "queued_to_vm_ready": 0.0,
            "vm_ready_to_runner_online": 0.0,
            "runner_online_to_first_step": 3.2,
            "queued_to_first_step": 3.2,
            "first_step_to_done": 125.0,
        },
    }
    row.update(over)
    return row


def guard(**state):
    base = {
        "enabled": True, "at": NOW - 5, "desired": "on", "classes": ["small"], "permission": "ok",
        "reasons": [], "healthy_since": NOW - 900, "restore_at": None, "error": None,
        "routes": {"RUNNER_LINUX_X64_SMALL": '["self-hosted","Linux","X64","ci-runners-small"]', "RUNNER_LINUX_ARM_LARGE": None},
    }  # fmt: skip
    base.update(state)
    return {"state": base, "flips": []}


class FastSizeRenderTests(unittest.TestCase):
    """The fast class at fcd size `fast`: its 2 GiB rows render, and a size fcd does not serve is said."""

    CLASSES = [
        {"name": "small", "labels": ["self-hosted", "Linux", "X64", "ci-runners-small"]},
        {"name": "fast", "labels": ["self-hosted", "Linux", "X64", "ci-runners-fast"], "size": "fast",
         "charge_gib": 1, "peak_default_gib": 1.5},
    ]

    def test_a_fast_size_and_its_fallback_render(self):
        scratch = {"ready": True, "caps_bytes": {"small": 6 << 30}, "vms": 0}
        fallback = {"fast": {"configured": "fast", "serving": "small", "reason": "fcd_does_not_know_size"}}
        row = timeline(1, **{"class": "fast", "shape": {"vcpus": 2, "memory_gib": 2}})
        page = status_page.render(status(classes=self.CLASSES, size_fallbacks=fallback, fcd={"scratch": scratch}), [row], guard())
        self.assertIn("created at a fallback size: fast at small, not fast (fcd_does_not_know_size)", page)
        self.assertEqual(status_page.created_size({"size_fallbacks": fallback}, "fast", status_page.registry({"classes": self.CLASSES})), "small")
        quiet = status_page.render(status(classes=self.CLASSES, size_fallbacks={}), [row], guard())
        self.assertNotIn("fallback size", quiet)
        self.assertEqual(status_page.created_size({}, "fast", status_page.registry({"classes": self.CLASSES})), "fast")


class RenderTests(unittest.TestCase):
    def page(self, **kwargs):
        kwargs.setdefault("timelines", [])
        kwargs.setdefault("guard", guard())
        return status_page.render(kwargs.pop("status", status()), kwargs.pop("timelines"), kwargs.pop("guard"), **kwargs)

    def cells(self, page, heading):
        """The text of every cell of the table after `heading`."""
        section = page.split(f"<h2>{heading}</h2>")[1].split("<h2>")[0]
        return re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", section)

    def test_queue_by_class_vms_by_phase_and_latency_windows(self):
        page = self.page()
        queue = self.cells(page, "Queue by class")
        self.assertEqual(queue[7:14], ["small", "5", "42.0s", "1", "12.5s", "3", "4"])
        self.assertEqual(queue[14:21], ["medium", "0", "-", "0", "-", "1", "1"])
        self.assertEqual(queue[28:35], ["fast", "1", "1.0s", "0", "-", "0", "2"])  # the fast lane has its own row
        vms = self.cells(page, "VMs by phase")
        self.assertEqual(vms[:7], ["class", *status_page.PHASES])
        self.assertEqual(vms[7:14], ["small", "2", "0", "0", "0", "4", "0"])
        self.assertEqual(vms[28:35], ["fast", "0", "0", "0", "0", "2", "0"])
        self.assertIn("8 in use, 120 free of 128", page)
        latency = self.cells(page, "Queued to first step")
        self.assertEqual(latency[5:10], ["10 min", "4", "6.0s", "9.0s", "9.0s"])
        self.assertEqual(latency[10:15], ["15 min", "7", "7.0s", "14.0s", "20.0s"])
        self.assertEqual(latency[15:20], ["24 h", "900", "5.0s", "12.0s", "2m10s"])
        self.assertNotIn("Queued to first step by class", page)  # an older scheduler publishes no class split

    def test_the_queue_is_the_whole_machines_with_several_repositories(self):
        #`queue` is the primary repository's; each other one's is under `repositories`, added in here.
        other = {"small": {"queued": 2, "oldest_s": 90.0, "idle_runners": 1, "unserved": 2, "oldest_unserved_s": 90.0}}
        page = self.page(status=status(repositories={"acme/gadgets": {"queue": other}}))
        queue = self.cells(page, "Queue by class")
        self.assertEqual(queue[7:14], ["small", "7", "90.0s", "3", "90.0s", "3", "5"])
        self.assertEqual(queue[14:21], ["medium", "0", "-", "0", "-", "1", "1"])

    def test_the_wait_of_each_class_is_shown_when_the_scheduler_publishes_it(self):
        empty = {"count": 0, "p50": None, "p90": None, "max": None}
        ten = {"small": {"count": 9, "p50": 3.0, "p90": 8.0, "max": 9.0}, "medium": {"count": 4, "p50": 75.0, "p90": 420.0, "max": 500.0}}
        day = {"small": {"count": 900, "p50": 2.0, "p90": 6.0, "max": 60.0}, "medium": {"count": 300, "p50": 30.0, "p90": 306.0, "max": 900.0}}
        by_class = {key: {kind: windows.get(kind, empty) for kind in status_page.CLASSES}
                    for key, windows in (("600", ten), ("900", ten), ("86400", day))}
        page = status_page.render(status(latency_windows_by_class=by_class), [], None, now=NOW)
        cells = self.cells(page, "Queued to first step by class")
        self.assertEqual(cells[7:14], ["small", "9", "3.0s", "8.0s", "900", "2.0s", "6.0s"])
        self.assertEqual(cells[14:21], ["medium", "4", "75.0s", "7m00s", "300", "30.0s", "5m06s"])
        self.assertEqual(cells[21:28], ["large", "0", "-", "-", "0", "-", "-"])
        self.assertIn("MemAvailable 120.5 GiB", page)
        self.assertIn("memory_pressure 3", page)

    def test_the_fast_reserve_in_use_is_shown_when_the_scheduler_reports_it(self):
        self.assertNotIn("fast reserve", self.page())
        admission = {"refusals": {}, "host": {}, "growth": {"fast_reserve": {"vms": 3, "cap": 4}}}
        self.assertIn("fast reserve 3 of 4 VMs", self.page(status=status(admission=admission)))
        self.assertIn("fast reserve 3 of 4 VMs", self.page(status=status(admission=admission), public=True))
        admission["growth"]["fast_reserve"] = {"vms": 1, "cap": 0}  # a reserve of 0 is off, and says so
        self.assertIn("fast reserve 1 of 0 VMs", self.page(status=status(admission=admission)))

    def test_pending_vms_charged_their_shape_ceiling_are_shown(self):
        self.assertNotIn("shape ceiling", self.page())
        decisions = {"medium": {"signal": "headroom", "pending_shape_ceiling": 2},
                     "small": {"signal": "headroom", "pending_shape_ceiling": 2}}
        for view in ("dynamic", "shadow"):
            admission = {"refusals": {}, "host": {}, view: {"per_class": decisions}}
            for public in (False, True):
                self.assertIn("2 pending VMs with no forecast charged their shape ceiling",
                              self.page(status=status(admission=admission), public=public))
        idle = {"refusals": {}, "host": {}, "dynamic": {"per_class": {"medium": {"pending_shape_ceiling": 0}}}}
        self.assertNotIn("shape ceiling", self.page(status=status(admission=idle)))

    def test_router_counts_waits_and_budget_are_visible_in_both_views_without_ids(self):
        sample = {"n": 3, "p50": 12, "p90": 45}
        router = {"classes": {"medium": {"decisions": {"server": 2, "hosted": 1}, "waits": {
            "server": {"actual": sample, "predicted": sample}}}},
            "hosted_today": {"utc_date": "2026-11-03", "jobs": 7, "cap": 20},
            "hosted_observed_at": NOW - 60}
        for public in (False, True):
            with self.subTest(public=public):
                page = self.page(status=status(router=router), public=public)
                self.assertIn("Router · last hour", page)
                self.assertIn("7 hosted jobs</strong> / cap 20", page)
                self.assertIn("12.0s", page)
                self.assertIn("45.0s", page)
                self.assertIn("60.0s ago", page)
                self.assertIn("completed timelines", page)
        router["hosted_today"]["cap"] = None
        router["hosted_observed_at"] = None
        page = self.page(status=status(router=router))
        self.assertIn("no cap", page)
        self.assertIn("no scorecard sample yet", page)

    def test_the_last_timelines_are_listed_newest_first_with_their_spans(self):
        rows = [timeline(n) for n in range(1, 51)]
        page = self.page(timelines=rows)
        self.assertIn("<h2>Last 50 timelines</h2>", page)
        cells = self.cells(page, "Last 50 timelines")
        first = cells[10:20]  # after the header row
        self.assertEqual(first[1:4], ["small", "CI / lint 50", "warm"])
        self.assertEqual(first[8], "3.2s")
        self.assertEqual(first[9], "2m05s")

    def test_names_that_come_from_pull_requests_are_escaped(self):
        page = self.page(timelines=[timeline(1, job_name=HOSTILE, workflow=HOSTILE, conclusion=HOSTILE)])
        self.assertNotIn("<img", page)
        self.assertNotIn("onerror=alert(1)>", page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt; &amp; &quot;quoted&quot;", page)
        self.assertNotIn("<script", page.lower())

    def test_the_tunnel_view_has_no_job_workflow_runner_or_vm_names(self):
        row = timeline(1, job_name="secret-job", workflow="Secret Workflow")
        full = self.page(timelines=[row])
        self.assertIn("secret-job", full)
        public = self.page(timelines=[row], public=True)
        for hidden in ("secret-job", "Secret Workflow", "fc-ci-", "a" * 32):
            self.assertNotIn(hidden, public)
        self.assertIn("3.2s", public)  # the numbers stay
        self.assertNotIn(">job<", public)
        self.assertIn(">job<", full)

    def scratch(self, **over):
        report = {
            "ready": True, "error": None, "dir": "/run/fcd-scratch", "used_bytes": 5 * (1 << 30), "committed_bytes": 7 * (1 << 30), "vms": 2,
            "total_bytes": 64 * (1 << 30), "free_bytes": 59 * (1 << 30),
            "caps_bytes": {"small": 6 * (1 << 30), "medium": 12 * (1 << 30), "large": 0},
            "counters": {"on": 7, "off": {"available_memory": 3, "memory_pressure": 1}},
            "per_vm": [
                {"vm": "a" * 32, "class": "small", "state": "on", "used_bytes": 1 << 30, "cap_bytes": 6 * (1 << 30)},
                {"vm": "b" * 32, "class": "medium", "state": "on", "used_bytes": 4 * (1 << 30), "cap_bytes": 12 * (1 << 30)},
                {"vm": "c" * 32, "class": "small", "state": "off:available_memory", "used_bytes": 0, "cap_bytes": 0},
            ],
        }  # fmt: skip
        report.update(over)
        growth = {"scratch": {"classes": ["medium", "small"], "expected_gib": {"small": 3.0, "medium": 5.0, "large": 8.0, "fast": 1.0}}}
        return status(fcd={"slots": {"total": 128, "free": 120, "in_use": 8}, "scratch": report},
                      admission={"refusals": {}, "host": {}, "growth": growth})

    def test_a_server_without_scratch_has_no_scratch_section(self):
        self.assertNotIn("RAM scratch", self.page())
        self.assertNotIn("RAM scratch", self.page(status=status(fcd={"slots": {}, "scratch": {}})))

    def test_scratch_shows_the_total_the_classes_and_each_vms_use(self):
        page = self.page(status=self.scratch())
        self.assertIn("<h2>RAM scratch</h2>", page)
        self.assertIn("5.0 GiB in use of 64.0 GiB (free 59.0 GiB, 7.0 GiB charged to the VMs that have it)", page)
        self.assertIn("2 VMs with scratch", page)
        self.assertIn("started on: 7", page)
        self.assertIn("available_memory 3, memory_pressure 1", page)  # why the rest started without it
        classes = self.cells(page, "RAM scratch")
        self.assertEqual(classes[:3], ["class", "drive", "expected use"])
        self.assertEqual(classes[3:6], ["small", "6.0 GiB", "3.0 GiB"])
        self.assertEqual(classes[6:9], ["medium", "12.0 GiB", "5.0 GiB"])
        self.assertEqual(classes[9:12], ["large", "off", "8.0 GiB"])
        self.assertEqual(classes[12:15], ["fast", "6.0 GiB", "1.0 GiB"])  # the fast lane's VMs are small ones: the small drive
        vms = classes[15:]
        self.assertEqual(vms[:5], ["vm", "class", "state", "in use", "drive"])
        self.assertEqual(vms[5:10], ["bbbbbbbb", "medium", "on", "4.0 GiB", "12.0 GiB"])  # the most in use first
        self.assertEqual(vms[15:20], ["cccccccc", "small", "off:available_memory", "0.0 GiB", "0.0 GiB"])

    def test_the_tunnel_view_has_the_numbers_and_no_vm_ids(self):
        page = self.page(status=self.scratch(), public=True)
        self.assertIn("5.0 GiB in use of 64.0 GiB", page)
        for hidden in ("a" * 8, "b" * 8, "c" * 8):
            self.assertNotIn(hidden, page)
        self.assertNotIn(">vm<", page)
        self.assertIn(">in use<", page)

    def test_a_tmpfs_that_is_not_there_says_so_and_escapes_its_reason(self):
        page = self.page(status=self.scratch(ready=False, error=HOSTILE, total_bytes=None, free_bytes=None, per_vm=[]))
        self.assertIn("unavailable", page)
        self.assertNotIn("<img", page)
        self.assertIn("&lt;img", page)
        self.assertIn("of - (free -,", page)

    def test_a_page_is_self_contained_and_refreshes(self):
        page = self.page()
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertIn('http-equiv="refresh"', page)
        self.assertNotIn("<script", page)
        self.assertNotIn("src=", page)
        self.assertNotIn("http://", page.replace("http-equiv", ""))

    def test_an_empty_scheduler_renders(self):
        page = status_page.render({}, [], {"state": None, "flips": []})
        self.assertIn("Queue by class", page)
        self.assertIn("Last 0 timelines", page)


def systemctl(states, returncode=0):
    """A stand-in for subprocess.run answering `systemctl show` with {unit name: (LoadState, ActiveState)}; it records
    each command it was given."""
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        blocks = [f"Id=ci-hostcache@{name}.service\nLoadState={load}\nActiveState={active}"
                  for name, (load, active) in states.items()]
        return unittest.mock.Mock(returncode=returncode, stdout="\n\n".join(blocks) + "\n")

    run.calls = calls
    return run


ALL_ACTIVE = {name: ("loaded", "active") for name in status_page.HOSTCACHE_UNITS}
NONE_INSTALLED = {name: ("not-found", "inactive") for name in status_page.HOSTCACHE_UNITS}


class HostcacheTests(unittest.TestCase):
    """A failed ci-hostcache@ unit (a git mirror was once down 36 hours unseen) is on the page and in /status.json."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.libexec, self.own = Path(tmp.name) / "libexec", Path(tmp.name) / "ci_runtime_config.py"
        self.own.write_text("current\n")

    def read(self, states, **kwargs):
        return status_page.read_hostcache(libexec=str(self.libexec), own_config=self.own, run=systemctl(states), **kwargs)

    def section(self, hostcache, public=False):
        page = status_page.render(status(hostcache=hostcache), [], guard(), public=public)
        self.assertNotIn("<script", page)
        return page.split("<strong>Host cache</strong>")[1].split("<strong>")[0].split("<h2>")[0] if hostcache else page

    def install(self, text="current\n"):
        self.libexec.mkdir(exist_ok=True)
        (self.libexec / "ci_runtime_config.py").write_text(text)

    def test_a_failed_git_mirror_is_a_red_banner_naming_the_unit(self):
        self.install()
        hostcache = self.read({**ALL_ACTIVE, "gitmirror": ("loaded", "failed")})
        self.assertEqual(hostcache, {"units": {"gitmirror": "failed", "actions_cache": "active", "cacheproxy": "active",
                                               "turbo": "active"}, "config": "same"})
        for public in (False, True):
            with self.subTest(public=public):
                section = self.section(hostcache, public)
                self.assertTrue(status_page.render(status(hostcache=hostcache), [], guard(), public=public)
                                .count('<div class="banner bad"><strong>Host cache</strong>: failed: <code>ci-hostcache@gitmirror</code>'), 1)
                self.assertIn('<span class="bad">failed: guests fetch from GitHub instead</span>', section)

    def test_every_unit_active_and_the_copies_matching_alerts_nothing(self):
        self.install()
        hostcache = self.read(ALL_ACTIVE)
        self.assertEqual(hostcache["config"], "same")
        section = self.section(hostcache)
        self.assertTrue(section.startswith(": all services active."), section)
        self.assertEqual(section.count('<span class="ok">active</span>'), 4)
        self.assertNotIn('class="bad"', section)
        self.assertNotIn('class="warn"', section)
        self.assertIn('<div class="banner ok"><strong>Host cache</strong>', status_page.render(status(hostcache=hostcache), [], guard()))

    def test_a_host_without_hostcache_shows_one_quiet_line_and_no_error(self):
        hostcache = self.read(NONE_INSTALLED)  # no libexec directory either
        self.assertEqual(hostcache, {"units": {name: "not_installed" for name in status_page.HOSTCACHE_UNITS}, "config": None})
        page = status_page.render(status(hostcache=hostcache), [], guard())
        self.assertIn('<p class="muted"><strong>Host cache</strong>: not installed on this host;', page)
        self.assertNotIn("banner bad\"><strong>Host cache", page)
        self.assertNotIn("banner warn\"><strong>Host cache", page)
        # A scheduler that publishes nothing (older, or another page's caller) adds nothing.
        self.assertNotIn("Host cache", status_page.render(status(), [], guard()))

    def test_each_unit_state_reads_distinctly(self):
        self.install()
        hostcache = self.read({"gitmirror": ("loaded", "failed"), "actions_cache": ("loaded", "active"),
                               "cacheproxy": ("loaded", "inactive"), "turbo": ("not-found", "inactive")})
        self.assertEqual(hostcache["units"], {"gitmirror": "failed", "actions_cache": "active", "cacheproxy": "inactive",
                                              "turbo": "not_installed"})
        section = self.section(hostcache)
        cells = re.findall(r'<td class="left"><code>ci-hostcache@(\w+)</code></td><td class="left">(.*?)</td>', section)
        self.assertEqual(cells, [
            ("gitmirror", '<span class="bad">failed: guests fetch from GitHub instead</span>'),
            ("actions_cache", '<span class="ok">active</span>'),
            ("cacheproxy", '<span class="warn">inactive: stopped, guests fetch from GitHub instead</span>'),
            ("turbo", '<span class="muted">not installed</span>'),
        ])
        # Only stopped units (no failure): a warning naming them.
        quiet = {**hostcache, "units": {**hostcache["units"], "gitmirror": "active"}}
        self.assertIn('<div class="banner warn"><strong>Host cache</strong>: not running: <code>ci-hostcache@cacheproxy</code>',
                      status_page.render(status(hostcache=quiet), [], guard()))

    def test_a_drifted_config_copy_is_a_warning_even_with_every_unit_active(self):
        self.install("stale\n")
        hostcache = self.read(ALL_ACTIVE)
        self.assertEqual(hostcache["config"], "differs")
        page = status_page.render(status(hostcache=hostcache), [], guard())
        self.assertIn('<div class="banner warn"><strong>Host cache</strong>: all services active. The git mirror', page)
        self.assertIn("<code>hostcache/install-hostcache.sh</code> as root", page)

    def test_systemctl_that_cannot_answer_reads_unknown_and_the_states_are_escaped(self):
        def broken(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

        for run in (broken, systemctl(ALL_ACTIVE, returncode=1)):
            with self.subTest(run=run):
                hostcache = status_page.read_hostcache(libexec=str(self.libexec), own_config=self.own, run=run)
                self.assertEqual(hostcache, {"units": {name: "unknown" for name in status_page.HOSTCACHE_UNITS}, "config": None})
                self.assertIn('<div class="banner warn"><strong>Host cache</strong>: not running:', status_page.render(status(hostcache=hostcache), [], guard()))
        page = status_page.render(status(hostcache={"units": {HOSTILE: HOSTILE}, "config": None}), [], guard())
        self.assertNotIn("<img", page)
        self.assertIn(status_page.esc(HOSTILE), page)

    def test_a_unit_or_state_off_the_list_is_never_passed_through(self):
        # systemd answering a unit nobody asked for, or a state the page does not know: neither reaches /status.json.
        run = systemctl({**ALL_ACTIVE, "gitmirror": ("loaded", "maintenance"), "turbo": ("loaded", "<b>x</b>"),
                         "evil": ("loaded", "failed")})
        hostcache = status_page.read_hostcache(libexec=str(self.libexec), own_config=self.own, run=run)
        self.assertEqual(hostcache["units"], {"gitmirror": "unknown", "actions_cache": "active", "cacheproxy": "active",
                                              "turbo": "unknown"})
        page = status_page.render(status(hostcache=hostcache), [], guard())
        self.assertNotIn("evil", page)
        self.assertNotIn("<b>x</b>", page)
        self.assertIn('<div class="banner warn"><strong>Host cache</strong>: not running: <code>ci-hostcache@gitmirror</code>, '
                      '<code>ci-hostcache@turbo</code>', page)

    def test_the_scheduler_publishes_it_in_status_json_beside_its_own_view(self):
        import scheduler  # the listener's /status.json is scheduler.listener_status over status_page.Cached(read_hostcache)

        run = systemctl({**ALL_ACTIVE, "gitmirror": ("loaded", "failed")})
        hostcache = status_page.Cached(lambda: status_page.read_hostcache(libexec=str(self.libexec), own_config=self.own, run=run))
        view = status()
        served = scheduler.listener_status(view, hostcache)
        self.assertEqual({k: v for k, v in served.items() if k != "hostcache"}, view)
        self.assertEqual(served["hostcache"]["units"]["gitmirror"], "failed")
        scheduler.listener_status(view, hostcache)
        self.assertEqual(len(run.calls), 1)  # read at most once per page refresh

    def test_the_read_asks_systemd_only_and_read_only(self):
        run = systemctl(ALL_ACTIVE)
        status_page.read_hostcache(libexec=str(self.libexec), own_config=self.own, run=run)
        self.assertEqual(run.calls, [["systemctl", "show", "--property=Id,LoadState,ActiveState", "--",
                                      *(f"ci-hostcache@{name}.service" for name in status_page.HOSTCACHE_UNITS)]])


class CachedTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.renders = 0

    def render(self):
        self.renders += 1
        return f"page {self.renders}"

    def cached(self, render=None):
        return status_page.Cached(render or self.render, ttl=10, clock=lambda: self.now)

    def test_a_page_is_rendered_once_per_refresh_however_often_it_is_asked_for(self):
        page = self.cached()
        self.assertEqual([page() for _ in range(500)], ["page 1"] * 500)
        self.now += 9.9
        self.assertEqual(page(), "page 1")
        self.now += 0.1  # ten seconds old
        self.assertEqual((page(), page()), ("page 2", "page 2"))
        self.assertEqual(self.renders, 2)

    def test_the_default_lifetime_is_the_pages_own_refresh(self):
        self.assertEqual(status_page.Cached(self.render).ttl, status_page.REFRESH_S)

    def test_a_failed_rendering_is_not_kept_and_is_tried_again(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise TimeoutError("scheduler busy")
            return "page"

        page = self.cached(flaky)
        with self.assertRaises(TimeoutError):
            page()
        self.assertEqual(page(), "page")
        self.assertEqual(len(calls), 2)

    def test_concurrent_callers_share_one_rendering(self):
        import threading

        started, release, results = threading.Event(), threading.Event(), []

        def slow():
            self.renders += 1
            started.set()
            release.wait(10)
            return "page"

        page = self.cached(slow)
        threads = [threading.Thread(target=lambda: results.append(page())) for _ in range(8)]
        for thread in threads:
            thread.start()
        started.wait(10)
        release.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual((results, self.renders), (["page"] * 8, 1))


class PublicErrorTests(unittest.TestCase):
    SECRET = "[Errno 2] No such file or directory: '/home/codepress/ci-server/guard/fixture-token'"

    def page(self, public, **state):
        return status_page.render(
            status(), [], guard(error=self.SECRET, **state), public=public
        )

    def test_the_public_view_shows_the_class_of_the_error_and_never_its_text(self):
        for state, shown in (
            ({"permission": "error"}, "last error: error"),
            ({"permission": "forbidden"}, "last error: forbidden"),
            ({"permission": "ok"}, "last error: write_incomplete"),
        ):
            page = self.page(True, **state)
            self.assertIn(shown, page, state)
            self.assertNotIn("/home/codepress", page)
            self.assertNotIn("No such file", page)
            self.assertNotIn("Errno", page)

    def test_the_local_view_keeps_the_full_text_for_the_operator(self):
        page = self.page(False, permission="error")
        self.assertIn("No such file or directory", page)
        self.assertIn("/home/codepress/ci-server/guard/fixture-token", page)

    def test_failed_flips_never_print_their_error_text_to_anyone(self):
        flip = {"t": NOW, "direction": "on", "ok": False, "reasons": [], "changed": {}, "error": self.SECRET}
        for public in (True, False):
            page = status_page.render(status(), [], {"state": guard()["state"], "flips": [flip]}, public=public)
            self.assertNotIn("No such file", page)


class GuardBannerTests(unittest.TestCase):
    def banner(self, state, now=NOW, flips=None):
        g = {"state": state, "flips": flips or []} if state is not None else {"state": None, "flips": []}
        section = status_page.guard_section(g, now)
        return re.sub(r"<[^>]+>", "", section)

    def test_each_guard_state_is_said_plainly(self):
        self.assertIn("no state yet", self.banner(None))
        self.assertIn("disabled", self.banner(guard(enabled=False)["state"]))
        self.assertIn("routes ON: small", self.banner(guard()["state"]))
        self.assertIn("routes OFF", self.banner(guard(desired="off", reasons=["fcd_unreachable"])["state"]))
        self.assertIn("fcd_unreachable", self.banner(guard(desired="off", reasons=["fcd_unreachable"])["state"]))
        self.assertIn("waiting for the first healthy window", self.banner(guard(desired=None)["state"]))
        self.assertIn("not running", self.banner(guard(at=NOW - 600)["state"]))
        self.assertIn("cannot write variables (forbidden)", self.banner(guard(permission="forbidden")["state"]))
        held = {"status": "active", "reason": "imgswap", "expires_at": NOW + 600}
        self.assertIn("maintenance hold (imgswap) until", self.banner(guard(maintenance_hold=held)["state"]))
        self.assertIn("routes ON: small", self.banner(guard(maintenance_hold={**held, "status": "expired"})["state"]))

    def test_a_low_root_free_warning_is_shown_on_a_healthy_server_and_nothing_without_one(self):
        section = status_page.guard_section(guard(warnings=["root_free_low:420.3GB:warn=476.5GB"]), NOW)
        text = re.sub(r"<[^>]+>", "", section)
        self.assertIn("routes ON: small", text)
        self.assertIn("warning, no route change: root_free_low:420.3GB:warn=476.5GB", text)
        self.assertIn('class="banner warn"', section)
        section = status_page.guard_section(guard(warnings=[]), NOW)
        self.assertNotIn("warning", re.sub(r"<[^>]+>", "", section))
        self.assertIn('class="banner ok"', section)

    def test_the_wait_for_the_routes_to_return_is_shown(self):
        text = self.banner(guard(desired="off", restore_at=NOW + 300)["state"])
        self.assertIn("routes return in 5m00s", text)

    def test_a_full_class_is_said_to_be_full_and_not_unhealthy(self):
        state = guard(
            classes=["small", "medium"], spilled={"medium": "queued_unserved:medium:99s"}, capacity_restore_s=120.0
        )["state"]
        section = status_page.guard_section({"state": state, "flips": []}, NOW)
        text = re.sub(r"<[^>]+>", "", section)
        self.assertIn("routes ON: small · medium on Blacksmith while the server is full", text)
        self.assertIn("full, not unhealthy: medium (queued_unserved:medium:99s)", text)
        self.assertIn("back after 2m00s with no job waiting and no refusal for room", text)
        self.assertNotIn("unhealthy:", text.replace("not unhealthy:", ""))  # nothing is unhealthy
        self.assertIn('class="banner warn"', section)

    def test_a_full_class_that_keeps_its_routes_is_said_to_wait_on_the_server(self):
        state = guard(classes=["small", "medium"], full={"medium": "queued_unserved:medium:400s:disk_write"})["state"]
        section = status_page.guard_section({"state": state, "flips": []}, NOW)
        text = re.sub(r"<[^>]+>", "", section)
        self.assertIn("routes ON: small, medium", text)
        self.assertIn("full, jobs wait on the server: medium (queued_unserved:medium:400s:disk_write)", text)
        self.assertNotIn("on Blacksmith", text)

    def test_a_capacity_flip_names_the_classes_it_moved(self):
        flips = [
            {"t": NOW - 60, "direction": "off", "ok": True, "reasons": ["queued_unserved:medium:99s"], "classes": ["medium"], "changed": {}},
            {"t": NOW - 600, "direction": "off", "ok": True, "reasons": ["fcd_unreachable"], "changed": {}},
        ]  # fmt: skip
        section = re.sub(r"<[^>]+>", "", status_page.guard_section({"state": guard()["state"], "flips": flips}, NOW))
        self.assertIn("off (medium)", section)
        self.assertEqual(section.count("off ("), 1)  # a health flip moves every route and says so by saying nothing

    def test_routes_show_their_values_and_unset_ones_as_unset(self):
        section = status_page.guard_section(guard(), NOW)
        self.assertIn("RUNNER_LINUX_ARM_LARGE", section)
        self.assertIn("unset", section)
        self.assertIn("ci-runners-small", section)

    def test_the_last_flips_are_listed_newest_first(self):
        flips = [
            {"t": NOW - 600, "direction": "off", "ok": True, "reasons": ["fcd_unreachable"], "changed": {"RUNNER_LINUX_X64_SMALL": ["x", None]}},
            {"t": NOW - 10, "direction": "on", "ok": False, "reasons": [], "changed": {}},
        ]  # fmt: skip
        section = status_page.guard_section({"state": guard()["state"], "flips": flips}, NOW)
        self.assertLess(section.index(status_page.clock(NOW - 10)), section.index(status_page.clock(NOW - 600)))
        self.assertIn("failed", section)
        self.assertIn("RUNNER_LINUX_X64_SMALL", section)


class ReadGuardTests(unittest.TestCase):
    def test_nothing_there_is_nothing_to_show(self):
        with tempfile.TemporaryDirectory(prefix="page-test-") as tmp:
            self.assertEqual(status_page.read_guard(tmp), {"state": None, "flips": []})

    def test_state_and_the_last_flips_survive_a_torn_line(self):
        with tempfile.TemporaryDirectory(prefix="page-test-") as tmp:
            directory = Path(tmp) / "guard"
            directory.mkdir()
            (directory / "state.json").write_text(json.dumps({"desired": "on"}))
            lines = [json.dumps({"n": n}) for n in range(30)]
            (directory / "flips.jsonl").write_text("\n".join(lines) + '\n{"torn')
            result = status_page.read_guard(tmp)
        self.assertEqual(result["state"], {"desired": "on"})
        self.assertEqual([f["n"] for f in result["flips"]], list(range(20, 30)))


class ReadScorecardTests(unittest.TestCase):
    def test_no_configured_path_reads_nothing_and_a_configured_one_is_read(self):
        self.assertIsNone(status_page.read_scorecard(None))
        with tempfile.TemporaryDirectory(prefix="page-test-") as tmp:
            path = Path(tmp) / "card.json"
            self.assertIsNone(status_page.read_scorecard(path))  # configured, not written yet
            path.write_text(json.dumps({"generated_at": NOW}))
            self.assertEqual(status_page.read_scorecard(path), {"generated_at": NOW})
            self.assertEqual(status_page.read_scorecard(str(path)), {"generated_at": NOW})
            path.write_text("[1]")
            self.assertIsNone(status_page.read_scorecard(path))


def refresh(**over):
    base = {
        "schema": 1, "state": "done", "result": "built", "reason_class": "built", "updated_at": NOW - 600, "window": "04:00-10:00",
        "reason": "installed 20261024-1 from 1234567890; verified, postcheck passed",
        "serving": {"build": "20261024-1", "commit": "1234567890abcdef", "manifest_sha256": "ab" * 32, "installed_at": NOW - 900},
        "drift": [{"input": "pnpm-lock.yaml", "label": "lockfile", "serving": "cd" * 32, "current": "ef" * 32}],
        "run": {"started_at": NOW - 7000, "finished_at": NOW - 600},
    }  # fmt: skip
    base.update(over)
    return {"status": base, "history": [{"run": {"started_at": NOW - 90000}, "result": "no_change", "reason_class": "no_change", "reason": "no baked input differs"}]}


class ImageRefreshTests(unittest.TestCase):
    def page(self, data, public=False):
        return status_page.render(status(), [], guard(), public=public, refresh=data)

    def section(self, data, public=False):
        return re.sub(r"<[^>]+>", " ", status_page.refresh_section(data, NOW, public))

    def test_no_result_yet_is_said(self):
        self.assertIn("no result yet", self.section({"status": None, "history": []}))
        self.assertIn("no result yet", self.section(None))

    def test_a_good_night_shows_the_new_build_and_what_differed(self):
        text = self.section(refresh())
        self.assertIn("rebuilt and installed 20261024-1", text)
        self.assertIn("lockfile", text)
        self.assertIn("cdcdcdcdcdcd", text)
        self.assertIn("efefefefefef", text)
        self.assertIn("1234567890ab", text)
        self.assertIn('banner ok', status_page.refresh_section(refresh(), NOW))

    def test_an_input_is_named_once_when_its_label_is_its_name(self):
        data = refresh(drift=[{"input": "guest-setup.sh", "label": "guest-setup.sh", "serving": "a" * 64, "current": "b" * 64},
                              {"input": "firecracker_image.py", "label": "builder source", "serving": "a" * 64, "current": "b" * 64}])
        section = status_page.refresh_section(data, NOW)
        self.assertEqual(section.count("guest-setup.sh"), 1)
        self.assertIn("builder source", section)
        self.assertIn("firecracker_image.py", section)

    def test_each_outcome_has_its_own_level(self):
        for over, level in (
            ({"result": "no_change", "reason_class": "no_change"}, "ok"),
            ({"result": "deferred", "reason_class": "io_busy", "reason": "busy"}, "warn"),
            ({"result": "failed", "reason_class": "verify_image_failed", "reason": "verify-image failed"}, "bad"),
            ({"result": "rolled_back", "reason_class": "install_failed"}, "bad"),
            ({"result": "rollback_failed", "reason_class": "rollback_failed"}, "bad"),
            ({"state": "running", "result": None, "phase": "snapshots"}, "warn"),
        ):
            self.assertIn("banner " + level, status_page.refresh_section(refresh(**over), NOW), over)

    def test_the_tier_that_triggered_the_run_is_reported(self):
        for tier, words in (("toolchain", "toolchain or builder inputs"), ("lockfile", "lockfile or workspace file only")):
            data = refresh(tier=tier, bake_age_days=9.25, drift=[{"input": "guest-setup.sh", "label": "guest-setup.sh", "tier": tier, "serving": "a" * 64, "current": "b" * 64}])
            for public in (False, True):
                text = self.section(data, public)
                self.assertIn("triggered by " + words, text, (tier, public))
                self.assertIn("baked 9.2 days ago", text)
        self.assertIn("toolchain", self.section(refresh(tier="toolchain", bake_age_days=1)), "the drift table has a tier column")
        self.assertNotIn("triggered by", self.section(refresh(tier=None)), "a night with nothing differing has no tier")

    def test_a_young_bake_waiting_for_the_lockfile_age_is_a_deferral_not_a_failure(self):
        data = refresh(result="deferred", reason_class="lockfile_young", tier="lockfile", bake_age_days=3.0, reason="only the lockfile or workspace file differs")
        banner = status_page.refresh_section(data, NOW)
        self.assertIn("banner warn", banner)
        self.assertIn("the last bake is young; waiting", banner)

    def test_a_failure_says_what_failed_and_that_nothing_was_installed(self):
        data = refresh(result="failed", reason_class="verify_image_failed", reason="verify-image failed; the serving snapshots are unchanged (6369): FAIL service-image redis:7")
        text = self.section(data)
        self.assertIn("verify-image failed; nothing installed", text)
        self.assertIn("FAIL service-image redis:7", text)

    def test_a_running_build_names_its_phase(self):
        self.assertIn("running: snapshots", self.section(refresh(state="running", result=None, phase="snapshots")))

    def test_a_status_that_stopped_updating_is_called_stuck_or_stale(self):
        self.assertIn("stuck", self.section(refresh(state="running", result=None, phase="install", updated_at=NOW - 40 * 3600)))
        self.assertIn("the nightly timer may be off", self.section(refresh(updated_at=NOW - 40 * 3600)))

    def test_the_tunnel_view_has_classes_only(self):
        data = refresh(result="failed", reason_class="verify_image_failed", reason="FAIL under /var/lib/codepress-firecracker-native-20261024-1/native/rootfs.ext4")
        text = self.section(data, public=True)
        self.assertIn("verify-image failed; nothing installed", text)
        for private in ("/var/lib", "rootfs.ext4", "1234567890ab", "cdcdcdcdcdcd", "efefefefefef"):
            self.assertNotIn(private, text)
        self.assertIn("1 baked input(s) differed", text)
        self.assertIn("20261024-1", text)

    def test_text_that_came_from_a_log_is_escaped(self):
        page = self.page(refresh(result="failed", reason_class="build_failed", reason=HOSTILE))
        self.assertNotIn("<img", page)
        self.assertIn("&lt;img", page)

    def test_the_section_sits_beside_the_scorecard_and_both_survive_the_tunnel_view(self):
        page = status_page.render(status(), [], guard(), now=NOW, refresh=refresh(), scorecard=None,
                                  scorecard_configured=True)
        self.assertIn("<h2>Image refresh</h2>", page)
        self.assertIn("no scorecard yet", page)
        # No scorecard configured (config.json has no scorecard.path): the private page has no such section at all.
        unset = status_page.render(status(), [], guard(), now=NOW, refresh=refresh())
        self.assertIn("<h2>Image refresh</h2>", unset)
        self.assertNotIn("scorecard", unset.lower())
        self.assertLess(page.index("<h2>Image refresh</h2>"), page.index("<h2>Last 0 timelines</h2>"))
        public = status_page.render(status(), [], guard(), public=True, now=NOW, refresh=refresh())
        self.assertIn("<h2>Image refresh</h2>", public)
        self.assertNotIn("scorecard", public.lower())

    def test_the_page_carries_the_section_and_stays_script_free(self):
        page = self.page(refresh())
        self.assertIn("<h2>Image refresh</h2>", page)
        self.assertNotIn("<script", page)
        self.assertIn("Last nights", page)


class ReadImageRefreshTests(unittest.TestCase):
    def test_nothing_there_is_nothing_to_show(self):
        with tempfile.TemporaryDirectory(prefix="page-test-") as tmp:
            self.assertEqual(status_page.read_image_refresh(tmp), {"status": None, "history": []})

    def test_status_and_the_last_nights_survive_a_torn_line(self):
        with tempfile.TemporaryDirectory(prefix="page-test-") as tmp:
            (Path(tmp) / "status.json").write_text(json.dumps({"state": "done"}))
            (Path(tmp) / "history.jsonl").write_text("\n".join(json.dumps({"n": n}) for n in range(10)) + '\n{"torn')
            result = status_page.read_image_refresh(tmp)
        self.assertEqual(result["status"], {"state": "done"})
        self.assertEqual([h["n"] for h in result["history"]], list(range(4, 10)))

    def test_the_directory_can_be_moved_by_the_environment(self):
        with tempfile.TemporaryDirectory(prefix="page-test-") as tmp:
            (Path(tmp) / "status.json").write_text(json.dumps({"state": "running"}))
            with unittest.mock.patch.dict("os.environ", {"CI_IMAGE_REFRESH_DIR": tmp}):
                self.assertEqual(status_page.read_image_refresh()["status"], {"state": "running"})


class FormatTests(unittest.TestCase):
    def test_durations_and_times(self):
        self.assertEqual(
            [status_page.seconds(v) for v in (None, 0.04, 99.94, 100, 3725, 400_000)],
            ["-", "0.0s", "99.9s", "1m40s", "62m05s", "111h06m"],
        )
        self.assertEqual(status_page.clock(0), "-")
        self.assertEqual(status_page.clock(NOW), "08:00:00Z")


if __name__ == "__main__":
    unittest.main()
