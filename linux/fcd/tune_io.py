#!/usr/bin/env python3
"""Root operator tool: the two live, reversible host changes that cut fcd's disk I/O.

    python3 -I tune_io.py status                         # any user: what is set now
    sudo python3 -I tune_io.py apply loop-dio            # direct I/O on the volume's loop device
    sudo python3 -I tune_io.py apply writeback           # keep ephemeral VM writes dirty in RAM
    sudo python3 -I tune_io.py rollback [loop-dio|writeback]
    add --dry-run to any apply/rollback to print what it would do.

Neither change stops fcd or a VM.

loop-dio   `losetup --direct-io=on` on the loop device behind the volume. The kernel
           freezes that queue for a moment and syncs what ext4 holds for the image.
           Persisted by the names' fcd_tune_unit (UNIT: oneshot, after the mount).
writeback  vm.dirty_expire_centisecs and the dirty thresholds, so the data a VM writes
           stays in RAM for its lifetime and dies with it instead of being flushed after
           30 s. The first apply saves the original values; rollback restores them.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def _ci_names():
    """ci_names from beside this file (installed, where the installer also writes names.json) or from the package
    directory above it (the source tree). `python3 -I` puts neither on sys.path; no other place is ever tried."""
    import importlib.util

    here = Path(__file__).resolve().parent
    for candidate in (here / "ci_names.py", here.parent / "ci_names.py"):
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("ci_names", candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ImportError(f"ci_names.py is neither beside {here} nor in its parent directory")


ci_names = _ci_names()
# The host's names: names.json the installer wrote beside this file, else the defaults.
NAMES = ci_names.installed(Path(__file__).resolve().parent)

GIB = 1 << 30
UNIT = NAMES.fcd_tune_unit
SYSCTL_FILE = NAMES.fcd_sysctl_file
VM_KEYS = (
    "dirty_expire_centisecs dirty_writeback_centisecs dirty_ratio dirty_background_ratio "
    "dirty_bytes dirty_background_bytes"
).split()
# What the host ran with before this tool (Ubuntu's kernel defaults).
DEFAULTS = {
    "dirty_expire_centisecs": 3000,
    "dirty_writeback_centisecs": 500,
    "dirty_ratio": 20,
    "dirty_background_ratio": 10,
    "dirty_bytes": 0,
    "dirty_background_bytes": 0,
}
SAFE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


class Failure(Exception):
    pass


class Env:
    """Every path and command goes through here so tests can use a fake tree."""

    def __init__(
        self,
        root="/var/lib/fcd",
        proc="/proc",
        sys_="/sys",
        etc="/etc",
        state=NAMES.fcd_tune_state,
        libexec=NAMES.fcd_libexec,
        euid=None,
        run=None,
        dry_run=False,
        out=print,
    ):
        self.root, self.proc, self.sys, self.etc = (
            str(root),
            Path(proc),
            Path(sys_),
            Path(etc),
        )
        self.state, self.libexec = Path(state), Path(libexec)
        self.euid = os.geteuid() if euid is None else euid
        self.dry_run, self.out = dry_run, out
        self._run = run or self._subprocess

    @staticmethod
    def _subprocess(argv):
        env = {"PATH": SAFE_PATH, "LC_ALL": "C"}
        done = subprocess.run(
            argv, env=env, capture_output=True, text=True, timeout=120
        )
        if done.returncode:
            raise Failure(
                f"{' '.join(argv)} failed ({done.returncode}): {(done.stderr or done.stdout).strip()[:300]}"
            )
        return done.stdout

    def read(self, path, default=""):
        try:
            return Path(path).read_text()
        except OSError:
            return default

    def do(self, argv):
        self.out(("would run: " if self.dry_run else "run: ") + " ".join(argv))
        return "" if self.dry_run else self._run(argv)

    def write(self, path, text, mode=0o644):
        self.out(("would write " if self.dry_run else "write ") + str(path))
        if self.dry_run:
            return
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)
        os.chmod(path, mode)

    def remove(self, path):
        if Path(path).exists():
            self.out(("would remove " if self.dry_run else "remove ") + str(path))
            if not self.dry_run:
                Path(path).unlink()

    def need_root(self):
        if self.euid != 0 and not self.dry_run:
            raise Failure(
                "this needs root (re-run with sudo), or add --dry-run to see what it would do"
            )


# ------------------------------------------------------------------- readings


def volume_loop(env):
    """Name of the loop device mounted at the fcd volume, or None."""
    for line in env.read(env.proc / "self" / "mountinfo").splitlines():
        f = line.split()
        if len(f) > 9 and f[4] == env.root and "-" in f:
            source = f[f.index("-") + 2]
            if source.startswith("/dev/loop"):
                return source.rsplit("/", 1)[1]
    return None


def loop_state(env, loop):
    base = env.sys / "block" / loop / "loop"
    return {
        "backing_file": env.read(base / "backing_file").strip(),
        "dio": env.read(base / "dio").strip() == "1",
    }


def vm_values(env):
    out = {}
    for key in VM_KEYS:
        text = env.read(env.proc / "sys" / "vm" / key).strip()
        out[key] = int(text) if text.isdigit() else None
    return out


def meminfo_kb(env, key):
    match = re.search(rf"^{key}:\s+(\d+) kB", env.read(env.proc / "meminfo"), re.M)
    return int(match[1]) if match else 0


def mount_unit(root):
    """systemd's escaped mount unit name for a path (systemd-escape -p --suffix=mount)."""
    parts = [p for p in root.split("/") if p]
    esc = [
        "".join(c if c.isalnum() or c in ":_." else f"\\x{ord(c):02x}" for c in p)
        for p in parts
    ]
    return "-".join(esc) + ".mount"


# ------------------------------------------------------------------- loop-dio


def unit_text(env):
    mount = mount_unit(env.root)
    return (
        "[Unit]\n"
        "Description=Direct I/O on the fcd volume's loop device\n"
        f"After={mount}\nBefore={NAMES.fcd_unit}\nRequires={mount}\n\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
        f"ExecStart=/usr/bin/python3 -I {env.libexec}/tune_io.py ensure loop-dio\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )


def ensure_loop_dio(env):
    """Turn direct I/O on if it is off. Idempotent: the unit and `apply` both call this."""
    loop = volume_loop(env)
    if not loop:
        raise Failure(f"{env.root} is not mounted from a loop device; nothing to do")
    before = loop_state(env, loop)
    if before["dio"]:
        env.out(f"/dev/{loop} ({before['backing_file']}) already has direct I/O on")
        return False
    env.do(["losetup", "--direct-io=on", f"/dev/{loop}"])
    if env.dry_run:
        return True
    if not loop_state(env, loop)["dio"]:
        raise Failure(
            f"the kernel did not enable direct I/O on /dev/{loop}: the backing file or its "
            "filesystem cannot do it, or the loop's block size is smaller than the disk's"
        )
    env.out(f"/dev/{loop}: direct I/O is now on")
    return True


def apply_loop_dio(env):
    env.need_root()
    loop = volume_loop(env)
    if loop:
        dirty = (meminfo_kb(env, "Dirty") + meminfo_kb(env, "Writeback")) / (1 << 20)
        env.out(
            f"note: {dirty:.1f} GiB dirty or in writeback now; the switch syncs the image first, so a quiet moment is cheaper"
        )
    ensure_loop_dio(env)
    dest = env.libexec / "tune_io.py"
    env.out(("would install " if env.dry_run else "install ") + str(dest))
    if not env.dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if Path(__file__).resolve() != dest.resolve():
            shutil.copyfile(__file__, dest)
            # The installed copy reads its names from beside itself, as every fcd tool does.
            if not (dest.parent / "ci_names.py").exists():
                shutil.copyfile(ci_names.__file__, dest.parent / "ci_names.py")
        os.chmod(dest, 0o755)
    env.write(env.etc / "systemd" / "system" / UNIT, unit_text(env))
    env.do(["systemctl", "daemon-reload"])
    env.do(["systemctl", "enable", UNIT])
    env.out("persisted: the unit turns it on again after a reboot or a remount")
    env.out("check: losetup -l -O NAME,DIO,BACK-FILE   (DIO must read 1)")
    env.out(
        "undo:  python3 -I tune_io.py rollback loop-dio     (or: losetup --direct-io=off /dev/"
        + (loop or "loopN")
        + ")"
    )


def rollback_loop_dio(env):
    env.need_root()
    loop = volume_loop(env)
    if loop and loop_state(env, loop)["dio"]:
        env.do(["losetup", "--direct-io=off", f"/dev/{loop}"])
    if (env.etc / "systemd" / "system" / UNIT).exists():
        env.do(["systemctl", "disable", UNIT])
        env.remove(env.etc / "systemd" / "system" / UNIT)
        env.do(["systemctl", "daemon-reload"])
    env.out("loop-dio: " + ("dry run, nothing changed" if env.dry_run else "rolled back"))


# ------------------------------------------------------------------- writeback


def writeback_values(args, total_kb):
    expire = int(args.expire_s * 100)
    background, hard = int(args.background_gib * GIB), int(args.hard_gib * GIB)
    if not 0 < background <= hard:
        raise Failure("--background-gib must be positive and not above --hard-gib")
    if hard > total_kb * 1024 * args.max_share and not args.force:
        raise Failure(
            f"--hard-gib {args.hard_gib} is more than {args.max_share:.0%} of RAM: dirty pages cannot be "
            "reclaimed without writing them, so a large cap turns memory pressure into a stall (--force to override)"
        )
    return {
        "dirty_expire_centisecs": expire,
        "dirty_writeback_centisecs": args.writeback_s * 100,
        "dirty_background_bytes": background,
        "dirty_bytes": hard,
    }


def write_vm(env, key, value):
    path = env.proc / "sys" / "vm" / key
    env.out(("would set " if env.dry_run else "set ") + f"vm.{key}={value}")
    if not env.dry_run:
        path.write_text(f"{value}\n")


def apply_writeback(env, args):
    env.need_root()
    want = writeback_values(args, meminfo_kb(env, "MemTotal"))
    state_file = env.state / "writeback-before.json"
    if not state_file.exists():
        env.write(state_file, json.dumps(vm_values(env), indent=1) + "\n", 0o600)
    # Bytes thresholds replace the ratios: writing one zeroes the other, so order is free.
    for key, value in want.items():
        write_vm(env, key, value)
    lines = [
        "# Written by tune_io.py. Undo: tune_io.py rollback writeback"
    ]
    lines += [f"vm.{k} = {v}" for k, v in want.items()]
    env.write(env.etc / "sysctl.d" / SYSCTL_FILE, "\n".join(lines) + "\n")
    env.out(
        f"persisted in /etc/sysctl.d/{SYSCTL_FILE}; original values saved in {state_file}"
    )
    env.out("undo:  python3 -I tune_io.py rollback writeback")


def rollback_writeback(env):
    env.need_root()
    state_file = env.state / "writeback-before.json"
    saved = {}
    if state_file.exists():
        try:
            saved = {
                k: v
                for k, v in json.loads(state_file.read_text()).items()
                if v is not None
            }
        except OSError:
            if not env.dry_run:
                raise
            # The saved copy is root-only (0600): a dry run by another user cannot show its values.
            env.out(
                f"would restore the original vm.dirty_* values saved in {state_file} (readable by root only, not shown)"
            )
            env.out(f"would remove {env.etc / 'sysctl.d' / SYSCTL_FILE} and {state_file}")
            env.out("writeback: dry run, would restore the saved values")
            return
    original = {**DEFAULTS, **saved}
    # Ratios last: writing a non-zero ratio clears the matching bytes value, and bytes
    # written after a ratio would win.
    for key in ("dirty_bytes", "dirty_background_bytes"):
        write_vm(env, key, original[key])
    for key in (
        "dirty_expire_centisecs",
        "dirty_writeback_centisecs",
        "dirty_ratio",
        "dirty_background_ratio",
    ):
        write_vm(env, key, original[key])
    env.remove(env.etc / "sysctl.d" / SYSCTL_FILE)
    env.remove(state_file)
    target = "the saved values" if saved else "the kernel defaults (no saved copy)"
    env.out(
        f"writeback: dry run, would restore {target}"
        if env.dry_run
        else f"writeback: rolled back to {target}"
    )


# ------------------------------------------------------------------- status


def status(env):
    loop = volume_loop(env)
    if loop:
        s = loop_state(env, loop)
        env.out(
            f"loop-dio    /dev/{loop} backs {env.root} ({s['backing_file']}): direct I/O {'ON' if s['dio'] else 'off'}"
        )
    else:
        env.out(f"loop-dio    {env.root} is not mounted from a loop device")
    unit = env.etc / "systemd" / "system" / UNIT
    env.out(
        f"            persistence unit {'installed' if unit.exists() else 'not installed'}"
    )
    values = vm_values(env)
    managed = (env.etc / "sysctl.d" / SYSCTL_FILE).exists()
    env.out(f"writeback   managed by this tool: {'yes' if managed else 'no'}")
    for key in VM_KEYS:
        env.out(f"            vm.{key} = {values[key]}")
    env.out(
        f"            dirty now {meminfo_kb(env, 'Dirty') / (1 << 20):.2f} GiB, "
        f"writeback {meminfo_kb(env, 'Writeback') / (1 << 20):.2f} GiB, "
        f"MemAvailable {meminfo_kb(env, 'MemAvailable') / (1 << 20):.0f} GiB"
    )


def main(argv=None, env=None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--root", default="/var/lib/fcd", help="the fcd volume's mount point"
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    for name in ("apply", "rollback"):
        s = sub.add_parser(name)
        s.add_argument(
            "what",
            nargs="?" if name == "rollback" else None,
            choices=("loop-dio", "writeback"),
        )
        s.add_argument("--dry-run", action="store_true")
        if name == "apply":
            s.add_argument(
                "--expire-s",
                type=float,
                default=600.0,
                help="how long a dirty page may wait (default 600)",
            )
            s.add_argument(
                "--writeback-s",
                type=int,
                default=5,
                help="flusher wake-up interval (default 5)",
            )
            s.add_argument(
                "--background-gib",
                type=float,
                default=32.0,
                help="start writing back above this (default 32)",
            )
            s.add_argument(
                "--hard-gib",
                type=float,
                default=64.0,
                help="throttle writers above this (default 64)",
            )
            s.add_argument(
                "--max-share",
                type=float,
                default=0.30,
                help="largest --hard-gib as a share of RAM",
            )
            s.add_argument("--force", action="store_true")
    ens = sub.add_parser("ensure", help="what the persistence unit runs")
    ens.add_argument("what", choices=("loop-dio",))
    args = p.parse_args(argv)
    env = env or Env(root=args.root, dry_run=getattr(args, "dry_run", False))
    env.dry_run = getattr(args, "dry_run", False) or env.dry_run
    try:
        if args.cmd == "status":
            status(env)
        elif args.cmd == "ensure":
            env.need_root()
            ensure_loop_dio(env)
        elif args.cmd == "apply":
            {
                "loop-dio": lambda: apply_loop_dio(env),
                "writeback": lambda: apply_writeback(env, args),
            }[args.what]()
        else:
            todo = [args.what] if args.what else ["writeback", "loop-dio"]
            for what in todo:
                {"loop-dio": rollback_loop_dio, "writeback": rollback_writeback}[what](
                    env
                )
    except Failure as e:
        print(f"tune_io: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
