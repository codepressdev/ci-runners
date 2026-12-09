#!/usr/bin/env python3
"""How much of a guest's files sit in a Firecracker snapshot's memory (its page cache), read-only. Stdlib only.

A restored guest starts with the memory the snapshot captured. A file that was in the guest's page cache then is read
at memory speed; one that was not is read from the VM's disk, at the disk's latency under CI load. This answers the
question for the files a runner start reads: it copies them out of the snapshot's `disk.ext4` with
`debugfs -c` (read-only, no mount, no root) and looks for each 4 KiB page of them in the `memory` file. A page that is
in the file and in the memory is cached; a file that was never read by the guest before the snapshot is 0%.

The snapshot files are read-only for everyone and the memory file of a class fcd serves is locked in the page cache,
so this adds no disk reads for that class; the disk image is read only where the runner's files are.

Exit status: 0 when every group is at least --min-percent resident (default 90), 1 when one is not, 2 when the
snapshot or its files could not be read.
"""

import argparse
import collections
import fnmatch
import hashlib
import json
import mmap
import os
from pathlib import Path
import subprocess
import sys
import tempfile

PAGE = 4096
PREFIX = 16
# What the guest agent warms (firecracker_guest_agent.RUNNER_WARM), as groups to report on. The runner tree and every library
# pattern of RUNNER_WARM are measured; the certificate store, the run scripts and openssl.cnf are warmed but not measured (small
# files, mostly shared with what the guest read at boot). snapshot_residency_test.py fails when RUNNER_WARM gains a path that is
# neither here nor named there as left out, so the two lists cannot drift apart unseen.
GROUPS = (
    ("runner", ("/opt/runner/bin",)),
    ("libraries", ("/usr/lib/x86_64-linux-gnu/libicuuc.so.*", "/usr/lib/x86_64-linux-gnu/libicui18n.so.*",
                   "/usr/lib/x86_64-linux-gnu/libicudata.so.*", "/usr/lib/x86_64-linux-gnu/libssl.so.3",
                   "/usr/lib/x86_64-linux-gnu/libcrypto.so.3", "/usr/lib/x86_64-linux-gnu/libstdc++.so.6",
                   "/usr/lib/x86_64-linux-gnu/libgcc_s.so.1", "/usr/lib/x86_64-linux-gnu/libz.so.1")),
    # Files the guest had read before the snapshot whatever the warm step does: a check that the method sees a cached file.
    ("control", ("/usr/bin/python3.12", "/usr/lib/x86_64-linux-gnu/libc.so.6")),
)


def debugfs(disk, request, run=subprocess.run):
    result = run(["debugfs", "-c", "-R", request, str(disk)], capture_output=True, text=True, timeout=600)
    return result.stdout


def glob_guest(disk, pattern, run=subprocess.run):
    """Guest paths matching `pattern`, which may use * in its last component only."""
    directory, _, name = pattern.rpartition("/")
    if "*" not in name:
        return [pattern]
    listing = debugfs(disk, "ls -p " + directory, run)
    names = [line.split("/")[5] for line in listing.splitlines() if line.count("/") >= 6]
    return [directory + "/" + entry for entry in sorted(names) if fnmatch.fnmatchcase(entry, name)]


def extract(disk, groups, out, run=subprocess.run):
    """Copy each group's guest files under `out/<group>/`, keeping their paths. Returns {group: [Path]}."""
    found = collections.OrderedDict()
    for group, patterns in groups:
        root = Path(out) / group
        root.mkdir(parents=True)
        for pattern in patterns:
            for path in glob_guest(disk, pattern, run):
                target = root / path.lstrip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                # A directory is copied whole by rdump into its parent; both commands report a failed chown (we are not root)
                # after the copy, which is why their output is not checked.
                if pattern.endswith("/bin"):
                    debugfs(disk, f"rdump {path} {target.parent}", run)
                else:
                    debugfs(disk, f"dump {path} {target}", run)
        found[group] = sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())
    return found


def index_pages(files):
    """{first PREFIX bytes of a page: [(file, page number, digest)]} for the whole non-zero pages of `files`."""
    index = collections.defaultdict(list)
    for path in files:
        data = Path(path).read_bytes()
        for number in range(len(data) // PAGE):
            page = data[number * PAGE:(number + 1) * PAGE]
            if any(page[:PREFIX]):
                index[page[:PREFIX]].append((str(path), number, hashlib.blake2b(page, digest_size=8).digest()))
    return index


def scan(memory, index):
    """The set of (file, page number) whose page is somewhere in the `memory` file."""
    found = set()
    with open(memory, "rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if not size:
            return found
        view = mmap.mmap(stream.fileno(), size, prot=mmap.PROT_READ)
        try:
            lookup = index.get
            for offset in range(0, size - PAGE + 1, PAGE):
                candidates = lookup(view[offset:offset + PREFIX])
                if candidates:
                    digest = hashlib.blake2b(view[offset:offset + PAGE], digest_size=8).digest()
                    found.update((name, number) for name, number, wanted in candidates if wanted == digest)
        finally:
            view.close()
    return found


def residency(memory, groups):
    """{group: {"pages": N, "resident": M, "files": F}} for {group: [paths]}."""
    index = index_pages([p for paths in groups.values() for p in paths])
    found = scan(memory, index)
    result = {}
    for group, paths in groups.items():
        names = {str(p) for p in paths}
        pages = [(name, number) for entries in index.values() for name, number, _digest in entries if name in names]
        result[group] = {"files": len(paths), "pages": len(pages), "resident": sum(1 for page in pages if page in found)}
    return result


def measure(snapshot, run=subprocess.run):
    """{group: {"files", "pages", "resident"}} for a class directory (`disk.ext4` and `memory`).

    Raises OSError when the guest's files cannot be copied out (no debugfs, no /opt/runner/bin in the disk)."""
    snapshot = Path(snapshot)
    with tempfile.TemporaryDirectory(prefix="residency-") as scratch:
        groups = extract(snapshot / "disk.ext4", GROUPS, scratch, run)
        if not groups["runner"]:
            raise OSError(f"no /opt/runner/bin in {snapshot / 'disk.ext4'}")
        return residency(snapshot / "memory", {group: paths for group, paths in groups.items() if paths})


def percent(value):
    return 100.0 * value["resident"] / value["pages"] if value["pages"] else 0.0


def render(snapshot, report, minimum):
    lines = [f"{snapshot}: share of each group's non-zero 4 KiB pages found in the snapshot memory"]
    for group, value in report.items():
        lines.append(f'  {group:10s} {value["files"]:4d} files {value["pages"] * PAGE / 2**20:8.1f} MiB  resident {percent(value):5.1f}%'
                     + ("" if group == "control" or percent(value) >= minimum else f"   BELOW {minimum:g}%"))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("snapshot", help="a class directory of fcd's snapshots (disk.ext4 and memory), e.g. /var/lib/fcd/snapshots/small")
    parser.add_argument("--min-percent", type=float, default=90.0, help="runner and library groups below this exit 1 (default: %(default)s)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = measure(args.snapshot)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"snapshot_residency: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"snapshot": args.snapshot, "groups": report}, indent=2) if args.json else render(args.snapshot, report, args.min_percent))
    low = [g for g, v in report.items() if g != "control" and percent(v) < args.min_percent]
    return 1 if low else 0


if __name__ == "__main__":
    sys.exit(main())
