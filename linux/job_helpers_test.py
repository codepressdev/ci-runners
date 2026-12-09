"""job-helpers.sh answers by exit status, and answers "no" everywhere except a CI server VM."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

HELPERS = Path(__file__).with_name("job-helpers.sh")


class JobHelpersTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="job-helpers-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()

    def dpkg(self, statuses):
        """A dpkg-query that knows `statuses` (package -> db status) and prints one line per name it knows."""
        (self.bin / "dpkg-query").write_text(
            "#!/usr/bin/env bash\nrc=0\nfor name in \"${@:3}\"; do\n  case \"$name\" in\n"
            + "".join(f"    {name}) echo {status};;\n" for name, status in statuses.items())
            + "    *) echo \"dpkg-query: no packages found matching $name\" >&2; rc=1;;\n  esac\ndone\nexit $rc\n"
        )
        (self.bin / "dpkg-query").chmod(0o755)

    def run_helper(self, *args, runner="fc-ci-0123", **extra):
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", **extra}
        if runner is not None:
            env["RUNNER_NAME"] = runner
        return subprocess.run(["bash", str(HELPERS), *args], env=env, capture_output=True, text=True)

    def test_packages_present_only_when_every_one_is_installed_on_a_server_vm(self):
        self.dpkg({"nasm": "installed", "glslc": "installed", "half": "config-files"})
        self.assertEqual(self.run_helper("packages-installed", "nasm", "glslc").returncode, 0)
        self.assertNotEqual(self.run_helper("packages-installed", "nasm", "half").returncode, 0)
        self.assertNotEqual(self.run_helper("packages-installed", "nasm", "missing").returncode, 0)
        self.assertNotEqual(self.run_helper("packages-installed").returncode, 0)

    def test_every_other_runner_gets_no(self):
        self.dpkg({"nasm": "installed"})
        for runner in (None, "", "blacksmith-4vcpu-ubuntu-2404", "GitHub Actions 1"):
            self.assertNotEqual(self.run_helper("packages-installed", "nasm", runner=runner).returncode, 0, runner)
            self.assertNotEqual(self.run_helper("vm", runner=runner).returncode, 0, runner)
        self.assertEqual(self.run_helper("vm").returncode, 0)

    def test_user_runtime_dir_only_when_a_server_job_has_none(self):
        target = self.tmp / "runtime"
        made = self.run_helper("user-runtime-dir", str(target))
        self.assertEqual((made.returncode, made.stdout), (0, f"XDG_RUNTIME_DIR={target}\n"))
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        # Again, as a later setup in the same job would: still private, same answer.
        target.chmod(0o755)
        self.assertEqual(self.run_helper("user-runtime-dir", str(target)).stdout, f"XDG_RUNTIME_DIR={target}\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        # Negative: a job that already has one (an image whose agent sets it), any other runner, or a relative path
        # changes nothing and exports nothing.
        other = self.tmp / "other"
        for args, extra in (((str(other),), {"XDG_RUNTIME_DIR": "/run/user/1001"}), (("relative",), {}), ((), {})):
            done = self.run_helper("user-runtime-dir", *args, **extra)
            self.assertEqual((done.returncode, done.stdout), (1, ""), (args, extra))
        for runner in (None, "blacksmith-4vcpu-ubuntu-2404"):
            self.assertEqual(self.run_helper("user-runtime-dir", str(other), runner=runner).returncode, 1, runner)
        self.assertFalse(other.exists())
        # Negative: a symlink planted where the directory should be is refused, not followed.
        (self.tmp / "elsewhere").mkdir()
        (self.tmp / "elsewhere").chmod(0o755)
        (self.tmp / "planted").symlink_to(self.tmp / "elsewhere")
        self.assertEqual(self.run_helper("user-runtime-dir", str(self.tmp / "planted")).returncode, 1)
        self.assertEqual((self.tmp / "elsewhere").stat().st_mode & 0o777, 0o755)

    def test_the_baked_store_needs_the_marker_the_bake_writes_last(self):
        store = self.tmp / "store"
        store.mkdir()
        env = {"CI_SERVER_PNPM_STORE": str(store)}
        self.assertNotEqual(self.run_helper("baked-pnpm-store", **env).returncode, 0)
        (store / ".ci-baked.json").write_text("{}")
        done = self.run_helper("baked-pnpm-store", **env)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, str(store)))
        self.assertNotEqual(self.run_helper("baked-pnpm-store", runner="blacksmith-4vcpu-ubuntu-2404", **env).returncode, 0)

    def test_the_baked_closure_needs_both_markers_and_the_cache_dir_and_prints_the_environment_to_export(self):
        store, cache = self.tmp / "store", self.tmp / "cache"
        env = {"CI_SERVER_PNPM_STORE": str(store), "CI_SERVER_PNPM_CACHE": str(cache)}
        store.mkdir()
        closure = lambda *args, **extra: self.run_helper("baked-pnpm-closure", "26.12.1", *args, **{**env, **extra})
        self.assertNotEqual(closure().returncode, 0, "no store marker")
        (store / ".ci-baked.json").write_text("{}")
        self.assertNotEqual(closure().returncode, 0, "a fetch-only store is not the closure")
        (store / ".ci-closure.json").write_text(json.dumps({"node": ["24.22.0", "26.12.1"]}))
        self.assertNotEqual(closure().returncode, 0, "no cache dir")
        cache.mkdir()
        done = closure()
        self.assertEqual((done.returncode, done.stdout), (0, f"pnpm_config_store_dir={store}\npnpm_config_cache_dir={cache}\n"))
        self.assertNotEqual(closure(runner="blacksmith-4vcpu-ubuntu-2404").returncode, 0)
        self.assertNotEqual(closure(runner=None).returncode, 0)
        (store / ".ci-baked.json").unlink()
        self.assertNotEqual(closure().returncode, 0, "the closure sits on the store the fetch made")

    def test_the_baked_closure_serves_only_a_node_major_it_was_built_under(self):
        store, cache = self.tmp / "store", self.tmp / "cache"
        store.mkdir()
        cache.mkdir()
        (store / ".ci-baked.json").write_text("{}")
        env = {"CI_SERVER_PNPM_STORE": str(store), "CI_SERVER_PNPM_CACHE": str(cache)}
        marker = store / ".ci-closure.json"
        cases = (
            # (what the marker says, the Node a job asks for, served?)
            ({"node": ["24.22.0"]}, "26.12.1", False),  # the image of a merge before the toolchain bake: Node 26 would rebuild
            ({"node": ["24.22.0"]}, "24", True),  # setup-web-e2e names the major
            ({"node": ["24.22.0"]}, "24.22.0", True),
            ({"node": ["24.22.0"]}, "24.99.1", True),  # a different minor of a baked major hashes the same
            ({"node": ["24.22.0", "26.12.1"]}, "26.12.1", True),
            ({"node": ["24.22.0", "26.12.1"]}, "v26.12.1", True),
            ({"node": ["24.22.0", "26.12.1"]}, "22", False),
            ({"node": ["260.1.0"]}, "26", False),  # a major is compared whole, not as a prefix
            ({"node": []}, "24", False),
            ({}, "24", False),  # a marker without a node list
            ({"node": "24.22.0"}, "24", False),  # a node list that is not a list
        )
        for body, node, served in cases:
            with self.subTest(marker=body, node=node):
                marker.write_text(json.dumps(body))
                self.assertEqual(self.run_helper("baked-pnpm-closure", node, **env).returncode == 0, served)
        marker.write_text("not json")
        self.assertNotEqual(self.run_helper("baked-pnpm-closure", "24", **env).returncode, 0)
        marker.write_text(json.dumps({"node": ["24.22.0"]}))
        for node in ("", "latest", "lts/*", "x", "-1"):
            with self.subTest(node=node):
                self.assertNotEqual(self.run_helper("baked-pnpm-closure", node, **env).returncode, 0)
        self.assertNotEqual(self.run_helper("baked-pnpm-closure", **env).returncode, 0, "no Node named")

    def metadata_cache(self):
        cache = self.tmp / "cache"
        for kind in ("metadata", "metadata-full"):
            (cache / "v11" / kind / "registry.npmjs.org").mkdir(parents=True)
            (cache / "v11" / kind / "registry.npmjs.org" / "left-pad.jsonl").write_text("{}")
        return cache

    def test_the_host_npm_cache_gets_the_packuments_the_bake_fetched_from_the_registry(self):
        cache = self.metadata_cache()
        done = self.run_helper("link-pnpm-metadata", str(cache), "http://172.31.250.1:8803/npm/")
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        for kind in ("metadata", "metadata-full"):
            link = cache / "v11" / kind / "172.31.250.1+8803"
            self.assertEqual((link.is_symlink(), os.readlink(link)), (True, "registry.npmjs.org"))
            self.assertEqual((link / "left-pad.jsonl").read_text(), "{}")
        self.assertEqual(self.run_helper("link-pnpm-metadata", str(cache), "http://172.31.250.1:8803/npm/").returncode, 0, "again")
        done = self.run_helper("link-pnpm-metadata", str(cache), "https://mirror.example/npm/")
        self.assertTrue((cache / "v11/metadata/mirror.example").is_symlink(), "a registry without a port is named by its host")

    def test_no_link_is_made_for_the_default_registry_a_directory_that_exists_or_any_other_runner(self):
        cache = self.metadata_cache()
        for kind in ("metadata", "metadata-full"):
            (cache / "v11" / kind / "172.31.250.1+8803").mkdir()
        for runner, registry in (("fc-ci-0123", "https://registry.npmjs.org/"), ("fc-ci-0123", "http://172.31.250.1:8803/npm/"),
                                 ("fc-ci-0123", ""), ("fc-ci-0123", "not a url"), ("fc-ci-0123", "http://a b/"),
                                 ("blacksmith-4vcpu-ubuntu-2404", "http://172.31.250.2:8803/npm/"), (None, "http://172.31.250.2:8803/npm/")):
            with self.subTest(runner=runner, registry=registry):
                self.assertEqual(self.run_helper("link-pnpm-metadata", str(cache), registry, runner=runner).returncode, 0)
        for kind in ("metadata", "metadata-full"):
            self.assertEqual(sorted(path.name for path in (cache / "v11" / kind).iterdir()), ["172.31.250.1+8803", "registry.npmjs.org"])
            self.assertFalse((cache / "v11" / kind / "172.31.250.1+8803").is_symlink(), "an existing directory is left as it is")
        self.assertEqual(self.run_helper("link-pnpm-metadata", str(self.tmp / "no-cache"), "http://172.31.250.1:8803/npm/").returncode, 0)

    def sudo(self, fail=None):
        """A sudo that records its arguments and succeeds, except for the mount command that has `fail` among its arguments."""
        log = self.tmp / "sudo.log"
        (self.bin / "sudo").write_text(
            f"#!/usr/bin/env bash\necho \"$*\" >> {log}\n"
            + (f"case \" $* \" in *\" {fail} \"*) exit 1;; esac\n" if fail else "")
            + "exit 0\n"
        )
        (self.bin / "sudo").chmod(0o755)
        return log

    def privileged(self, log):
        return log.read_text().splitlines() if log.exists() else []

    def test_a_server_job_with_scratch_gets_both_packument_directories_read_only(self):
        cache, log = self.metadata_cache(), self.sudo()
        (cache / "dlx").mkdir()
        (cache / "v11" / "index").mkdir()
        done = self.run_helper("keep-pnpm-metadata-off-disk", str(cache), CI_SCRATCH="on")
        self.assertEqual(done.returncode, 0)
        directories = sorted(f"{cache}/v11/{kind}" for kind in ("metadata", "metadata-full"))
        self.assertEqual(sorted(self.privileged(log)), sorted(
            [f"-n mount --bind {d} {d}" for d in directories] + [f"-n mount -o remount,bind,ro {d}" for d in directories]
        ), "each packument directory is bind-mounted over itself, then remounted read-only; nothing else under the cache dir is touched")
        self.assertEqual(len(done.stdout.splitlines()), 2)
        self.assertTrue(all(d in done.stdout for d in directories))

    def test_nothing_is_mounted_without_a_server_vm_that_has_scratch(self):
        cache, log = self.metadata_cache(), self.sudo()
        cases = (
            ("scratch off", {"runner": "fc-ci-0123", "CI_SCRATCH": "off"}),
            ("scratch never decided", {"runner": "fc-ci-0123"}),
            ("an empty answer", {"runner": "fc-ci-0123", "CI_SCRATCH": ""}),
            ("a different spelling", {"runner": "fc-ci-0123", "CI_SCRATCH": "ON"}),
            ("blacksmith", {"runner": "blacksmith-4vcpu-ubuntu-2404", "CI_SCRATCH": "on"}),
            ("no runner name", {"runner": None, "CI_SCRATCH": "on"}),
        )
        for name, options in cases:
            with self.subTest(name):
                done = self.run_helper("keep-pnpm-metadata-off-disk", str(cache), **options)
                self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertEqual(self.privileged(log), [])
        for argument in (str(self.tmp / "no-cache"), ""):
            done = self.run_helper("keep-pnpm-metadata-off-disk", argument, CI_SCRATCH="on")
            self.assertEqual((done.returncode, done.stdout), (0, ""), "no cache dir, nothing to do")
        self.assertEqual(self.run_helper("keep-pnpm-metadata-off-disk", CI_SCRATCH="on").returncode, 0)
        self.assertEqual(self.privileged(log), [])

    def test_terminal_server_jobs_protect_packuments_even_without_scratch(self):
        cache, log = self.metadata_cache(), self.sudo()
        for state in ("on", "off", ""):
            with self.subTest(scratch=state):
                done = self.run_helper("keep-pnpm-metadata-off-disk", str(cache), "terminal", CI_SCRATCH=state)
                self.assertEqual(done.returncode, 0)
                self.assertEqual(len(self.privileged(log)), 4)
                log.unlink()
        done = self.run_helper("keep-pnpm-metadata-off-disk", str(cache), "terminal", runner="blacksmith-4vcpu-ubuntu-2404")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.privileged(log), [])

    def test_a_mount_that_fails_leaves_the_job_running_with_the_directory_as_it_was(self):
        cache = self.metadata_cache()
        log = self.sudo(fail="--bind")
        done = self.run_helper("keep-pnpm-metadata-off-disk", str(cache), CI_SCRATCH="on")
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertEqual([line for line in self.privileged(log) if "remount" in line or "umount" in line], [], "no half-made mount is worked on")
        log.unlink()
        self.sudo(fail="-o")
        done = self.run_helper("keep-pnpm-metadata-off-disk", str(cache), CI_SCRATCH="on")
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        undone = [line for line in self.privileged(log) if line.startswith("-n umount")]
        self.assertEqual(len(undone), 2, "a directory whose remount failed is not left bind-mounted writable")

    def test_an_unknown_subcommand_is_a_usage_error(self):
        self.assertEqual(self.run_helper("nonsense").returncode, 2)


if __name__ == "__main__":
    unittest.main()
