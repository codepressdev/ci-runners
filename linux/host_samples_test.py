from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import host_samples
from host_samples import HostSamples

DAY = host_samples.DAY_S
T0 = datetime(2026, 10, 10, tzinfo=timezone.utc).timestamp()


class HostSamplesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "sched" / "host-samples"

    def rows(self):
        return [
            json.loads(line)
            for path in sorted(self.directory.glob("*.jsonl"))
            for line in path.read_text().splitlines()
        ]

    def test_cadence_uses_sample_clock_and_survives_restart(self):
        writer = HostSamples(self.root)
        self.assertTrue(writer.write({"at": T0, "host": {"available": 42}}))
        for at in (T0, T0 + 14.999, T0 - 100):
            self.assertFalse(writer.write({"at": at}))
        restarted = HostSamples(self.root)
        self.assertFalse(restarted.write({"at": T0 + 14}))
        self.assertTrue(restarted.write({"at": T0 + 15}))
        self.assertEqual(self.rows(), [{"at": T0, "host": {"available": 42}}, {"at": T0 + 15}])

    def test_utc_days_rotate_and_whole_day_retention_survives_restarts(self):
        self.assertEqual(HostSamples(self.root).retention_s, 14 * DAY)
        for day in range(20):
            self.assertTrue(HostSamples(self.root).write({"at": T0 + day * DAY + 12 * 3600}))
        self.assertEqual(
            [path.name for path in sorted(self.directory.iterdir())],
            [f"2026-10-{day:02}.jsonl" for day in range(15, 30)],
        )
        self.assertEqual(len(self.rows()), 15)
        writer = HostSamples(self.root)
        self.assertTrue(writer.write({"at": T0 + 20 * DAY - 1}))
        self.assertTrue(writer.write({"at": T0 + 20 * DAY + 14}))
        self.assertEqual(len(list(self.directory.glob("*.jsonl"))), 15)
        self.assertEqual(self.rows()[-1]["at"], T0 + 20 * DAY + 14)

    def test_fourteen_day_retention_keeps_fifteen_segments_and_removes_only_older(self):
        for day in range(16):
            self.segment(day, 1024)
        self.assertTrue(HostSamples(self.root, interval_s=0).write({"at": T0 + 15 * DAY}))
        self.assertEqual(
            [path.name for path in sorted(self.directory.iterdir())],
            [f"2026-10-{10 + day:02}.jsonl" for day in range(1, 16)],
        )
        self.assertEqual((self.directory / "2026-10-25.jsonl").stat().st_size, 1024 + len(f'{{"at":{T0 + 15 * DAY}}}\n'))

    def test_short_retention_removes_only_expired_daily_segments(self):
        writer = HostSamples(self.root, retention_s=DAY)
        for day in range(3):
            self.assertTrue(writer.write({"at": T0 + day * DAY}))
        self.assertEqual([path.name for path in sorted(self.directory.iterdir())], [
            "2026-10-11.jsonl", "2026-10-12.jsonl",
        ])

    def test_zero_interval_still_obeys_row_daily_and_total_byte_bounds(self):
        row = {"at": T0, "note": "\u00e9"}
        encoded = (json.dumps(row, separators=(",", ":")) + "\n").encode()
        with patch.object(host_samples, "MAX_FILE_BYTES", 2 * len(encoded)):
            writer = HostSamples(self.root, interval_s=0)
            self.assertTrue(writer.write(row))
            self.assertTrue(writer.write(row))
            self.assertFalse(writer.write(row))
            self.assertFalse(HostSamples(self.root, interval_s=0).write(row))
        self.assertEqual(len(self.rows()), 2)
        with patch.object(host_samples, "MAX_ROW_BYTES", 20):
            with self.assertRaisesRegex(ValueError, "row byte limit"):
                writer.write({"at": T0 + 1, "note": "x" * 40})
        self.assertEqual(len(self.rows()), 2)

    def test_total_cap_evicts_oldest_and_never_rewrites_current_segment(self):
        writer = HostSamples(self.root, interval_s=0)
        self.assertTrue(writer.write({"at": T0}))
        size = next(self.directory.iterdir()).stat().st_size
        with patch.object(host_samples, "MAX_TOTAL_BYTES", size):
            self.assertTrue(writer.write({"at": T0 + DAY}))
            self.assertEqual([row["at"] for row in self.rows()], [T0 + DAY])
            self.assertFalse(writer.write({"at": T0 + DAY}))
            self.assertEqual([row["at"] for row in self.rows()], [T0 + DAY])

    def segment(self, day, size):
        # Sparse, so a full-size segment costs no disk; its last byte ends a row.
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"2026-10-{10 + day:02}.jsonl"
        with path.open("wb") as stream:
            stream.truncate(size - 1)
            stream.seek(size - 1)
            stream.write(b"\n")
        return path

    def test_daily_cap_holds_a_full_peak_day_and_refuses_past_it(self):
        row = {"at": T0}
        length = len((json.dumps(row, separators=(",", ":")) + "\n").encode())
        self.assertGreaterEqual(host_samples.MAX_FILE_BYTES, 5760 * host_samples.MAX_ROW_BYTES)
        path = self.segment(0, 200 * 1024 * 1024)  # past the old 128 MiB cap
        writer = HostSamples(self.root, interval_s=0)
        self.assertTrue(writer.write(row))
        self.segment(0, host_samples.MAX_FILE_BYTES - length)
        self.assertTrue(writer.write(row))
        self.assertEqual(path.stat().st_size, host_samples.MAX_FILE_BYTES)
        self.assertFalse(writer.write(row))
        self.assertEqual(path.stat().st_size, host_samples.MAX_FILE_BYTES)

    def test_fourteen_days_of_capped_segments_stay_within_total_bytes(self):
        self.assertEqual(host_samples.MAX_TOTAL_BYTES, host_samples.MAX_FILES * host_samples.MAX_FILE_BYTES)
        self.assertGreaterEqual(host_samples.MAX_TOTAL_BYTES, 15 * host_samples.MAX_FILE_BYTES)
        # Retention keeps all 15 days, so only the byte bound can evict the oversized oldest one.
        oversized = self.segment(0, 2 * host_samples.MAX_FILE_BYTES + 1024 * 1024)
        for day in range(1, 14):
            self.segment(day, host_samples.MAX_FILE_BYTES)
        today = self.segment(14, host_samples.MAX_FILE_BYTES - 1024)
        self.assertTrue(HostSamples(self.root, interval_s=0).write({"at": T0 + 14 * DAY}))
        self.assertFalse(oversized.exists())
        self.assertTrue(today.exists())
        self.assertEqual(len(list(self.directory.glob("*.jsonl"))), 14)
        total = sum(path.stat().st_size for path in self.directory.glob("*.jsonl"))
        self.assertLessEqual(total, host_samples.MAX_TOTAL_BYTES)

    def test_file_count_is_bounded_with_long_retention_and_restarts(self):
        with patch.object(host_samples, "MAX_FILES", 3):
            for day in range(6):
                self.assertTrue(HostSamples(self.root, retention_s=100 * DAY).write({"at": T0 + day * DAY}))
        self.assertEqual([row["at"] for row in self.rows()], [T0 + day * DAY for day in (3, 4, 5)])

    def test_retention_leaves_foreign_files_directories_and_symlinks_alone(self):
        self.directory.mkdir(parents=True)
        foreign = [self.directory / name for name in ("notes.jsonl", "2026-99-01.jsonl", "2026-01-01.jsonl.bak")]
        for path in foreign:
            path.write_text("foreign")
        subdir = self.directory / "2026-01-02.jsonl"
        subdir.mkdir()
        external = self.root / "external.jsonl"
        external.write_text("foreign")
        link = self.directory / "2026-01-03.jsonl"
        link.symlink_to(external)
        self.assertTrue(HostSamples(self.root).write({"at": T0}))
        self.assertEqual([path.read_text() for path in foreign], ["foreign"] * len(foreign))
        self.assertTrue(subdir.is_dir())
        self.assertTrue(link.is_symlink())
        self.assertEqual(external.read_text(), "foreign")

    def test_write_errors_are_visible_and_failed_write_does_not_consume_cadence(self):
        writer = HostSamples(self.root)
        writer.directory.mkdir(parents=True)
        target = writer.directory / "2026-10-10.jsonl"
        target.mkdir()
        with self.assertRaisesRegex(OSError, "regular file"):
            writer.write({"at": T0})
        target.rmdir()
        self.assertTrue(writer.write({"at": T0}))
        with patch.object(Path, "open", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                writer.write({"at": T0 + 15})
        self.assertTrue(writer.write({"at": T0 + 15}))

    def test_incomplete_row_does_not_hide_cadence_or_corrupt_further_rows(self):
        self.assertTrue(HostSamples(self.root).write({"at": T0}))
        target = self.directory / "2026-10-10.jsonl"
        with target.open("ab") as stream:
            stream.write(b'{"at":9999999999')
        before = target.read_bytes()
        writer = HostSamples(self.root)
        self.assertFalse(writer.write({"at": T0 + 14}))
        with self.assertRaisesRegex(OSError, "incomplete row"):
            writer.write({"at": T0 + 15})
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(writer.write({"at": T0 + DAY}))

    def test_symlink_for_current_segment_is_never_followed(self):
        self.directory.mkdir(parents=True)
        external = self.root / "external.jsonl"
        external.write_text("foreign")
        (self.directory / "2026-10-10.jsonl").symlink_to(external)
        with self.assertRaisesRegex(OSError, "regular file"):
            HostSamples(self.root).write({"at": T0})
        self.assertEqual(external.read_text(), "foreign")

    def test_invalid_samples_and_settings_are_rejected(self):
        for at in (None, True, "123", -1, float("nan"), float("inf"), 10**30):
            with self.subTest(at=at), self.assertRaises(ValueError):
                HostSamples(self.root).write({"at": at})
        for sample in ({"at": T0, "bad": object()}, {"at": T0, "bad": float("nan")}):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                HostSamples(self.root).write(sample)
        for kwargs in ({"interval_s": -1}, {"retention_s": -1}, {"interval_s": float("inf")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                HostSamples(self.root, **kwargs)
        self.assertFalse(self.directory.exists())


if __name__ == "__main__":
    unittest.main()
