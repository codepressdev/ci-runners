from pathlib import Path
import tempfile
import unittest

from dynamic_admission import GIB, Policy
from live_resources import LiveResources


class LiveResourcesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.proc, self.sys = self.root / "proc", self.root / "sys"
        self.store = self.root / "var" / "lib" / "fcd"
        self.store.mkdir(parents=True)
        self.image = self.root / "var" / "lib" / "fcd.img"
        self.image.touch()
        self.drive_number = "259:0"
        self.drive = self.device("nvme0n1", self.drive_number)
        self.partition = self.device("nvme0n1p2", "259:2", parent=self.drive)
        self.loop = self.device("loop3", "7:3")
        self.put(self.loop / "loop" / "backing_file", str(self.image) + "\n")
        self.mount_rows = [
            self.mount(1, 0, "259:2", Path("/")),
            self.mount(2, 1, "7:3", self.store),
        ]
        self.mountinfo()
        self.cpu()
        self.disk_values = {
            "nvme0n1": ("259:0", 10, 100, 40),
            "nvme0n1p2": ("259:2", 100, 1000, 400),
            "loop3": ("7:3", 1000, 10000, 4000),
        }
        self.diskstats()
        self.reader = LiveResources(self.proc, self.sys, self.store)

    @staticmethod
    def escaped(value):
        return (
            str(value)
            .replace("\\", "\\134")
            .replace(" ", "\\040")
            .replace("\t", "\\011")
            .replace("\n", "\\012")
        )

    @staticmethod
    def put(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def device(self, name, number, parent=None, slot="pci"):
        path = (parent or self.sys / "devices" / slot / "block") / name
        self.put(path / "dev", number + "\n")
        if parent is not None:
            self.put(path / "partition", "2\n")
        link = self.sys / "dev" / "block" / number
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(path, target_is_directory=True)
        return path

    def mount(self, ident, parent, number, point, root="/"):
        return f"{ident} {parent} {number} {self.escaped(root)} {self.escaped(point)} rw shared:1 - xfs /dev/irrelevant rw"

    def mountinfo(self):
        self.put(self.proc / "self" / "mountinfo", "\n".join(self.mount_rows) + "\n")

    def cpu(self, values=(100, 0, 100, 600, 200, 0, 0, 0, 10, 0), cores=4):
        ids = (
            [f"cpu{index}" for index in range(cores)]
            if isinstance(cores, int)
            else cores
        )
        rows = ["cpu " + " ".join(map(str, values))]
        rows.extend(f"{ident} 1 0 1 1 0 0 0 0 0 0" for ident in ids)
        self.put(self.proc / "stat", "\n".join(rows) + "\nctxt 42\n")

    def diskstats(self):
        rows = []
        for name, (number, writes, sectors, milliseconds) in self.disk_values.items():
            major, minor = number.split(":")
            rows.append(
                f"{major} {minor} {name} 0 0 0 0 {writes} 0 {sectors} {milliseconds} 0 0 0"
            )
        self.put(self.proc / "diskstats", "\n".join(rows) + "\n")

    def test_first_sample_is_unknown_then_cpu_and_physical_disk_deltas(self):
        first = self.reader.read(10)
        self.assertEqual(first["cpu_cores"], 4)
        self.assertIsNone(first["cpu_idle_cores"])
        self.assertIsNone(first["disk_write_bps"])
        self.assertIn("7:3@devices/pci/block/loop3", first["disk_device"])
        self.assertIn("259:2@devices/pci/block/nvme0n1/nvme0n1p2", first["disk_device"])
        self.assertIn("259:0@devices/pci/block/nvme0n1", first["disk_device"])
        # 100 user + 200 idle + 100 iowait ticks: iowait is busy, guest
        # overlaps user, so neither adds spare capacity or a second denominator.
        self.cpu((200, 0, 100, 800, 300, 0, 0, 0, 110, 0))
        self.disk_values["nvme0n1"] = ("259:0", 15, 140, 70)
        self.diskstats()
        reading = self.reader.read(14)
        self.assertEqual(reading["cpu_idle_fraction"], 0.5)
        self.assertEqual(reading["cpu_idle_cores"], 2)
        self.assertEqual(reading["disk_write_bps"], 40 * 512 / 4)
        self.assertEqual(reading["disk_write_latency_ms"], 6)
        self.assertIsNone(reading["resource_error"])

    def test_store_symlink_nested_bind_mount_and_escaped_paths(self):
        pool = self.root / "pool with\tspaces\\040suffix"
        backing = pool / "images" / "fcd.img\n"
        self.put(backing, "")
        drive = self.device("nvme8n1", "259:8")
        self.device("nvme8n1p1", "259:9", parent=drive)
        # Root is a bind of a subdirectory. Its source text is intentionally
        # unrelated: major:minor and sysfs, rather than source/name, are authority.
        self.mount_rows.append(self.mount(3, 1, "259:9", pool, root="/bound directory"))
        self.mountinfo()
        self.put(self.loop / "loop" / "backing_file", str(backing) + "\n")
        alias = self.root / "store-alias"
        alias.symlink_to(self.store, target_is_directory=True)
        self.disk_values["nvme8n1"] = ("259:8", 5, 10, 15)
        self.diskstats()
        reading = LiveResources(self.proc, self.sys, alias).read(0)
        self.assertIn("259:8@devices/pci/block/nvme8n1", reading["disk_device"])
        self.assertIn("/bound directory", reading["disk_device"])
        self.assertNotIn("259:0@", reading["disk_device"])

    def test_longest_mount_match_respects_path_components(self):
        child = self.store / "vms"
        child.mkdir()
        unrelated = self.root / "var" / "lib" / "fcd-unrelated"
        unrelated.mkdir()
        self.device("sdb", "8:16")
        self.device("sdc", "8:32")
        self.mount_rows.extend(
            [self.mount(3, 1, "8:32", unrelated), self.mount(4, 2, "8:16", child)]
        )
        self.mountinfo()
        self.disk_values.update({"sdb": ("8:16", 1, 1, 1), "sdc": ("8:32", 1, 1, 1)})
        self.diskstats()
        self.assertIn(
            "8:16@", LiveResources(self.proc, self.sys, child).read(0)["disk_device"]
        )
        self.assertIn("259:0@", self.reader.read(0)["disk_device"])

    def test_overmount_hides_old_nested_mount_even_when_it_is_longer(self):
        child = self.store / "vms"
        child.mkdir()
        self.device("sdb", "8:16")
        self.device("sdc", "8:32")
        self.mount_rows.extend(
            [self.mount(3, 2, "8:16", child), self.mount(4, 2, "8:32", self.store)]
        )
        self.mountinfo()
        self.disk_values.update({"sdb": ("8:16", 1, 1, 1), "sdc": ("8:32", 1, 1, 1)})
        self.diskstats()
        reading = LiveResources(self.proc, self.sys, child).read(0)
        self.assertIn("8:32@", reading["disk_device"])
        self.assertNotIn("8:16@", reading["disk_device"])

    def test_recursive_loop_backing_chain_and_cycle(self):
        outer_pool = self.root / "outer-pool"
        outer_pool.mkdir()
        outer_image = outer_pool / "fcd.img"
        outer_image.touch()
        loop7 = self.device("loop7", "7:7")
        self.put(loop7 / "loop" / "backing_file", str(self.image) + "\n")
        self.put(self.loop / "loop" / "backing_file", str(outer_image) + "\n")
        self.mount_rows.append(self.mount(3, 1, "7:7", outer_pool))
        self.mountinfo()
        first = self.reader.read(0)
        self.assertIn("7:3@", first["disk_device"])
        self.assertIn("7:7@", first["disk_device"])
        self.assertIn("259:0@", first["disk_device"])
        cycle = self.store / "cycle.img"
        cycle.touch()
        self.put(loop7 / "loop" / "backing_file", str(cycle) + "\n")
        missing = self.reader.read(15)
        self.assertIsNone(missing["disk_device"])
        self.assertIsNone(missing["disk_write_bps"])
        self.assertIn("disk:unavailable", missing["resource_error"])

    def test_direct_new_disk_move_resets_the_delta_then_uses_new_counters(self):
        old_identity = self.reader.read(0)["disk_device"]
        self.device("nvme9n1", "259:16")
        self.mount_rows[1] = self.mount(2, 1, "259:16", self.store)
        self.mountinfo()
        self.disk_values["nvme9n1"] = ("259:16", 1000, 100000, 2000)
        self.diskstats()
        moved = self.reader.read(15)
        self.assertNotEqual(old_identity, moved["disk_device"])
        self.assertIsNone(moved["disk_write_bps"])
        self.assertIsNone(moved["disk_write_latency_ms"])
        self.assertIn("disk:device_changed", moved["resource_error"])
        self.disk_values["nvme9n1"] = ("259:16", 1010, 100300, 2030)
        self.diskstats()
        reading = self.reader.read(30)
        self.assertEqual(reading["disk_write_bps"], 300 * 512 / 15)
        self.assertEqual(reading["disk_write_latency_ms"], 3)

    def test_same_major_minor_sysfs_identity_change_resets_the_delta(self):
        self.put(self.drive / "device" / "serial", "old-drive\n")
        old_identity = self.reader.read(0)["disk_device"]
        self.put(self.drive / "device" / "serial", "replacement-drive\n")
        self.disk_values["nvme0n1"] = ("259:0", 100, 10000, 1000)
        self.diskstats()
        reading = self.reader.read(15)
        self.assertNotEqual(reading["disk_device"], old_identity)
        self.assertIn("replacement-drive", reading["disk_device"])
        self.assertIsNone(reading["disk_write_bps"])

    def drive_identity(self, diskseq, wwid="eui.0025385b71b0ff01", serial="S5P2NG0R"):
        """A fresh reader's identity for the store drive with these sysfs attributes."""
        self.put(self.drive / "diskseq", f"{diskseq}\n")
        self.put(self.drive / "wwid", f"{wwid}\n")
        self.put(self.drive / "device" / "serial", f"{serial}\n")
        return LiveResources(self.proc, self.sys, self.store).read(0)["disk_device"]

    def rated_decision(self, ratings, **drive):
        """A policy's decision on two consecutive low-IO samples of the store drive."""
        mib = 1024 ** 2
        self.drive_identity(**drive)
        reader = LiveResources(self.proc, self.sys, self.store)
        policy = Policy({"disk_capacity_rating_bps_by_device": ratings})
        demand = {"memory_gib": 1, "cpu_cores": 0.25, "disk_write_bps": mib, "scratch_gib": 0}
        forecast = {"p50": dict(demand), "p90": dict(demand), "samples": 20, "source": "job"}
        snap = None
        for at, sectors in ((0, 100), (15, 100 + 50 * mib * 15 // 512)):
            self.cpu((200 + at, 0, 100, 800 + 10 * at, 300, 0, 0, 0, 110, 0))
            self.disk_values["nvme0n1"] = (self.drive_number, 10 + at, sectors, 40 + at)
            self.diskstats()
            snap = {"sample_at": at, "mem_available_gib": 150, "mem_psi": 0, "cpu_psi": 0,
                    "slice_current": 60 * GIB, "slice_raw_current": 70 * GIB,
                    "slice_high": 240 * GIB, "slice_max": 280 * GIB,
                    **reader.read(at), "io_full_psi": 0}
            policy.observe(snap, at)
        self.assertIsNone(snap["resource_error"])
        return policy.decide("medium", forecast, snap, [], 15)

    def test_reboot_renumbered_diskseq_keeps_the_identity_and_its_rating(self):
        before, after = self.drive_identity(diskseq=10), self.drive_identity(diskseq=11)
        self.assertEqual(before, after)
        self.assertNotIn("diskseq", before)
        self.assertIn("259:0@devices/pci/block/nvme0n1;wwid=eui.0025385b71b0ff01;device/serial=S5P2NG0R", before)
        decision = self.rated_decision({before: 500 * 1024 ** 2}, diskseq=11)
        self.assertTrue(decision["allowed"])
        self.assertEqual((decision["capacity_rating_bps"], decision["capacity_source"]),
                         (500 * 1024 ** 2, "rating_floor"))

    def test_a_swapped_drive_on_the_same_major_minor_is_unrated(self):
        rated = self.drive_identity(diskseq=10)
        for drive in ({"wwid": "eui.ffffffffffffffff"}, {"serial": "REPLACEMENT"}):
            with self.subTest(**drive):
                swapped = self.drive_identity(diskseq=10, **drive)
                self.assertNotEqual(swapped, rated)
                self.assertIn("259:0@devices/pci/block/nvme0n1;", swapped)  # same major:minor and path
                decision = self.rated_decision({rated: 500 * 1024 ** 2}, diskseq=10, **drive)
                self.assertEqual(decision["signal"], "disk_capacity_unknown")
                self.assertNotIn("capacity_rating_bps", decision)

    def test_a_legacy_rating_key_with_diskseq_matches_the_live_identity(self):
        live = self.drive_identity(diskseq=11)
        drive = "259:0@devices/pci/block/nvme0n1"
        # The key as the identity spelled it before diskseq was dropped, from an earlier boot.
        legacy = live.replace(drive + ";", drive + ";diskseq=10;")
        self.assertIn(";diskseq=10;wwid=", legacy)
        decision = self.rated_decision({legacy: 500 * 1024 ** 2}, diskseq=11)
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["capacity_rating_bps"], 500 * 1024 ** 2)
        other = legacy.replace("wwid=eui.0025385b71b0ff01", "wwid=eui.ffffffffffffffff")
        decision = self.rated_decision({other: 500 * 1024 ** 2}, diskseq=11)
        self.assertEqual(decision["signal"], "disk_capacity_unknown")

    def reboot(self, drive, partition, slot):
        """A fresh /proc and /sys where the kernel numbered and placed the same drive anew."""
        self.proc, self.sys = self.root / f"proc-{drive}", self.root / f"sys-{drive}"
        self.drive_number = drive
        self.drive = self.device("nvme0n1", drive, slot=slot)
        self.device("nvme0n1p2", partition, parent=self.drive)
        loop = self.device("loop3", "7:3")
        self.put(loop / "loop" / "backing_file", str(self.image) + "\n")
        self.mount_rows = [self.mount(1, 0, partition, Path("/")), self.mount(2, 1, "7:3", self.store)]
        self.mountinfo()
        self.cpu()
        self.disk_values = {"nvme0n1": (drive, 10, 100, 40), "nvme0n1p2": (partition, 100, 1000, 400),
                            "loop3": ("7:3", 1000, 10000, 4000)}
        self.diskstats()

    def test_a_reboot_that_renumbers_minors_and_moves_the_slot_keeps_the_rating(self):
        rated = self.drive_identity(diskseq=10)
        legacy = rated.replace("nvme0n1;", "nvme0n1;diskseq=10;")
        for drive, partition, slot in (("259:3", "259:4", "pci"), ("259:7", "259:9", "pci0000:40")):
            with self.subTest(drive=drive, slot=slot):
                self.reboot(drive, partition, slot)
                live = self.drive_identity(diskseq=11)
                self.assertNotEqual(live, rated)
                self.assertIn(f"{drive}@devices/{slot}/block/nvme0n1;wwid=", live)
                for key in (rated, legacy):
                    decision = self.rated_decision({key: 500 * 1024 ** 2}, diskseq=11)
                    self.assertTrue(decision["allowed"])
                    self.assertEqual((decision["capacity_rating_bps"], decision["capacity_source"]),
                                     (500 * 1024 ** 2, "rating_floor"))
                    self.assertEqual(decision["device_chain"], live)
                for drive_ids in ({"serial": "REPLACEMENT"}, {"wwid": "eui.ffffffffffffffff"}):
                    decision = self.rated_decision({rated: 500 * 1024 ** 2}, diskseq=11, **drive_ids)
                    self.assertEqual(decision["signal"], "disk_capacity_unknown")

    def test_disk_counter_resets_are_unknown_and_rebaseline(self):
        for reset in ((9, 200, 80), (20, 90, 80), (20, 200, 39)):
            with self.subTest(reset=reset):
                self.disk_values["nvme0n1"] = ("259:0", 10, 100, 40)
                self.diskstats()
                reader = LiveResources(self.proc, self.sys, self.store)
                reader.read(0)
                self.disk_values["nvme0n1"] = ("259:0", *reset)
                self.diskstats()
                reading = reader.read(10)
                self.assertIsNone(reading["disk_write_bps"])
                self.assertIsNone(reading["disk_write_latency_ms"])
                self.assertIn("disk:counter_reset", reading["resource_error"])
                self.disk_values["nvme0n1"] = (
                    "259:0",
                    reset[0] + 2,
                    reset[1] + 10,
                    reset[2] + 6,
                )
                self.diskstats()
                next_reading = reader.read(20)
                self.assertEqual(next_reading["disk_write_bps"], 512)
                self.assertEqual(next_reading["disk_write_latency_ms"], 3)

    def test_cpu_counter_reset_and_topology_change_are_unknown(self):
        self.reader.read(0)
        self.cpu((1000, 0, 100, 500, 200, 0, 0, 0))
        reset = self.reader.read(15)
        self.assertIsNone(reset["cpu_idle_fraction"])
        self.assertIn("cpu:counter_reset", reset["resource_error"])
        self.cpu((1100, 0, 100, 700, 200, 0, 0, 0))
        self.assertAlmostEqual(self.reader.read(30)["cpu_idle_fraction"], 2 / 3)
        self.cpu((1200, 0, 100, 800, 200, 0, 0, 0), cores=3)
        changed = self.reader.read(45)
        self.assertEqual(changed["cpu_cores"], 3)
        self.assertIsNone(changed["cpu_idle_cores"])
        self.assertIn("cpu:cpu_set_changed", changed["resource_error"])

    def test_nonpositive_elapsed_and_no_ticks_do_not_fabricate_rates(self):
        for next_time in (10, 5):
            with self.subTest(next_time=next_time):
                reader = LiveResources(self.proc, self.sys, self.store)
                reader.read(10)
                reading = reader.read(next_time)
                self.assertIsNone(reading["cpu_idle_cores"])
                self.assertIsNone(reading["disk_write_bps"])
                self.assertIsNone(reading["disk_write_latency_ms"])
                self.assertIn("cpu:nonpositive_elapsed", reading["resource_error"])
                self.assertIn("disk:nonpositive_elapsed", reading["resource_error"])
        self.reader.read(0)
        unchanged = self.reader.read(15)
        self.assertIsNone(unchanged["cpu_idle_fraction"])
        self.assertEqual(unchanged["disk_write_bps"], 0)
        self.assertIsNone(unchanged["disk_write_latency_ms"])
        self.assertEqual(unchanged["resource_error"], "cpu:no_ticks")
        self.cpu((200, 0, 100, 800, 300, 0, 0, 0, 110, 0))
        idle_disk = self.reader.read(30)
        self.assertEqual(idle_disk["disk_write_bps"], 0)
        self.assertIsNone(idle_disk["disk_write_latency_ms"])
        self.assertIsNone(idle_disk["resource_error"])

    def test_valid_disk_pressure_suspends_floor_despite_real_cpu_no_ticks_and_recovers(self):
        mib = 1024 ** 2
        sectors_per_sample = 50 * mib * 15 // 512

        def sample(at, io_full):
            return {"sample_at": at, "mem_available_gib": 150, "mem_psi": 0, "cpu_psi": 0,
                    "slice_current": 60 * GIB, "slice_raw_current": 70 * GIB,
                    "slice_high": 240 * GIB, "slice_max": 280 * GIB,
                    **self.reader.read(at), "io_full_psi": io_full}

        demand = {"memory_gib": 1, "cpu_cores": 0.25, "disk_write_bps": 10 * mib, "scratch_gib": 0}
        forecast = {"p50": dict(demand), "p90": dict(demand), "samples": 20, "source": "job"}
        baseline = sample(0, 0)
        device = baseline["disk_device"]
        self.assertIsNotNone(device)
        self.assertIsNone(baseline["disk_write_bps"])
        policy = Policy({"disk_capacity_rating_bps_by_device": {device: 500 * mib}})
        policy.observe(baseline, 0)
        self.assertIsNone(policy.status()["capacity_bps"])

        self.cpu((200, 0, 100, 800, 300, 0, 0, 0, 110, 0))
        self.disk_values["nvme0n1"] = ("259:0", 20, 100 + sectors_per_sample, 60)
        self.diskstats()
        low_io = sample(15, 0)
        self.assertIsNone(low_io["resource_error"])
        self.assertEqual(low_io["disk_write_bps"], 50 * mib)
        policy.observe(low_io, 15)
        self.assertEqual(policy.status()["capacity_bps"], 500 * mib)
        self.assertEqual(policy.status()["capacity_source"], "rating_floor")
        self.assertEqual(policy.status()["capacity_floor_state"], "active")
        self.assertTrue(policy.decide("medium", forecast, low_io, [], 15)["allowed"])

        # Leave the real CPU counters unchanged while the physical disk advances.
        self.disk_values["nvme0n1"] = ("259:0", 30, 100 + 2 * sectors_per_sample, 80)
        self.diskstats()
        pressured = sample(30, 30)
        self.assertEqual(pressured["resource_error"], "cpu:no_ticks")
        self.assertIsNone(pressured["cpu_idle_cores"])
        self.assertEqual(pressured["disk_device"], device)
        self.assertEqual(pressured["disk_write_bps"], 50 * mib)
        policy.observe(pressured, 30)
        self.assertEqual(policy.status()["capacity_bps"], 40 * mib)
        self.assertEqual(policy.status()["capacity_source"], "pressure_downshift")
        self.assertEqual(policy.status()["capacity_floor_state"], "suspended")
        self.assertEqual(policy.status()["capacity_floor_reason"], "io_full_psi_at_or_above_max")
        self.assertFalse(policy.decide("medium", forecast, pressured, [], 30)["allowed"])

        self.cpu((300, 0, 100, 1000, 400, 0, 0, 0, 210, 0))
        self.disk_values["nvme0n1"] = ("259:0", 40, 100 + 3 * sectors_per_sample, 100)
        self.diskstats()
        recovered = sample(45, 0)
        self.assertIsNone(recovered["resource_error"])
        policy.observe(recovered, 45)
        result = policy.decide("medium", forecast, recovered, [], 45)
        self.assertEqual(result["capacity_bps"], 500 * mib)
        self.assertEqual(result["capacity_estimate_bps"], 40 * mib)
        self.assertEqual(result["capacity_source"], "rating_floor")
        self.assertEqual(result["capacity_floor_state"], "active")
        self.assertEqual(result["capacity_floor_reason"], "io_full_psi_below_recover")
        self.assertEqual(result["signal"], "headroom")
        self.assertTrue(result["allowed"])

    def test_missing_cpu_and_disk_reads_clear_only_their_own_baseline(self):
        self.reader.read(0)
        cpu_text = (self.proc / "stat").read_text()
        (self.proc / "stat").unlink()
        self.disk_values["nvme0n1"] = ("259:0", 20, 200, 80)
        self.diskstats()
        missing_cpu = self.reader.read(10)
        self.assertIsNone(missing_cpu["cpu_cores"])
        self.assertEqual(missing_cpu["disk_write_bps"], 100 * 512 / 10)
        self.assertIn("cpu:unavailable", missing_cpu["resource_error"])
        self.put(self.proc / "stat", cpu_text)
        disk_text = (self.proc / "diskstats").read_text()
        (self.proc / "diskstats").unlink()
        missing_disk = self.reader.read(20)
        self.assertIn("cpu:first_sample", missing_disk["resource_error"])
        self.assertIsNotNone(missing_disk["disk_device"])
        self.assertIsNone(missing_disk["disk_write_bps"])
        self.assertIn("disk:unavailable", missing_disk["resource_error"])
        self.put(self.proc / "diskstats", disk_text)
        self.assertIn("disk:first_sample", self.reader.read(30)["resource_error"])

    def test_missing_mount_sysfs_backing_and_malformed_counters_are_safe(self):
        paths = [
            self.proc / "self" / "mountinfo",
            self.drive / "dev",
            self.loop / "loop" / "backing_file",
        ]
        for path in paths:
            with self.subTest(path=path):
                before = path.read_text()
                path.unlink()
                reading = LiveResources(self.proc, self.sys, self.store).read(0)
                self.assertIsNone(reading["disk_device"])
                self.assertIn("disk:unavailable", reading["resource_error"])
                self.put(path, before)
        self.put(self.proc / "stat", "cpu invalid values\ncpu0 1 2 3 4\n")
        self.put(
            self.proc / "diskstats", "259 0 nvme0n1 0 0 0 0 broken 0 100 40 0 0 0\n"
        )
        reading = self.reader.read(0)
        self.assertIsNone(reading["cpu_idle_fraction"])
        self.assertIsNone(reading["disk_write_bps"])
        self.assertEqual(reading["resource_error"], "cpu:unavailable; disk:unavailable")

    def test_linear_mapper_follows_one_slave_and_multiple_slaves_are_unknown(self):
        mapper = self.device("dm-0", "253:0")
        (mapper / "slaves").mkdir()
        (mapper / "slaves" / self.partition.name).symlink_to(
            self.partition, target_is_directory=True
        )
        self.mount_rows[0] = self.mount(1, 0, "253:0", Path("/"))
        self.mountinfo()
        self.assertIn("259:0@", self.reader.read(0)["disk_device"])
        second = self.device("sdb", "8:16")
        (mapper / "slaves" / "sdb").symlink_to(second, target_is_directory=True)
        reading = self.reader.read(15)
        self.assertIsNone(reading["disk_device"])
        self.assertIn("disk:unavailable", reading["resource_error"])

    def test_invalid_clock_clears_baselines(self):
        self.reader.read(0)
        reading = self.reader.read(float("nan"))
        self.assertEqual(reading["resource_error"], "clock:invalid")
        self.assertTrue(
            all(
                value is None
                for key, value in reading.items()
                if key != "resource_error"
            )
        )
        self.assertEqual(
            self.reader.read(15)["resource_error"],
            "cpu:first_sample; disk:first_sample",
        )


if __name__ == "__main__":
    unittest.main()
