#!/usr/bin/env bash
# The acceptance run of bootstrap.py on a clean KVM machine, as root:
#   sudo bash linux/bootstrap-smoke.sh [--config CONFIG] [--work DIR] [--out DIR] [--no-second-build]
# It changes the machine (a CI user and group, a slice, IPv4 forwarding, the root helper, fcd and its volume), so run
# it on a machine made for it, such as a fresh cloud VM. In order:
#   1. machine        what the machine is: CPUs, memory, free disk, and whether any interface holds a global address
#   2. bad checksum   bootstrap with a wrong Firecracker pin stops, names it, and installs nothing
#   3. bootstrap      bootstrap.py --host-setup with the minimal profile: downloads, host setup, root helper, first image
#   4. image          the signed downloads' gpgv proofs, guest-setup.sh's stages in the builder guest, the build's
#                     profile-driven readiness, and the root helper's files (root's, with ci_names.py and names.json)
#   5. fcd            install-fcd.sh, then one VM of the small class, the guest agent's readiness, and its destroy
#   6. second build   build_image.py itself, on the assets the first build installed (skipped with --no-second-build)
# Each check is a row in <out>/rows.txt (PASS or FAIL, then what it saw); the evidence files sit beside it. The exit
# status is 0 only when every row passed. Each long stage has a time limit (SMOKE_*_S below) and prints its start and
# its end with the seconds it took, and the build's own stage lines as they come, so a stuck stage shows where it is.
set -uo pipefail
[[ ${EUID} -eq 0 ]] || { echo 'bootstrap-smoke: root required' >&2; exit 1; }
linux=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
config=$linux/bootstrap.config.json
work=/var/tmp/ci-bootstrap
out=/var/tmp/ci-bootstrap-evidence
second=1
while (($#)); do
  case $1 in
    --config) config=$2; shift 2 ;;
    --work) work=$2; shift 2 ;;
    --out) out=$2; shift 2 ;;
    --no-second-build) second=0; shift ;;
    *) echo "usage: bootstrap-smoke.sh [--config CONFIG] [--work DIR] [--out DIR] [--no-second-build]" >&2; exit 2 ;;
  esac
done
config=$(readlink -f -- "$config")
mkdir -p -- "$out"
: >"$out/rows.txt"
failed=0
# Time limits per stage, in seconds: the first image (downloads and build), install-fcd.sh, one VM's boot, and the
# second build. The build itself is bounded by --build-seconds (5400) inside the first two.
bootstrap_s=${SMOKE_BOOTSTRAP_S:-6000}
install_s=${SMOKE_INSTALL_S:-1200}
boot_s=${SMOKE_BOOT_S:-900}
second_s=${SMOKE_SECOND_BUILD_S:-6000}
stage_started=$SECONDS
stage() { # stage NAME: say when the previous one ended and this one starts
  echo "bootstrap-smoke: $(date -u +%H:%M:%SZ) start $1 (previous stage took $((SECONDS - stage_started)) s;" \
    "$(df -h --output=avail "$(dirname "$work")" | tail -n 1 | tr -d ' ') free)"
  stage_started=$SECONDS
}
took() { echo "$1 $((SECONDS - stage_started))" >>"$out/timings.txt"; }
# The builder guest's console is the only place guest-setup.sh's progress shows. While a build runs, print its newest
# lines to the job log every 2 minutes; afterwards keep each console in the evidence (the last 2 MiB of each).
consoles() { find "$fc_build/runs" -name console.log -printf '%T@ %p\n' 2>/dev/null | sort -n | cut -d' ' -f2-; }
watch_console() {
  while sleep 120; do
    echo "bootstrap-smoke: $(date -u +%H:%M:%SZ) host: $(free -m | awk '/^Mem:/ {print "memory used " $3 " MiB, available " $7 " MiB"} /^Swap:/ {print "; swap used " $3 " MiB"}' | tr -d '\n');" \
      "load $(cut -d' ' -f1-3 /proc/loadavg); $(df -h --output=avail "$(dirname "$work")" | tail -n 1 | tr -d ' ') free"
    newest=$(consoles | tail -n 1)
    [[ -n $newest ]] && { echo "bootstrap-smoke: $(date -u +%H:%M:%SZ) guest console ($newest):"; tail -n 8 "$newest" | cut -c1-300; }
    # A cancelled job may be killed before any trap runs: keep the consoles as they stand on every tick.
    keep_consoles live
  done
}
keep_consoles() { # keep_consoles NAME
  local n=0 f
  while read -r f; do n=$((n + 1)); tail -c 2097152 "$f" >"$out/$1-console-$n.log"; done < <(consoles)
}
# guest-setup.sh's own output stays in the guest (/var/log/ci-firecracker-build); a failed build preserves its disk
# under builds/<id>. Copy those logs out of each preserved disk, read-only, and print the end of its stderr.
guest_logs() { # guest_logs NAME
  local disk id mnt f
  mnt=$(mktemp -d)
  for disk in "$fc_build"/builds/*/rootfs.ext4; do
    [[ -f $disk ]] || continue
    id=$(basename "$(dirname "$disk")")
    mount -o ro,loop,noload "$disk" "$mnt" 2>>"$out/checks.log" || continue
    for f in setup.stdout.raw setup.stderr.raw commands.stderr.raw commands.failed-stdout.raw; do
      [[ -f $mnt/var/log/ci-firecracker-build/$f ]] && tail -c 1048576 "$mnt/var/log/ci-firecracker-build/$f" >"$out/$1-guest-$id-$f"
    done
    umount "$mnt"
    echo "bootstrap-smoke: the end of guest-setup.sh's stderr in the preserved disk $id:"
    tail -n 40 "$out/$1-guest-$id-setup.stderr.raw" 2>/dev/null | cut -c1-300
  done
  rmdir "$mnt"
}
error_line() { grep '^{' "$1" | tail -n 1 | cut -c1-600; } # the last JSON error line a command printed
# A cancelled or timed-out job still keeps what the guest printed.
trap 'kill "${watcher:-}" 2>/dev/null; keep_consoles interrupted; echo "bootstrap-smoke: interrupted" >&2; exit 130' INT TERM
row() { # row NAME PASS|FAIL DETAIL
  printf '%s %s %s\n' "$2" "$1" "$3" | tee -a "$out/rows.txt"
  [[ $2 == PASS ]] || failed=1
}
check() { # check NAME DETAIL COMMAND...: PASS when the command succeeds
  local name=$1 detail=$2
  shift 2
  if "$@" >>"$out/checks.log" 2>&1; then row "$name" PASS "$detail"; else row "$name" FAIL "$detail"; fi
}
{ read -r user; read -r fcd_libexec; read -r fc_libexec; read -r fc_state; read -r fc_build; } < <(
  python3 -I "$linux/ci_names.py" get user fcd_libexec firecracker_libexec firecracker_state firecracker_build --config "$config")
pins=$linux/bootstrap.pins.json
pin() { python3 -I -c 'import json, sys; v = json.load(open(sys.argv[1]))
for k in sys.argv[2].split("."): v = v[k]
print(v)' "$pins" "$1"; }

# 1. The machine.
stage machine
{
  echo "cpus $(nproc)"
  echo "memory_gib $(awk '/MemTotal/ {printf "%.1f", $2 / 1048576}' /proc/meminfo)"
  echo "free_disk $(df -h --output=avail / | tail -1) on /, $(df -h --output=avail "$(dirname "$work")" | tail -1) under $(dirname "$work")"
  echo "kvm $(ls -l /dev/kvm 2>&1)"
  echo "kernel $(uname -r)"
} | tee "$out/machine.txt"
ip -j -4 addr show >"$out/addresses.json"
global=$(python3 -I -c 'import ipaddress, json, sys
print(" ".join(a["local"] for l in json.load(open(sys.argv[1])) for a in l.get("addr_info", [])
               if ipaddress.ip_address(a["local"]).is_global))' "$out/addresses.json")
row machine PASS "$(paste -sd ' ' "$out/machine.txt" | cut -c1-300); global addresses on interfaces: ${global:-none}"

# 2. A wrong Firecracker checksum: stops, names it, installs nothing.
stage bad-checksum
bad=$work.bad-pins
mkdir -p -- "$bad"
python3 -I -c 'import json, sys; p = json.load(open(sys.argv[1])); p["firecracker"]["sha256"] = "0" * 64
json.dump(p, open(sys.argv[2], "w"))' "$pins" "$bad/pins.json"
timeout 600 python3 -B "$linux/bootstrap.py" --config "$config" --host-setup --pins "$bad/pins.json" --work "$bad/work" \
  >"$out/bad-checksum.stdout" 2>"$out/bad-checksum.stderr"
status=$?
installed=$( (ls -d "$fc_libexec" "$fc_build" "$fc_state-pool" 2>/dev/null; id -u "$user" 2>/dev/null) | wc -l)
if ((status == 2)) && grep -q 'firecracker_checksum_mismatch' "$out/bad-checksum.stderr" && ((installed == 0)); then
  row bad-checksum PASS "exit $status, $(tail -n 1 "$out/bad-checksum.stderr"); nothing installed"
else
  row bad-checksum FAIL "exit $status, $(tail -n 1 "$out/bad-checksum.stderr"); $installed installed paths or users"
fi
rm -rf -- "$bad"

# 3. bootstrap.py on the clean machine. Its progress lines (stderr) show in the log as they come.
stage bootstrap
started=$SECONDS
watch_console & watcher=$!
timeout "$bootstrap_s" python3 -B "$linux/bootstrap.py" --config "$config" --host-setup --work "$work" \
  >"$out/bootstrap.json" 2> >(tee "$out/bootstrap.stderr" >&2)
status=$?
kill "$watcher" 2>/dev/null
took bootstrap
keep_consoles bootstrap
bootstrap_ok=0
if ((status == 0)); then row bootstrap PASS "exit 0 in $((SECONDS - started)) s"; bootstrap_ok=1; else
  row bootstrap FAIL "exit $status in $((SECONDS - started)) s: $(error_line "$out/bootstrap.stderr")"
  guest_logs bootstrap
fi
for f in config.json host-policy.json build/verified-inputs.json build/builder-readiness.jsonl \
  build/builder-seal-receipt.json build/builder-failure.json build/native/build-report.json build/native/manifest.json; do
  [[ -f $work/$f ]] && cp -- "$work/$f" "$out/$(echo "$f" | tr / -)"
done
cp -r -- "$work/proofs" "$out/proofs" 2>/dev/null

# 4. What the image build proved.
check signed-downloads "gpgv VALIDSIG by Ubuntu's cloud image key for the image, kernel and initrd checksum lists, and each sha256 row matched" \
  python3 -I -c 'import json, sys
v = json.load(open(sys.argv[1]))
proofs = v["signature_proofs"]
assert set(proofs) == {"image", "kernel", "initrd"}, proofs
assert all(p["returncode"] == 0 and p["signing_fingerprint"] == "D2EB44626FDDC30B513D5BB71A5D6C4C7DB87C81" for p in proofs.values())
print(json.dumps({k: p["checksums_sha256"] for k, p in proofs.items()}))' "$out/build-verified-inputs.json"
check guest-setup "the builder guest ran guest-setup.sh to its end: readiness READY_NOT_QUALIFIED, then a clean seal" \
  python3 -I -c 'import json, sys
report = json.load(open(sys.argv[1]))
assert report["outcome"] == "NATIVE_BUILD_READY_NOT_CI_QUALIFIED", report["outcome"]
result = report["build"]["readiness"]
assert result["status"] == "READY_NOT_QUALIFIED" and result["readiness"]["ready"] is True, result
receipt = json.load(open(sys.argv[2]))
assert receipt["normal_shutdown"] is True and receipt["cleanup_complete"] is True, receipt
print("stages", [json.loads(l).get("build_marker", {}).get("stage") for l in open(sys.argv[3]) if "build_marker" in l])' \
  "$out/build-native-build-report.json" "$out/build-builder-seal-receipt.json" "$out/build-builder-readiness.jsonl"
check build-readiness "the minimal profile's readiness in the builder guest: ready without dockerd or pnpm" \
  python3 -I -c 'import json, sys
r = json.load(open(sys.argv[1]))["build"]["readiness"]["readiness"]
m = json.load(open(sys.argv[2]))
assert m["profile"]["name"] == "minimal" and m["profile"]["readiness"]["docker"] is False and m["profile"]["readiness"]["pnpm"] is False
assert r["ready"] is True and not r.get("docker_ready"), r
assert m["rootfs"]["logical_bytes"] == 8 * 1024**3, m["rootfs"]
print(json.dumps(r)[:400])' "$out/build-native-build-report.json" "$out/build-native-manifest.json"
stat -c '%U:%G %a %n' "$fc_libexec" "$fc_libexec"/* >"$out/helper-files.txt" 2>&1
check helper-path "firecracker_host.py with ci_names.py and names.json beside it, all root's, ran the build" \
  python3 -I -c 'import sys
rows = dict((line.split()[2].rsplit("/", 1)[-1], line.split()[0]) for line in open(sys.argv[1]) if line.strip())
need = ("firecracker_host.py", "firecracker.py", "ci_names.py", "names.json")
assert all(rows.get(n) == "root:root" for n in need), rows
print(rows)' "$out/helper-files.txt"

# 5. install-fcd.sh, then one VM: only on the assets a finished bootstrap staged.
if ((!bootstrap_ok)); then
  stage finish
  echo "bootstrap-smoke: bootstrap failed, so install-fcd.sh, the VM and the second build did not run"
  echo "bootstrap-smoke: $(grep -c '^PASS' "$out/rows.txt") passed, $(grep -c '^FAIL' "$out/rows.txt") failed; evidence in $out"
  exit 1
fi
stage install-fcd
# The volume file sits on /var/lib: a path under a mount point systemd knows (such as a cloud resource disk's /mnt)
# makes the loop mount depend on that mount's unit. 20G is sparse and holds the 8 GiB image and its snapshot.
FCD_VOLUME_FILE=${FCD_VOLUME_FILE:-/var/lib/ci-bootstrap-fcd.img} FCD_VOLUME_SIZE=${FCD_VOLUME_SIZE:-20G} \
  CI_RUNNERS_CONFIG=$config timeout "$install_s" bash "$linux/fcd/install-fcd.sh" >"$out/install-fcd.log" 2>&1
status=$?
took install-fcd
fcd_unit=$(python3 -I "$linux/ci_names.py" get fcd_unit --config "$config")
if ((status == 0)); then row install-fcd PASS "exit 0"; else
  row install-fcd FAIL "exit $status: $(tail -c 600 "$out/install-fcd.log")"
  { systemctl status --no-pager --all 'var-lib-fcd.mount' mnt.mount; systemctl list-dependencies --no-pager var-lib-fcd.mount
    journalctl -xe --no-pager -n 150; } >"$out/install-fcd-units.txt" 2>&1
  journalctl -u "$fcd_unit" --no-pager >"$out/fcd-journal.txt" 2>&1
  echo "bootstrap-smoke: install-fcd.sh failed, so no VM was booted"
fi
if ((status == 0)); then
stage boot
started=$SECONDS
FCD_CALL_TIMEOUT_S=$boot_s timeout $((boot_s + 60)) runuser -u "$user" -- python3 -I "$fcd_libexec/fcd.py" call create class=small \
  >"$out/fcd-create.json" 2>&1
status=$?
took boot
vm=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("vm", ""))' "$out/fcd-create.json" 2>/dev/null)
if ((status == 0)) && [[ -n $vm ]]; then
  row fcd-boot PASS "one small VM ready in $((SECONDS - started)) s: $(head -c 400 "$out/fcd-create.json")"
else
  row fcd-boot FAIL "exit $status: $(head -c 600 "$out/fcd-create.json")"
fi
if [[ -n $vm ]]; then
  check guest-readiness "the booted guest's agent: ready, Docker not required and not running, no pnpm, as the minimal profile asks" \
    python3 -I - "/var/lib/fcd/vms/$vm/v.sock" "$vm" "$out/guest-readiness.json" <<'PY'
import json, re, socket, sys, uuid
path, vm, report = sys.argv[1:4]
answers = {}
for op in ("ready", "info"):
    body = {"v": 1, "id": vm, "request_id": uuid.uuid4().hex, "op": op}
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(60)
        sock.connect(path)
        sock.sendall(b"CONNECT 9000\n")
        stream = sock.makefile("rb")
        assert re.fullmatch(rb"OK [0-9]+\n", stream.readline(128))
        sock.sendall(json.dumps(body).encode() + b"\n")
        reply = json.loads(stream.readline())
    assert reply.get("ok") is True, reply
    answers[op] = reply["result"]
json.dump(answers, open(report, "w"), indent=2)
ready, info = answers["ready"], answers["info"]
# `ready` is the agent's readiness; info's own "ready" turns true only after fcd's prepare op, sent at job launch.
assert ready["ready"] is True and ready["docker_required"] is False and ready["docker_ready"] is False, answers
assert info["uid"] == 1001 and info["boot_id"] == ready["boot_id"], answers
assert info["docker_required"] is False and info["docker_ready"] is False and info["docker_version"] is None, info
assert "pnpm" not in info["tools"] and "docker" not in info["tools"], info["tools"]
assert set(info["tools"]) == {"git", "node", "runner"}, info["tools"]
print(json.dumps(info["tools"]))
PY
  runuser -u "$user" -- python3 -I "$fcd_libexec/fcd.py" call destroy "vm=$vm" >"$out/fcd-destroy.json" 2>&1
  check fcd-destroy "the VM is destroyed and fcd holds none" python3 -I -c 'import json, subprocess, sys
assert json.load(open(sys.argv[1])).get("ok") is True
listed = json.loads(subprocess.run(["runuser", "-u", sys.argv[2], "--", "python3", "-I", sys.argv[3], "call", "list"],
                                   capture_output=True, text=True, check=True).stdout)
assert not [v for v in listed["vms"] if not v.get("warm")], listed' "$out/fcd-destroy.json" "$user" "$fcd_libexec/fcd.py"
fi
journalctl -u "$fcd_unit" --no-pager -n 300 >"$out/fcd-journal.txt" 2>&1

fi

# 6. build_image.py itself, on the assets the first build installed (it carries their host-policy.json over).
if ((second)); then
  stage second-build
  started=$SECONDS
  watch_console & watcher=$!
  timeout "$second_s" python3 -B "$linux/build_image.py" --config "$config" --profile "$linux/profiles/minimal" \
    --release-date "$(pin ubuntu.release_date)" --runner-version "$(pin runner.version)" --runner-sha256 "$(pin runner.sha256)" \
    --firecracker "$work/bin/firecracker" --firecracker-sha256 "$(sha256sum "$work/bin/firecracker" | cut -d' ' -f1)" \
    --keyring "$(pin ubuntu.keyring)" --work "$work.second" --stop build >"$out/build-image.json" \
    2> >(tee "$out/build-image.stderr" >&2)
  status=$?
  kill "$watcher" 2>/dev/null
  took second-build
  keep_consoles second-build
  if ((status == 0)) && cmp -s "$fc_build/assets/host-policy.json" "$work/host-policy.json"; then
    row build-image-cli PASS "exit 0 in $((SECONDS - started)) s; the host policy was carried over from the first build's assets"
  else
    row build-image-cli FAIL "exit $status in $((SECONDS - started)) s: $(error_line "$out/build-image.stderr")"
    guest_logs second-build
  fi
fi
stage finish
echo "bootstrap-smoke: $(grep -c '^PASS' "$out/rows.txt") passed, $(grep -c '^FAIL' "$out/rows.txt") failed; evidence in $out"
exit "$failed"
