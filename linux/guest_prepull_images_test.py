"""The service-image pre-pull in guest-setup.sh (bake_prepull_images, for the tags a profile's prepull_images lists),
run against a fake docker with a file-backed image store: no daemon, network, apt or guest build. A failed image is
left out and the build goes on."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from image_publication_test import shell_function

HERE = Path(__file__).parent
GUEST_SETUP = HERE / "guest-setup.sh"


def functions(*names):
    script = GUEST_SETUP.read_text()
    return "\n".join(shell_function(script, name) for name in names)


# A docker CLI over a JSON store {name: {"id", "platform", "repo_digests"}}. Pulling a tag resolves it to a digest the
# way a registry would (DIGESTS maps tag to digest, else one derived from the tag) and stores the image under the tag
# and under repository@digest, with Docker's familiar RepoDigests spelling. FAIL_PULL, WRONG_PLATFORM and
# OTHER_REPOSITORY name tags whose pull fails, records arm64, or records a RepoDigest of another repository.
FAKE_DOCKER = r'''
import hashlib, json, os, sys
from pathlib import Path
store_path = Path(os.environ["DOCKER_STORE"])
store = json.loads(store_path.read_text()) if store_path.exists() else {}
args = sys.argv[1:]
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write("\t".join(args) + "\n")
def listed(name, ref):
    return ref in os.environ.get(name, "").split()
def familiar(name):
    name = name.removeprefix("docker.io/")
    return name.removeprefix("library/")
if args[0] == "pull":
    tag = args[-1]
    if listed("FAIL_PULL", tag):
        sys.exit("pull access denied")
    digest = json.loads(os.environ.get("DIGESTS", "{}")).get(tag) or "sha256:" + hashlib.sha256(tag.encode()).hexdigest()
    repo = familiar(tag.rsplit(":", 1)[0])
    image = {"id": "sha256:id-" + digest[7:19], "platform": "linux/arm64" if listed("WRONG_PLATFORM", tag) else args[args.index("--platform") + 1],
             "repo_digests": [("someone/else" if listed("OTHER_REPOSITORY", tag) else repo) + "@" + digest]}
    store[tag] = store[repo + "@" + digest] = image
    store_path.write_text(json.dumps(store))
elif args[:2] == ["image", "inspect"]:
    fmt, name = (args[3], args[4]) if args[2] == "--format" else (None, args[2])
    image = store.get(name) or store.get(familiar(name.split("@")[0]) + "@" + name.split("@")[1] if "@" in name else name)
    if image is None:
        sys.exit("No such image: " + name)
    out = {"{{.Id}}": image["id"] + "\n", "{{.Os}}/{{.Architecture}}": image["platform"] + "\n",
           "{{range .RepoDigests}}{{println .}}{{end}}": "".join(d + "\n" for d in image["repo_digests"]),
           None: json.dumps([image]) + "\n"}[fmt]
    sys.stdout.write(out)
elif args[:2] == ["image", "rm"]:
    for name in args[2:]:
        store.pop(name, None)
    store_path.write_text(json.dumps(store))
else:
    sys.exit("fake docker: unexpected " + " ".join(args))
'''

SECOND = {"tag": "docker.io/library/redis:7.4", "usedBy": "test"}
DIGEST = "sha256:" + "c" * 64


class BakePrepullImagesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="guest-prepull-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "bin").mkdir()
        docker = self.tmp / "bin" / "docker"
        docker.write_text(f"#!{sys.executable}\n{FAKE_DOCKER}")
        docker.chmod(0o755)
        self.store = self.tmp / "store.json"
        self.log = self.tmp / "docker.log"
        self.manifest = self.tmp / "baked-tools.json"
        self.pins = [{"tag": "postgres:16"}, SECOND]
        self.first = self.pins[0]["tag"]

    def bake(self, store=None, **env):
        (self.tmp / "pins.json").write_text(json.dumps(self.pins))
        if store is not None:
            self.store.write_text(json.dumps(store))
        return subprocess.run(["bash", "-c", f"set -euo pipefail\n{functions('docker_repository', 'bake_prepull_images')}\nbake_prepull_images\necho survived"],
                              env={"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "DOCKER_STORE": str(self.store),
                                   "DOCKER_LOG": str(self.log), "CI_SERVER_PREPULL_IMAGES": str(self.tmp / "pins.json"),
                                   "CI_SERVER_BAKED_TOOLS": str(self.manifest), **env},
                              capture_output=True, text=True)

    def tools(self):
        return json.loads(self.manifest.read_text())["tools"]

    def calls(self, verb):
        return [line.split("\t") for line in self.log.read_text().splitlines() if line.startswith(verb + "\t")]

    def test_each_tag_is_pulled_for_amd64_and_its_resolved_digest_joins_the_manifest(self):
        self.manifest.write_text(json.dumps({"v": 1, "tools": {"pnpm@12.3.4": "/usr/local/bin/pnpm"}}))
        done = self.bake(DIGESTS=json.dumps({self.first: DIGEST}))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls("pull"), [["pull", "--quiet", "--platform", "linux/amd64", p["tag"]] for p in self.pins])
        store = json.loads(self.store.read_text())
        second = store[SECOND["tag"]]["repo_digests"][0].split("@")[1]
        self.assertEqual(self.tools(), {"pnpm@12.3.4": "/usr/local/bin/pnpm", f"image@{self.first}": DIGEST,
                                        f"image@{SECOND['tag']}": second}, "the entries written before are kept")
        self.assertEqual(oct(self.manifest.stat().st_mode & 0o777), "0o644")
        self.assertEqual(done.stdout.splitlines(), [f"bake_prepull_images: baked {self.first}@{DIGEST} {SECOND['tag']}@{second}", "survived"])

    def test_the_digest_follows_the_tag_from_one_bake_to_the_next(self):
        moved = "sha256:" + "d" * 64
        for digest in (DIGEST, moved):
            self.store.unlink(missing_ok=True)
            self.assertEqual(self.bake(DIGESTS=json.dumps({self.first: digest})).returncode, 0)
            self.assertEqual(self.tools()[f"image@{self.first}"], digest)

    def test_without_a_manifest_one_is_started(self):
        done = self.bake()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(self.manifest.read_text())["v"], 1)
        self.assertEqual(sorted(self.tools()), sorted(f"image@{p['tag']}" for p in self.pins))

    def test_a_failed_pull_wrong_platform_or_digest_of_another_repository_leaves_only_that_image_out(self):
        for case in ("FAIL_PULL", "WRONG_PLATFORM", "OTHER_REPOSITORY"):
            with self.subTest(case=case):
                self.store.unlink(missing_ok=True)
                self.manifest.unlink(missing_ok=True)
                done = self.bake(**{case: self.first})
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.splitlines()[-1], "survived")
                self.assertRegex(done.stderr, rf"bake_prepull_images: {re.escape(self.first)} failed.*; not baked")
                self.assertEqual(list(self.tools()), [f"image@{SECOND['tag']}"])
                self.assertNotIn(self.first, json.loads(self.store.read_text()), "the failed tag is removed from the store")

    def test_a_tag_already_in_the_store_is_left_as_it_is_and_not_recorded(self):
        theirs = {"id": "sha256:theirs", "platform": "linux/amd64", "repo_digests": []}
        done = self.bake(store={self.first: theirs})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"bake_prepull_images: {self.first} is already in the image store; not baked", done.stderr)
        self.assertEqual(json.loads(self.store.read_text())[self.first], theirs)
        self.assertNotIn(f"image@{self.first}", self.tools())

    def test_nothing_baked_writes_no_manifest_and_an_unreadable_one_is_not_replaced(self):
        done = self.bake(FAIL_PULL=" ".join(p["tag"] for p in self.pins))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.manifest.exists())
        self.manifest.write_text("{not json")
        self.store.unlink(missing_ok=True)
        done = self.bake()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("digests not recorded", done.stderr)
        self.assertEqual(self.manifest.read_text(), "{not json")
        self.assertFalse(Path(f"{self.manifest}.new").exists())

    def test_an_unreadable_list_bakes_nothing_and_the_build_goes_on(self):
        (self.tmp / "bin" / "jq").write_text("#!/bin/sh\nexit 2\n")
        (self.tmp / "bin" / "jq").chmod(0o755)
        done = self.bake()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("nothing baked", done.stderr)
        self.assertEqual(done.stdout.strip(), "survived")
        self.assertFalse(self.log.exists(), "docker was never asked")

    def test_docker_repository_matches_familiar_and_full_spellings(self):
        cases = {"postgres:16": "postgres", "docker.io/library/redis:7": "redis", "redis@sha256:" + "a" * 64: "redis",
                 "docker.io/library/postgres@sha256:" + "a" * 64: "postgres", "pgvector/pgvector:pg16": "pgvector/pgvector",
                 "registry.local:5000/team/app:1": "registry.local:5000/team/app", "registry.local:5000/team/app": "registry.local:5000/team/app"}
        script = functions("docker_repository") + "".join(f"\ndocker_repository '{name}'" for name in cases)
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.splitlines(), list(cases.values()))


if __name__ == "__main__":
    unittest.main()
