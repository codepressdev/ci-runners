#!/usr/bin/env python3
"""One-job Firecracker guest control. Host credentials never belong here."""
import argparse
import base64
import calendar
import contextlib
from datetime import datetime
import fcntl
import functools
import glob
import hashlib
import http.client
import ipaddress
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import stat
import sys
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# Host-local services (scripts/ci-linux-server/hostcache/) the host's firewall lets a VM reach: a git mirror
# of the repositories CI checks out, an Actions cache, an npm registry cache and a Turborepo remote cache. Each is
# used only if it answers when the runner starts; otherwise the job goes to GitHub, npm or Vercel directly, exactly as before.
# Which repositories the git mirror serves is the host's config (config.json git_mirror.repositories), which the
# mirror lists at /repositories.json (mirror_repositories). A mirror that answers without a list (one installed before
# the runtime config answers 404) is taken to serve the repository this runner was minted for, as its JIT config names it
# (runner_repository; the scheduler mints for its job's repository from config.json `repositories`).
HOSTCACHE = {
    "address": "172.31.250.1", "git_port": 8801, "cache_port": 8802, "proxy_port": 8803, "turbo_port": 8804,
    "turbo_team": "ci-hostcache", "turbo_token": "ci-hostcache",
    "run_dir": "/run/ci-hostcache", "preload": "/usr/local/lib/ci-server/hostcache_preload.mjs",
}
MIRROR_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
MAX_FRAME = 65536
PORT = 9000
JOB_PATH = "/home/ci/.cargo/bin:/home/ci/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SMOKE_IMAGE = "busybox@sha256:dc88b80842580654294472735332ec7c7789a4010ec9a68b69f9b88c19abede6"
AGENT = "/usr/local/lib/ci-server/firecracker_guest_agent.py"
RUNNER = "/opt/runner"
LOOPBACK_PROBE = "/usr/local/lib/ci-server/guest_loopback_probe.py"
HEX = re.compile(r"[a-f0-9]{32}\Z")
RUNNER_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
OPS = ("info", "prepare", "launch", "start_runner", "status", "ready", "loopback", "memory_probe", "reidentify", "scratch", "cache_giveback", "shutdown")
# RAM scratch (fcd: FCD_SCRATCH). fcd attaches a second virtio-blk drive, backed by host RAM, and tells the agent its size
# with the `scratch` op before the runner starts. The agent formats it ext4 (no journal, no barriers: a job's VM is
# destroyed, never recovered) and bind-mounts it at the runner's work directory and /tmp, which is where a job's test-phase
# writes go. Docker's data root and the home directory stay on the image disk. Without the op, or without the drive, or if
# any step fails, nothing is mounted and the job runs on the image disk as it always did, and its log says so.
SCRATCH = {
    "device": "vdb",  # the root drive is vda; fcd adds the scratch drive second
    "mount": "/mnt/ci-scratch",
    "targets": (("work", "/opt/runner/_work", 1001, 0o755), ("tmp", "/tmp", 0, 0o1777)),
}
# The job-start hook: the runner runs it (ACTIONS_RUNNER_HOOK_JOB_STARTED) before any step of the job. It
# fails a job whose head repository is not its base repository: a fork's pull request job that reached this VM, which
# GitHub may hand to any idle registered runner before the scheduler sees its webhook. It also prints the scratch line.
# It lives beside the runner's run directory: /run/ci-firecracker/hooks/job-started.sh.
JOB_HOOK_NAME = "hooks/job-started.sh"
JOB_START_CHECK = ("/usr/bin/python3", AGENT, "job-start-check")
EVENT_MAX_BYTES = 64 << 20  # GitHub caps a webhook payload at 25 MB; the event file is that payload
SCRATCH_MKFS = ["mkfs.ext4", "-q", "-F", "-m", "0", "-O", "^has_journal", "-E", "lazy_itable_init=1,nodiscard", "-L", "ci-scratch"]
# noinit_itable: the inode tables are zero already (the drive is a new sparse file), so the kernel must not write them out.
SCRATCH_MOUNT_OPTIONS = "noatime,nodiratime,barrier=0,noinit_itable"
SCRATCH_BYTES = (64 << 20, 1 << 40)
SCRATCH_REASON = re.compile(r"[a-z0-9_:.-]{1,48}\Z")
# File-cache give-back (fcd: FCD_CACHE_GIVEBACK). A guest keeps every file it reads or writes in its page cache,
# and a cached page is not a free page, so the balloon's free page reporting never returns it to the host. fcd tells the agent with
# the `cache_giveback` op, before the runner starts, which of two ways to keep the cache small while the job runs, and from the
# runner's start the agent does it until the runner exits:
#   cap   every `interval_s`, set `memory.high` of the cgroup the runner and every job process live in (the agent's own, since it
#         starts them) to its memory that is not file cache plus `headroom_bytes`. The kernel then reclaims file pages (and writes
#         back dirty ones) once the cache outgrows the headroom, on the job's own allocations. `memory.high` only throttles and
#         reclaims, it never kills; `memory.max` is never touched, so a job that needs more than the cap is slowed, not OOM-killed.
#   drop  every `interval_s`, write 1 to drop_caches: only clean, unmapped page-cache pages go, and the dirty ones the image
#         deliberately holds stay.
# What a job reads again comes back from the VM's disk. Without the op nothing is started and nothing is written, and the guest
# behaves as it always did.
CACHE_GIVEBACK = {"drop_caches": "/proc/sys/vm/drop_caches", "cgroup_root": "/sys/fs/cgroup"}
CACHE_MODES = ("cap", "drop")
CACHE_INTERVAL_S = (0.1, 3600)
CACHE_HEADROOM_BYTES = (128 << 20, 64 << 30)
MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}\Z")
HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\Z")
# Linux random(4): force the CRNG to reseed from the input pool now (needs CAP_SYS_ADMIN).
RNDRESEEDCRNG = 0x5207
SEED_BYTES = (32, 128)
# 2020-01-01 and 2100-01-01: a host clock outside this is a bug, not a time to step to.
CLOCK_RANGE_NS = (1_577_836_800 * 10**9, 4_102_444_800 * 10**9)
RUNNER_COMMS = {"run.sh", "run-helper.sh", "Runner.Listener", "Runner.Worker"}
# What starting the runner reads (a `strace -f -e openat` of Runner.Listener on Ubuntu 24.04, runner 2.338: 67 assemblies and
# native libraries of /opt/runner/bin, ICU, OpenSSL and the C++ runtime; the first job's Runner.Worker is more of /opt/runner/bin,
# and a TLS handshake reads the certificate store). A snapshot restores whatever the guest held in its page cache when it was
# taken; none of this was there, so every runner start and every first job read it from the VM's disk, which
# at CI load answers in tens of milliseconds. Read once before the snapshot, it is memory the VMs of a class share.
RUNNER_WARM = {
    "trees": ("/opt/runner/bin", "/etc/ssl/certs"),
    "files": ("/opt/runner/run.sh", "/opt/runner/run-helper.sh.template", "/opt/runner/safe_sleep.sh", "/usr/lib/ssl/openssl.cnf"),
    "libraries": ("libicuuc.so.*", "libicui18n.so.*", "libicudata.so.*", "libssl.so.3", "libcrypto.so.3", "libstdc++.so.6",
                  "libgcc_s.so.1", "libz.so.1"),
    "library_dir": "/usr/lib/x86_64-linux-gnu",
}
WARM_CHUNK = 1 << 20
# What a link-only `pnpm install` looks up on the baked dependency closure: the 139,112 files of the
# store's packages, one statx each (it checks every file of a package before it links it), and the package directories of the global
# virtual store (15,354 statx). A lookup loads the entry's inode and directory entry into the guest's inode and dentry caches, which a
# snapshot keeps like the page cache; none of the files is read. Cold, it is a 128 KiB read of the VM's disk per few hundred inodes.
# Each pair is a glob and the depth down to which every entry is looked up: store/v11/files/<xx>/<hash>, and
# links/<scope>/<name>/<version>/<hash>/node_modules/<name> (a scoped package is one deeper) without the packages' own trees.
STAT_WARM = (("/opt/ci/pnpm-store/v*/files", 2), ("/opt/ci/pnpm-store/v*/links", 7))
# The lookups run after the files are read and must not hold the snapshot back (wait_runner_warm gives up at 60 s): past this
# they stop, and the report says so.
STAT_WARM_SECONDS = 30
# Touch every page of an anonymous mapping, then free it: the balloon check watches the host give it back.
MEMORY_PROBE = ("import mmap, sys\nsize = int(sys.argv[1]) << 20\nmemory = mmap.mmap(-1, size)\n"
                "for offset in range(0, size, 4096):\n    memory[offset] = 1\nmemory.close()\nprint(size >> 20)")


class GuestError(Exception):
    pass


def boot_config(cmdline):
    values = {}
    for part in cmdline.split():
        if part.startswith("ci.fc_") and "=" in part:
            key, value = part.split("=", 1)
            if key in values:
                raise GuestError("duplicate_boot_identity")
            values[key] = value
    identity = values.get("ci.fc_id", "")
    if not HEX.fullmatch(identity):
        raise GuestError("bad_boot_identity")
    network = [values.get(key) for key in ("ci.fc_ip", "ci.fc_gateway", "ci.fc_dns")]
    try:
        seconds = int(values.get("ci.fc_job_seconds", "21600"))
        if network == [None] * 3:
            # A boot without network parameters idles with the agent listening.
            return {"id": identity, "address": None, "gateway": None, "dns": None, "job_seconds": seconds}
        address = ipaddress.IPv4Interface(values["ci.fc_ip"])
        gateway = ipaddress.IPv4Address(values["ci.fc_gateway"])
        dns = [str(ipaddress.IPv4Address(x)) for x in values["ci.fc_dns"].split(",")]
    except (KeyError, ValueError):
        raise GuestError("bad_boot_network") from None
    if gateway not in address.network or gateway == address.ip or not 1 <= len(dns) <= 2 or not 1 <= seconds <= 21600:
        raise GuestError("bad_boot_network")
    return {"id": identity, "address": str(address), "gateway": str(gateway), "dns": dns, "job_seconds": seconds}


def command(argv, timeout=30, data=None):
    try:
        result = subprocess.run(argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise GuestError("guest_command_unavailable") from None
    if result.returncode:
        raise GuestError("guest_command_failed")
    return result.stdout.decode("utf-8", "replace")[:8192].strip()


def ci_command(argv):
    return ["/usr/sbin/runuser", "-u", "ci", "--", "env", "HOME=/home/ci", "PATH=" + JOB_PATH, *argv]


def private_json(path, obj):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# The job user's runtime directory, as a login session gives it on an Ubuntu runner (Blacksmith, GitHub-hosted).
# Without XDG_RUNTIME_DIR, `systemd-analyze --user` and other user-mode systemd tools fail with "Failed to initialize
# manager", so a test that passes on Blacksmith fails here.
USER_RUNTIME_DIR = "/run/user/1001"


def job_environment():
    return {"HOME": "/home/ci", "USER": "ci", "LOGNAME": "ci", "SHELL": "/bin/bash", "PATH": JOB_PATH,
            "RUNNER_TOOL_CACHE": "/opt/hostedtoolcache", "AGENT_TOOLSDIRECTORY": "/opt/hostedtoolcache",
            "ImageOS": "ubuntu24", "XDG_RUNTIME_DIR": USER_RUNTIME_DIR}


def disable_runner_update(jit):
    """Return the JIT configuration with the runner's self-update turned off.

    The configuration is base64 JSON mapping the runner's settings/credential
    file names to base64 contents. DisableUpdate in `.runner` makes the runner
    tell GitHub it will not update, so a job never waits for a runner download.
    """
    try:
        files = json.loads(base64.b64decode(jit, validate=True))
        settings = json.loads(base64.b64decode(files[".runner"], validate=True))
        if not isinstance(files, dict) or not isinstance(settings, dict):
            raise ValueError
        # The runner matches settings names case-insensitively; keep the file's own style.
        key = next((k for k in settings if k.lower() == "disableupdate"), None)
        if key is None:
            key = "DisableUpdate" if any(k[:1].isupper() for k in settings) else "disableUpdate"
        files[".runner"] = base64.b64encode(json.dumps({**settings, key: True}).encode()).decode()
        return base64.b64encode(json.dumps(files).encode()).decode()
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise GuestError("invalid_jit_config") from None


def runner_repository(jit):
    """The owner/name the runner's JIT configuration was minted for (`.runner`'s gitHubUrl), or None when it does not
    say. The guest cannot read the host's config.json; its runner's configuration is that config's answer for this job."""
    try:
        files = json.loads(base64.b64decode(jit, validate=True))
        settings = json.loads(base64.b64decode(files[".runner"], validate=True))
        url = next(value for key, value in settings.items() if key.lower() == "githuburl")
        parsed = urllib.parse.urlsplit(url)
    except (ValueError, KeyError, TypeError, UnicodeError, StopIteration, AttributeError):
        return None
    name = parsed.path.strip("/")
    if parsed.scheme != "https" or parsed.hostname != "github.com" or not MIRROR_REPOSITORY.match(name):
        return None
    return name


# Characters that can continue a repository name. git's insteadOf is a prefix match, so a rule for
# https://github.com/owner/codepress would also catch .../codepress-browser-extension. The longest matching
# prefix wins, so a rule that sends each "<repo><c>" back to itself keeps those on GitHub. A second listed repository
# that starts the same (owner/codepress-app-template) still reaches its own mirror path: its rule is longer than the
# "<repo>-" rule that keeps it off the first repository's.
NAME_CONTINUATIONS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"


def git_mirror_rules(address, port, repositories):
    """git config that sends exactly the listed repositories through the host mirror, for fetches only.

    owner/codepress, owner/codepress.git and owner/codepress/... go to the mirror; a repository whose
    name merely starts the same (codepress-browser-extension, codepress.github.io) stays on GitHub; pushes of every
    such URL stay on GitHub because the mirror serves upload-pack only (pushInsteadOf beats insteadOf for pushes)."""
    text = []
    for repository in repositories:
        github, base = "https://github.com/" + repository, "http://%s:%d/%s" % (address, port, repository)
        text.append('[url "%s"]\n\tinsteadOf = %s\n\tinsteadOf = %s.git\n' % (base, github, github))
        for character in NAME_CONTINUATIONS + ".":
            text.append('[url "%s%s"]\n\tinsteadOf = %s%s\n' % (github, character, github, character))
        for character in NAME_CONTINUATIONS:
            text.append('[url "%s.git%s"]\n\tinsteadOf = %s.git%s\n' % (github, character, github, character))
        text.append('[url "%s"]\n\tpushInsteadOf = %s\n' % (github, github))
    return "".join(text)


def mirror_repositories(address, port, timeout=0.4, opener=None, fallback=()):
    """The repositories the host git mirror serves this job, from its /repositories.json. Called only once the mirror's
    port answers; when /repositories.json gives no usable list (a mirror that predates it answers 404, or the answer is
    unreadable or lists only bad names), the mirror is one that serves `fallback`: the repository this job's runner was
    minted for (runner_repository), none when that is unknown. An empty list is an answer: the mirror serves this job
    nothing (it mirrors several repositories and does not know this job's), so no rules are written and git fetches
    from GitHub."""
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        with opener("http://%s:%d/repositories.json" % (address, port), timeout=timeout) as response:
            listed = json.loads(response.read(65536))["repositories"]
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return tuple(fallback)
    if not isinstance(listed, list):
        return tuple(fallback)
    if not listed:
        return ()
    return tuple(name for name in listed if isinstance(name, str) and MIRROR_REPOSITORY.match(name)) or tuple(fallback)


def host_service_reachable(address, port, timeout=0.4, connect=socket.create_connection):
    try:
        with connect((address, port), timeout):
            return True
    except OSError:
        return False


def hostcache_wiring(config=HOSTCACHE, reachable=host_service_reachable, repositories=None, fallback=()):
    """Point git and actions/cache at the host-local services that answer now.

    git: publishes <run_dir>/gitconfig: empty unless the mirror answers, then rules (git_mirror_rules) sending the
    repositories it serves (`repositories(address, port)`, by default mirror_repositories: its list, or `fallback`, the
    runner's own repository, when it has none) to it. Nothing includes it from a system or user gitconfig (guest-setup.sh asserts
    that), so origin keeps reading GitHub; a job hands the file to the git commands that fetch, with
    `-c include.path=<run_dir>/gitconfig`. actions/cache: the returned
    environment loads the preload into every Node process of the job. npm: it names the registry cache for
    pnpm and npm. Turbo: it points TURBO_API at the host's remote cache, with a placeholder team and token (the service
    accepts any; a step that sets TURBO_TEAM and TURBO_TOKEN itself for Vercel overrides them, TURBO_API stays). Returns that
    environment; it never raises, because a missing service means "use GitHub, npm or Vercel", never "fail the job".
    """
    env, state = {}, {"git": False, "cache": False, "npm": False, "turbo": False}
    try:
        run_dir = Path(config["run_dir"])
        run_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        run_dir.chmod(0o755)
        address = config["address"]
        if repositories is None:
            repositories = functools.partial(mirror_repositories, fallback=fallback)
        listed = repositories(address, config["git_port"]) if reachable(address, config["git_port"]) else ()
        git = bool(listed)
        text = git_mirror_rules(address, config["git_port"], listed) if git else ""
        (run_dir / "gitconfig").write_text(text)
        (run_dir / "gitconfig").chmod(0o644)
        state["git"] = git
        if reachable(address, config["cache_port"]):
            env["NODE_OPTIONS"] = "--import=file://" + config["preload"]
            state["cache"] = True
        if reachable(address, config["proxy_port"]):
            registry = "http://%s:%d/npm/" % (address, config["proxy_port"])
            env["pnpm_config_registry"] = env["npm_config_registry"] = registry
            state["npm"] = True
        if reachable(address, config["turbo_port"]):
            env["TURBO_API"] = "http://%s:%d" % (address, config["turbo_port"])
            env["TURBO_TEAM"], env["TURBO_TOKEN"] = config["turbo_team"], config["turbo_token"]
            state["turbo"] = True
        (run_dir / "state.json").write_text(json.dumps(state))
        (run_dir / "state.json").chmod(0o644)
    except (OSError, KeyError, ValueError):
        return {}
    return env


def warm_paths(config=RUNNER_WARM, root=Path("/")):
    """The regular files of `config` that exist under `root`, each once. Missing paths are skipped: the image decides what exists."""
    def under(path):
        return root / str(path).lstrip("/")
    found = {}
    for tree in config["trees"]:
        for directory, _names, files in os.walk(under(tree), followlinks=True):
            for name in sorted(files):
                found[Path(directory, name)] = None
    for path in config["files"]:
        found[under(path)] = None
    for pattern in config["libraries"]:
        for path in sorted(under(config["library_dir"]).glob(pattern)):
            found[path] = None
    return [path for path in found if path.is_file()]


def warm_stat_trees(config=STAT_WARM, root=Path("/"), clock=time.monotonic, seconds=STAT_WARM_SECONDS):
    """Look up every entry of the STAT_WARM trees down to each one's depth, reading no file. Returns (entries, complete)."""
    deadline, entries = clock() + seconds, 0
    for pattern, depth in config:
        for top in sorted(glob.glob(str(root / str(pattern).lstrip("/")))):
            pending = [(top, 1)]
            while pending:
                if clock() > deadline:
                    return entries, False
                directory, level = pending.pop()
                try:
                    with os.scandir(directory) as scan:
                        for entry in scan:
                            os.lstat(entry.path)
                            entries += 1
                            if level < depth and entry.is_dir(follow_symlinks=False):
                                pending.append((entry.path, level + 1))
                except OSError:
                    continue
    return entries, True


def warm_runner_files(config=RUNNER_WARM, root=Path("/"), clock=time.monotonic, stat_config=STAT_WARM):
    """Read every file of `config` once, so it sits in the page cache. Returns what was read; an unreadable file is counted, not fatal.

    Then look up the baked dependency closure's entries (STAT_WARM), which fills the inode and dentry caches instead."""
    started, files, size, unreadable = clock(), 0, 0, 0
    buffer = bytearray(WARM_CHUNK)
    for path in warm_paths(config, root):
        try:
            with open(path, "rb", buffering=0) as stream:
                while True:
                    count = stream.readinto(buffer)
                    if not count:
                        break
                    size += count
            files += 1
        except OSError:
            unreadable += 1
    read_seconds = round(clock() - started, 3)
    looked_up = time.monotonic()
    entries, complete = warm_stat_trees(stat_config, root)
    return {"state": "done", "files": files, "bytes": size, "unreadable": unreadable, "seconds": read_seconds,
            "stat_entries": entries, "stat_complete": complete, "stat_seconds": round(time.monotonic() - looked_up, 3)}


def spawn_runner(jit, extra_env=None):
    """Start the standard runner as the job user; the JIT config is only in its argv."""
    groups = os.getgrouplist("ci", 1001)
    return subprocess.Popen([RUNNER + "/run.sh", "--jitconfig", jit], cwd=RUNNER, env={**job_environment(), **(extra_env or {})},
                            user=1001, group=1001, extra_groups=groups, umask=0o022, start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _full_name(value):
    """A repository object's owner/name (lower case), or None when the object or its name is missing."""
    name = value.get("full_name") if isinstance(value, dict) else None
    return name.lower() if isinstance(name, str) and name else None


def fork_heads(event, repository):
    """[(head, base)] of every pull request or workflow run the event names, by owner/name (lower case, None where the
    event does not say). `repository`: the job's own (GITHUB_REPOSITORY), the base when the event names none."""
    own = _full_name(event.get("repository")) or (repository.lower() if isinstance(repository, str) and repository else None)
    pairs = []
    pull = event.get("pull_request")
    if pull is not None:
        pull = pull if isinstance(pull, dict) else {}
        head, base = pull.get("head"), pull.get("base")
        pairs.append((_full_name((head or {}).get("repo") if isinstance(head, dict) else None),
                      _full_name((base or {}).get("repo") if isinstance(base, dict) else None) or own))
    run = event.get("workflow_run")
    if run is not None:
        run = run if isinstance(run, dict) else {}
        pairs.append((_full_name(run.get("head_repository")), _full_name(run.get("repository")) or own))
    return pairs


def job_start_check(env=None, out=None):
    """The job-start hook's verdict, as its exit status: 0 lets the job's steps run, 1 fails the job before any step.
    A job whose event names a pull request or workflow run from another repository than its base (a fork),
    or whose head repository is gone, fails; so does a job whose event cannot be read, since nothing then says whose
    code it runs. Every other job (push, schedule, dispatch, a same-repository pull request) runs as before."""
    env = os.environ if env is None else env
    out = out or (lambda line: print(line, flush=True))
    path = env.get("GITHUB_EVENT_PATH")
    try:
        if not path:
            raise ValueError("no GITHUB_EVENT_PATH")
        with open(path, "rb") as handle:
            data = handle.read(EVENT_MAX_BYTES + 1)
        if len(data) > EVENT_MAX_BYTES:
            raise ValueError("event file too large")
        event = json.loads(data)
        if not isinstance(event, dict):
            raise ValueError("event is not an object")
    except (OSError, ValueError, UnicodeError, RecursionError):
        out("::error::This runner refuses a job whose event it cannot read: nothing says whose code it would run.")
        return 1
    for head, base in fork_heads(event, env.get("GITHUB_REPOSITORY")):
        if head is None or base is None or head != base:
            out("::error::This runner does not run jobs from forks: the head repository %s is not the base repository "
                "%s. Run this job on a GitHub-hosted runner." % (head or "(missing)", base or "(missing)"))
            return 1
    return 0


def in_thread(function):
    threading.Thread(target=function, daemon=True).start()


def reseed_entropy(seed):
    """Mix host-supplied bytes into the input pool, then make the CRNG reseed from it now.

    A restored guest starts with the snapshot's CRNG state, so every clone would otherwise hand out
    the same random bytes until the kernel next reseeds (or vmgenid fires, where the kernel has it).
    """
    try:
        fd = os.open("/dev/urandom", os.O_WRONLY)
        try:
            os.write(fd, seed)
            fcntl.ioctl(fd, RNDRESEEDCRNG, 0)
        finally:
            os.close(fd)
    except OSError:
        raise GuestError("entropy_reseed_failed") from None


def step_clock(time_ns):
    """Set the wall clock; a restored guest's clock is where the snapshot left it."""
    try:
        time.clock_settime_ns(time.CLOCK_REALTIME, time_ns)
    except OSError:
        raise GuestError("clock_step_failed") from None


def replace_file(path, text, mode):
    """Atomically replace a regular file's content, keeping it in the same directory.

    The agent runs with umask 077, which would turn a 0644 open() into 0600: /etc/hosts and the
    resolver would then be unreadable to the job user and every lookup the runner makes would fail.
    The mode is set on the descriptor, not left to the umask."""
    pending = path.with_name(path.name + ".reidentify")
    try:
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(pending, path)
    except OSError:
        with contextlib.suppress(OSError):
            pending.unlink()
        raise GuestError("identity_file_unwritable") from None


# glibc's defaults (5 s timeout, 2 attempts, the first server first) turn one lost UDP answer into a 5 s wait, and the
# guest talks to public resolvers through the host's NAT: created VMs' start delays step by about 6 s.
# A lost answer now costs 1 s, a lookup is tried 3 times and spread over both servers. Go reads these options too; .NET,
# Node and curl go through glibc. `single-request-reopen` is deliberately not here: it was not
# justified without the conntrack counters.
RESOLVER_OPTIONS = "options timeout:1 attempts:3 rotate\n"


def resolver_text(dns):
    return "".join("nameserver " + x + "\n" for x in dns) + RESOLVER_OPTIONS


REIDENTIFY_FIELDS = {"new_id", "address", "gateway", "dns", "mac", "hostname", "machine_id", "seed", "time_ns"}


def reidentify_values(request):
    """Validated identity from a `reidentify` request; every field is checked, none is trusted."""
    def text(key, pattern):
        value = request.get(key)
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise GuestError("invalid_reidentify")
        return value
    try:
        address = ipaddress.IPv4Interface(request.get("address"))
        gateway = ipaddress.IPv4Address(request.get("gateway"))
        dns = request.get("dns", [])
        if not isinstance(dns, list) or len(dns) > 2:
            raise ValueError
        dns = [str(ipaddress.IPv4Address(x)) for x in dns]
        seed = bytes.fromhex(request.get("seed"))
    except (ValueError, TypeError):
        raise GuestError("invalid_reidentify") from None
    time_ns = request.get("time_ns")
    mac = text("mac", MAC)
    if (gateway not in address.network or gateway == address.ip or address.network.prefixlen != 30
            or not SEED_BYTES[0] <= len(seed) <= SEED_BYTES[1] or type(time_ns) is not int
            or not CLOCK_RANGE_NS[0] < time_ns < CLOCK_RANGE_NS[1] or int(mac[:2], 16) & 1):
        raise GuestError("invalid_reidentify")
    return {"id": text("new_id", HEX), "address": str(address), "gateway": str(gateway), "dns": dns, "mac": mac,
            "hostname": text("hostname", HOSTNAME), "machine_id": text("machine_id", HEX), "seed": seed,
            "time_ns": time_ns}


def hosts_text(hostname):
    # The image's hosts file (guest-setup.sh) with the machine's own name on the 127.0.1.1 line.
    return "127.0.0.1 localhost\n127.0.1.1 " + hostname + "\n::1 localhost ip6-localhost ip6-loopback\n"


# v2.338.2 HostTraceListener.WriteHeader writes UTC to the second. Include the
# padded severity and service in every match. Only these local names leave the VM.
_WORKER_PHASES = {
    b"INFO JobRunner] Shutting down the job server queue.": "queue_shutdown",
    b"INFO JobServerQueue] Fire signal to shutdown all queues.": "queue_signal",
    b"INFO JobServerQueue] All queue process task stopped.": "background_stopped",
    b"VERB JobServerQueue] Draining web console line queue.": "console_draining",
    b"INFO JobServerQueue] Web console line queue drained.": "console_drained",
    b"VERB JobServerQueue] Draining file upload queue.": "files_draining",
    b"INFO JobServerQueue] File upload queue drained.": "files_drained",
    b"VERB JobServerQueue] Draining results upload queue.": "results_draining",
    b"INFO JobServerQueue] Results upload queue drained.": "results_drained",
    b"VERB JobServerQueue] Draining timeline update queue.": "timeline_draining",
    b"INFO JobServerQueue] Timeline update queue drained.": "timeline_drained",
    b"INFO JobServerQueue] All queue process tasks have been stopped, and all queues are drained.": "queues_drained",
    b"ERR  JobRunner] Caught exception from JobServerQueue.ShutdownAsync": "queue_error",
    b"INFO JobRunner] Raising job completed against run service": "completion_attempt",
    b"INFO JobRunner] Raising job completed event": "completion_attempt",
    b"ERR  RunServer] Catch exception during request": "run_service_retry_error",
}
_GUID = rb"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_COMPLETION_ERROR = re.compile(
    rb"ERR  JobRunner\] (?:Catch exception while attempting to (?:complete job|raise JobCompletedEvent for job) "
    + _GUID + rb", job request [0-9]{1,19}|TaskOrchestrationPlan(?:NotFound|Security|Terminated)Exception"
    rb" received, while attempting to raise JobCompletedEvent for job " + _GUID + rb")\.")
_WORKER_EXIT = re.compile(rb"INFO JobDispatcher\] Worker finished for job " + _GUID + rb"\. Code: -?[0-9]{1,10}")
_DIAG_NAME = re.compile(r"(Worker|Runner)_([0-9]{8}-[0-9]{6})-utc\.log")
_DIAG_HEADER = re.compile(rb"\[([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2})Z ")
_DIAG_ROOT = "/"
_DIAG_TAIL = 8192


def _phase_line(line, worker):
    if not (header := _DIAG_HEADER.match(line)):
        return None
    message = line[header.end():]
    if worker:
        name = _WORKER_PHASES.get(message)
        if name is None and _COMPLETION_ERROR.fullmatch(message):
            name = "completion_error"
    else:
        name = "worker_exit" if _WORKER_EXIT.fullmatch(message) else None
    if name:
        try:
            when = datetime(*map(int, re.split(rb"[- :]", header[1])))
            return name, calendar.timegm(when.timetuple()) * 1000
        except ValueError:
            pass
    return None


def _diag_open(parent, name, flags):
    # Linux openat2 (x86_64 and arm64). Stay on the guest root filesystem,
    # including during rename/mount races. Miss a sample on an uncached lookup.
    if sys.platform != "linux" or os.uname().machine not in ("x86_64", "aarch64"):
        raise OSError
    import ctypes
    resolve = 0x01 | 0x04 | 0x08 | 0x20  # NO_XDEV | NO_SYMLINKS | BENEATH | CACHED
    how = (ctypes.c_uint64 * 3)(flags | os.O_CLOEXEC, 0, resolve)
    fd = ctypes.CDLL(None).syscall(437, parent, os.fsencode(name), how, ctypes.sizeof(how))
    if fd < 0:
        raise OSError
    return fd


def _diag_tail(directory, name, launched):
    # Pin before opening for I/O. Even a device swapped in after scandir must
    # never get an open callback. Reopen only the pinned regular inode via procfs.
    path = _diag_open(directory, name, os.O_PATH)
    try:
        info = os.fstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mtime_ns < launched:
            return b""
        fd = os.open(f"/proc/self/fd/{path}", os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    finally:
        os.close(path)
    try:
        if not os.path.samestat(info, os.fstat(fd)):
            return b""
        start = max(0, info.st_size - _DIAG_TAIL)
        data = bytearray(info.st_size - start)
        count = os.preadv(fd, [data], start, os.RWF_NOWAIT)
        data = bytes(data[:count])
        return data.partition(b"\n")[2] if start else data
    finally:
        os.close(fd)


def _diagnostic_phases(launched, now):
    # launch.json is written durably before either kind of launch. Its mtime
    # bounds the search; only the runner's own timestamps become observations.
    first = launched // 1_000_000_000
    if not 0 <= now - first <= 21600 + 900:
        return
    with contextlib.ExitStack() as stack:
        root = os.open(_DIAG_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, root)
        directory = _diag_open(root, "opt/runner/_diag", os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK)
        stack.callback(os.close, directory)
        if os.fstat(directory).st_size > 65536:
            return
        files = {"Worker": [], "Runner": []}
        with os.scandir(directory) as entries:
            for entry in itertools.islice(entries, 64):
                match = _DIAG_NAME.fullmatch(entry.name)
                if match:
                    files[match[1]].append((match[2], entry.name))
        for kind, names in files.items():
            for timestamp, name in sorted(names)[-2:]:
                try:
                    stamp = datetime.strptime(timestamp, "%Y%m%d-%H%M%S")
                    created = calendar.timegm(stamp.timetuple())
                    if not first <= created <= now:
                        continue
                    tail = _diag_tail(directory, name, launched)
                except (OSError, ValueError, OverflowError):
                    continue
                # Full, newline-terminated records only. Ignore long lines without
                # allocating a list for every line in a newline flood.
                for line in re.finditer(rb"(?m)^\[.{1,255}\n", tail):
                    phase = _phase_line(line[0][:-1], kind == "Worker")
                    if phase and max(first + 1, created) <= phase[1] // 1000 <= now:
                        yield phase


class Guest:
    def __init__(self, cfg, boot_id, state_dir=Path("/var/lib/ci-firecracker"),
                 run_dir=Path("/run/ci-firecracker/runner"), run=command, clock=time.monotonic,
                 etc_dir=Path("/etc"), spawn=spawn_runner, background=in_thread, sys_dir=Path("/sys"),
                 proc_dir=Path("/proc"), reseed=reseed_entropy, step=step_clock,
                 resolver=Path("/run/ci-firecracker/resolv.conf"), urandom=Path("/dev/urandom"), hostcache=hostcache_wiring,
                 warm=warm_runner_files, scratch_config=SCRATCH, chown=os.chown,
                 user_runtime_dir=Path(USER_RUNTIME_DIR), cache_config=CACHE_GIVEBACK, cache_stop=None,
                 job_hook=None, job_check=JOB_START_CHECK):
        self.hostcache = hostcache
        self.job_hook = Path(job_hook) if job_hook is not None else Path(run_dir).parent / JOB_HOOK_NAME
        self.job_check = tuple(job_check)
        self.scratch_line = None  # the job log's scratch line, once the `scratch` op decided
        self.user_runtime_dir = user_runtime_dir
        self.scratch_config, self.chown = scratch_config, chown
        self.scratch_state = None  # what the `scratch` op decided, once it ran
        self.cache_config, self.cache_stop = cache_config, cache_stop or threading.Event()
        self.cache_state = None  # what the `cache_giveback` op decided, once it ran
        self.cache_cgroup = None  # the job's cgroup, for mode cap
        self.cache_asked = None  # what the decision was asked for: (mode, interval_s, headroom_bytes)
        self.cache_stats = {"ticks": 0, "failed": 0, "last_ms": None, "max_ms": None, "total_ms": 0.0, "last_high_bytes": None}
        self.cfg, self.boot_id, self.state_dir, self.run_dir = cfg, boot_id, state_dir, run_dir
        self.run, self.clock = run, clock
        self.etc_dir = etc_dir
        self.profile_row = None  # image_profile(), once read
        self.spawn, self.background, self.sys_dir, self.proc_dir = spawn, background, sys_dir, proc_dir
        self.reseed, self.step, self.resolver, self.urandom = reseed, step, resolver, urandom
        # The id this guest booted with. A snapshot restore keeps it until `reidentify`, so the host
        # may still address a retried `reidentify` with it after the new id has been adopted.
        self.boot_identity = cfg["id"]
        self.runner = None
        self.phase_sample = (None, None, ())
        self.phase_busy = threading.Lock()
        self.runner_lock = threading.Lock()
        self.warm = warm
        self.runner_warm = {"state": "pending"}
        self.unit = "ci-fc-job-" + cfg["id"] + ".service"
        self.prepared = False
        self.versions = None
        self.intent_path = state_dir / "launch.json"
        self.intent = None
        if self.intent_path.exists():
            self.intent = json.loads(self.intent_path.read_text())
            if self.intent.get("id") != cfg["id"] or self.intent.get("boot_id") != boot_id:
                raise GuestError("foreign_launch_intent")

    def warm_runner(self):
        """Fill the page cache with the runner's files (see RUNNER_WARM). Run off the request path; `ready` reports the outcome."""
        self.runner_warm = {"state": "running"}
        try:
            self.runner_warm = self.warm()
        except Exception as error:  # noqa: BLE001 - a warm cache is an optimisation; the guest works without it
            self.runner_warm = {"state": "failed", "error": type(error).__name__}

    def image_profile(self):
        """The toolchain profile the image was built from (`profile` in ci-server-inputs.json, written by
        firecracker_image.overlay), or {} for an image from before profiles, which carries Docker and our tools."""
        if self.profile_row is None:
            try:
                row = json.loads((self.etc_dir / "ci-server-inputs.json").read_text()).get("profile")
            except (OSError, ValueError):
                row = None
            self.profile_row = row if isinstance(row, dict) else {}
        return self.profile_row

    def docker_required(self):
        """A ready guest runs Docker unless its profile says it carries none."""
        return self.image_profile().get("readiness", {}).get("docker", True) is not False

    def tool_commands(self):
        """What `info` asks each baked tool for its version, as the job user. Every one must answer."""
        profile = self.image_profile()
        if not profile:
            return {"git": ["git", "--version"], "node": ["node", "--version"],
                    "pnpm": ["pnpm", "--version"], "python": ["/home/ci/.local/bin/python3.13", "--version"],
                    "uv": ["uv", "--version"], "rust": ["rustc", "--version"],
                    "gh": ["gh", "--version"], "psql": ["psql", "--version"],
                    "pg_isready": ["pg_isready", "--version"], "docker": ["docker", "--version"],
                    "runner": [RUNNER + "/bin/Runner.Listener", "--version"]}
        readiness, toolchains = profile.get("readiness", {}), profile.get("toolchains", {})
        commands = {"git": ["git", "--version"]}
        if toolchains.get("node"):
            commands["node"] = ["node", "--version"]
        if readiness.get("pnpm"):
            commands["pnpm"] = ["pnpm", "--version"]
        if readiness.get("docker"):
            commands["docker"] = ["docker", "--version"]
        commands.update({name: list(argv) for name, argv in (readiness.get("tools") or {}).items()})
        commands["runner"] = [RUNNER + "/bin/Runner.Listener", "--version"]
        return commands

    def docker_version(self):
        try:
            return self.run(ci_command(["docker", "info", "--format", "{{.ServerVersion}}"]), timeout=10)
        except GuestError:
            return None

    def info(self):
        if self.versions is None:
            self.versions = {name: self.run(ci_command(argv), timeout=10) for name, argv in self.tool_commands().items()}
            if self.run(ci_command(["id", "-u"]), timeout=5) != "1001":
                raise GuestError("wrong_job_uid")
        required = self.docker_required()
        docker = self.docker_version() if required else None
        controls = {}
        for name in ("ci-server-image.json", "ci-server-inputs.json", "ci-firecracker-image.json"):
            p = self.etc_dir / name
            if p.is_file():
                controls[name] = hashlib.sha256(p.read_bytes()).hexdigest()
        return {"boot_id": self.boot_id, "tools": self.versions, "uid": 1001,
                "docker_ready": bool(docker), "docker_version": docker, "docker_required": required,
                "ready": self.prepared and (bool(docker) or not required), "image_controls_sha256": controls,
                "network": {k: self.cfg[k] for k in ("address", "gateway", "dns")},
                "job": self.status()}

    def smoke(self):
        name = "ci-fc-smoke-" + self.cfg["id"]
        cid = None
        try:
            # The fixed public official BusyBox amd64 image is <1MiB compressed.
            # All shell text is fixed here; the RPC accepts no shell/command.
            cid = self.run(["docker", "run", "--detach", "--name", name,
                            "--label", "ci.fc_id=" + self.cfg["id"],
                            "--publish", "127.0.0.1::8080", SMOKE_IMAGE, "sh", "-c",
                            "mkdir -p /www; printf FC_SERVICE_READY > /www/index.html; exec httpd -f -p 8080 -h /www"], timeout=120)
            if not re.fullmatch(r"[a-f0-9]{64}", cid):
                raise GuestError("bad_smoke_container_identity")
            binding = self.run(["docker", "port", cid, "8080/tcp"], timeout=10)
            match = re.fullmatch(r"127\.0\.0\.1:([0-9]+)", binding)
            if not match or not 1 <= int(match[1]) <= 65535:
                raise GuestError("bad_smoke_port")
            deadline = self.clock() + 10
            while True:
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open("http://127.0.0.1:" + match[1], timeout=1) as response:
                        if response.read(128) != b"FC_SERVICE_READY":
                            raise GuestError("wrong_smoke_response")
                    return {"container": cid, "service_network": True, "image": SMOKE_IMAGE}
                except (urllib.error.URLError, TimeoutError):
                    if self.clock() >= deadline:
                        raise GuestError("smoke_service_timeout") from None
                    threading.Event().wait(0.1)
        finally:
            if cid is not None:
                actual = self.run(["docker", "inspect", "--format", '{{.Id}} {{index .Config.Labels "ci.fc_id"}}', name], timeout=10)
                if actual != cid + " " + self.cfg["id"]:
                    raise GuestError("smoke_cleanup_identity_uncertain")
                self.run(["docker", "stop", "--time", "3", cid], timeout=10)
                self.run(["docker", "rm", cid], timeout=10)

    def prepare(self):
        if self.intent is not None:
            raise GuestError("job_already_started")
        required = self.docker_required()
        if required:
            self.run(["systemctl", "start", "docker.service"], timeout=60)
            version = self.run(ci_command(["docker", "info", "--format", "{{.ServerVersion}}"]), timeout=10)
        else:
            version = None  # the profile carries no Docker: there is no daemon to start or smoke-test
        self.run(ci_command(["/usr/bin/python3", "-c",
                 "import socket; s=socket.socket(socket.AF_INET6); s.bind(('::1',0)); s.close()"]), timeout=10)
        smoke = self.smoke() if required else None
        self.prepared = True
        return {"ready": True, "docker_version": version, "ipv6_loopback": True, "smoke": smoke}

    def launch(self, request):
        if self.intent is not None:
            raise GuestError("launch_already_attempted_use_status")
        if not self.prepared:
            raise GuestError("prepare_required")
        jit, name = request.get("jit_config"), request.get("runner_name")
        if not isinstance(jit, str) or not 1 <= len(jit) <= 50000 or not isinstance(name, str) or not re.fullmatch(r"fc-ci-[a-f0-9]{32}", name):
            raise GuestError("invalid_launch")
        if name != "fc-ci-" + self.cfg["id"]:
            raise GuestError("wrong_runner_identity")
        try:
            base64.b64decode(jit, validate=True)
        except (ValueError, UnicodeError):
            raise GuestError("invalid_jit_encoding") from None
        intent = {"id": self.cfg["id"], "boot_id": self.boot_id,
                  "launch_request_id": request["request_id"], "runner_name": name, "unit": self.unit}
        private_json(self.intent_path, intent)  # before payload or service mutation
        self.intent = intent
        payload = self.run_dir / "jit"
        fd = os.open(payload, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fchown(fd, 1001, 1001)
            with os.fdopen(fd, "w") as f:
                f.write(jit)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            # Intent stays durable; no second launch is admitted.
            raise GuestError("launch_uncertain") from None
        argv = ["systemd-run", "--unit=" + self.unit, "--uid=ci", "--gid=ci",
                "--property=WorkingDirectory=" + RUNNER, "--property=RemainAfterExit=yes",
                "--property=RuntimeMaxSec=" + str(self.cfg["job_seconds"]),
                "--property=StandardOutput=null", "--property=StandardError=null",
                "--setenv=HOME=/home/ci", "--setenv=PATH=" + JOB_PATH,
                "--setenv=RUNNER_TOOL_CACHE=/opt/hostedtoolcache",
                "--setenv=AGENT_TOOLSDIRECTORY=/opt/hostedtoolcache", "--setenv=ImageOS=ubuntu24",
                "--setenv=XDG_RUNTIME_DIR=" + str(self.user_runtime_dir),
                "/usr/bin/python3", AGENT, "--runner-child"]
        self.ensure_user_runtime_dir()
        try:
            self.run(argv, timeout=30)
        except GuestError:
            raise GuestError("launch_uncertain_use_status") from None
        return self.status()

    def ready(self):
        """Cheap readiness for a booted or restored guest; needs no network. Docker counts only when the image's
        profile carries it."""
        required = self.docker_required()
        docker = bool(self.docker_version()) if required else False
        try:
            with socket.socket(socket.AF_INET6) as probe:
                probe.bind(("::1", 0))
            loopback = True
        except OSError:
            loopback = False
        drivers = self.sys_dir / "bus/virtio/drivers/virtio_balloon"
        balloon = drivers.is_dir() and any(entry.name.startswith("virtio") for entry in drivers.iterdir())
        uptime = float((self.proc_dir / "uptime").read_text().split()[0])
        lookups = self.lookup_files_readable()
        reply = {"ready": (docker or not required) and loopback and lookups, "docker_ready": docker,
                 "docker_required": required, "ipv6_loopback": loopback,
                 "lookup_files_readable": lookups, "balloon": balloon,
                 "boot_id": self.boot_id, "uptime_s": uptime, "runner_processes": self.runner_processes(),
                 "runner_warm": self.runner_warm, "job": self.status(), "runner_phases": True}
        if self.scratch_state is not None:
            reply["scratch"] = self.scratch_state
        if self.cache_state is not None:
            reply["cache_giveback"] = self.cache_report()
        return reply

    def lookup_files_readable(self):
        """/etc/hosts and the resolver (when there is one) can be read by the job user, which is not root.
        A guest where they cannot be resolves no name for the runner, so it is not ready."""
        return all(path.stat().st_mode & 0o004 for path in (self.etc_dir / "hosts", self.resolver) if path.exists())

    def runner_comms(self):
        """Names of the runner-related processes alive right now (comm is 15 characters at most)."""
        found = []
        for entry in self.proc_dir.glob("[0-9]*/comm"):
            try:
                names = {entry.read_text().strip()}
            except OSError:  # the process exited while being listed
                continue
            try:
                # .NET can rename threads, so also identify the process by the executable it runs.
                names.add(os.path.basename(os.readlink(entry.parent / "exe")))
            except OSError:
                pass
            found.extend(name for name in names if name in RUNNER_COMMS)
        return sorted(found)

    def runner_processes(self):
        return len(self.runner_comms())

    def memory_probe(self, request):
        mib = request.get("mib")
        if type(mib) is not int or not 1 <= mib <= 65536:
            raise GuestError("invalid_memory_probe")
        self.run(ci_command(["/usr/bin/python3", "-c", MEMORY_PROBE, str(mib)]), timeout=300)
        return {"touched_mib": mib}

    def loopback(self):
        probe = self.run(ci_command(["/usr/bin/python3", LOOPBACK_PROBE]), timeout=30)
        try:
            return json.loads(probe)
        except ValueError:
            raise GuestError("loopback_probe_unreadable") from None

    def start_runner(self, request):
        """Start the preinstalled runner now. One attempt per VM lifetime; no prepare needed."""
        if self.intent is not None:
            raise GuestError("launch_already_attempted_use_status")
        jit, name, seconds = request.get("jit_config"), request.get("runner_name", ""), request.get("job_seconds", self.cfg["job_seconds"])
        if not isinstance(jit, str) or not 1 <= len(jit) <= 50000 or not isinstance(name, str) or (name and not RUNNER_NAME.fullmatch(name)):
            raise GuestError("invalid_start_runner")
        if type(seconds) is not int or not 1 <= seconds <= 21600:
            raise GuestError("invalid_job_seconds")
        jit = disable_runner_update(jit)
        intent = {"id": self.cfg["id"], "boot_id": self.boot_id, "launch_request_id": request["request_id"],
                  "runner_name": name, "mode": "direct"}
        private_json(self.intent_path, intent)  # before the process exists
        self.intent = intent
        self.ensure_user_runtime_dir()
        try:
            repository = runner_repository(jit)
            self.write_job_hook()  # no runner starts without its fork check
            extra = {**self.hostcache(fallback=(repository,) if repository else ()), **self.scratch_env(),
                     "ACTIONS_RUNNER_HOOK_JOB_STARTED": str(self.job_hook)}
            process = self.spawn(jit, extra)
        except (OSError, ValueError):
            # The process never existed, so unlike a lost reply this is definitive: report it as the terminal result.
            with self.runner_lock:
                self.runner = {"pid": None, "started": self.clock(), "exited": self.clock(), "returncode": None,
                               "timeout": False, "spawn_failed": True}
            raise GuestError("spawn_failed") from None
        with self.runner_lock:
            self.runner = {"pid": process.pid, "started": self.clock(), "exited": None, "returncode": None, "timeout": False}
        self.background(lambda: self.watch_runner(process, seconds))
        if self.cache_state is not None and self.cache_state["state"] == "on":
            self.background(self.cache_loop)
        return self.status()

    def watch_runner(self, process, seconds):
        """Reap the runner and enforce the job deadline; runs off the request path."""
        timeout = False
        try:
            returncode = process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            timeout = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            returncode = process.wait()
        with self.runner_lock:
            self.runner.update(exited=self.clock(), returncode=returncode, timeout=timeout)
        self.cache_stop.set()

    def direct_status(self, result):
        with self.runner_lock:
            runner = dict(self.runner) if self.runner else None
        if runner is None:  # agent restarted after launch: the obligation remains, the process is unknown
            return result
        if runner.get("spawn_failed"):
            result.update(state="terminal", result="spawn_failed", started_monotonic=runner["started"], exited_monotonic=runner["exited"])
            return result
        result["pid"] = runner["pid"]
        result["started_monotonic"] = runner["started"]
        if runner["returncode"] is None:
            result["state"] = "running"
            return result
        code = runner["returncode"]
        result.update(state="terminal", exited_monotonic=runner["exited"],
                      exit_code=code if code >= 0 else None, signal=-code if code < 0 else None,
                      result="timeout" if runner["timeout"] else "success" if code == 0 else "signal" if code < 0 else "exit-code")
        return result

    def status(self):
        if self.intent is None:
            return {"state": "not_launched", "launch_request_id": None, "result": None, "exit_code": None,
                    "pid": None, "signal": None}
        result = {"state": "uncertain", "launch_request_id": self.intent["launch_request_id"],
                  "result": None, "exit_code": None, "pid": None, "signal": None}
        if self.intent.get("mode") == "direct":
            return self.direct_status(result)
        result["unit"] = self.unit
        try:
            raw = self.run(["systemctl", "show", self.unit,
                           "--property=Id,LoadState,ActiveState,SubState,Result,ExecMainStatus,MainPID,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic"], timeout=10)
            fields = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
            if fields.get("Id") != self.unit or fields.get("LoadState") != "loaded":
                return result
            pid = int(fields.get("MainPID", "-1"))
            start = int(fields.get("ExecMainStartTimestampMonotonic", "0"))
            end = int(fields.get("ExecMainExitTimestampMonotonic", "0"))
            if fields.get("ActiveState") == "active" and fields.get("SubState") == "running" and pid > 0:
                result["state"] = "running"
            elif fields.get("ActiveState") == "activating":
                result["state"] = "starting"
            elif pid == 0 and start > 0 and end >= start and fields.get("ActiveState") in ("active", "inactive", "failed"):
                result.update(state="terminal", result=fields.get("Result"), exit_code=int(fields["ExecMainStatus"]))
            result["systemd"] = fields
        except (GuestError, ValueError, KeyError):
            pass
        return result

    def reidentify(self, request):
        """Give a guest restored from a snapshot its own identity, before any job runs.

        Every clone of a snapshot wakes with the template's address, MAC, hostname, machine-id,
        random state and clock. The host sends the new values; nothing here is derived from the
        snapshot. Idempotent while no job has started, so a lost reply can simply be retried.
        """
        if self.intent is not None:
            raise GuestError("job_already_started")
        new = reidentify_values(request)
        self.reseed(new["seed"])
        before_ns = time.time_ns()
        self.step(new["time_ns"])
        self.run(["hostname", new["hostname"]], timeout=10)
        replace_file(self.etc_dir / "hostname", new["hostname"] + "\n", 0o644)
        replace_file(self.etc_dir / "hosts", hosts_text(new["hostname"]), 0o644)
        replace_file(self.etc_dir / "machine-id", new["machine_id"] + "\n", 0o444)
        self.run(["ip", "link", "set", "dev", "eth0", "address", new["mac"]], timeout=10)
        self.run(["ip", "address", "flush", "dev", "eth0"], timeout=10)
        self.run(["ip", "address", "add", new["address"], "dev", "eth0"], timeout=10)
        self.run(["ip", "route", "replace", "default", "via", new["gateway"], "dev", "eth0"], timeout=10)
        self.run(["ip", "neigh", "flush", "dev", "eth0"], timeout=10)
        if new["dns"]:
            replace_file(self.resolver, resolver_text(new["dns"]), 0o644)
        self.cfg.update(id=new["id"], address=new["address"], gateway=new["gateway"], dns=new["dns"] or self.cfg["dns"])
        self.unit = "ci-fc-job-" + new["id"] + ".service"
        try:
            with self.urandom.open("rb") as stream:
                sample = stream.read(8).hex()
        except OSError:
            raise GuestError("entropy_unreadable") from None
        return {"id": new["id"], "hostname": new["hostname"], "machine_id": new["machine_id"],
                "address": new["address"], "gateway": new["gateway"], "mac": new["mac"], "urandom_first_8": sample,
                "clock_step_ms": round((new["time_ns"] - before_ns) / 1e6, 1),
                "vmgenid": (self.sys_dir / "bus/acpi/drivers/vmgenid").is_dir()}

    def scratch(self, request):
        """Decide this job's scratch before the runner starts: format and mount the RAM drive of `bytes`, or
        (bytes 0) record that there is none and `reason`. Idempotent for a retried request; a decision that
        was made stays made. A drive that cannot be used is not an error: the answer is state "off" and why,
        and the job runs on the image disk."""
        if self.intent is not None:
            raise GuestError("job_already_started")
        size, reason = request.get("bytes"), request.get("reason", "not_granted")
        low, high = SCRATCH_BYTES
        if (type(size) is not int or size % 512 or size and not low <= size <= high
                or not isinstance(reason, str) or not SCRATCH_REASON.fullmatch(reason)):
            raise GuestError("invalid_scratch")
        if self.scratch_state is not None:
            if self.scratch_state.get("bytes", 0) != size:
                raise GuestError("scratch_already_decided")
            return self.scratch_state
        result = self.mount_scratch(size) if size else {"state": "off", "reason": reason}
        self.scratch_state = result
        self.write_scratch_hook(result)
        return result

    def mount_scratch(self, size):
        config = self.scratch_config
        device, mount = config["device"], Path(config["mount"])
        off = lambda why: {"state": "off", "reason": why, "bytes": size}  # noqa: E731
        try:
            sectors = int((self.sys_dir / "block" / device / "size").read_text())
        except (OSError, ValueError):
            return off("no_drive")
        if sectors * 512 != size:
            return off("size_mismatch")
        try:
            cmdline = (self.proc_dir / "cmdline").read_text().split()
        except OSError:
            return off("cmdline_unreadable")
        if any(part in ("root=/dev/" + device, "root=/dev/" + device + "1") for part in cmdline):
            return off("is_root_device")
        node, mounted = "/dev/" + device, []
        started = self.clock()
        try:
            self.run([*SCRATCH_MKFS, node], timeout=120)
            os.makedirs(mount, exist_ok=True)
            self.run(["mount", "-t", "ext4", "-o", SCRATCH_MOUNT_OPTIONS, node, str(mount)], timeout=30)
            mounted.append(str(mount))
            for name, target, owner, mode in config["targets"]:
                source = mount / name
                source.mkdir(exist_ok=True)
                self.chown(source, owner, owner)
                source.chmod(mode)
                os.makedirs(target, exist_ok=True)
                self.run(["mount", "--bind", str(source), target], timeout=30)
                mounted.append(target)
        except (GuestError, OSError):
            for path in reversed(mounted):  # leave the image disk exactly as it was
                try:
                    self.run(["umount", path], timeout=30)
                except GuestError:
                    pass
            return off("mount_failed")
        return {"state": "on", "device": device, "bytes": size, "mounts": [t[1] for t in config["targets"]],
                "mkfs_mount_ms": round((self.clock() - started) * 1000, 1)}

    def write_scratch_hook(self, result):
        """The job-start hook prints this line, so the job log says whether the job has scratch. A log line is never
        worth a failed scratch decision: a hook that cannot be written here is written again as the runner starts."""
        if result["state"] == "on":
            gib = result["bytes"] / (1 << 30)
            self.scratch_line = "scratch: on (%.1f GiB of host RAM, ext4, at %s)" % (gib, " and ".join(result["mounts"]))
        else:
            self.scratch_line = "scratch: off (%s)" % result["reason"]
        try:
            self.write_job_hook()
        except (GuestError, OSError):
            pass

    def write_job_hook(self):
        """Write the job-start hook the runner runs before any step (ACTIONS_RUNNER_HOOK_JOB_STARTED): the scratch
        line, when there is one, then the fork check (job_start_check), whose failure fails the job.
        Root-owned, 0755 in a 0755 directory: the job user can run it, never change it. Raises OSError when it cannot
        be written; start_runner then starts no runner."""
        hook = self.job_hook
        lines = ["#!/bin/sh"]
        if self.scratch_line is not None:
            lines.append("echo %s" % shlex.quote(self.scratch_line))
        lines.append("exec " + " ".join(shlex.quote(part) for part in self.job_check))
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.parent.chmod(0o755)  # the agent's umask is 077; the runner is not root
        replace_file(hook, "\n".join(lines) + "\n", 0o755)

    def cache_giveback(self, request):
        """Decide before the runner starts whether this job gives its file cache back, and how: `mode` (cap or drop) and
        `interval_s` seconds between its steps, plus `headroom_bytes` for cap; or `interval_s` 0 (and `reason`) for no.
        Idempotent for a retried request; a decision that was made stays made. This only records the decision: the work
        starts with the runner (a warm VM that waits for a job holds nothing worth giving back, and its snapshot's warmed
        runner files are what the job's first seconds read). A cap the guest cannot set is a decision not to, with why."""
        if self.intent is not None:
            raise GuestError("job_already_started")
        interval, reason = request.get("interval_s"), request.get("reason", "not_asked")
        mode, headroom = request.get("mode"), request.get("headroom_bytes")
        low, high = CACHE_INTERVAL_S
        if (type(interval) not in (int, float) or interval and not low <= interval <= high
                or not isinstance(reason, str) or not SCRATCH_REASON.fullmatch(reason)):
            raise GuestError("invalid_cache_giveback")
        if interval:
            floor, ceiling = CACHE_HEADROOM_BYTES
            if mode not in CACHE_MODES or (mode == "cap") != (headroom is not None) or (
                    mode == "cap" and (type(headroom) is not int or not floor <= headroom <= ceiling)):
                raise GuestError("invalid_cache_giveback")
        elif mode is not None or headroom is not None:
            raise GuestError("invalid_cache_giveback")
        asked = (mode, interval, headroom) if interval else (None, 0, None)
        if self.cache_state is not None:
            if asked != self.cache_asked:
                raise GuestError("cache_giveback_already_decided")
            return self.cache_state
        self.cache_asked = asked
        if not interval:
            self.cache_state = {"state": "off", "reason": reason}
        elif mode == "cap" and not self.set_cache_cgroup():
            self.cache_state = {"state": "off", "reason": "no_memory_high"}
        else:
            self.cache_state = {"state": "on", "mode": mode, "interval_s": interval, **({"headroom_bytes": headroom} if headroom else {})}
        return self.cache_state

    def set_cache_cgroup(self):
        """Find the job's cgroup, and whether its `memory.high` can be set: the guest needs cgroup v2 with the memory controller."""
        self.cache_cgroup = self.job_cgroup()
        return self.cache_cgroup is not None and (self.cache_cgroup / "memory.high").is_file()

    def job_cgroup(self):
        """The cgroup (v2) the agent runs in, which is where the runner and everything it starts live; None if there is none."""
        try:
            line = next(l for l in (self.proc_dir / "self/cgroup").read_text().splitlines() if l.startswith("0::"))
        except (OSError, StopIteration):
            return None
        return Path(self.cache_config["cgroup_root"]) / line[3:].lstrip("/")

    def timed(self, step):
        """Run one step of the give-back and count it; never raises, because a step that failed is not worth a failed job."""
        started = self.clock()
        try:
            step()
            failed = False
        except (OSError, ValueError, KeyError):
            failed = True
        elapsed = round((self.clock() - started) * 1000, 1)
        stats = self.cache_stats
        stats["failed" if failed else "ticks"] += 1
        if not failed:
            stats.update(last_ms=elapsed, max_ms=max(elapsed, stats["max_ms"] or 0.0), total_ms=round(stats["total_ms"] + elapsed, 1))

    def drop_cache(self):
        Path(self.cache_config["drop_caches"]).write_text("1")

    def cap_cache(self):
        """Keep the cgroup's file cache to `headroom_bytes` over what it cannot give back: memory.high is its memory that
        is not on the file LRU lists (anon, slab, stacks, page tables) plus the headroom."""
        cgroup = self.cache_cgroup
        stat = dict(line.split() for line in (cgroup / "memory.stat").read_text().splitlines())
        current = int((cgroup / "memory.current").read_text())
        high = current - int(stat["active_file"]) - int(stat["inactive_file"]) + self.cache_state["headroom_bytes"]
        (cgroup / "memory.high").write_text(str(high))
        self.cache_stats["last_high_bytes"] = high

    def cache_loop(self):
        """Runs off the request path from the runner's start until it exits (`watch_runner` sets the stop). A cap starts
        at once, a drop after the first interval, and a cap is lifted when the runner is gone."""
        state = self.cache_state
        step = self.cap_cache if state["mode"] == "cap" else self.drop_cache
        if state["mode"] == "cap":
            self.timed(step)
        while not self.cache_stop.wait(state["interval_s"]):
            self.timed(step)
        if state["mode"] == "cap":
            with contextlib.suppress(OSError):
                (self.cache_cgroup / "memory.high").write_text("max")

    def cache_report(self):
        report = dict(self.cache_state)
        if report["state"] == "on":
            report["stats"] = dict(self.cache_stats)
            if report["mode"] == "cap":  # how often the job went over the cap, which the kernel answered by reclaiming
                with contextlib.suppress(OSError, StopIteration, ValueError):
                    events = (self.cache_cgroup / "memory.events").read_text().splitlines()
                    report["stats"]["high_events"] = int(next(l.split()[1] for l in events if l.startswith("high ")))
        return report

    def ensure_user_runtime_dir(self):
        """The job user's XDG_RUNTIME_DIR: a directory only it can use (0700, ci:ci), as pam_systemd makes one at login.
        Best effort: if it cannot be made the job runs as it did before this existed, never fails to start."""
        path = self.user_runtime_dir
        try:
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            path.mkdir(mode=0o700, exist_ok=True)
            if path.is_symlink() or not path.is_dir():
                return False
            path.chmod(0o700)
            self.chown(path, 1001, 1001)
            return True
        except OSError:
            return False

    def scratch_env(self):
        """What the runner is started with once the scratch decision is made; nothing before it. The job-start hook
        is set by start_runner for every job, asked or not."""
        if self.scratch_state is None:
            return {}
        return {"CI_SCRATCH": "on" if self.scratch_state["state"] == "on" else "off"}

    def _phase_launch(self):
        if self.intent is not None:
            return self.cfg["id"], self.boot_id, self.intent["launch_request_id"]
        return None

    def _read_runner_phases(self, launch):
        info = self.intent_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return
        source = (info.st_dev, info.st_ino, info.st_mtime_ns)
        previous, file_id, pairs = self.phase_sample
        # Re-reading overlapping tails is idempotent. Preserve source order for
        # ties, with the listener's exit last even if it arrived on an earlier poll.
        samples = dict.fromkeys(pairs) if (previous, file_id) == (launch, source) else {}
        for phase in _diagnostic_phases(info.st_mtime_ns, int(time.time())):
            if len(samples) < 32:
                samples[phase] = None
            elif phase[0] == "worker_exit" and not any(name == "worker_exit" for name, _ in samples):
                samples.popitem()
                samples[phase] = None
        ordered = sorted(samples, key=lambda item: (item[1], item[0] == "worker_exit"))
        if launch == self._phase_launch():
            self.phase_sample = (launch, source, ordered)  # publish a complete snapshot in one assignment

    def _sample_runner_phases(self):
        # Even a regular-file open can stall on a permission hook. Never join
        # this callback, queue behind it or launch a second reader while it runs.
        launch = self._phase_launch()
        if launch is None or not self.phase_busy.acquire(blocking=False):
            return

        def sample():
            try:
                with contextlib.suppress(Exception):
                    self._read_runner_phases(launch)
            finally:
                self.phase_busy.release()

        try:
            self.background(sample)
        except Exception:  # noqa: BLE001 - status works even when the optional reader cannot start
            self.phase_busy.release()

    def dispatch(self, request):
        if not isinstance(request, dict) or type(request.get("v")) is not int or request["v"] != 1 or not isinstance(request.get("request_id"), str) or not HEX.fullmatch(request["request_id"]):
            raise GuestError("wrong_request_identity")
        op = request.get("op")
        if request.get("id") != self.cfg["id"] and not (op == "reidentify" and request.get("id") == self.boot_identity):
            raise GuestError("wrong_request_identity")
        allowed = {"v", "id", "request_id", "op"}
        if op == "launch":
            allowed |= {"jit_config", "runner_name"}
        if op == "start_runner":
            allowed |= {"jit_config", "runner_name", "job_seconds"}
        if op == "status":
            allowed.add("runner_phases")
        if op == "memory_probe":
            allowed |= {"mib"}
        if op == "reidentify":
            allowed |= REIDENTIFY_FIELDS
        if op == "scratch":
            allowed |= {"bytes", "reason"}
        if op == "cache_giveback":
            allowed |= {"mode", "interval_s", "headroom_bytes", "reason"}
        if set(request) - allowed:
            raise GuestError("unknown_request_fields")
        if op == "info":
            return self.info()
        if op == "prepare":
            return self.prepare()
        if op == "launch":
            return self.launch(request)
        if op == "start_runner":
            return self.start_runner(request)
        if op == "status":
            requested = request.get("runner_phases") is True
            if requested:
                self._sample_runner_phases()
            result = {**self.status(), "runner_comms": self.runner_comms(),
                      **({"cache_giveback": self.cache_report()} if self.cache_state is not None else {})}
            if requested:
                launch, _, phases = self.phase_sample
                if phases and launch == self._phase_launch():
                    result["phases"] = [list(pair) for pair in phases]
            return result
        if op == "ready":
            return self.ready()
        if op == "loopback":
            return self.loopback()
        if op == "memory_probe":
            return self.memory_probe(request)
        if op == "reidentify":
            return self.reidentify(request)
        if op == "scratch":
            return self.scratch(request)
        if op == "cache_giveback":
            return self.cache_giveback(request)
        if op == "shutdown":
            state = self.status()
            if state["state"] not in ("not_launched", "terminal"):
                raise GuestError("job_not_terminal")
            return {"reboot_requested": True, "job": state, "host_cleanup_authorized": False}
        raise GuestError("unknown_operation")


def runner_child(payload=Path("/run/ci-firecracker/runner/jit")):
    if os.getuid() != 1001 or os.environ.get("HOME") != "/home/ci":
        raise GuestError("wrong_runner_user")
    fd = os.open(payload, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 1001 or st.st_mode & 0o077:
            raise GuestError("unsafe_jit_file")
        jit = f.read(50001)
    if not 1 <= len(jit) <= 50000:
        raise GuestError("invalid_jit_file")
    payload.unlink()  # before GitHub's normal guest runner argv is constructed
    os.chdir(RUNNER)
    os.execve(RUNNER + "/run.sh", ["./run.sh", "--jitconfig", jit], os.environ)


def handle_frame(raw, guest):
    request = None
    try:
        if len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
            raise GuestError("invalid_frame")
        request = json.loads(raw)
        response = {"ok": True, "result": guest.dispatch(request)}
    except (ValueError, GuestError, OSError) as e:
        response = {"ok": False, "error": str(e) if isinstance(e, GuestError) else "invalid_request"}
    except Exception:
        response = {"ok": False, "error": "guest_operation_failed"}
    echo = request if isinstance(request, dict) else {}
    request_id = echo.get("request_id")
    op = echo.get("op")
    # The reply to a successful `reidentify` carries the id the request was addressed with, not the new one.
    reply_id = echo["id"] if response["ok"] and op == "reidentify" else guest.cfg["id"]
    response.update(v=1, id=reply_id,
                    request_id=request_id if isinstance(request_id, str) and HEX.fullmatch(request_id) else None,
                    op=op if op in OPS else None)
    if len(json.dumps(response).encode()) > MAX_FRAME - 1:
        optional = "phases" if op == "status" else "runner_phases" if op == "ready" else None
        if (optional and response["ok"] and response["result"].pop(optional, None) is not None
                and len(json.dumps(response).encode()) <= MAX_FRAME - 1):
            return response
        response = {"v": 1, "id": reply_id, "request_id": response["request_id"],
                    "op": response["op"], "ok": False, "error": "response_too_large"}
    return response


def exchange(conn, guest):
    try:
        with conn.makefile("rb") as f:
            raw = f.readline(MAX_FRAME + 1)
        response = handle_frame(raw, guest)
        conn.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode())
        return response
    except OSError:
        # A lost launch response leaves its intent/unit intact for status.
        return None


def runtime_dirs(control=Path("/run/ci-firecracker")):
    control.mkdir(mode=0o755, exist_ok=True)
    control.chmod(0o755)
    os.chown(control, 0, 0)
    private = control / "runner"
    private.mkdir(mode=0o700, exist_ok=True)
    private.chmod(0o700)
    os.chown(private, 1001, 1001)
    return private


def configure_network(cfg, run=command, resolver=Path("/run/ci-firecracker/resolv.conf")):
    if cfg["address"] is None:
        return
    run(["ip", "link", "set", "eth0", "up"], timeout=10)
    run(["ip", "address", "replace", cfg["address"], "dev", "eth0"], timeout=10)
    run(["ip", "route", "replace", "default", "via", cfg["gateway"], "dev", "eth0"], timeout=10)
    run(["sysctl", "-w", "net.ipv6.conf.lo.disable_ipv6=0", "net.ipv6.conf.eth0.disable_ipv6=1"], timeout=10)
    resolver.write_text(resolver_text(cfg["dns"]))
    os.chown(resolver, 0, 0)
    resolver.chmod(0o644)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runner-child", action="store_true")
    args = parser.parse_args()
    if args.runner_child:
        runner_child()
        return
    if os.geteuid() != 0:
        raise GuestError("guest_root_required")
    os.umask(0o077)
    cfg = boot_config(Path("/proc/cmdline").read_text())
    state_dir = Path("/var/lib/ci-firecracker")
    state_dir.mkdir(mode=0o700, exist_ok=True)
    runtime_dirs()
    configure_network(cfg)
    guest = Guest(cfg, Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as server:
        server.bind((socket.VMADDR_CID_ANY, PORT))
        server.listen(4)
        # Console marker for boot-timing reports; carries no identity or secret.
        print("CI_FC_AGENT_READY uptime=" + Path("/proc/uptime").read_text().split()[0], flush=True)
        # After the marker, so a cold boot's readiness never waits for it.
        in_thread(guest.warm_runner)
        while True:
            conn, peer = server.accept()
            with conn:
                conn.settimeout(15)
                if peer[0] != 2:
                    continue
                response = exchange(conn, guest)
                if response and response["ok"] and response["op"] == "shutdown":
                    command(["systemctl", "--no-block", "reboot"], timeout=10)
                    return


if __name__ == "__main__":
    if sys.argv[1:] == ["job-start-check"]:  # the job-start hook, run as the job user before any step
        raise SystemExit(job_start_check())
    try:
        main()
    except Exception:
        # Never render subprocess args, JIT bytes, credentials or exception text.
        raise SystemExit("firecracker_guest_agent_failed") from None
