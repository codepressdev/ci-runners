"""Linux CPU and store-device deltas, with an injected sample clock and roots."""

from dataclasses import dataclass
import math
from pathlib import Path
import re


def _unescape(value: str) -> str:
    # mountinfo escapes whitespace and backslashes with these octal sequences.
    return re.sub(r"\\(040|011|012|134)", lambda match: chr(int(match[1], 8)), value)


@dataclass(frozen=True)
class _Mount:
    ident: str
    parent: str
    device: str
    root: str
    point: Path


class LiveResources:
    """Read-only, single-owner sampler. No first/reset/missing delta is a zero.

    CPU idle excludes iowait. Disk latency is mean write completion latency
    (delta milliseconds writing / delta completed writes); no completions means
    unknown latency, even when the measured throughput is zero. Only the last
    CPU and last device counters are retained, and failed reads clear them.
    """

    def __init__(
        self,
        proc: Path = Path("/proc"),
        sys: Path = Path("/sys"),
        store: Path = Path("/var/lib/fcd"),
    ):
        self.proc, self.sys, self.store = Path(proc), Path(sys), Path(store)
        self._cpu_previous = None
        self._disk_previous = None

    def _cpu(self) -> tuple[tuple[str, ...], tuple[int, ...]]:
        counters = None
        cores = set()
        for line in (self.proc / "stat").read_text().splitlines():
            fields = line.split()
            if not fields:
                continue
            if fields[0] == "cpu":
                if len(fields) < 5:
                    raise ValueError("missing CPU counters")
                # guest/guest_nice are already included in user/nice.
                counters = tuple(int(value) for value in fields[1:9])
            elif re.fullmatch(r"cpu\d+", fields[0]):
                cores.add(fields[0])
        if counters is None or not cores or any(value < 0 for value in counters):
            raise ValueError("missing CPU counters")
        return tuple(sorted(cores)), counters

    def _mounts(self) -> list[_Mount]:
        mounts = []
        for line in (self.proc / "self" / "mountinfo").read_text().splitlines():
            before, separator, after = line.partition(" - ")
            fields = before.split()
            if not separator or len(fields) < 6 or len(after.split()) < 3:
                continue
            if not re.fullmatch(r"\d+:\d+", fields[2]):
                continue
            mounts.append(
                _Mount(
                    fields[0],
                    fields[1],
                    fields[2],
                    _unescape(fields[3]),
                    Path(_unescape(fields[4])),
                )
            )
        return mounts

    @staticmethod
    def _mount_for(path: Path, mounts: list[_Mount]) -> _Mount:
        candidates = sorted(
            (mount for mount in mounts if path.is_relative_to(mount.point)),
            key=lambda mount: len(mount.point.parts),
            reverse=True,
        )
        by_id = {mount.ident: mount for mount in mounts}
        covered = {
            (mount.point, mount.parent)
            for mount in mounts
            if mount.ident != mount.parent
        }
        for candidate in candidates:
            # An overmount hides submounts of the previous mount too. Walking
            # parents prevents an old, hidden child winning the longest match.
            current = candidate
            visited, checked_points = set(), set()
            hidden = False
            while current is not None and current.ident not in visited:
                if (
                    current.point not in checked_points
                    and (current.point, current.ident) in covered
                ):
                    hidden = True
                    break
                visited.add(current.ident)
                checked_points.add(current.point)
                current = by_id.get(current.parent)
            if not hidden:
                return candidate
        raise ValueError("no visible store mount")

    def _block(self, device: str) -> tuple[Path, str]:
        if not re.fullmatch(r"\d+:\d+", device):
            raise ValueError("invalid block device")
        node = (self.sys / "dev" / "block" / device).resolve(strict=True)
        if (node / "dev").read_text().strip() != device:
            raise ValueError("block mapping changed")
        identity = f"{device}@{node.relative_to(self.sys.resolve()).as_posix()}"
        # Not `diskseq`: the kernel renumbers it on every boot, which unkeyed the
        # configured disk rating after each reboot. wwid and serial name the drive.
        for name in ("wwid", "device/wwid", "device/serial"):
            try:
                value = (node / name).read_text().strip()
            except (OSError, UnicodeError):
                continue
            if value:
                identity += f";{name}={value[:256]}"
        return node, identity

    def _disk_device(self) -> tuple[str, str]:
        mounts = self._mounts()
        mount = self._mount_for(self.store.resolve(strict=True), mounts)
        device = mount.device
        chain = [f"mount={mount.device}:{mount.root}@{mount.point}"]
        visited = set()
        for _ in range(16):
            if device in visited:
                raise ValueError("cyclic block backing chain")
            visited.add(device)
            node, identity = self._block(device)
            chain.append(identity)
            if (node / "partition").exists():
                # Observe the whole physical drive, including other partitions
                # competing for its write cache, and never infer names by suffix.
                device = (node.parent / "dev").read_text().strip()
                continue
            backing = node / "loop" / "backing_file"
            if backing.exists():
                # Unlike mountinfo, the kernel emits this sysfs path literally
                # followed by one newline (drivers/block/loop.c).
                name = backing.read_text().removesuffix("\n")
                if not name.startswith("/"):
                    raise ValueError("loop backing file is not absolute")
                backing_path = Path(name).resolve(strict=True)
                chain.append(f"backing={backing_path}")
                mount = self._mount_for(backing_path, mounts)
                chain.append(f"mount={mount.device}:{mount.root}@{mount.point}")
                device = mount.device
                continue
            # A single slave can be followed (e.g. a linear device mapper).
            # Multiple physical devices have no single-device capacity signal.
            slaves = (
                sorted((node / "slaves").iterdir())
                if (node / "slaves").exists()
                else []
            )
            if len(slaves) > 1:
                raise ValueError("multiple backing devices")
            if slaves:
                device = (slaves[0] / "dev").read_text().strip()
                continue
            if node.name.startswith("loop"):
                raise ValueError("loop backing file is missing")
            return " -> ".join(chain), device
        raise ValueError("block backing chain is too deep")

    def _disk(self, device: str) -> tuple[int, int, int]:
        for line in (self.proc / "diskstats").read_text().splitlines():
            fields = line.split()
            if len(fields) >= 11 and f"{fields[0]}:{fields[1]}" == device:
                counters = tuple(int(fields[index]) for index in (7, 9, 10))
                if any(value < 0 for value in counters):
                    break
                return counters
        raise ValueError("missing disk write counters")

    def read(self, now: float) -> dict:
        out = dict(
            cpu_cores=None,
            cpu_idle_cores=None,
            cpu_idle_fraction=None,
            disk_device=None,
            disk_write_bps=None,
            disk_write_latency_ms=None,
            resource_error=None,
        )
        errors = []
        try:
            valid_time = math.isfinite(now)
        except (TypeError, OverflowError):
            valid_time = False
        if not valid_time:
            self._cpu_previous = self._disk_previous = None
            out["resource_error"] = "clock:invalid"
            return out

        try:
            cores, counters = self._cpu()
            previous = self._cpu_previous
            self._cpu_previous = (now, cores, counters)
            out["cpu_cores"] = len(cores)
            if previous is None:
                errors.append("cpu:first_sample")
            elif previous[1] != cores or len(previous[2]) != len(counters):
                errors.append("cpu:cpu_set_changed")
            elif now <= previous[0]:
                errors.append("cpu:nonpositive_elapsed")
            else:
                delta = tuple(value - old for value, old in zip(counters, previous[2]))
                if any(value < 0 for value in delta):
                    errors.append("cpu:counter_reset")
                elif sum(delta) == 0:
                    errors.append("cpu:no_ticks")
                else:
                    out["cpu_idle_fraction"] = delta[3] / sum(delta)
                    out["cpu_idle_cores"] = len(cores) * out["cpu_idle_fraction"]
        except (OSError, ValueError, RuntimeError):
            self._cpu_previous = None
            errors.append("cpu:unavailable")

        try:
            identity, device = self._disk_device()
            out["disk_device"] = identity
            counters = self._disk(device)
            previous = self._disk_previous
            self._disk_previous = (now, identity, counters)
            if previous is None:
                errors.append("disk:first_sample")
            elif previous[1] != identity:
                errors.append("disk:device_changed")
            elif now <= previous[0]:
                errors.append("disk:nonpositive_elapsed")
            else:
                writes, sectors, milliseconds = tuple(
                    value - old for value, old in zip(counters, previous[2])
                )
                if min(writes, sectors, milliseconds) < 0:
                    errors.append("disk:counter_reset")
                else:
                    out["disk_write_bps"] = sectors * 512 / (now - previous[0])
                    if writes:
                        out["disk_write_latency_ms"] = milliseconds / writes
        except (OSError, ValueError, RuntimeError):
            self._disk_previous = None
            errors.append("disk:unavailable")
        out["resource_error"] = "; ".join(errors) or None
        return out
