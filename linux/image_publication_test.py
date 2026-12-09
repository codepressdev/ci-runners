"""Execute the real finisher against fake VM readback, without LXD or a guest."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).parent
IMAGE_SCRIPT = SOURCE / "image.sh"
RUNTIME_INPUTS = (
    "guest-setup.sh",
    "guest_client_probe.py",
    "network.py",
    "config.json",
    "package.json",
)
OWNER = "CodePress CI server VM pool v1"
BUILD_ID = "a" * 16
BASE = "b" * 64
FINGERPRINT = "c" * 64


def shell_function(script, name):
    """Extract the checked-in function body to execute it, not a test rewrite."""
    start = script.index(f"{name}() {{")
    first_line_end = script.index("\n", start)
    if script[start:first_line_end].endswith("}"):
        return script[start:first_line_end]
    return script[start : script.index("\n}\n", start) + 2]


def input_path(source, name):
    return source.parent.parent / name if name == "package.json" else source / name


def prepare_template(directory):
    source = directory / "repo" / "scripts" / "ci-linux-server"
    source.mkdir(parents=True)
    shutil.copyfile(IMAGE_SCRIPT, source / "image.sh")
    shutil.copyfile(SOURCE / "image_provenance.py", source / "image_provenance.py")
    for name in RUNTIME_INPUTS:
        shutil.copyfile(input_path(SOURCE, name), input_path(source, name))
    archive = directory / "state" / "vm-image-inputs" / BUILD_ID
    archive.mkdir(parents=True)
    files = {}
    for name in ("image.sh", *RUNTIME_INPUTS):
        path = input_path(source, name)
        shutil.copyfile(path, archive / name)
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    inputs = {
        "v": 1,
        "instanceType": "virtual-machine",
        "owner": OWNER,
        "buildId": BUILD_ID,
        "baseFingerprint": BASE,
        "runnerVersion": "2.333.0",
        "runnerSha256": "d" * 64,
        "pnpmVersion": "12.0.0",
        "pnpmSha256": "e" * 64,
        "files": files,
    }
    (archive / "inputs.json").write_text(json.dumps(inputs))
    record = {
        **inputs,
        "name": "ci-server-vm-image-" + BUILD_ID,
        "inputs": inputs,
        "inputsSha256": hashlib.sha256(
            (archive / "inputs.json").read_bytes()
        ).hexdigest(),
        "publishIntent": {
            **inputs,
            "inputs": inputs,
            "inputsSha256": hashlib.sha256(
                (archive / "inputs.json").read_bytes()
            ).hexdigest(),
            "storageDriver": "dir",
            "diskQuotaSupported": False,
            "logicalBlockDiskGiB": 80,
            "diskEnforcement": "guest-block-device",
            "diskPhysicalQuotaSupported": False,
            "guestHardware": {"rootDiskBytes": 85899345920},
            "tools": {
                "instanceType": "virtual-machine",
                "runner": inputs["runnerVersion"],
                "pnpm": inputs["pnpmVersion"],
            },
            "sourceBridge": {
                "scope": "manifest-finalization-only",
                "bakedImageRecipeSha256": files["image.sh"],
            },
        },
    }
    (directory / "state" / "vm-image-build.json").write_text(json.dumps(record))
    (directory / "images.json").write_text(
        json.dumps(
            [
                {
                    "fingerprint": FINGERPRINT,
                    "architecture": "x86_64",
                    "type": "virtual-machine",
                    "public": False,
                    "properties": {
                        "ci-server.owner": OWNER,
                        "ci-server.build": BUILD_ID,
                        "ci-server.instance-type": "virtual-machine",
                    },
                }
            ]
        )
    )
    (directory / "instances.json").write_text(
        json.dumps(
            [
                {
                    "name": record["name"],
                    "type": "virtual-machine",
                    "status": "Stopped",
                    "config": {
                        "user.ci-server.owner": OWNER,
                        "user.ci-server.build": BUILD_ID,
                        "volatile.base_image": BASE,
                    },
                }
            ]
        )
    )


@unittest.skipUnless(IMAGE_SCRIPT.exists(), "image.sh is closed")
class PublicationTests(unittest.TestCase):
    def test_finisher_rechecks_runtime_inputs_after_builder_readback(self):
        # This executes actual publication logic, jq and provenance checking.
        # VM state/agent/stop responses are stand-ins: this does not qualify an
        # image, establish real LXD ownership, or exercise guest capabilities.
        script = IMAGE_SCRIPT.read_text()
        functions = "\n".join(
            shell_function(script, name)
            for name in ("atomic_json", "read_builder", "builder_exit", "finish_image")
        )
        harness = (
            r"""set -euo pipefail
root="$FIXTURE/state"
source_dir="$FIXTURE/repo/scripts/ci-linux-server"
owner='CodePress CI server VM pool v1'
recipe_sha="$(sha256sum "$source_dir/image.sh" | cut -d ' ' -f 1)"
die() { echo "$*" >&2; exit 1; }
lx() {
  case "$*" in
    'image list local: --format=json') cat "$FIXTURE/images.json" ;;
    'list local: --format=json') cat "$FIXTURE/instances.json" ;;
    start\ local:ci-server-vm-image-*) ;;
    file\ pull\ local:ci-server-vm-image-*/etc/ci-server-inputs.json\ -)
      if [[ -n "$MUTATE_PATH" ]]; then
        printf '\nchanged during builder readback\n' >> "$MUTATE_PATH"
      fi
      cat "$root/vm-image-inputs/aaaaaaaaaaaaaaaa/inputs.json"
      ;;
    *) echo 'unexpected fake LXD operation' >&2; return 97 ;;
  esac
}
wait_guest_agent() { :; }
stop_owned_builder() { :; }
cleanup_builder() { :; }
"""
            + functions
            + "\nfinish_image\n"
        )
        with tempfile.TemporaryDirectory(prefix="ci-image-publication.") as directory:
            base = Path(directory)
            template = base / "template"
            prepare_template(template)
            for name in (None, *RUNTIME_INPUTS):
                with self.subTest(changed=name):
                    fixture = base / (name or "unchanged")
                    shutil.copytree(template, fixture)
                    root = fixture / "state"
                    record_path = root / "vm-image-build.json"
                    record = json.loads(record_path.read_text())
                    record["publishIntent"]["storagePath"] = str(root / "storage")
                    record_path.write_text(json.dumps(record))
                    original_record = record_path.read_bytes()
                    archive = root / "vm-image-inputs" / BUILD_ID
                    original_archive = {
                        path.name: path.read_bytes() for path in archive.iterdir()
                    }
                    source = fixture / "repo" / "scripts" / "ci-linux-server"
                    changed = input_path(source, name) if name else None
                    result = subprocess.run(
                        ["bash", "-c", harness],
                        env={
                            **os.environ,
                            "FIXTURE": str(fixture),
                            "MUTATE_PATH": str(changed) if changed else "",
                        },
                        capture_output=True,
                        text=True,
                    )
                    manifest = root / "vm-image.json"
                    if changed is None:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(
                            json.loads(manifest.read_text())["fingerprint"], FINGERPRINT
                        )
                    else:
                        self.assertTrue(
                            changed.read_text().endswith(
                                "changed during builder readback\n"
                            )
                        )
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(manifest.exists())
                        self.assertEqual(record_path.read_bytes(), original_record)
                        self.assertEqual(
                            {
                                path.name: path.read_bytes()
                                for path in archive.iterdir()
                            },
                            original_archive,
                        )
                        self.assertIn(
                            f"runtime image input changed: {name}; rebuild",
                            result.stderr,
                        )


if __name__ == "__main__":
    unittest.main()
