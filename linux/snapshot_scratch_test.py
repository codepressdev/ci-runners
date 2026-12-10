"""The RAM scratch drive from build to restore, inside this package: a class snapshot built with `scratch_gib` (build_image.py
--scratch-gib, through firecracker_image.run_all) carries the drive in its template and a `scratch` entry in its manifest, one built
without it carries neither, and this package's fcd reads each the way it reads any class snapshot. Simulated: fake VMs, no KVM."""
import importlib.util
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest

import firecracker_image_snapshot_test as snapshot_tests
import firecracker_image_vm as vm_tools

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("package_fcd", HERE / "fcd" / "fcd.py")
fcd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fcd)
GIB = 1 << 30


def run(argv, **kwargs):
    """The snapshot stage's commands: its disk copies as plain copies (GNU cp's --reflink is not everywhere), the rest as they are."""
    if argv[0] == "cp":
        shutil.copyfile(argv[-2], argv[-1])
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    return vm_tools.command(argv, **kwargs)


class ScratchDriveTests(snapshot_tests.Fixture):
    def built(self, scratch_gib):
        """small, medium and large as snapshot_all builds them for `scratch_gib` (class -> GiB): {class: (manifest, fcd's reading)}."""
        snapshot_tests.snap.snapshot_all(self.image, ("small", "medium", "large"), self.make, scratch_gib=scratch_gib, clock=self.clock,
                                         wait=self.clock.wait, sync=lambda: None, residency=lambda out: self.resident, run=run)
        out = {}
        for name in ("small", "medium", "large"):
            directory = self.image / "snapshots" / name
            manifest = json.loads((directory / "manifest.json").read_text())
            out[name] = (manifest, fcd.read_snapshot(directory, name, manifest["firecracker"]["version"]))
        return out

    def test_a_drive_asked_for_is_baked_declared_and_read_by_fcd_at_that_size(self):
        classes = self.built({"small": 6, "medium": 12, "large": 24})
        for name, gib in (("small", 6), ("medium", 12), ("large", 24)):
            manifest, snapshot = classes[name]
            self.assertEqual(manifest["scratch"], {"kind": "blk", "bytes": gib * GIB})
            self.assertEqual(manifest["paths_baked_into_vmstate"]["scratch_drive_path_on_host"], fcd.SCRATCH_DRIVE_NAME)
            self.assertEqual(snapshot.scratch_bytes, gib * GIB)
        self.assertEqual(sorted(spec["scratch_bytes"] for spec in self.world.specs if spec["class"] == "medium"), [12 * GIB, 12 * GIB])

    def test_without_one_there_is_no_drive_no_declaration_and_fcd_reads_none(self):
        for name, (manifest, snapshot) in self.built(None).items():
            self.assertNotIn("scratch", manifest)
            self.assertNotIn("scratch_drive_path_on_host", manifest["paths_baked_into_vmstate"])
            self.assertEqual(snapshot.scratch_bytes, 0, name)
        self.assertTrue(all(spec["scratch_bytes"] == 0 for spec in self.world.specs))


if __name__ == "__main__":
    unittest.main()
