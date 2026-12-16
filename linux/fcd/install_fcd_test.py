"""Run the installer against a fixture host: no root, devices, mounts or services.

Only the root/hardware prerequisite predicates and hardcoded host paths are mapped
to temporary files. The whole install flow runs with fake host commands on PATH.
"""

import contextlib
import io
import json
import os
import importlib.util
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest


HERE = Path(__file__).resolve().parent


class InstallVolumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="install-fcd-")
        self.addCleanup(self.tmp.cleanup)
        self.host = Path(self.tmp.name)
        self.bin = self.host / "bin"
        self.bin.mkdir()
        self.calls = self.host / "calls"
        self.calls.touch()
        self.volume = self.host / "var/lib/fcd.img"
        self.volume.parent.mkdir(parents=True)
        self.root = self.host / "var/lib/fcd"
        self.unit = self.host / "etc/systemd/system/var-lib-fcd.mount"
        self.unit.parent.mkdir(parents=True)
        self.kept_device = self.host / "dev/disk/by-uuid/kept"
        self.unit.write_text(f"# operator mount\n[Mount]\nWhat={self.kept_device}\nOptions=noatime\n")
        self.original_unit = self.unit.read_bytes()
        self.device = self.host / "dev/disk/by-id/new-store-part1"
        for path, content in {
            "dev/kvm": "", "dev/net/tun": "", "sys/fs/cgroup/cgroup.controllers": "",
            "proc/sys/net/ipv4/ip_forward": "1\n", "run/fcd.sock": "",
            "assets/vmlinux": "kernel", "assets/rootfs.ext4": "image",
            "assets/host-policy.json": '{"denied_cidrs":["8.8.8.8/32"]}',
            "dev/disk/by-id/new-store-part1": "blank device bytes",
            "dev/disk/by-uuid/kept": "existing SSD store bytes",
        }.items():
            target = self.host / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        (self.host / "sys/fs/cgroup/acmeci.slice").mkdir()
        # The deployment's names: prefix acme, with fcd's libexec moved under the fixture host.
        self.libexec = self.host / "usr/local/libexec/acme-fcd"
        self.config = self.host / "config.json"
        self.config.write_text(json.dumps({"repositories": ["acme/widgets"], "name_prefix": "acme",
                                           "names": {"title": "Acme", "fcd_libexec": str(self.libexec)}}))
        self.shim("firecracker", 'echo "Firecracker fixture"', target=self.host / "assets/firecracker")

        # Remap all absolute host paths used by the script, including its defaults.
        script = (HERE / "install-fcd.sh").read_text()
        script = script.replace('[[ ${EUID} -eq 0 ]]', 'true')
        script = script.replace('[[ -c /dev/kvm && -c /dev/net/tun ]]', '[[ -f /dev/kvm && -f /dev/net/tun ]]')
        script = re.sub(r"/(?:var/lib|etc/systemd|usr/local/libexec|dev|sys|proc|run)/",
                        lambda match: str(self.host) + match[0], script)
        # The source tree's layout: fcd/ beside ci_names.py.
        (self.host / "fcd").mkdir()
        self.script = self.host / "fcd/install-fcd.sh"
        self.script.write_text(script)
        for name in ("fcd.py", "io_probe.py", "tune_io.py", "fcd.service"):
            shutil.copyfile(HERE / name, self.host / "fcd" / name)
        shutil.copyfile(HERE.parent / "ci_names.py", self.host / "ci_names.py")
        shutil.copyfile(HERE.parent / "host_settings.py", self.host / "host_settings.py")

        self.shim("findmnt", '''
case "$*" in
  "-no SOURCE "*) [[ -n $FAKE_SOURCE ]] && echo "$FAKE_SOURCE" ;;
  "-no FSTYPE "*) echo "$FAKE_FSTYPE" ;;
  *) exit 99 ;;
esac
''')
        self.shim("lsblk", '''
case "${@: -1}" in
  /dev/loop*) echo loop ;;
  /dev/sda1|"$FCD_VOLUME_DEVICE") echo part ;;
  "$FAKE_KEPT_DEVICE") [[ -e $FAKE_KEPT_DEVICE ]] && echo part ;;
  *) exit 1 ;;
esac
''')
        self.shim("losetup", 'echo "$FAKE_BACKING"')
        self.shim("blkid", '''
echo "blkid $*" >>"$CALLS"
if [[ $* == *"-s TYPE"* ]]; then echo "${FAKE_FILE_FSTYPE:-xfs}"; exit; fi
[[ $FAKE_SIGNATURE == 0 ]] && echo 'TYPE="xfs"'
exit "$FAKE_SIGNATURE"
''')
        self.shim("systemctl", '''
echo "systemctl $*" >>"$CALLS"
case "$*" in
  "show --property=What --value var-lib-fcd.mount")
    [[ ${FAKE_SHOW_RESULT:-0} == 0 ]] || exit "$FAKE_SHOW_RESULT"
    sed -n 's/^What=//p' "$FAKE_UNIT" ;;
  "show --property=Options --value var-lib-fcd.mount")
    [[ ${FAKE_SHOW_RESULT:-0} == 0 ]] || exit "$FAKE_SHOW_RESULT"
    sed -n 's/^Options=//p' "$FAKE_UNIT" ;;
  "start var-lib-fcd.mount") exit "${FAKE_MOUNT_RESULT:-0}" ;;
  stop*|restart*|"disable --now "*)
    if [[ -n ${FAKE_ACTIVE:-} ]]; then : >"$FAKE_ACTIVE"; exit 98; fi ;;
  *) [[ $1 != is-active ]] ;;
esac
''')
        self.shim("systemd-escape", 'echo var-lib-fcd.mount')
        self.shim("xfs_info", 'echo "reflink=$FAKE_REFLINK"')
        self.shim("xfs_bmap", 'printf "header\\n0: extent\\n"')
        self.shim("mkfs.xfs", 'echo "mkfs.xfs $*" >>"$CALLS"')
        self.shim("sync", 'echo "sync $*" >>"$CALLS"')
        self.shim("getent", 'exit 0')
        self.shim("id", 'echo 1000')
        self.shim("runuser", 'echo "health fixture"')
        for name in ("systemd-run", "ip", "iptables", "iptables-restore", "ip6tables"):
            self.shim(name, 'exit 0')
        # Keep real install/copy behavior, omitting ownership changes that need root.
        self.shim("install", '''
args=()
while (($#)); do
  case $1 in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
done
exec /usr/bin/install "${args[@]}"
''')
        self.env = {
            **os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "FCD_ROOT": str(self.root), "FCD_VOLUME_FILE": str(self.volume),
            "FCD_VOLUME_SIZE": "1M", "FCD_ASSETS": str(self.host / "assets"),
            "FCD_VOLUME_DEVICE": "", "FCD_SNAPSHOTS_FROM": "", "FCD_MKFS_OPTS": "-m reflink=1,crc=1",
            "CALLS": str(self.calls), "FAKE_SOURCE": "/dev/sda1", "FAKE_FSTYPE": "xfs",
            "FAKE_REFLINK": "1", "FAKE_BACKING": str(self.volume), "FAKE_SIGNATURE": "2",
            "FAKE_KEPT_DEVICE": str(self.kept_device), "FAKE_UNIT": str(self.unit),
            "CI_RUNNERS_CONFIG": str(self.config),
        }

    def shim(self, name, body, target=None):
        path = target or self.bin / name
        path.write_text("#!/usr/bin/env bash\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    def run_install(self, **env):
        return subprocess.run(["bash", str(self.script)], env={**self.env, **env},
                              capture_output=True, text=True, timeout=15)

    def test_mounted_device_preserves_unit_and_does_not_create_image(self):
        for retained in (False, True):
            with self.subTest(retained_image=retained):
                if retained:
                    self.volume.write_bytes(b"stale file store")
                result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("install-fcd: done.", result.stdout)
                self.assertEqual(self.unit.read_bytes(), self.original_unit)
                self.assertEqual(self.volume.exists(), retained)
                if retained:
                    self.assertEqual(self.volume.read_bytes(), b"stale file store")
        calls = self.calls.read_text()
        self.assertNotIn("mkfs.xfs", calls)
        self.assertNotIn("blkid", calls)
        self.assertNotIn("var-lib-fcd.mount", calls)

    def test_existing_filesystem_refuses_before_any_change(self):
        result = self.run_install(FAKE_SOURCE="", FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already holds a filesystem", result.stderr)
        self.assertEqual(self.unit.read_bytes(), self.original_unit)
        self.assertEqual(self.device.read_text(), "blank device bytes")
        self.assertFalse(self.volume.exists())
        self.assertFalse(self.root.exists())
        self.assertFalse((self.host / "usr").exists())
        self.assertEqual(self.calls.read_text(), f"blkid -p {self.device}\n")

    def test_unmounted_installed_device_preserves_store_and_hostcache(self):
        bind_name = r"var-lib-ci\x2dhostcache.mount"
        bind_unit = self.unit.parent / bind_name
        bind_unit.write_text("[Unit]\nRequires=var-lib-fcd.mount\n[Mount]\n"
                             f"What={self.root}/ci-hostcache\nWhere={self.host}/var/lib/ci-hostcache\n"
                             "Options=bind\n")
        dropin = self.unit.parent / "ci-hostcache@.service.d/10-ssd-store.conf"
        dropin.parent.mkdir()
        dropin.write_text(f"[Unit]\nRequiresMountsFor={self.root}/ci-hostcache\n")
        original_bind, original_dropin = bind_unit.read_bytes(), dropin.read_bytes()
        # These active dependents must never be stopped to recover the parent
        # mount. Model their state so any accidental stop also breaks the fixture.
        active = self.host / "hostcache-active"
        active.write_text(bind_name + "\nci-hostcache@npm.service\nci-hostcache@cache.service\n")
        original_active = active.read_bytes()
        for retained in (False, True):
            with self.subTest(retained_image=retained):
                if retained:
                    self.volume.write_bytes(b"stale file store")
                self.calls.write_text("")
                result = self.run_install(FAKE_SOURCE="", FAKE_ACTIVE=str(active))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.unit.read_bytes(), self.original_unit)
                self.assertEqual(self.kept_device.read_bytes(), b"existing SSD store bytes")
                self.assertEqual(self.volume.exists(), retained)
                if retained:
                    self.assertEqual(self.volume.read_bytes(), b"stale file store")
                self.assertEqual(bind_unit.read_bytes(), original_bind)
                self.assertEqual(dropin.read_bytes(), original_dropin)
                self.assertEqual(active.read_bytes(), original_active)
                calls = self.calls.read_text()
                self.assertIn("systemctl start var-lib-fcd.mount\n", calls)
                self.assertNotIn("systemctl enable --now var-lib-fcd.mount", calls)
                self.assertNotIn("blkid", calls)
                self.assertNotIn("mkfs.xfs", calls)

    def test_unmounted_missing_installed_device_refuses_file_fallback(self):
        self.kept_device.unlink()
        result = self.run_install(FAKE_SOURCE="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing file fallback", result.stderr)
        self.assertEqual(self.unit.read_bytes(), self.original_unit)
        self.assertFalse(self.volume.exists())
        self.assertFalse(self.root.exists())
        self.assertFalse((self.host / "usr").exists())
        self.assertNotIn("mkfs.xfs", self.calls.read_text())

    def test_unmounted_installed_device_mount_failure_never_falls_back(self):
        result = self.run_install(FAKE_SOURCE="", FAKE_MOUNT_RESULT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.unit.read_bytes(), self.original_unit)
        self.assertEqual(self.kept_device.read_bytes(), b"existing SSD store bytes")
        self.assertFalse(self.volume.exists())
        self.assertFalse((self.host / "usr").exists())
        self.assertNotIn("mkfs.xfs", self.calls.read_text())

    def test_unreadable_installed_unit_refuses_file_fallback(self):
        result = self.run_install(FAKE_SOURCE="", FAKE_SHOW_RESULT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot read installed var-lib-fcd.mount", result.stderr)
        self.assertEqual(self.unit.read_bytes(), self.original_unit)
        self.assertFalse(self.volume.exists())
        self.assertFalse(self.root.exists())
        self.assertNotIn("mkfs.xfs", self.calls.read_text())

    def test_fresh_device_writes_mount_without_loop_and_formats_only_device(self):
        result = self.run_install(FAKE_SOURCE="", FCD_VOLUME_DEVICE=str(self.device))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.volume.exists())
        self.assertIn(f"What={self.device}\n", self.unit.read_text())
        self.assertIn("Options=noatime\n", self.unit.read_text())
        self.assertNotIn("loop", self.unit.read_text())
        calls = self.calls.read_text()
        self.assertEqual([line for line in calls.splitlines() if line.startswith("mkfs.xfs ")],
                         [f"mkfs.xfs -q -L fcd -m reflink=1,crc=1 {self.device}"])
        self.assertIn("systemctl enable --now var-lib-fcd.mount", calls)

    def test_probe_errors_also_refuse_before_formatting(self):
        for status in ("1", "8"):
            with self.subTest(status=status):
                result = self.run_install(FAKE_SOURCE="", FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot safely probe", result.stderr)
                self.assertEqual(self.unit.read_bytes(), self.original_unit)
                self.assertNotIn("mkfs.xfs", self.calls.read_text())

    def test_mounted_device_still_requires_xfs_and_reflinks(self):
        for env, message in (({"FAKE_FSTYPE": "ext4"}, "not an XFS mount"),
                             ({"FAKE_REFLINK": "0"}, "not formatted with reflink=1")):
            with self.subTest(env=env):
                result = self.run_install(**env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.unit.read_bytes(), self.original_unit)
                self.assertFalse(self.volume.exists())
                self.assertFalse(self.root.exists())

    def test_file_mode_creates_sparse_volume_and_writes_original_mount_bytes(self):
        # A file-backed unit remains file mode; only installed device units
        # suppress the original sparse-file installation path.
        self.unit.write_text(f"[Mount]\nWhat={self.volume}\nOptions=loop,noatime\n")
        result = self.run_install(FAKE_SOURCE="")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.volume.stat().st_size, 1024**2)
        expected = ("[Unit]\nDescription=Acme fcd copy-on-write volume\n\n[Mount]\n"
                    f"What={self.volume}\nWhere={self.root}\nType=xfs\nOptions=loop,noatime\n\n"
                    "[Install]\nWantedBy=local-fs.target\n")
        self.assertEqual(self.unit.read_text(), expected)
        self.calls.write_text("")
        result = self.run_install(FAKE_SOURCE="/dev/loop3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.unit.read_text(), expected)
        self.assertNotIn("mkfs.xfs", self.calls.read_text())

    def test_loop_backed_by_another_file_is_not_device_mode(self):
        result = self.run_install(FAKE_SOURCE="/dev/loop3", FAKE_BACKING=str(self.host / "other.img"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not " + str(self.volume), result.stderr)
        self.assertEqual(self.unit.read_bytes(), self.original_unit)
        self.assertFalse(self.volume.exists())

    def test_file_mode_without_installed_unit_still_creates_volume(self):
        self.unit.unlink()
        result = self.run_install(FAKE_SOURCE="")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.volume.stat().st_size, 1024**2)
        self.assertIn(f"What={self.volume}\n", self.unit.read_text())
        self.assertIn("Options=loop,noatime\n", self.unit.read_text())

    def test_an_unknown_snapshot_class_is_refused_before_any_change(self):
        result = self.run_install(FAKE_SOURCE="", FCD_SNAPSHOT_CLASSES="small fats")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FCD_SNAPSHOT_CLASSES: unknown class fats", result.stderr)
        self.assertFalse(self.volume.exists())
        self.assertFalse(self.root.exists())
        self.assertEqual(self.calls.read_text(), "")

    def test_the_names_come_from_the_config_and_are_installed_beside_the_daemon(self):
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        unit = (self.host / "etc/systemd/system/acme-fcd.service").read_text().splitlines()
        self.assertIn("Description=Acme Firecracker VM daemon (fcd)", unit)
        self.assertIn(f"ExecStart=/usr/bin/python3 -I {self.libexec}/fcd.py serve", unit)
        self.assertIn("EnvironmentFile=-/etc/default/acme-fcd", unit)
        self.assertIn(f"RequiresMountsFor={self.root}", unit)
        self.assertFalse(any("{{" in line or "@ROOT@" in line for line in unit))
        names = json.loads((self.libexec / "names.json").read_text())
        self.assertEqual((names["prefix"], names["slice"], names["fcd_libexec"]), ("acme", "acmeci.slice", str(self.libexec)))
        self.assertTrue((self.libexec / "ci_names.py").is_file())
        self.assertIn("systemctl enable acme-fcd.service", self.calls.read_text())

    def test_a_missing_or_refused_config_is_refused_before_any_change(self):
        for env, message in (({"CI_RUNNERS_CONFIG": ""}, "CI_RUNNERS_CONFIG must name the deployment config.json"),
                             ({"CI_RUNNERS_CONFIG": str(self.host / "absent.json")}, "is not readable"),
                             ({"CI_RUNNERS_CONFIG": str(self.host / "bad.json")}, "invalid_name_prefix")):
            with self.subTest(env=env):
                (self.host / "bad.json").write_text(json.dumps({"repositories": ["acme/widgets"], "name_prefix": "Bad Name"}))
                result = self.run_install(FAKE_SOURCE="", **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.volume.exists())
                self.assertFalse(self.root.exists())
                self.assertFalse((self.host / "usr").exists())
                self.assertEqual(self.unit.read_bytes(), self.original_unit)
                self.assertEqual(self.calls.read_text(), "")

    def test_the_slice_the_config_names_must_exist(self):
        (self.host / "sys/fs/cgroup/acmeci.slice").rmdir()
        result = self.run_install(FAKE_SOURCE="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("acmeci.slice does not exist", result.stderr)
        self.assertFalse(self.root.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "the image copy uses GNU cp and stat")
    def test_the_host_section_sets_the_copy_the_class_shapes_and_the_reserve_and_accepts_a_natd_policy(self):
        self.shim("cp", 'echo "cp $*" >>"$CALLS"\nexec /bin/cp "$@"')
        dropin = self.host / "etc/systemd/system/acme-fcd.service.d/host-settings.conf"
        # Without a host section: a full copy, no drop-in, and a policy without a global /32 is refused.
        (self.host / "assets/host-policy.json").write_text('{"denied_cidrs":["192.0.2.10/32"]}')
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("host-policy.json must list denied_cidrs including the host public /32", result.stderr)
        (self.host / "assets/host-policy.json").write_text('{"denied_cidrs":["8.8.8.8/32"]}')
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cp --sparse=never -- " + str(self.host / "assets/rootfs.ext4"), self.calls.read_text())
        self.assertFalse(dropin.exists())
        # A small NAT'd machine's config.
        config = json.loads(self.config.read_text())
        config["host"] = {"image_copy": "sparse", "class_shapes": {"small": [1, 2]}, "mem_reserve_gib": 2,
                          "require_global_host_cidr": False, "large_host_checks": False}
        self.config.write_text(json.dumps(config))
        (self.host / "assets/host-policy.json").write_text(
            '{"denied_cidrs":["192.0.2.10/32"],"require_global_host_cidr":false}')
        self.calls.write_text("")
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0", FCD_REPLACE_IMAGE="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cp --reflink=auto --sparse=always -- " + str(self.host / "assets/rootfs.ext4"), self.calls.read_text())
        self.assertEqual(dropin.read_text(), "[Service]\nEnvironment=FCD_CLASS_SHAPES=small=1x2\n"
                                             "Environment=FCD_SCRATCH_FLOOR_GIB=2.0\n")
        # Back to a config without one: the drop-in goes.
        del config["host"]
        self.config.write_text(json.dumps(config))
        (self.host / "assets/host-policy.json").write_text('{"denied_cidrs":["8.8.8.8/32"]}')
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(dropin.exists())

    def test_a_refused_host_section_is_refused_before_any_change(self):
        config = json.loads(self.config.read_text())
        config["host"] = {"image_copy": "fast"}
        self.config.write_text(json.dumps(config))
        result = self.run_install(FAKE_SOURCE="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid_image_copy", result.stderr)
        self.assertFalse(self.root.exists())
        self.assertEqual(self.calls.read_text(), "")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the snapshot copy uses GNU cp and stat")
    def test_fast_snapshot_is_installed_only_when_listed(self):
        source = self.host / "build/snapshots"
        for klass in ("small", "fast"):
            for name in ("vmstate", "memory", "disk.ext4", "manifest.json"):
                (source / klass).mkdir(parents=True, exist_ok=True)
                (source / klass / name).write_text(klass + " " + name)
        result = self.run_install(FAKE_SOURCE="", FCD_SNAPSHOTS_FROM=str(source))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / "snapshots/small/manifest.json").exists())
        self.assertFalse((self.root / "snapshots/fast").exists(), "the default list is small, medium and large")
        result = self.run_install(FAKE_SOURCE="", FCD_SNAPSHOTS_FROM=str(source), FCD_SNAPSHOT_CLASSES="fast")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "snapshots/fast/manifest.json").read_text(), "fast manifest.json")
        self.assertIn("install-fcd: fast snapshot installed", result.stdout)


    # ---- a live snapshot class that is a link (what a hot swap leaves) is never moved to the trash
    def snapshot_source(self, classes=("small", "medium", "large"), label="new"):
        source = self.host / "build/snapshots"
        for klass in classes:
            (source / klass).mkdir(parents=True, exist_ok=True)
            for name in ("vmstate", "memory", "disk.ext4", "manifest.json"):
                (source / klass / name).write_text("%s %s %s" % (label, klass, name))
        return source

    def live_class(self, klass, label="old"):
        folder = self.root / "snapshots" / klass
        folder.mkdir(parents=True)
        for name in ("vmstate", "memory", "disk.ext4", "manifest.json"):
            (folder / name).write_text("%s %s %s" % (label, klass, name))
        return folder

    def hot_swapped(self, klass, missing=False, label="old"):
        """snapshots/<class> as a hot swap leaves it: a link into snapshots.gen/<gen>/<class>, whose folder may be gone."""
        generation = self.root / "snapshots.gen/20261203-4" / klass
        generation.parent.mkdir(parents=True, exist_ok=True)
        if not missing:
            generation.mkdir()
            for name in ("vmstate", "memory", "disk.ext4", "manifest.json"):
                (generation / name).write_text("%s %s %s" % (label, klass, name))
        (self.root / "snapshots").mkdir(parents=True, exist_ok=True)
        (self.root / "snapshots" / klass).symlink_to(generation)
        return generation

    def store_tree(self):
        out = {}
        for directory, dirs, files in os.walk(self.root):
            for name in dirs + files:
                full = os.path.join(directory, name)
                out[os.path.relpath(full, self.root)] = (os.readlink(full) if os.path.islink(full)
                                                         else None if os.path.isdir(full) else Path(full).read_bytes())
        return out

    def purge_the_trash(self):
        """fcd's own purge of the trash, as its next start runs it."""
        spec = importlib.util.spec_from_file_location("fcd_purge_for_install_test", HERE / "fcd.py")
        fcd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fcd)
        with contextlib.redirect_stderr(io.StringIO()):
            fcd.purge_trash_dir(self.root, threading.Event())

    @unittest.skipUnless(sys.platform.startswith("linux"), "the snapshot copy uses GNU cp and stat")
    def test_a_live_link_is_refused_before_fcd_stops_or_anything_changes(self):
        for missing in (False, True):
            for mounted in ("", "/dev/sda1"):
                with self.subTest(target_missing=missing, mounted=bool(mounted)):
                    shutil.rmtree(self.root, ignore_errors=True)
                    self.calls.write_text("")
                    source = self.snapshot_source()
                    self.live_class("small")
                    generation = self.hot_swapped("medium", missing=missing)
                    self.live_class("large")
                    before = self.store_tree()
                    result = self.run_install(FAKE_SOURCE=mounted, FCD_SNAPSHOTS_FROM=str(source))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("snapshots/medium is a link to %s (%s)" % (generation, "which is missing" if missing else "which exists"), result.stderr)
                    self.assertIn("refused before fcd stopped or anything changed", result.stderr)
                    self.assertEqual(self.calls.read_text(), "", "no systemctl, mount, format or sync ran")
                    self.assertEqual(self.store_tree(), before, "nothing in the store changed, nothing went to the trash")
                    self.assertFalse(self.volume.exists())
                    if missing:
                        # the missing target comes back later: nothing in the trash can reach it
                        generation.mkdir(parents=True)
                        (generation / "memory").write_text("came back")
                    self.purge_the_trash()
                    self.assertEqual(sorted(os.listdir(generation)), ["memory"] if missing else ["disk.ext4", "manifest.json", "memory", "vmstate"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "the snapshot copy uses GNU cp and stat")
    def test_links_inside_a_class_or_on_the_snapshot_path_are_refused(self):
        def inner_link():
            self.live_class("small").joinpath("extra").symlink_to("/etc/passwd")

        def snapshots_link():
            elsewhere = self.host / "elsewhere"
            elsewhere.mkdir()
            self.root.mkdir(parents=True)
            (self.root / "snapshots").symlink_to(elsewhere)

        for name, arrange, expect in (("a link inside a class", inner_link, "which is a link or not a regular file"),
                                      ("the snapshots folder is a link", snapshots_link, "nothing on the snapshot path may be a link")):
            with self.subTest(name):
                shutil.rmtree(self.root, ignore_errors=True)
                shutil.rmtree(self.host / "elsewhere", ignore_errors=True)
                self.calls.write_text("")
                source = self.snapshot_source()
                arrange()
                result = self.run_install(FAKE_SOURCE="", FCD_SNAPSHOTS_FROM=str(source))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expect, result.stderr)
                self.assertEqual(self.calls.read_text(), "")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the snapshot copy uses GNU cp and stat")
    def test_a_link_on_the_same_manifest_is_not_replaced_and_not_called_a_copy(self):
        source = self.snapshot_source(classes=("small",))
        generation = self.hot_swapped("small", label="new")
        result = self.run_install(FAKE_SOURCE="", FCD_SNAPSHOTS_FROM=str(source), FCD_SNAPSHOT_CLASSES="small")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("small snapshot already installed (same manifest), as a link to %s: not replaced, and it is not a separate copy" % generation, result.stdout)
        self.assertTrue((self.root / "snapshots/small").is_symlink())
        self.assertEqual(os.listdir(self.root / "trash"), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "the snapshot copy uses GNU cp and stat")
    def test_a_real_folder_is_still_replaced_and_set_aside_as_a_folder(self):
        source = self.snapshot_source(classes=("small",))
        self.live_class("small")
        result = self.run_install(FAKE_SOURCE="", FCD_SNAPSHOTS_FROM=str(source), FCD_SNAPSHOT_CLASSES="small")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "snapshots/small/manifest.json").read_text(), "new small manifest.json")
        trashed = list((self.root / "trash").iterdir())
        self.assertEqual(len(trashed), 1)
        self.assertTrue(trashed[0].is_dir() and not trashed[0].is_symlink())
        self.assertEqual((trashed[0] / "manifest.json").read_text(), "old small manifest.json")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the snapshot copy uses GNU cp and stat")
    def test_a_class_that_becomes_a_link_after_the_checks_is_refused_and_never_trashed(self):
        # Between the first check and the one before the stop (xfs_info runs between them), and after both (the copy's chmod).
        for shim, expect in (("xfs_info", "refused before fcd stopped or anything changed"),
                             ("chmod", "became a link after it was checked; it was not moved. fcd is stopped and is left stopped")):
            with self.subTest(changed_during=shim):
                shutil.rmtree(self.root, ignore_errors=True)
                self.calls.write_text("")
                source = self.snapshot_source(classes=("small",))
                self.live_class("small")
                generation = self.root / "snapshots.gen/g/small"
                body = '''
if [[ ! -e $FAKE_ONCE ]]; then : >"$FAKE_ONCE"; mkdir -p "%(parent)s"; mv -T "%(live)s" "%(gen)s"; ln -s "%(gen)s" "%(live)s"; fi
''' % {"parent": generation.parent, "gen": generation, "live": self.root / "snapshots/small"}
                once = self.host / ("once-" + shim)
                original = (self.bin / shim).read_text() if (self.bin / shim).exists() else None
                self.shim(shim, body + ('echo "reflink=$FAKE_REFLINK"' if shim == "xfs_info" else 'exec /bin/chmod "$@"'))
                try:
                    result = self.run_install(FAKE_SOURCE="", FCD_SNAPSHOTS_FROM=str(source), FCD_SNAPSHOT_CLASSES="small", FAKE_ONCE=str(once))
                finally:
                    if original is not None:
                        (self.bin / shim).write_text(original)
                    else:
                        (self.bin / shim).unlink()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expect, result.stderr)
                self.assertTrue((self.root / "snapshots/small").is_symlink())
                self.assertEqual(os.listdir(self.root / "trash") if (self.root / "trash").exists() else [], [])
                self.assertNotRegex(self.calls.read_text(), r"systemctl start \S*fcd\.service", "fcd is not started")
                self.purge_the_trash()
                self.assertEqual(sorted(os.listdir(generation)), ["disk.ext4", "manifest.json", "memory", "vmstate"])

    def portable_image_copy(self):
        """The rootfs copy's GNU-only cp, stat and numfmt calls, as plain copies: the copy path runs on any host."""
        self.shim("cp", '''
args=()
for a in "$@"; do case $a in --sparse=*|--reflink=*|--) ;; *) args+=("$a") ;; esac; done
exec /bin/cp "${args[@]}"
''')
        self.shim("stat", '''
if [[ $1 == -c && $2 == %s ]]; then wc -c <"$3" | tr -d " "; else exec /usr/bin/stat "$@"; fi
''')
        self.shim("numfmt", 'echo "${@: -1}"')

    def image(self):
        return {name: (self.root / "images/current" / name).read_bytes()
                for name in ("rootfs.ext4", "vmlinux", "initrd", "manifest.json")}

    def test_a_reinstall_keeps_the_kernel_initrd_and_manifest_of_a_refreshed_image(self):
        # The image refresh swaps images/current as a whole and leaves the pool assets at an older build.
        for name, content in {"rootfs.ext4": "refreshed rootfs", "vmlinux": "refreshed kernel",
                              "initrd": "refreshed initrd", "manifest.json": '{"build":"refreshed"}'}.items():
            (self.root / "images/current").mkdir(parents=True, exist_ok=True)
            (self.root / "images/current" / name).write_text(content)
        for name, content in {"initrd": "older initrd", "manifest.json": '{"build":"older"}'}.items():
            (self.host / "assets" / name).write_text(content)
        before = self.image()
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.image(), before)

    def test_a_kept_image_without_a_kernel_gets_the_kernel_back_and_nothing_else(self):
        (self.root / "images/current").mkdir(parents=True)
        (self.root / "images/current/rootfs.ext4").write_text("refreshed rootfs")
        (self.host / "assets/manifest.json").write_text('{"build":"older"}')
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "images/current/vmlinux").read_text(), "kernel")
        self.assertFalse((self.root / "images/current/manifest.json").exists())

    def test_a_first_install_and_a_replaced_image_take_the_whole_image_from_the_assets(self):
        self.portable_image_copy()
        for build in ("first", "second"):
            with self.subTest(build=build):
                for name in ("rootfs.ext4", "vmlinux", "initrd", "manifest.json"):
                    (self.host / "assets" / name).write_text(f"{build} {name}")
                replace = {"FCD_REPLACE_IMAGE": "1"} if build == "second" else {}
                result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0", **replace)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.image(), {name: f"{build} {name}".encode()
                                                for name in ("rootfs.ext4", "vmlinux", "initrd", "manifest.json")})

    def test_a_saved_image_choice_refuses_a_replaced_image_and_is_never_changed(self):
        self.portable_image_copy()
        for name in ("rootfs.ext4", "vmlinux", "initrd", "manifest.json"):
            (self.host / "assets" / name).write_text(f"first {name}")
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        before = self.image()
        state = self.root / "image-state.json"
        state.write_text('{"current": "img-2", "previous": "current"}\n')
        for name in ("rootfs.ext4", "vmlinux", "initrd", "manifest.json"):
            (self.host / "assets" / name).write_text(f"newer {name}")
        self.calls.write_text("")
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0", FCD_REPLACE_IMAGE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("saved image choice (current: img-2", result.stderr)
        self.assertIn("refused before fcd stopped or anything changed", result.stderr)
        self.assertNotIn("systemctl stop", self.calls.read_text())
        self.assertEqual(self.image(), before)
        # Without FCD_REPLACE_IMAGE the install goes on and keeps both the image and the choice.
        result = self.run_install(FCD_VOLUME_DEVICE=str(self.device), FAKE_SIGNATURE="0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.image(), before)
        self.assertEqual(state.read_text(), '{"current": "img-2", "previous": "current"}\n')

if __name__ == "__main__":
    unittest.main()
