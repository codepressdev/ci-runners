#!/usr/bin/env bash
# Root operator installation of fcd. Nothing in the repository installs or runs
# this; the daemon, its volume and its unit exist only after you run it:
#   sudo CI_RUNNERS_CONFIG=<the deployment's config.json> bash linux/fcd/install-fcd.sh
# The names (the CI user and group, the slice, the unit, the paths) come from that config.json
# (name_prefix, names; ci_names.py), which is required. The resolved names are written beside the
# installed daemon as names.json, with ci_names.py; the daemon reads them from there.
# Re-running is safe: an existing volume is kept, an image with few extents is
# kept (FCD_REPLACE_IMAGE=1 re-copies it anyway) together with its kernel, initrd and manifest.json, which are
# installed only with the rootfs they belong to (a refreshed images/current is never overwritten by FCD_ASSETS), and a running daemon is
# restarted only when it holds no VMs (warm-pool VMs are its own and do not count): stopped,
# checked to hold nothing, started. It is stopped before anything it reads is replaced.
#
# Snapshots for restore: FCD_SNAPSHOTS_FROM=<native image dir>/snapshots copies the
# class snapshots (FCD_SNAPSHOT_CLASSES, default "small medium large"; fast too when listed) onto the volume, where fcd
# reflinks them per VM. Installing them turns nothing on: restore and the warm pool stay off until
# FCD_RESTORE=1 / FCD_WARM_POOL=1 are put in fcd's settings file (fcd_env_file). A daemon that holds VMs is
# never left running over replaced snapshots: the install is refused until it holds none.
set -euo pipefail
[[ ${EUID} -eq 0 ]] || { echo 'install-fcd: root operator required' >&2; exit 1; }
die() { echo "install-fcd: $*" >&2; exit 1; }

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# The names first: every other default below is one of them.
config=${CI_RUNNERS_CONFIG:-}
[[ -n $config ]] || die 'CI_RUNNERS_CONFIG must name the deployment config.json (it names the user, group, slice and paths); nothing changed'
[[ -r $config ]] || die "the config $config (CI_RUNNERS_CONFIG) is not readable; nothing changed"
names_py=$src/../ci_names.py
[[ -f $names_py ]] || die "ci_names.py not found next to the fcd directory"
# One python3 start resolves every name, writes names.json and renders the unit: each start is slow on a busy host.
resolved=$(mktemp -d)
trap 'rm -rf -- "$resolved"' EXIT
fields=$(python3 -I "$names_py" get fcd_unit fcd_env_file slice title firecracker_state group user fcd_libexec \
  --config "$config" --write-json "$resolved/names.json" --write-unit "$src/fcd.service" "$resolved/fcd.service") \
  || die "the config $config is refused (above); nothing changed"
names_json=$(<"$resolved/names.json")
unit_text=$(<"$resolved/fcd.service")
{ read -r fcd_unit; read -r env_file; read -r slice; read -r title; read -r fc_state; read -r name_group; read -r name_user
  read -r libexec; } <<<"$fields"
root=${FCD_ROOT:-/var/lib/fcd}
volume=${FCD_VOLUME_FILE:-/var/lib/fcd.img}
device=${FCD_VOLUME_DEVICE:-}  # fresh device install only; an existing live mount decides the mode
size=${FCD_VOLUME_SIZE:-1200G}
assets=${FCD_ASSETS:-$fc_state-pool/assets}
image=${FCD_IMAGE:-current}
group=${FCD_GROUP:-$name_group}
vm_user=${FCD_VM_USER:-$name_user}

# The host's sizes (config.json `host`, host_settings.py): how the golden image is copied, the class shapes and the
# memory floor. A config without a `host` section copies in full and leaves fcd's own defaults, as before.
host_py=$src/../host_settings.py
[[ -f $host_py ]] || die "host_settings.py not found next to the fcd directory"
host_fields=$(python3 -I "$host_py" get image_copy fcd_class_shapes mem_reserve_gib --config "$config") \
  || die "the config $config has a refused host section (above); nothing changed"
{ read -r image_copy; read -r class_shapes; read -r mem_reserve_gib; } <<<"$host_fields"
has_host=$(python3 -I -c 'import json, sys; print(int("host" in json.load(open(sys.argv[1]))))' "$config")
if [[ $image_copy == sparse ]]; then copy_flags=(--reflink=auto --sparse=always); else copy_flags=(--sparse=never); fi

# --- preconditions: refuse early, change nothing
# FCD_SNAPSHOT_CLASSES names the classes fcd.py serves snapshots for; fast (2 vCPU / 2 GiB) only when it is listed.
for class in ${FCD_SNAPSHOT_CLASSES:-small medium large}; do
  case $class in small | medium | large | fast) ;; *) die "FCD_SNAPSHOT_CLASSES: unknown class $class (small, medium, large, fast)" ;; esac
done
# Snapshot classes this install would replace: each must be a real folder of regular files, never a link. A hot swap
# leaves $root/snapshots/<class> a link into snapshots.gen/<gen>: moving that link to the trash lets fcd's trash purge follow it
# and delete the generation's files, and over a link to a folder that is gone the final rename fails after fcd stopped.
# Every class is checked before fcd stops or anything changes, and again just before the stop; replacing a link is not supported
# yet, so the install is refused. A class already on the same manifest is not replaced, but a link is never
# called a separate copy. Prints the first refusal and returns 1; prints nothing when there is no snapshot to install.
# fcd's saved image choice (<root>/image-state.json, written only by fcd's image_activate and image_rollback) decides
# which images/<name> cold boots use, not FCD_IMAGE. The installer never changes it, and it does not rewrite an image
# under it: FCD_REPLACE_IMAGE=1 then refuses, before fcd stops or anything changes. Prints the refusal and returns 1.
image_refusal() {
  local state=$root/image-state.json current
  [[ -e $state || -L $state ]] || return 0
  [[ ${FCD_REPLACE_IMAGE:-} == 1 ]] || return 0
  current=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["current"])' "$state" 2>/dev/null) || current=unreadable
  echo "fcd has a saved image choice (current: $current, in $state, set by image_activate); FCD_REPLACE_IMAGE=1 would overwrite images/$image under it and that choice is not the installer's to change. Stage the new image with fcd's image_stage, image_test_create and image_activate instead"
  return 1
}
snapshot_refusal() {
  [[ -n ${FCD_SNAPSHOTS_FROM:-} ]] || return 0
  local class from to odd p
  for p in "$root" "$root/snapshots" "$root/trash"; do
    [[ ! -L $p ]] || { echo "$p is a link (to $(readlink -- "$p")); nothing on the snapshot path may be a link"; return 1; }
  done
  for class in ${FCD_SNAPSHOT_CLASSES:-small medium large}; do
    from=$FCD_SNAPSHOTS_FROM/$class
    to=$root/snapshots/$class
    [[ -f $from/manifest.json ]] || continue
    if [[ -L $to ]]; then
      [[ -f $to/manifest.json ]] && cmp -s -- "$from/manifest.json" "$to/manifest.json" && continue   # not replaced
      echo "$to is a link to $(readlink -- "$to") ($([[ -e $to ]] && echo 'which exists' || echo 'which is missing')): a hot swap's generation. A link is never moved to the trash; install this build by hot swap, or wait for the reviewed way to replace a link (not built yet)"
      return 1
    elif [[ -e $to ]]; then
      [[ -d $to ]] || { echo "$to is not a folder"; return 1; }
      odd=$(find "$to" -mindepth 1 ! -type f ! -type d -print -quit 2>&1) || { echo "$to cannot be checked: $odd"; return 1; }
      [[ -z $odd ]] || { echo "$to holds $odd, which is a link or not a regular file"; return 1; }
    fi
  done
}
if ! refusal=$(snapshot_refusal); then die "$refusal; refused before fcd stopped or anything changed"; fi
if ! refusal=$(image_refusal); then die "$refusal; refused before fcd stopped or anything changed"; fi
for tool in mkfs.xfs xfs_info blkid truncate findmnt lsblk losetup systemd-escape systemd-run systemctl \
  ip iptables iptables-restore ip6tables python3 runuser; do
  command -v "$tool" >/dev/null || die "missing command: $tool"
done
getent group "$group" >/dev/null || die "group $group does not exist"
getent group kvm >/dev/null || die "group kvm does not exist"
id -u "$vm_user" >/dev/null || die "user $vm_user does not exist"
[[ -c /dev/kvm && -c /dev/net/tun ]] || die '/dev/kvm and /dev/net/tun are required'
[[ -e /sys/fs/cgroup/cgroup.controllers ]] || die 'cgroup v2 is required'
[[ -d /sys/fs/cgroup/$slice ]] || die "$slice does not exist (its MemoryMax caps every CI VM)"
[[ $(cat /proc/sys/net/ipv4/ip_forward) == 1 ]] || die 'IPv4 forwarding must already be enabled (net.ipv4.ip_forward=1)'
for f in firecracker vmlinux rootfs.ext4 host-policy.json; do
  [[ -f $assets/$f ]] || die "missing $assets/$f (set FCD_ASSETS to the reviewed image bundle)"
done
python3 -I - "$assets/host-policy.json" <<'PY' || die 'host-policy.json must list denied_cidrs including the host public /32 (or, with "require_global_host_cidr": false, its own /32)'
import ipaddress, json, sys
policy = json.load(open(sys.argv[1]))
nets = [ipaddress.ip_network(v) for v in policy["denied_cidrs"]]
wanted = policy.get("require_global_host_cidr", True)
sys.exit(0 if any(n.version == 4 and n.prefixlen == 32 and (n.is_global or not wanted) for n in nets) else 1)
PY
# The live mount takes precedence over both volume settings. In particular a retained fcd.img
# after migration must never cause an install to point the next boot back at the old store.
volume_mode=file
mount_unit=$(systemd-escape -p --suffix=mount "$root")
existing_device=0
mount_source=$(findmnt -no SOURCE "$root" || true)
if [[ -n $mount_source ]]; then
  mount_type=$(lsblk -dnro TYPE "$mount_source") || die "cannot identify mounted device $mount_source"
  if [[ $mount_type == loop ]]; then
    backing=$(losetup -no BACK-FILE "$mount_source") || die "cannot identify backing file for $mount_source"
    [[ $(readlink -f -- "$backing") == "$(readlink -f -- "$volume")" ]] || die "$root is mounted from $mount_source backed by $backing, not $volume"
  else
    [[ -n $mount_type ]] || die "$root is not mounted from a block device"
    volume_mode=device
  fi
elif [[ -n $device ]]; then
  device_type=$(lsblk -dnro TYPE "$device") || die "$device is not a block device"
  [[ -n $device_type && $device_type != loop ]] || die "$device is not a dedicated block device"
  # blkid -p returns 2 only when it found no signature. Probe failures and ambiguous
  # signatures are refusals too; never use -f to overwrite an existing filesystem.
  if blkid -p "$device"; then
    die "$device already holds a filesystem or partition table; refusing to format it"
  else
    probe_rc=$?
    [[ $probe_rc == 2 ]] || die "cannot safely probe $device (blkid exit $probe_rc); refusing to format it"
  fi
  volume_mode=device
elif [[ -f /etc/systemd/system/$mount_unit ]]; then
  # An unmounted SSD store is still the installed store. Use systemd's effective
  # What/Options (including drop-ins), and keep the unit and its device intact.
  # In particular, never replace it with the retained pre-migration fcd.img.
  mount_what=$(systemctl show --property=What --value "$mount_unit") || die "cannot read installed $mount_unit What; refusing file fallback"
  mount_options=$(systemctl show --property=Options --value "$mount_unit") || die "cannot read installed $mount_unit Options; refusing file fallback"
  if [[ $mount_what == /dev/* && ,$mount_options, != *,loop,* ]]; then
    device_type=$(lsblk -dnro TYPE "$mount_what") || die "installed store device $mount_what is missing or is not a block device; refusing file fallback"
    [[ -n $device_type && $device_type != loop ]] || die "installed store device $mount_what is not a dedicated block device; refusing file fallback"
    volume_mode=device
    existing_device=1
  fi
fi

# --- XFS (reflink) volume, mounted at $root
if [[ $volume_mode == file ]]; then
  free=$(df --output=avail -B1 "$(dirname "$volume")" | tail -1 | tr -d ' ')
  size_bytes=$(numfmt --from=iec "$size")
  if ((free < size_bytes)); then
    echo "install-fcd: warning: $(dirname "$volume") has ${free} bytes free, less than the ${size} volume; the sparse file can fill the disk" >&2
  fi
  if [[ ! -e $volume ]]; then
    rm -f -- "$volume.tmp"
    truncate -s "$size" "$volume.tmp"
    # FCD_MKFS_OPTS only matters here: an existing volume is never reformatted. The default is what
    # shipped first; a rebuilt volume may want a larger agcount and rmapbt.
    # shellcheck disable=SC2086 # the options are a word list on purpose
    mkfs.xfs -q -L fcd ${FCD_MKFS_OPTS:--m reflink=1,crc=1} "$volume.tmp"
    mv -- "$volume.tmp" "$volume"
  else
    [[ $(blkid -p -o value -s TYPE "$volume") == xfs ]] || die "$volume exists and is not XFS; refusing to reformat it"
  fi
elif [[ -z $mount_source && $existing_device == 0 ]]; then
  # Fresh device only: the probe above refused any existing filesystem before any changes.
  # shellcheck disable=SC2086 # the options are a word list on purpose, as in file mode
  mkfs.xfs -q -L fcd ${FCD_MKFS_OPTS:--m reflink=1,crc=1} "$device"
fi
if ((existing_device)); then
  mkdir -p -- "$root"
  # Starting an existing mount needs no stop/unmount of the store or its
  # ci-hostcache bind mount and services. Leave their state and units intact.
  systemctl start "$mount_unit"
elif [[ $volume_mode == file || -z $mount_source ]]; then
  mount_options=loop,noatime
  if [[ $volume_mode == device ]]; then volume=$device; mount_options=noatime; fi
  cat >"/etc/systemd/system/$mount_unit" <<EOF
[Unit]
Description=$title fcd copy-on-write volume

[Mount]
What=$volume
Where=$root
Type=xfs
Options=$mount_options

[Install]
WantedBy=local-fs.target
EOF
  mkdir -p -- "$root"
  systemctl daemon-reload
  systemctl enable --now "$mount_unit"
fi
if [[ $(findmnt -no FSTYPE "$root") != xfs ]]; then
  # Name what the mount needed and did not get: a volume file under a mount point systemd manages (a cloud image's
  # resource disk at /mnt, for one) makes the loop mount require that mount's unit.
  failed=$(systemctl list-dependencies --plain --no-legend --all "$mount_unit" 2>/dev/null | awk '{print $NF}' |
    while read -r unit; do systemctl is-failed --quiet "$unit" 2>/dev/null && echo "$unit"; done | sort -u | tr '\n' ' ' || true)
  die "$root is not an XFS mount${failed:+ (failed units it needs: ${failed% }; keep FCD_VOLUME_FILE on the root filesystem, as the default /var/lib/fcd.img is)}"
fi
xfs_info "$root" | grep -q 'reflink=1' || die "$root was not formatted with reflink=1"
# Return freed blocks to the backing file or discard them on the dedicated device.
systemctl enable --now fstrim.timer >/dev/null 2>&1 || echo 'install-fcd: warning: could not enable fstrim.timer; trim the volume with `fstrim -v '"$root"'`' >&2

# --- a running daemon: stop it before replacing anything it reads, if it holds no real VMs
# (the warm pool's VMs are fcd's own; stopping destroys them). One that holds VMs keeps running.
libexec_fcd=$libexec/fcd.py
real_vms() {
  python3 -I "$libexec_fcd" call list 2>/dev/null |
    python3 -I -c 'import json, sys; print(sum(1 for v in json.load(sys.stdin)["vms"] if not v.get("warm")))' 2>/dev/null ||
    echo unknown
}
# Again, now that the store is mounted (a store started above shows its snapshots only now) and right before fcd is stopped.
if ! refusal=$(snapshot_refusal); then die "$refusal; refused before fcd stopped or anything changed"; fi
if ! refusal=$(image_refusal); then die "$refusal; refused before fcd stopped or anything changed"; fi
was_active=0 stopped=0 vms=0
if systemctl is-active --quiet "$fcd_unit"; then
  was_active=1
  vms=$(real_vms)
  if [[ $vms == 0 ]]; then
    # Stop, then prove nothing is held: never start a daemon on top of a VM, unit, cgroup or
    # directory the old one left. (Stopping runs `fcd.py sweep` as ExecStopPost.)
    echo "install-fcd: stopping $fcd_unit (it holds no VMs) so the new code, image and snapshots load together"
    systemctl stop "$fcd_unit"
    held_units=$(systemctl list-units --all --plain --no-legend 'fcd-vm-*.service' | wc -l)
    held_cgroups=$(find "/sys/fs/cgroup/$slice" -maxdepth 1 -name 'fcd-vm-*' 2>/dev/null | wc -l)
    held_dirs=$(find "$root/vms" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l)
    if ((held_units + held_cgroups + held_dirs > 0)) || [[ -e /run/fcd.sock ]]; then
      die "$fcd_unit stopped but still holds $held_units units, $held_cgroups cgroups, $held_dirs VM directories (or its socket); not continuing. Run: python3 -I $libexec_fcd sweep"
    fi
    stopped=1
  elif [[ -n ${FCD_SNAPSHOTS_FROM:-} ]]; then
    die "$fcd_unit is running and holds $vms VMs; replacing its snapshots under it would mix two builds. Stop it first (systemctl stop $fcd_unit destroys every VM) and re-run"
  fi
fi

# --- layout, image and host policy
install -d -o root -g root -m 0755 "$root" "$root/images" "$root/images/$image"
install -d -o root -g root -m 0711 "$root/vms"
dest=$root/images/$image
# Every VM disk is a reflink of this file and a reflink costs time per extent, so
# the image must be a few large extents. `cp --sparse=always` would turn every
# zero 4 KiB block into a hole and leave thousands; write it out in full instead.
# A small host sets host.image_copy "sparse" (host_settings.py): it copies with --reflink=auto --sparse=always,
# writing only the data, and keeps the extents that leaves (clones are slower; nothing is rewritten for them).
max_extents=${FCD_MAX_IMAGE_EXTENTS:-256}
data_extents() { xfs_bmap "$1" | awk 'NR > 1 && !/hole/' | wc -l; }
rewrite=0
if [[ -f $dest/rootfs.ext4 && $image_copy == full && -e $root/image-state.json ]]; then
  echo "install-fcd: fcd has a saved image choice ($root/image-state.json); images/$image is kept as it is" >&2
elif [[ -f $dest/rootfs.ext4 && $image_copy == full ]]; then
  have=$(data_extents "$dest/rootfs.ext4")
  if ((have > max_extents)); then
    echo "install-fcd: the installed rootfs has $have extents (> $max_extents); rewriting it contiguously"
    rewrite=1
  fi
fi
if [[ ! -f $dest/rootfs.ext4 || $rewrite == 1 || ${FCD_REPLACE_IMAGE:-} == 1 ]]; then
  echo "install-fcd: copying the rootfs ($image_copy, $(numfmt --to=iec "$(stat -c %s "$assets/rootfs.ext4")") logical; can take minutes)"
  rm -f -- "$dest/rootfs.ext4.tmp"
  cp "${copy_flags[@]}" -- "$assets/rootfs.ext4" "$dest/rootfs.ext4.tmp"
  [[ $(stat -c %s "$dest/rootfs.ext4.tmp") == "$(stat -c %s "$assets/rootfs.ext4")" ]] || die 'copied rootfs has the wrong size'
  chmod 0444 "$dest/rootfs.ext4.tmp"
  mv -f -- "$dest/rootfs.ext4.tmp" "$dest/rootfs.ext4"
  # Written out before anything relies on it: with writeback retention (tune_io.py) the host may
  # otherwise hold the whole image dirty for minutes, and the golden image is not ephemeral.
  sync -f -- "$dest/rootfs.ext4"
  # The kernel, initrd and manifest.json are the same build as this rootfs (the manifest records the kernel's
  # and initrd's sha256, and the serving snapshots bind to its hash), so they are installed with it and only
  # with it. A kept rootfs keeps them: the image refresh swaps images/$image as a whole without touching
  # $assets, and the bundle's older files would otherwise describe and boot a newer rootfs.
  install -o root -g root -m 0444 "$assets/vmlinux" "$dest/vmlinux"
  for f in initrd manifest.json; do
    if [[ -f $assets/$f ]]; then install -o root -g root -m 0444 "$assets/$f" "$dest/$f"; fi
  done
fi
extents=$(data_extents "$dest/rootfs.ext4")
echo "install-fcd: rootfs has $extents data extents"
((extents <= max_extents)) || [[ $image_copy == sparse ]] || echo "install-fcd: warning: $extents extents will make VM clones slow; defragment the volume or rewrite the file" >&2
# A kept image keeps its kernel, initrd and manifest too: they are one build with the rootfs (above).
# Only a missing kernel is put back, or fcd could boot nothing.
[[ -f $dest/vmlinux ]] || install -o root -g root -m 0444 "$assets/vmlinux" "$dest/vmlinux"
install -o root -g root -m 0444 "$assets/host-policy.json" "$root/host-policy.json"

# --- snapshots (optional): contiguous copies on the volume, so a per-VM reflink is cheap
if [[ -n ${FCD_SNAPSHOTS_FROM:-} ]]; then
  install -d -o root -g root -m 0755 "$root/snapshots"
  install -d -o root -g root -m 0700 "$root/trash"
  for class in ${FCD_SNAPSHOT_CLASSES:-small medium large}; do
    from=$FCD_SNAPSHOTS_FROM/$class
    to=$root/snapshots/$class
    [[ -f $from/manifest.json ]] || { echo "install-fcd: no $class snapshot in $FCD_SNAPSHOTS_FROM; skipping it"; continue; }
    if [[ -f $to/manifest.json ]] && cmp -s -- "$from/manifest.json" "$to/manifest.json"; then
      if [[ -L $to ]]; then
        echo "install-fcd: $class snapshot already installed (same manifest), as a link to $(readlink -- "$to"): not replaced, and it is not a separate copy"
      else
        echo "install-fcd: $class snapshot already installed (same manifest)"
      fi
      continue
    fi
    echo "install-fcd: copying the $class snapshot ($image_copy copy, can take minutes)"
    partial=$root/snapshots/.$class.partial
    rm -rf -- "$partial"
    install -d -o root -g root -m 0755 "$partial"
    for f in vmstate memory disk.ext4 manifest.json; do
      [[ -f $from/$f ]] || die "$from/$f is missing"
      cp "${copy_flags[@]}" -- "$from/$f" "$partial/$f"
      [[ $(stat -c %s "$partial/$f") == "$(stat -c %s "$from/$f")" ]] || die "copied $class/$f has the wrong size"
      chmod 0444 "$partial/$f"
    done
    # An older copy is set aside for the daemon to delete once it is serving (a swap by rename).
    # Only a real folder: a link is never moved there (fcd's purge would follow it). The checks above refused one; this is the last guard.
    if [[ -L $to ]]; then
      die "$to became a link after it was checked; it was not moved. fcd is stopped and is left stopped: do not start it without a reviewed plan"
    elif [[ -d $to ]]; then
      mv -T -- "$to" "$root/trash/snapshot-$class.$(date +%s)"
    elif [[ -e $to ]]; then
      die "$to is not a folder; it was not moved. fcd is stopped and is left stopped: do not start it without a reviewed plan"
    fi
    mv -- "$partial" "$to"
    sync -f -- "$to/manifest.json" # the snapshot files are not ephemeral either (see the golden image above)
    echo "install-fcd: $class snapshot installed; data extents: memory $(data_extents "$to/memory"), disk $(data_extents "$to/disk.ext4")"
  done
  echo "install-fcd: snapshots are verified (sha256 against each manifest) by the daemon in the background after it starts"
fi

# --- daemon, VMM binary and unit
install -d -o root -g root -m 0755 "$libexec"
# The names first: fcd.py, io_probe.py and tune_io.py read them from beside themselves.
install -o root -g root -m 0644 "$names_py" "$libexec/ci_names.py"
printf '%s\n' "$names_json" >"$libexec/names.json.tmp"
chmod 0644 "$libexec/names.json.tmp"
mv -f -- "$libexec/names.json.tmp" "$libexec/names.json"
install -o root -g root -m 0755 "$src/fcd.py" "$libexec/fcd.py"
# Operator tools (read-only probe; the two live host tunings). Installing them changes nothing.
install -o root -g root -m 0755 "$src/io_probe.py" "$libexec/io_probe.py"
install -o root -g root -m 0755 "$src/tune_io.py" "$libexec/tune_io.py"
install -o root -g root -m 0755 "$assets/firecracker" "$libexec/firecracker"
"$libexec/firecracker" --version 2>/dev/null | head -1
printf '%s\n' "$unit_text" | sed "s|@ROOT@|$root|g" >"/etc/systemd/system/$fcd_unit"
chmod 0644 "/etc/systemd/system/$fcd_unit"
# The config's host sizes reach fcd as a drop-in; fcd's settings file (EnvironmentFile) still overrides them.
dropin=/etc/systemd/system/$fcd_unit.d/host-settings.conf
if ((has_host)); then
  install -d -o root -g root -m 0755 "$(dirname "$dropin")"
  printf '[Service]\nEnvironment=FCD_CLASS_SHAPES=%s\nEnvironment=FCD_SCRATCH_FLOOR_GIB=%s\n' "$class_shapes" "$mem_reserve_gib" >"$dropin"
  chmod 0644 "$dropin"
else
  rm -f -- "$dropin"
fi
systemctl daemon-reload
systemctl enable "$fcd_unit"
command -v conntrack >/dev/null || echo 'install-fcd: note: the conntrack package is not installed; a reused slot will keep its old connection-tracking entries' >&2
if ((was_active && !stopped)); then
  echo "install-fcd: $fcd_unit is running ($vms VMs); to load new code run \`systemctl restart $fcd_unit\` (this destroys every VM)"
else
  echo "install-fcd: nothing held; starting $fcd_unit"
  systemctl start "$fcd_unit" # Type=notify: returns once the daemon serves
fi

# --- sudo-free access for members of $group, proved as $vm_user
ls -l /run/fcd.sock
runuser -u "$vm_user" -- python3 -I "$libexec/fcd.py" call health ||
  die "$vm_user cannot reach /run/fcd.sock (is $vm_user in group $group?)"
echo "install-fcd: done. Members of group $group can use /run/fcd.sock without sudo."
echo "install-fcd: acceptance run: sudo CI_RUNNERS_CONFIG=$config bash $src/live_test.sh"
echo "install-fcd: disk I/O tuning (read-only status): python3 -I $libexec/tune_io.py status"
if [[ -d $root/snapshots ]]; then
  echo "install-fcd: restore is OFF. To turn it on: echo FCD_RESTORE=1 >>$env_file (add FCD_WARM_POOL=1 for the warm pool), then systemctl restart $fcd_unit"
  echo "install-fcd: restore acceptance run (turns both on and off again itself): sudo CI_RUNNERS_CONFIG=$config bash $src/live_test.sh --restore"
fi
