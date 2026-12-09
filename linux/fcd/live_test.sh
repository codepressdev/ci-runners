#!/usr/bin/env bash
# Live acceptance run for fcd. Run as root on the CI host after install-fcd.sh, with
# CI_RUNNERS_CONFIG set to the deployment's config.json (its names: the fcd unit, its settings
# file, the CI slice and group, the libexec directory):
#
#   sudo CI_RUNNERS_CONFIG=<config.json> bash fcd/live_test.sh [--vms 70] [--out DIR]
#   sudo CI_RUNNERS_CONFIG=<config.json> bash fcd/live_test.sh --restore [--vms 70] [--out DIR] [--env KEY=VALUE ...]
#   sudo CI_RUNNERS_CONFIG=<config.json> bash fcd/live_test.sh --restore --generation GEN [--classes small,medium,large[,fast]] [--vms 10] [--out DIR]
#   sudo CI_RUNNERS_CONFIG=<config.json> bash fcd/live_test.sh --diagnose [--sizes 1,10,70] [--out DIR] [--env KEY=VALUE ...]
#
# --restore runs the snapshot checks instead of the cold-boot ones. It needs the
# class snapshots installed (install-fcd.sh with FCD_SNAPSHOTS_FROM=<native/snapshots>), rewrites
# FCD_RESTORE and FCD_WARM_POOL in the fcd settings file (fcd_env_file), restarts the daemon for each of
# two phases and puts the file and the daemon back when it ends:
#   load  FCD_RESTORE=1, no warm pool: N parallel create(small) -> all restored, create-to-ready
#         p95 <= 1 s, and every VM has its own address, MAC, hostname, machine-id and urandom bytes
#   warm  FCD_RESTORE=1 FCD_WARM_POOL=1: a burst of 10 create(small) -> the first 2 are warm VMs,
#         assigned within 4 s, and the pool is back to 2 ready within 10 s
# --env sets an fcd knob (e.g. --env FCD_SNAPSHOT_MEMORY=share) for every phase.
# FCD_SETTLE_S sets the snapshot verification allowance per restore phase (3600 s
# when called directly; rebuild-plan.sh derives it from SNAP_BYTES for the SSD).
# --generation probes an already staged set while CI serves: load only, with 10
# parallel small VMs by default (--vms changes that count), and one medium/large
# VM each to leave memory for serving jobs. It never changes env or services.
# Its latency gate judges the image, not the host's load: per class it first runs the
# same burst against the generation fcd serves, then passes the staged p95 when it is
#   <= LIVE_P95_S (absolute, default 1.0 s), or
#   <= LIVE_P95_RATIO (default 1.5) x the serving p95 + LIVE_P95_SLACK_S (default 0.5 s).
# The report says both p95s and which rule passed. A serving burst with errors, or a
# serving generation fcd cannot test-create (it can only probe a generation it staged
# since it started, so not a set installed by drain-install), leaves the absolute rule.
#
# --diagnose (restore_diag.py) explains a restore that does not come up. For FCD_SNAPSHOT_MEMORY=clone and
# then =share it makes batches of parallel restores (--sizes) and samples the VMs from outside while they
# start: the VMM's state, each vCPU thread's state and page faults, a bare vsock CONNECT, host pressure,
# and each VM's console. It judges nothing; the evidence is under <out>/diag-clone and <out>/diag-share.
#
# It boots real Firecracker VMs through /run/fcd.sock and checks, in order:
#   1. load      70 parallel create(small) -> 70 agent-ready VMs, zero errors, clone p95 <= 100 ms
#   2. destroy   70 parallel destroy -> no firecracker process, unit, cgroup, disk clone or attached TAP within 10 s
#   3. chaos A   SIGKILL one VM's firecracker -> fcd reports it gone and frees its slot within 5 s
#   4. chaos B   SIGKILL fcd mid-create, systemd restarts it -> leftovers swept, creates admitted within 30 s
#   5. access    a caller outside the CI group is denied
# It touches only fcd's own resources (fcd-vm-* units, fcdt### TAPs, <root>/vms) and
# reports (without judging) the legacy pool's <firecracker_unit_prefix>* units before and after:
# that pool's own controller may retire VMs meanwhile. It destroys the VMs it
# created on exit. Output: the report below, also saved under --out
# as fcd-live-report.txt and fcd-live-report.json. Exit status 0 only if every check passed.
set -uo pipefail
[[ ${EUID} -eq 0 ]] || { echo 'live_test: root required' >&2; exit 1; }

vms=
mode=cold
generation=
classes=small,medium,large
sizes=1,10,70
modes=clone,share
restore_phases="load warm"
extra_env=()
out=/var/tmp/fcd-live-$(date -u +%Y%m%dT%H%M%SZ)
while (($#)); do
  case $1 in
    --vms) vms=$2; shift 2 ;;
    --out) out=$2; shift 2 ;;
    --restore) mode=restore; shift ;;
    --generation) [[ -n ${2:-} ]] || { echo "live_test: --generation cannot be empty" >&2; exit 2; }; generation=$2; shift 2 ;;
    --classes) classes=$2; shift 2 ;;
    --diagnose) mode=diagnose; shift ;;
    --sizes) sizes=$2; shift 2 ;;
    --modes) modes=$2; shift 2 ;;
    --phases) restore_phases=${2//,/ }; shift 2 ;;
    --env) [[ $2 == FCD_*=* ]] || { echo "live_test: --env wants FCD_NAME=value" >&2; exit 2; }; extra_env+=("$2"); shift 2 ;;
    *) echo "usage: live_test.sh [--restore|--diagnose] [--generation GEN] [--classes small,medium,large] [--vms N] [--sizes 1,10,70] [--modes clone,share] [--phases load,warm] [--env FCD_X=y] [--out DIR]" >&2; exit 2 ;;
  esac
done
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# The names come from the deployment's config.json, as install-fcd.sh takes them: refuse before anything changes.
config=${CI_RUNNERS_CONFIG:-}
[[ -n $config && -r $config ]] || {
  echo "live_test: set CI_RUNNERS_CONFIG to the deployment's readable config.json (it names the fcd unit, slice and paths); nothing was changed" >&2
  exit 1
}
names=$(python3 -I "$src/../ci_names.py" json --config "$config") ||
  { echo "live_test: the names in $config are refused (above); nothing was changed" >&2; exit 1; }
# One field of that JSON (ci_names refuses quotes and backslashes in a name, so no value needs unescaping).
name() { sed -n "s/^  \"$1\": \"\(.*\)\",\{0,1\}\$/\1/p" <<<"$names"; }
fcd_unit=$(name fcd_unit) env_file=$(name fcd_env_file) libexec=$(name fcd_libexec) slice=$(name slice)
group=$(name group) legacy_prefix=$(name firecracker_unit_prefix)
mkdir -p -- "$out"

if [[ -n $generation ]]; then
  [[ $mode == restore && ${#extra_env[@]} -eq 0 ]] || {
    echo "live_test: --generation requires --restore and cannot change --env" >&2
    exit 2
  }
  [[ $classes =~ ^(small|medium|large|fast)(,(small|medium|large|fast))*$ ]] || {
    echo "live_test: --classes requires a comma-separated list of small,medium,large,fast" >&2
    exit 2
  }
  vms=${vms:-10}
  {
    echo "== fcd staged generation $generation, classes=$classes, small_vms=$vms, medium/large_vms=1, LIVE_P95_S=${LIVE_P95_S:-1.0} LIVE_P95_RATIO=${LIVE_P95_RATIO:-1.5} LIVE_P95_SLACK_S=${LIVE_P95_SLACK_S:-0.5}"
    status=0
    for klass in ${classes//,/ }; do
      class_vms=1
      [[ $klass == small || $klass == fast ]] && class_vms=$vms  # fast (2 GiB) bursts like small; medium and large test one VM
      python3 -I "$src/live_restore.py" load --generation "$generation" --class "$klass" --vms "$class_vms" \
        --out "$out/$klass" --settle-seconds "${FCD_SETTLE_S:-3600}" --p95-seconds "${LIVE_P95_S:-1.0}" \
        --p95-ratio "${LIVE_P95_RATIO:-1.5}" --p95-slack-seconds "${LIVE_P95_SLACK_S:-0.5}" || { status=1; break; }
    done
    exit "$status"
  } 2>&1 | tee "$out/fcd-live-restore-report.txt"
  exit "${PIPESTATUS[0]}"
fi
vms=${vms:-70}

if [[ $mode == restore || $mode == diagnose ]]; then
  root=${FCD_ROOT:-/var/lib/fcd}
  sock=${FCD_SOCKET:-/run/fcd.sock}
  # Refuse before changing anything: the test restarts fcd, which destroys every VM it holds.
  # The warm pool's VMs are fcd's own and do not count; a daemon that cannot say what it
  # holds is treated as holding VMs.
  held=$(python3 -I "$libexec/fcd.py" call list 2>/dev/null | python3 -I -c 'import json, sys; print(sum(1 for v in json.load(sys.stdin)["vms"] if not v.get("warm")))' 2>/dev/null || echo unknown)
  if [[ $held != 0 ]]; then
    echo "live_test: fcd holds $held VMs (or is not answering); the --restore test restarts it and would destroy them. Nothing was changed." >&2
    exit 1
  fi
  ls "$root"/snapshots/*/manifest.json >/dev/null 2>&1 || {
    echo "live_test: no snapshots installed; run: sudo FCD_SNAPSHOTS_FROM=<native dir>/snapshots bash $src/install-fcd.sh" >&2
    exit 1
  }
  saved=$(mktemp)
  had_env=0
  [[ -f $env_file ]] && { had_env=1; cp -p -- "$env_file" "$saved"; }
  # From here on the knobs and the daemon are put back whatever happens (a restart
  # destroys the test VMs).
  restore_env() {
    if ((had_env)); then cp -p -- "$saved" "$env_file"; else rm -f -- "$env_file"; fi
    rm -f -- "$saved"
    systemctl restart "$fcd_unit" || echo "live_test: could not restart $fcd_unit" >&2
  }
  trap restore_env EXIT
  # Rewrite the given KEY=VALUE lines in the env file, keeping every other line.
  set_env() {
    touch -- "$env_file"
    for kv in "$@"; do sed -i "/^${kv%%=*}=/d" "$env_file"; echo "$kv" >>"$env_file"; done
  }
  restart_fcd() {
    systemctl stop "$fcd_unit"
    systemctl start "$fcd_unit" # Type=notify: returns once the daemon serves
  }
  {
    echo "== fcd restore live test $(date -u +%FT%TZ) on $(hostname), kernel $(uname -r), $(nproc) CPUs, vms=$vms"
    echo "== snapshots installed in $root/snapshots:"
    ls -l "$root"/snapshots/*/manifest.json 2>&1 | sed 's/^/   /'
    echo "== firecracker: $("$libexec/firecracker" --version 2>&1 | head -1)"
    status=0
    if [[ $mode == diagnose ]]; then phases=$(printf 'diag-%s ' ${modes//,/ }); else phases=$restore_phases; fi
    for phase in $phases; do
      case $phase in
        load) set_env FCD_RESTORE=1 FCD_WARM_POOL=0 ;;
        warm) set_env FCD_RESTORE=1 FCD_WARM_POOL=1 ;;
        # A cold fallback that cannot come up should fail fast here, not hold the batch for a minute.
        diag-*) set_env FCD_RESTORE=1 FCD_WARM_POOL=0 "FCD_SNAPSHOT_MEMORY=${phase#diag-}" FCD_RESTORE_DEADLINE_S=30 FCD_READY_DEADLINE_S=8 ;;
      esac
      ((${#extra_env[@]})) && set_env "${extra_env[@]}"
      echo "== phase $phase: $(grep -E '^FCD_' "$env_file" | tr '\n' ' ')"
      restart_fcd || { echo "live_test: $fcd_unit did not start" >&2; status=1; break; }
      if [[ $phase == diag-* ]]; then
        FCD_SOCKET=$sock python3 -I "$src/restore_diag.py" --out "$out/$phase" --sizes "$sizes" || status=1
      else
        FCD_SOCKET=$sock python3 -I "$src/live_restore.py" "$phase" --vms "$vms" --out "$out" --settle-seconds "${FCD_SETTLE_S:-3600}" || status=1
      fi
      echo "== journalctl -u $fcd_unit, restore/snapshot/warm events"
      journalctl -u "$fcd_unit" --no-pager -o cat 2>&1 | grep -E 'snapshot_|restore_|warm_|trash_|serving' | tail -40 | cut -c1-300
    done
    echo "== done; fcd put back as found (restart destroys the test VMs)"
    exit "$status"
  } 2>&1 | tee "$out/fcd-live-$mode-report.txt"
  exit "${PIPESTATUS[0]}"
fi
export FCD_SOCKET=${FCD_SOCKET:-/run/fcd.sock} FCD_ROOT=${FCD_ROOT:-/var/lib/fcd} FCD_LIVE_VMS=$vms FCD_LIVE_OUT=$out
export FCD_LIVE_UNIT=$fcd_unit FCD_LIVE_SLICE=$slice FCD_LIVE_FIRECRACKER=$libexec/firecracker FCD_LIVE_GROUP=$group \
  FCD_LIVE_LEGACY_PREFIX=$legacy_prefix

{
  echo "== fcd live test $(date -u +%FT%TZ) on $(hostname), kernel $(uname -r), $(nproc) CPUs, vms=$vms"
  echo "== systemctl status $fcd_unit"; systemctl status "$fcd_unit" --no-pager -n 0 2>&1 | head -8
  echo "== golden image data extents (a reflink costs time per extent): $(PATH=$PATH:/usr/sbin xfs_bmap "$FCD_ROOT/images/${FCD_IMAGE:-current}/rootfs.ext4" 2>&1 | awk 'NR > 1 && !/hole/' | wc -l)"
  python3 -I - <<'PY'
import asyncio, json, os, signal, subprocess, sys, time

os.environ["PATH"] += ":/usr/local/sbin:/usr/sbin:/sbin"  # runuser, ip: not always on a sudo PATH
SOCK, ROOT = os.environ["FCD_SOCKET"], os.environ["FCD_ROOT"]
N, OUT = int(os.environ["FCD_LIVE_VMS"]), os.environ["FCD_LIVE_OUT"]
SLICE = "/sys/fs/cgroup/" + os.environ["FCD_LIVE_SLICE"]
FIRECRACKER = os.environ["FCD_LIVE_FIRECRACKER"]
UNIT, GROUP, LEGACY = os.environ["FCD_LIVE_UNIT"], os.environ["FCD_LIVE_GROUP"], os.environ["FCD_LIVE_LEGACY_PREFIX"]
results, created = [], set()


def say(*a):
    print(*a, flush=True)


def check(name, passed, **detail):
    results.append({"check": name, "pass": bool(passed), **detail})
    say(f"{'PASS' if passed else 'FAIL'}  {name}  {json.dumps(detail, default=str)}")


def pct(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, -(-len(ordered) * q // 100) - 1))]


def sh(*argv):
    return subprocess.run(argv, capture_output=True, text=True).stdout


async def rpc(op, timeout=300, **fields):
    reader, writer = await asyncio.open_unix_connection(SOCK, limit=1 << 24)
    try:
        writer.write(json.dumps({"op": op, **fields}).encode() + b"\n")
        return json.loads(await asyncio.wait_for(reader.readline(), timeout))
    finally:
        writer.close()


def ls(path):
    return sorted(os.listdir(path)) if os.path.isdir(path) else []


def readback():
    """Everything a destroyed VM must have left behind, counted."""
    units = [l for l in sh("systemctl", "list-units", "--all", "--no-legend", "--plain", "fcd-vm-*").splitlines() if l.strip()]
    cgroups = [n for n in ls(SLICE) if n.startswith("fcd-vm-")]
    disks = ls(ROOT + "/vms")
    procs = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")[0] == FIRECRACKER.encode():
                procs.append(pid)
        except OSError:
            pass
    attached = [l.split()[0] for l in sh("ip", "-br", "link").splitlines() if l.startswith("fcdt") and "LOWER_UP" in l]
    return {"firecracker_procs": len(procs), "units": len(units), "cgroups": len(cgroups), "vm_dirs": len(disks), "attached_taps": len(attached)}


def legacy_units():
    return sorted(l.split()[0] for l in sh("systemctl", "list-units", "--all", "--no-legend", "--plain", LEGACY + "*").splitlines() if l.strip())


async def create(klass):
    start = time.monotonic()
    try:
        reply = await rpc("create", **{"class": klass})
    except Exception as e:  # noqa: BLE001
        reply = {"ok": False, "error": type(e).__name__}
    reply["_client_s"] = round(time.monotonic() - start, 3)
    if reply.get("vm"):
        created.add(reply["vm"])
    return reply


async def destroy(vm):
    reply = await rpc("destroy", vm=vm)
    if reply.get("ok"):
        created.discard(vm)
    return reply


async def wait_for(predicate, deadline):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


async def main():
    health = await rpc("health")
    say("health:", json.dumps(health))
    if not health.get("ok") or (await rpc("list"))["vms"]:
        check("preflight: fcd healthy with no VMs", False, health=health)
        return
    legacy_before = legacy_units()
    free_before = health["slots"]["free"]
    say(f"legacy pool units before: {len(legacy_before)}; fcd slots free: {free_before}")

    # The pool of pre-made clones fills in the background after start.
    t0 = time.monotonic()
    while time.monotonic() - t0 < 180:
        pool = health.get("clone_pool") or {}
        if pool.get("ready", 0) >= pool.get("target", 0):
            break
        await asyncio.sleep(0.5)
        health = await rpc("health")
    say(f"clone pool before load: {pool} after {round(time.monotonic() - t0, 1)} s")

    # 1. load
    t0 = time.monotonic()
    replies = await asyncio.gather(*[create("small") for _ in range(N)])
    wall = time.monotonic() - t0
    ok = [r for r in replies if r.get("ok")]
    errors = {}
    for r in replies:
        if not r.get("ok"):
            key = f"{r.get('error')}: {str(r.get('detail', ''))[:200]}"
            errors[key] = errors.get(key, 0) + 1
    phase = lambda name: [r["phases_ms"][name] for r in ok if name in r.get("phases_ms", {})]
    clone95 = pct(phase("clone"), 95)
    check(f"load: {N} parallel create(small) -> {N} agent-ready VMs, zero errors", len(ok) == N, ok=len(ok), errors=errors, wall_s=round(wall, 2))
    check("load: disk clone p95 <= 100 ms", clone95 is not None and clone95 <= 100, p50_ms=pct(phase("clone"), 50), p95_ms=clone95, max_ms=max(phase("clone") or [0]))
    say("phase timings (ms) p50/p95/max: " + "; ".join(f"{n}={pct(phase(n), 50)}/{pct(phase(n), 95)}/{max(phase(n) or [0])}" for n in ("clone", "spawn", "ready", "total")))
    metrics = await rpc("metrics")
    rss = [v["rss_bytes"] for v in metrics["vms"] if v.get("rss_bytes")]
    say(f"metrics: {len(metrics['vms'])} VMs, rss avg {round(sum(rss) / max(len(rss), 1) / 2**20)} MiB, max {round(max(rss or [0]) / 2**20)} MiB; slice memory.current {round(metrics['slice']['memory_current'] / 2**30, 1)} GiB of admission limit {round(metrics['slice']['admission_limit'] / 2**30)} GiB; clone_ms {metrics['clone_ms']}")
    disks = {}
    for v in metrics["vms"]:
        disks[v.get("disk")] = disks.get(v.get("disk"), 0) + 1
    say(f"disk source of the {len(metrics['vms'])} VMs up: {disks}; clone pool now {(await rpc('health')).get('clone_pool')}")
    say(f"readback while up: {readback()}")

    # 2. destroy
    t0 = time.monotonic()
    destroyed = await asyncio.gather(*[destroy(r["vm"]) for r in ok], return_exceptions=True)
    reply_s = time.monotonic() - t0
    clean = lambda: all(v == 0 for v in readback().values())
    gone = await wait_for(clean, max(0.0, 10 - reply_s))
    elapsed = time.monotonic() - t0
    check(f"destroy: {len(ok)} parallel destroy -> processes, units, cgroups, disk clones, attached TAPs gone within 10 s", gone and elapsed <= 10 and all(isinstance(d, dict) and d.get("gone") for d in destroyed), elapsed_s=round(elapsed, 2), replies_s=round(reply_s, 2), readback=readback())
    health = await rpc("health")
    check("destroy: every slot returned to the pool", health["slots"]["free"] == free_before, slots=health["slots"])
    say("ls readback  " + ROOT + "/vms: " + repr(ls(ROOT + "/vms")))
    say("ls readback  " + SLICE + " (fcd-vm-*): " + repr([n for n in ls(SLICE) if n.startswith("fcd-vm-")]))
    say("ip -br link (fcd TAPs stay as the free pool; none may be LOWER_UP/attached):")
    say("\n".join(l for l in sh("ip", "-br", "link").splitlines() if l.startswith("fcdt"))[:3000])

    # 3. chaos A: SIGKILL a firecracker
    victims = await asyncio.gather(*[create("small") for _ in range(3)])
    vm = victims[0]["vm"]
    pid = next(v["pid"] for v in (await rpc("metrics"))["vms"] if v["vm"] == vm)
    free_with = (await rpc("health"))["slots"]["free"]
    t0 = time.monotonic()
    os.kill(pid, signal.SIGKILL)

    async def reported_gone():
        return vm not in [v["vm"] for v in (await rpc("list"))["vms"]]

    while time.monotonic() - t0 < 5 and not await reported_gone():
        await asyncio.sleep(0.05)
    gone_s = time.monotonic() - t0
    health = await rpc("health")
    check("chaos A: SIGKILL of a VM's firecracker -> reported gone and slot freed within 5 s", await reported_gone() and gone_s <= 5 and health["slots"]["free"] == free_with + 1, seconds=round(gone_s, 2), pid=pid, slots=health["slots"], readback=readback())
    for r in victims[1:]:
        await destroy(r["vm"])
    created.discard(vm)

    # 4. chaos B: SIGKILL fcd mid-create
    main_pid = int(sh("systemctl", "show", "-p", "MainPID", "--value", UNIT).strip())
    inflight = [asyncio.ensure_future(create("small")) for _ in range(4)]
    await asyncio.sleep(1.5)  # clones and VMMs exist; the guests are still booting
    mid = readback()
    t0 = time.monotonic()
    os.kill(main_pid, signal.SIGKILL)
    await asyncio.gather(*inflight, return_exceptions=True)
    created.clear()
    new_pid, healthy_s = None, None
    while time.monotonic() - t0 < 60:
        try:
            h = await rpc("health", timeout=2)
            if h.get("ok") and h["pid"] != main_pid:
                new_pid, healthy_s = h["pid"], time.monotonic() - t0
                break
        except Exception:  # noqa: BLE001
            await asyncio.sleep(0.1)
    swept = readback()
    check("chaos B: SIGKILL of fcd mid-create -> leftovers swept before the new daemon serves", new_pid is not None and all(v == 0 for v in swept.values()), killed_pid=main_pid, new_pid=new_pid, healthy_after_s=healthy_s and round(healthy_s, 2), during_create=mid, after_restart=swept)
    admitted_s = None
    while time.monotonic() - t0 < 30 and admitted_s is None:
        r = await create("small")
        if r.get("ok"):
            admitted_s = time.monotonic() - t0
    check("chaos B: the pool admits again within 30 s of the kill", admitted_s is not None and admitted_s <= 30, seconds=admitted_s and round(admitted_s, 2))
    await asyncio.gather(*[destroy(v) for v in list(created)])

    # 5. access
    st = os.stat(SOCK)
    denied = subprocess.run(["runuser", "-u", "nobody", "--", "python3", "-I", "-c", f"import socket; s = socket.socket(socket.AF_UNIX); s.connect({SOCK!r})"], capture_output=True, text=True)
    groups = sh("id", "-nG", "nobody").split()
    check(f"access: a non-root caller outside group {GROUP} is denied", denied.returncode != 0 and "Permission denied" in denied.stderr and GROUP not in groups, mode=oct(st.st_mode & 0o777), owner=f"{st.st_uid}:{st.st_gid}", stderr=denied.stderr.strip().splitlines()[-1:] )

    # untouched legacy pool + final state
    say(f"legacy pool units (never touched by this test; its own controller may retire VMs): before {len(legacy_before)}, after {len(legacy_units())}")
    check("final: no fcd VMs, processes, units, cgroups or disks left", all(v == 0 for v in readback().values()), readback=readback())


async def run():
    try:
        await main()
    except Exception:  # noqa: BLE001
        import traceback

        check("driver completed", False, traceback=traceback.format_exc())
    finally:
        # Never leave test VMs behind, whatever failed.
        for vm in list(created):
            try:
                await rpc("destroy", vm=vm, timeout=60)
            except Exception:  # noqa: BLE001
                pass
        with open(os.path.join(OUT, "fcd-live-report.json"), "w") as f:
            json.dump(results, f, indent=1, default=str)
        failed = [r["check"] for r in results if not r["pass"]]
        say(f"\n== {len(results) - len(failed)}/{len(results)} checks passed" + (f"; FAILED: {failed}" if failed else ""))
        sys.exit(1 if failed or not results else 0)


asyncio.run(run())
PY
  status=$?
  echo "== journalctl -u $fcd_unit (last 80 lines)"; journalctl -u "$fcd_unit" --no-pager -n 80 -o cat 2>&1 | cut -c1-300
  exit "$status"
} 2>&1 | tee "$out/fcd-live-report.txt"
exit "${PIPESTATUS[0]}"
