"""Offline tests for snapshot_residency.py against synthetic memory files; no debugfs, KVM or snapshot needed."""
import contextlib
import importlib.util
import io
from pathlib import Path
import random
import tempfile
import types
import unittest

SPEC = importlib.util.spec_from_file_location("snapshot_residency", Path(__file__).with_name("snapshot_residency.py"))
residency = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(residency)
PAGE = residency.PAGE


def pages(seed, count):
    """`count` distinct non-zero pages, the same for the same seed."""
    rng = random.Random(seed)
    return [bytes([1 + rng.randrange(255)]) + rng.randbytes(PAGE - 1) for _ in range(count)]


AGENT = importlib.util.spec_from_file_location("fc_guest", Path(__file__).with_name("firecracker_guest_agent.py"))
agent = importlib.util.module_from_spec(AGENT)
AGENT.loader.exec_module(agent)


class CoverageTests(unittest.TestCase):
    """What the agent warms and what this tool measures are two lists; they must not drift apart."""

    # Warmed but deliberately not measured: the certificate store (hundreds of small files), the run scripts, openssl.cnf.
    NOT_MEASURED_TREES = {"/etc/ssl/certs"}
    NOT_MEASURED_FILES = {"/opt/runner/run.sh", "/opt/runner/run-helper.sh.template", "/opt/runner/safe_sleep.sh", "/usr/lib/ssl/openssl.cnf"}

    def group(self, name):
        return set(dict(residency.GROUPS)[name])

    def test_every_warmed_tree_is_measured_or_named_as_left_out(self):
        self.assertEqual(set(agent.RUNNER_WARM["trees"]) - self.NOT_MEASURED_TREES, self.group("runner"))

    def test_every_warmed_library_pattern_is_measured(self):
        directory = agent.RUNNER_WARM["library_dir"]
        self.assertEqual({directory + "/" + pattern for pattern in agent.RUNNER_WARM["libraries"]}, self.group("libraries"))

    def test_every_warmed_file_is_named_as_left_out(self):
        self.assertEqual(set(agent.RUNNER_WARM["files"]), self.NOT_MEASURED_FILES)

    def test_the_control_group_is_not_something_the_agent_warms(self):
        warmed = {directory for directory in agent.RUNNER_WARM["trees"]} | set(agent.RUNNER_WARM["files"])
        self.assertTrue(self.group("control").isdisjoint(warmed))


class ResidencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="residency-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def file(self, name, content):
        path = self.root / name
        path.write_bytes(content)
        return path

    def memory(self, chunks):
        return self.file("memory", b"".join(chunks))

    def test_a_cached_file_is_resident_wherever_its_pages_sit_and_an_unread_one_is_not(self):
        cached, unread = pages("cached", 6), pages("unread", 5)
        memory = self.memory([bytes(PAGE), cached[3], cached[0], bytes(PAGE) * 2, *cached[1:3], *cached[4:], pages("other", 1)[0]])
        report = residency.residency(memory, {"runner": [self.file("a.dll", b"".join(cached)), self.file("b.dll", b"".join(unread))]})
        self.assertEqual(report["runner"], {"files": 2, "pages": 11, "resident": 6})

    def test_half_a_file_is_half_resident(self):
        data = pages("half", 8)
        report = residency.residency(self.memory(data[:4] + [bytes(PAGE)] * 4), {"runner": [self.file("a.dll", b"".join(data))]})
        self.assertEqual((report["runner"]["pages"], report["runner"]["resident"]), (8, 4))

    def test_zero_pages_a_short_tail_and_pages_that_only_share_a_prefix_never_count(self):
        data = pages("prefix", 3)
        lookalike = data[0][:residency.PREFIX] + bytes(PAGE - residency.PREFIX)  # same first bytes, different page
        padded = b"".join(data) + bytes(PAGE) + b"tail shorter than a page"
        memory = self.memory([lookalike, bytes(PAGE), data[1]])
        report = residency.residency(memory, {"runner": [self.file("a.dll", padded)]})
        # Three pages count (the zero page and the short tail do not), and only data[1] is in memory.
        self.assertEqual((report["runner"]["pages"], report["runner"]["resident"]), (3, 1))

    def test_a_file_with_no_whole_page_and_an_empty_memory_are_zero_not_an_error(self):
        report = residency.residency(self.memory([]), {"runner": [self.file("tiny", b"abc")]})
        self.assertEqual(report["runner"], {"files": 1, "pages": 0, "resident": 0})

    def test_the_same_page_in_two_files_is_counted_for_each(self):
        shared = pages("shared", 2)
        files = [self.file("one.dll", b"".join(shared)), self.file("two.dll", b"".join(shared))]
        report = residency.residency(self.memory(shared), {"runner": files})
        self.assertEqual((report["runner"]["pages"], report["runner"]["resident"]), (4, 4))

    def test_guest_paths_are_globbed_from_debugfs_listing_in_the_last_component_only(self):
        listing = "/12/100644/0/0/libicuuc.so.74/2090/\n/13/120777/0/0/libicuuc.so.74.2/22/\n/14/100644/0/0/libother.so.1/5/\n"
        run = lambda argv, **kwargs: types.SimpleNamespace(stdout=listing)
        self.assertEqual(residency.glob_guest("disk", "/usr/lib/libicuuc.so.*", run),
                         ["/usr/lib/libicuuc.so.74", "/usr/lib/libicuuc.so.74.2"])
        self.assertEqual(residency.glob_guest("disk", "/usr/lib/libssl.so.3", run), ["/usr/lib/libssl.so.3"])

    def test_render_marks_only_the_groups_that_are_below_the_bar_and_never_the_control(self):
        report = {"runner": {"files": 3, "pages": 1000, "resident": 0}, "libraries": {"files": 2, "pages": 100, "resident": 100},
                  "control": {"files": 1, "pages": 10, "resident": 0}}
        text = residency.render("/snap", report, 90.0)
        self.assertIn("BELOW 90%", [line for line in text.splitlines() if "runner" in line][0])
        self.assertNotIn("BELOW", [line for line in text.splitlines() if "libraries" in line][0])
        self.assertNotIn("BELOW", [line for line in text.splitlines() if "control" in line][0])


class FakeDebugfs:
    """Answers the three debugfs requests snapshot_residency makes, from a dict of guest path -> bytes."""

    def __init__(self, guest):
        self.guest, self.requests = guest, []

    def __call__(self, argv, **kwargs):
        request = argv[argv.index("-R") + 1]
        self.requests.append(request)
        verb, *args = request.split()
        out = ""
        if verb == "ls":
            directory = args[-1].rstrip("/") + "/"
            names = sorted({path[len(directory):].split("/")[0] for path in self.guest if path.startswith(directory)})
            out = "".join(f"/{i}/100644/0/0/{name}/1/\n" for i, name in enumerate(names, 12))
        elif verb == "rdump":
            source, destination = args[0].rstrip("/"), Path(args[1])
            for path, data in self.guest.items():
                if path.startswith(source + "/"):
                    target = destination / Path(source).name / path[len(source) + 1:]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
        elif verb == "dump" and args[0] in self.guest:
            Path(args[1]).write_bytes(self.guest[args[0]])
        return types.SimpleNamespace(stdout=out)


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="residency-measure-")
        self.addCleanup(self.temp.cleanup)
        self.snapshot = Path(self.temp.name)
        (self.snapshot / "disk.ext4").write_bytes(b"not read: the fake answers for it")
        self.runner, self.libs, self.control = pages("runner", 6), pages("libs", 4), pages("control", 3)
        self.guest = {"/opt/runner/bin/Runner.Listener.dll": b"".join(self.runner[:4]), "/opt/runner/bin/sub/Runner.Worker.dll": b"".join(self.runner[4:]),
                      "/usr/lib/x86_64-linux-gnu/libicudata.so.74": b"".join(self.libs), "/usr/lib/x86_64-linux-gnu/libc.so.6": b"".join(self.control)}

    def memory(self, chunks):
        (self.snapshot / "memory").write_bytes(b"".join(chunks))

    def test_measure_reports_each_group_from_the_files_copied_out_of_the_disk(self):
        self.memory([bytes(PAGE), *self.runner, *self.libs[:2], *self.control])
        debugfs = FakeDebugfs(self.guest)
        report = residency.measure(self.snapshot, debugfs)
        self.assertEqual(report["runner"], {"files": 2, "pages": 6, "resident": 6})
        self.assertEqual(report["libraries"], {"files": 1, "pages": 4, "resident": 2})
        self.assertEqual(report["control"], {"files": 1, "pages": 3, "resident": 3})
        self.assertEqual(residency.percent(report["libraries"]), 50.0)
        self.assertTrue(all(request.split()[0] in ("ls", "rdump", "dump") for request in debugfs.requests))  # read-only verbs only

    def test_a_snapshot_without_the_runner_install_is_unmeasurable_not_zero(self):
        self.memory([bytes(PAGE)])
        with self.assertRaisesRegex(OSError, "no /opt/runner/bin"):
            residency.measure(self.snapshot, FakeDebugfs({"/usr/lib/x86_64-linux-gnu/libc.so.6": b"".join(self.control)}))

    def test_the_command_line_exits_zero_one_or_two(self):
        measure = residency.measure
        self.addCleanup(setattr, residency, "measure", measure)
        guest = {"value": self.guest}
        residency.measure = lambda snapshot: measure(snapshot, FakeDebugfs(guest["value"]))
        quiet = contextlib.redirect_stdout(io.StringIO())
        self.memory([*self.runner, *self.libs])
        with quiet:
            self.assertEqual(residency.main([str(self.snapshot)]), 0)
            self.memory([bytes(PAGE)] * 4)
            self.assertEqual(residency.main([str(self.snapshot)]), 1)
            guest["value"] = {}
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(residency.main([str(self.snapshot)]), 2)


if __name__ == "__main__":
    unittest.main()
