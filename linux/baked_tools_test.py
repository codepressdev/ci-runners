"""baked-tools.sh answers by exit status: a path for the exact baked version on a CI server VM, and no everywhere else."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

BAKED_TOOLS = Path(__file__).with_name("baked-tools.sh")


class BakedToolsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="baked-tools-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.node = self.tmp / "node-26"
        self.node.mkdir()
        self.manifest = self.tmp / "baked-tools.json"

    def write(self, tools, v=1):
        self.manifest.write_text(json.dumps({"v": v, "tools": tools}))

    def ask(self, tool, version, runner="fc-ci-0123"):
        # A scratch environment, never os.environ: a RUNNER_NAME from the machine running the tests must not leak in.
        env = {"PATH": os.environ["PATH"], "CI_SERVER_BAKED_TOOLS": str(self.manifest)}
        if runner is not None:
            env["RUNNER_NAME"] = runner
        return subprocess.run(["bash", str(BAKED_TOOLS), "baked", tool, version], env=env, capture_output=True, text=True)

    def test_the_exact_baked_version_prints_its_path_on_a_server_vm(self):
        self.write({"node@26.12.1": str(self.node)})
        done = self.ask("node", "26.12.1")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, str(self.node)))

    def test_a_version_that_differs_from_the_one_asked_for_is_a_miss_so_the_job_downloads_what_it_asked_for(self):
        old = self.tmp / "node-24"
        old.mkdir()
        self.write({"node@24.22.0": str(old)})
        for asked in ("26.12.1", "24", "24.22", "24.22.1", "24.22.0-rc.1", ">=24"):
            with self.subTest(asked=asked):
                self.assertEqual(self.ask("node", asked).returncode, 1)
        self.assertEqual(self.ask("node", "24.22.0").returncode, 0)
        self.assertEqual(self.ask("uv", "24.22.0").returncode, 1)

    def test_every_other_runner_gets_no_even_when_the_image_has_the_tool(self):
        self.write({"node@26.12.1": str(self.node)})
        for runner in (None, "", "blacksmith-4vcpu-ubuntu-2404", "GitHub Actions 1", "xfc-ci-0123"):
            with self.subTest(runner=runner):
                self.assertEqual(self.ask("node", "26.12.1", runner=runner).returncode, 1)
        self.assertEqual(self.ask("node", "26.12.1").returncode, 0)

    def test_an_image_without_a_usable_manifest_has_nothing_baked(self):
        self.assertEqual(self.ask("node", "26.12.1").returncode, 1, "no manifest, as on an image built before the bake")
        for text in ("", "not json", "[]", '{"v": 2, "tools": {"node@26.12.1": "%s"}}' % self.node, '{"v": 1}',
                     '{"v": 1, "tools": {"node@26.12.1": ""}}', '{"v": 1, "tools": {"node@26.12.1": 7}}',
                     '{"v": 1, "tools": {"node@26.12.1": "%s/gone"}}' % self.tmp):
            with self.subTest(manifest=text):
                self.manifest.write_text(text)
                self.assertEqual(self.ask("node", "26.12.1").returncode, 1)

    def test_a_tool_or_version_that_is_not_a_plain_token_is_a_miss_and_other_usage_is_an_error(self):
        self.write({"node@26.12.1": str(self.node), "../x@1": str(self.node), "n@1 2": str(self.node)})
        for tool, version in (("../x", "1"), ("n", "1 2"), ("node@26.12.1", ""), ("", "26.12.1"), ("Node", "26.12.1"), ("node", "-1")):
            with self.subTest(tool=tool, version=version):
                self.assertEqual(self.ask(tool, version).returncode, 1)
        env = {"PATH": os.environ["PATH"], "RUNNER_NAME": "fc-ci-0123", "CI_SERVER_BAKED_TOOLS": str(self.manifest)}
        for args in ((), ("nonsense",), ("baked",), ("baked", "node"), ("baked", "node", "26.12.1", "extra")):
            with self.subTest(args=args):
                done = subprocess.run(["bash", str(BAKED_TOOLS), *args], env=env, capture_output=True, text=True)
                self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()
