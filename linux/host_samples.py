"""Bounded host-observation history; the scheduler supplies each sample's clock."""

from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import stat

DAY_S = 86400
MAX_ROW_BYTES = 64 * 1024
# A 15 s day is at most 5,760 rows x 64 KiB = 360 MiB, so a full day always fits.
# Measured peak: ~5,600 rows of ~30 KB, about 168 MB a day.
MAX_FILE_BYTES = 512 * 1024 * 1024
# 14 whole UTC days plus the partial current day, with one spare.
MAX_FILES = 16
MAX_TOTAL_BYTES = MAX_FILES * MAX_FILE_BYTES
SEGMENT_NAME = re.compile(r"\d{4}-\d{2}-\d{2}\.jsonl\Z")


def _timestamp(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("host sample at must be a finite epoch timestamp")
    try:
        at = float(value)
        if not math.isfinite(at) or at < 0:
            raise ValueError("host sample at must be a finite epoch timestamp")
        datetime.fromtimestamp(at, timezone.utc)
    except (OverflowError, OSError) as exc:
        raise ValueError("host sample at is outside the supported epoch range") from exc
    return at


class HostSamples:
    """Append at most one JSON row per interval to UTC daily segments.

    A false result means cadence or a hard storage cap skipped the row. Invalid
    samples raise ValueError and filesystem errors propagate as OSError, so the
    scheduler can report them without failing its control loop. Only regular
    files with exact, valid daily names in this dedicated directory are pruned.
    """

    def __init__(self, root: Path, interval_s: float = 15.0, retention_s: float = 1209600.0):
        if not math.isfinite(interval_s) or interval_s < 0:
            raise ValueError("host sample interval must be finite and nonnegative")
        if not math.isfinite(retention_s) or retention_s < 0:
            raise ValueError("host sample retention must be finite and nonnegative")
        self.directory = root / "sched" / "host-samples"
        self.interval_s = interval_s
        self.retention_s = retention_s
        self._last_at: float | None = None
        self._loaded = False

    def _segments(self) -> list[tuple[Path, date, int]]:
        segments = []
        for path in self.directory.iterdir():
            if not SEGMENT_NAME.fullmatch(path.name):
                continue
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                segments.append((path, day, info.st_size))
        return sorted(segments, key=lambda item: item[1])

    def _restore_cadence(self, segments: list[tuple[Path, date, int]]) -> None:
        # Read a bounded tail, even if a pre-existing segment is unexpectedly big.
        # A partial final row must not erase the last complete sample's cadence.
        for path, _, size in reversed(segments):
            with path.open("rb") as stream:
                stream.seek(max(0, size - 2 * MAX_ROW_BYTES))
                tail = stream.read(2 * MAX_ROW_BYTES)
            for line in reversed(tail.split(b"\n")[:-1]):
                try:
                    sample = json.loads(line)
                    self._last_at = _timestamp(sample["at"])
                except (ValueError, KeyError, TypeError):
                    continue
                return

    def write(self, sample: dict) -> bool:
        at = _timestamp(sample.get("at"))
        if self._last_at is not None and at - self._last_at < self.interval_s:
            return False

        # iterencode avoids collecting the entire serialized payload before
        # checking its bound. ensure_ascii makes character and byte counts equal.
        chunks = []
        size = 1  # The terminating newline is part of the row limit.
        try:
            for chunk in json.JSONEncoder(separators=(",", ":"), allow_nan=False).iterencode(sample):
                size += len(chunk)
                if size > MAX_ROW_BYTES:
                    raise ValueError("host sample exceeds the row byte limit")
                chunks.append(chunk)
        except (TypeError, OverflowError, RecursionError) as exc:
            raise ValueError("host sample must be a bounded JSON object") from exc
        row = ("".join(chunks) + "\n").encode("ascii")

        self.directory.mkdir(parents=True, exist_ok=True)
        if self.directory.is_symlink():
            raise OSError("host sample directory must not be a symlink")
        segments = self._segments()
        if not self._loaded:
            self._restore_cadence(segments)
            self._loaded = True
            if self._last_at is not None and at - self._last_at < self.interval_s:
                return False

        today = datetime.fromtimestamp(at, timezone.utc).date()
        # Keep the partial oldest UTC day: 14 days can occupy 15 segments.
        keep_days = min(math.ceil(self.retention_s / DAY_S), MAX_FILES - 1)
        oldest = today - timedelta(days=keep_days)
        retained = []
        for path, day, file_size in segments:
            if day < oldest:
                path.unlink()
            else:
                retained.append((path, day, file_size))

        target = self.directory / f"{today.isoformat()}.jsonl"
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise OSError("host sample segment must be a regular file")
        target_exists = target.exists()
        current_size = next((size for path, _, size in retained if path == target), 0)
        if current_size + len(row) > MAX_FILE_BYTES:
            return False

        # The hard bounds hold even with a zero cadence or very long retention.
        while retained and (
            len(retained) + (not target_exists) > MAX_FILES
            or sum(size for _, _, size in retained) + len(row) > MAX_TOTAL_BYTES
        ):
            removable = next((item for item in retained if item[0] != target), None)
            if removable is None:
                return False
            removable[0].unlink()
            retained.remove(removable)
        if len(row) > MAX_TOTAL_BYTES:
            return False

        with target.open("a+b") as stream:
            if stream.tell():
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    raise OSError("host sample segment ends with an incomplete row")
            stream.write(row)
        self._last_at = at
        return True
