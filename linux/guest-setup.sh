#!/usr/bin/env bash
# Runs only in a new, owned Ubuntu Firecracker image-builder guest; never on the host.
# The base guest every image has (the job user, the Actions runner, the guest hardening and checks), plus what the
# image's toolchain profile asks for (image_profile.py): its apt packages, Node, pnpm and Docker, then its bake.sh,
# its prepull images and its action archives. Nothing here knows any one repository's stack.
# Usage: guest-setup.sh RUNNER_VERSION RUNNER_SHA256 [PNPM_VERSION PNPM_SHA256]   (the pnpm pin only when the profile installs pnpm)
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
# The image builder unit runs this as root with only /usr/sbin:/usr/bin:/sbin:/bin. The bake installs Node, pnpm, uv,
# gh and the AWS CLI into /usr/local/bin and then runs them by name, here and in the profile's bake.sh, so this script
# names its own fixed PATH with that prefix. It never extends an inherited one. /usr/local is root's own in a new guest
# that no job has run in yet.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# needrestart (apt's post-invoke hook) only lists what it would restart. In its default mode it restarted the image
# builder's own service mid-build. The env covers every apt call below as root; the conf.d file
# (write_needrestart_list_mode) also covers apt run through sudo or another env, and stays in the final image, where
# restarting services after a job's apt-get in a one-job VM only costs time.
export NEEDRESTART_MODE=l
write_needrestart_list_mode() {
  local dir="${CI_SERVER_NEEDRESTART_CONF_DIR:-/etc/needrestart/conf.d}"
  mkdir -p "$dir"
  printf '%s\n' '# ci-server: list only; never restart services after apt (guest-setup.sh).' "\$nrconf{restart} = 'l';" > "$dir/90-ci-server-list-only.conf"
  chmod 0644 "$dir/90-ci-server-list-only.conf"
}
virtualization="$(systemd-detect-virt --vm || true)"
[[ "$EUID" == 0 && "$(uname -m)" == x86_64 && ( "$virtualization" == kvm || "$virtualization" == qemu ) ]] || { echo 'requires a root x64 KVM/QEMU VM guest' >&2; exit 1; }
# shellcheck source=/etc/os-release
source /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && ( $# == 2 || $# == 4 ) ]] || exit 1
runner_version="$1" runner_sha="$2" pnpm_version="${3:-}" pnpm_sha="${4:-}"
[[ "$runner_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$runner_sha" =~ ^[a-f0-9]{64}$ ]] || exit 1
[[ $# == 2 || ( "$pnpm_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$pnpm_sha" =~ ^[a-f0-9]{64}$ ) ]] || exit 1
[[ ! -e /opt/runner && ! -e /opt/actions-runner && ! -e /etc/ci-server-image.json ]] || { echo 'refusing to resume a dirty image' >&2; exit 1; }
[[ -f /etc/ci-server-inputs.json ]] || { echo 'missing source-bound image inputs' >&2; exit 1; }
[[ "$(python3 -c 'import json; print(json.load(open("/etc/ci-server-inputs.json")).get("backend", ""))')" == firecracker ]] \
  || { echo 'only the Firecracker image builder runs this script' >&2; exit 1; }

# The sources and the profile's inputs, staged next to this script by firecracker_image.py and hash-bound with it.
staged_inputs="${CI_SERVER_BAKE_INPUTS:-/usr/local/lib/ci-firecracker-build}"
profile_json="${CI_SERVER_PROFILE:-$staged_inputs/profile/profile.json}"
# One value of the profile by its dotted key: a string or number as it is, a boolean as true/false, a list one item
# per line, null or a missing key as nothing.
profile_value() {
  python3 -I -c '
import json, sys
value = json.load(open(sys.argv[1]))
for key in sys.argv[2].split("."):
    value = value.get(key) if isinstance(value, dict) else None
if isinstance(value, bool):
    print("true" if value else "false")
elif isinstance(value, list):
    print("\n".join(str(item) for item in value)) if value else None
elif value is not None:
    print(value)
' "$profile_json" "$1"
}
[[ -f "$profile_json" ]] || { echo "no toolchain profile at $profile_json" >&2; exit 1; }
profile_name="$(profile_value name)"
want_docker="$(profile_value toolchains.docker)"
want_pnpm="$(profile_value toolchains.pnpm)"
need_docker="$(profile_value readiness.docker)"
need_pnpm="$(profile_value readiness.pnpm)"
need_clients="$(profile_value readiness.clients)"  # empty (absent) means true
node_version="$(profile_value toolchains.node.version)"
node_sha="$(profile_value toolchains.node.sha256)"
# Each list is read into a variable first, so a profile_value that fails stops the build (set -e) instead of leaving
# an empty list; an empty list is no array entries.
profile_list() {
  local value
  value="$(profile_value "$2")"
  IFS=$'\n' read -r -d '' -a "$1" <<< "$value" || true
}
profile_apt=() prepull_images=() baked_actions=()
profile_list profile_apt toolchains.apt
profile_list prepull_images prepull_images
# "owner/repo <sha>" rows the runner copies instead of downloading the action (bake_network_guards).
profile_list baked_actions action_archives
[[ "$want_pnpm" != true || -n "$pnpm_version" ]] || { echo "profile $profile_name installs pnpm, but no pnpm pin was given" >&2; exit 1; }
[[ "$want_pnpm" == true || -z "$pnpm_version" ]] || { echo "profile $profile_name installs no pnpm, but a pnpm pin was given" >&2; exit 1; }
echo "guest-setup: profile $profile_name (docker=$want_docker pnpm=$want_pnpm node=${node_version:-none})"

cat > /etc/sysctl.d/90-ci-server-ipv6.conf <<'EOF'
net.ipv6.conf.all.disable_ipv6=1
net.ipv6.conf.default.disable_ipv6=1
# conf/all writes every interface; restore only lo after that write.
net.ipv6.conf.lo.disable_ipv6=0
EOF
sysctl --load /etc/sysctl.d/90-ci-server-ipv6.conf
# `localhost` must resolve to both families: Ubuntu's stock hosts file maps ::1 only to ip6-localhost.
# cloud-init is masked here, so nothing else adds the hostname sudo looks up.
cat > /etc/hosts <<'EOF'
127.0.0.1 localhost
127.0.1.1 ci-firecracker
::1 localhost ip6-localhost ip6-loopback
EOF

# The Firecracker builder already stopped and masked Ubuntu's automatic upgrades and waited for their apt locks
# (firecracker_image_builder.py stage apt-quiesce) before running this script.
write_needrestart_list_mode
apt-get update
# The base guest: what the runner, the guest agent, its probes and the checks below need.
# libnss-myhostname answers `*.localhost` with loopback (order_hosts_lookup below).
apt-get install -y --no-install-recommends \
  ca-certificates curl gnupg sudo git git-lfs jq unzip zip xz-utils python3 \
  openssh-client iproute2 iptables libnss-myhostname \
  libicu74 liblttng-ust1t64 libkrb5-3 zlib1g
if ((${#profile_apt[@]})); then
  apt-get install -y --no-install-recommends "${profile_apt[@]}"
fi
configure_docker_registry_mirror() {
  python3 - "${1:-/etc/docker/daemon.json}" <<'PY'
import json
from pathlib import Path
import sys

path = Path(sys.argv[1])
config = json.loads(path.read_text()) if path.exists() else {}
config["registry-mirrors"] = ["https://mirror.gcr.io"]
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(config, indent=2) + "\n")
PY
}
if [[ "$want_docker" == true ]]; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  cat > /etc/apt/sources.list.d/docker.sources <<'EOF'
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/docker.asc
EOF
  apt-get update
  # Configure before package installation can start Docker. The runner still pulls the original Docker Hub names;
  # the daemon tries Google's cache first and falls back to Hub if the mirror is unavailable.
  configure_docker_registry_mirror
  apt-get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
useradd --create-home --uid 1001 --user-group --shell /bin/bash ci
if [[ "$want_docker" == true ]]; then
  usermod --append --groups docker ci
fi
printf 'ci ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/ci
chmod 0440 /etc/sudoers.d/ci
visudo --check --file /etc/sudoers.d/ci
install -d -o ci -g ci /opt/runner /opt/hostedtoolcache

scratch="$(mktemp -d /tmp/ci-server-image.XXXXXX)"
chmod 0755 "$scratch"
trap 'rm -rf -- "$scratch"' EXIT
cd "$scratch"
download() { curl --fail --location --silent --show-error --retry 5 --retry-all-errors "$1" -o "$2"; printf '%s  %s\n' "$3" "$2" | sha256sum --check --strict; }
# The profile's Node, from the official release with its pinned checksum: the system Node, and in the Actions tool
# cache, so `actions/setup-node` asking for that version finds it instead of downloading it.
baked_entries=()
if [[ -n "$node_version" ]]; then
  # The official linux-x64 build links libatomic.so.1, which a profile without a compiler toolchain does not pull in.
  apt-get install -y --no-install-recommends libatomic1
  download "https://nodejs.org/dist/v$node_version/node-v$node_version-linux-x64.tar.xz" "node-$node_version.tar.xz" "$node_sha"
  tar -xJf "node-$node_version.tar.xz" --strip-components=1 -C /usr/local
  install -d -o ci -g ci "/opt/hostedtoolcache/node/$node_version/x64"
  tar -xJf "node-$node_version.tar.xz" --strip-components=1 -C "/opt/hostedtoolcache/node/$node_version/x64"
  touch "/opt/hostedtoolcache/node/$node_version/x64.complete"
  chown -R ci:ci /opt/hostedtoolcache/node
  [[ "$(node --version)" == "v$node_version" ]]
  baked_entries+=("node@$node_version"$'\t'"/opt/hostedtoolcache/node/$node_version/x64")
fi
# The config's pnpm pin, when the profile installs pnpm.
if [[ "$want_pnpm" == true ]]; then
  download "https://github.com/pnpm/pnpm/releases/download/v$pnpm_version/pnpm-linux-x64.tar.gz" pnpm.tar.gz "$pnpm_sha"
  install -d /opt/pnpm
  tar -xzf pnpm.tar.gz -C /opt/pnpm
  ln -s /opt/pnpm/pnpm /usr/local/bin/pnpm
  [[ "$(pnpm --version)" == "$pnpm_version" ]]
  baked_entries+=("pnpm@$pnpm_version"$'\t'"/usr/local/bin/pnpm")
fi

# The profile's own bake, sourced from the scratch directory: every function and variable above is available to it.
# shellcheck source=/dev/null
source "$staged_inputs/profile/bake.sh"
cd "$scratch"

download "https://github.com/actions/runner/releases/download/v$runner_version/actions-runner-linux-x64-$runner_version.tar.gz" runner.tar.gz "$runner_sha"
tar -xzf runner.tar.gz -C /opt/runner
chown -R ci:ci /opt/runner
/opt/runner/bin/installdependencies.sh
require_docker_registry_mirror() {
  local mirrors
  mirrors="$(docker info --format '{{range .RegistryConfig.Mirrors}}{{println .}}{{end}}')" || return 1
  printf 'Docker registry mirrors:\n%s\n' "$mirrors"
  grep -Eq '^https://mirror[.]gcr[.]io/?$' <<< "$mirrors" || {
    echo 'Docker is missing https://mirror.gcr.io; refusing to bake an image that pulls directly from Docker Hub' >&2
    return 1
  }
}
if [[ "$want_docker" == true ]]; then
  systemctl enable docker.service containerd.service
  systemctl start docker.service
  require_docker_registry_mirror
  docker info --format '{{.ServerVersion}}'
  docker buildx version
  docker compose version
  runuser -u ci -- docker info --format '{{.ServerVersion}}'
fi
# Download stall guards. About 1 in 300 GitHub downloads stops making progress until the client's own timeout: a 300 s
# TLS handshake for git and curl, a 3 min socket timer plus ~600 s for the actions toolkit, 100 s for the runner's
# action download. Each piece below is optional, written to its own file, and listed in the manifest only when it is
# in place, so a failure leaves the image exactly as it was without it.
# - curl (job user only): connect-timeout bounds the connect and TLS handshake; speed-limit/speed-time abort a transfer
#   that moves under 1000 B/s for 60 s. A job that streams or long-polls with curl and expects a minute of near silence
#   is cut; such a call passes `-q` (skip .curlrc) or its own --speed-time.
# - git (system gitconfig): the same low-speed abort after the handshake. Git has no connect timeout setting. This is no
#   URL rewrite, so assert_no_system_git_rewrites still passes.
# - git (runner environment): the same limit as GIT_HTTP_LOW_SPEED_LIMIT/_TIME in /opt/runner/.env, which reaches every job
#   step that runs on the VM itself (a container step gets only what its job sets). The steps that use the
#   host's git mirror set GIT_CONFIG_NOSYSTEM=1 for their whole job, which switches the
#   system gitconfig off; git reads these variables either way. They win over every http.lowSpeed* config, `git -c`
#   included, so a step that needs its own limit sets the variables, not the config.
#   90 s, not 60: the mirror sends nothing while it builds a pack. Of 46,818 answered waits for a pack on 2026-12-17..22
#   the longest silence was 54.8 s, and the median large build grew from 25.6 s to 31.9 s in those days. A limit that
#   cuts a healthy wait makes a job download from GitHub, which costs more than 30 s more on a real hang.
# - Action archives (the profile's action_archives): the runner copies
#   $ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE/<owner>_<repo>/<sha>.tar.gz instead of downloading the action (its HTTP timeout
#   cannot go below 100 s). Read from /opt/runner/.env, which the runner loads at start. A SHA not listed is downloaded
#   as before.
# Prints the manifest entries (name<TAB>path) of what it put in place; never fails the build.
bake_network_guards() {
  local root="${CI_SERVER_BAKE_ROOT:-/opt/ci}" home="${CI_SERVER_BAKE_HOME:-/home/ci}" owner="${CI_SERVER_BAKE_OWNER:-ci:ci}"
  local gitconfig="${CI_SERVER_GITCONFIG_SYSTEM:-/etc/gitconfig}" runner_env="${CI_SERVER_RUNNER_ENV:-/opt/runner/.env}"
  local codeload="${CI_SERVER_CODELOAD:-https://codeload.github.com}"
  local archives="$root/action-archives" pin repo sha dir top done_pins=()
  if printf '%s\n' '# guest-setup.sh bake_network_guards: end stalled downloads instead of waiting minutes.' \
      'connect-timeout = 30' 'speed-limit = 1000' 'speed-time = 60' > "$home/.curlrc" \
    && chown "$owner" "$home/.curlrc" && chmod 0644 "$home/.curlrc"; then
    printf 'curlrc@connect-timeout=30,speed-limit=1000,speed-time=60\t%s\n' "$home/.curlrc"
  else
    echo 'bake_network_guards: curlrc failed; not baked' >&2
    rm -f -- "$home/.curlrc"
  fi
  if git config --file "$gitconfig" http.lowSpeedLimit 1000 && git config --file "$gitconfig" http.lowSpeedTime 90 \
    && chmod 0644 "$gitconfig"; then
    printf 'git-low-speed@lowSpeedLimit=1000,lowSpeedTime=90\t%s\n' "$gitconfig"
  else
    echo 'bake_network_guards: git low-speed config failed; not baked' >&2
    git config --file "$gitconfig" --unset http.lowSpeedLimit 2> /dev/null || true
    git config --file "$gitconfig" --unset http.lowSpeedTime 2> /dev/null || true
  fi
  # The runner's .env is replaced whole, so it never holds half a line: first with the git limits, then with the archives.
  if printf '%s\n' 'GIT_HTTP_LOW_SPEED_LIMIT=1000' 'GIT_HTTP_LOW_SPEED_TIME=90' > "$runner_env.new" \
    && chmod 0644 "$runner_env.new" && mv -- "$runner_env.new" "$runner_env"; then
    printf 'git-low-speed-env@GIT_HTTP_LOW_SPEED_LIMIT=1000,GIT_HTTP_LOW_SPEED_TIME=90\t%s\n' "$runner_env"
  else
    echo 'bake_network_guards: git low-speed runner .env failed; not baked' >&2
    rm -f -- "$runner_env.new"
  fi
  for pin in "${baked_actions[@]}"; do
    read -r repo sha <<< "$pin"
    dir="$archives/${repo//\//_}"
    # The runner downloads the same archive (api.github.com .../tarball/<sha> redirects to codeload's legacy.tar.gz),
    # whose only top directory is <owner>-<repo>-<sha7>; gzip bytes are not stable, so that is what is checked.
    if install -d -m 0755 "$archives" "$dir" \
      && curl --fail --location --silent --show-error --retry 5 --retry-all-errors --connect-timeout 30 \
        --output "$dir/$sha.tar.gz.part" "$codeload/$repo/legacy.tar.gz/$sha" \
      && top="$(tar -tzf "$dir/$sha.tar.gz.part" | cut -d/ -f1 | sort -u)" \
      && [[ "$top" == "${repo//\//-}-${sha:0:7}" ]] \
      && chmod 0644 "$dir/$sha.tar.gz.part" && mv -- "$dir/$sha.tar.gz.part" "$dir/$sha.tar.gz"; then
      done_pins+=("$repo@$sha")
    else
      echo "bake_network_guards: action $repo@$sha failed; not baked" >&2
      rm -f -- "$dir/$sha.tar.gz.part"
    fi
  done
  if ((${#done_pins[@]})) && { [[ ! -e "$runner_env" ]] || cat -- "$runner_env"; } > "$runner_env.new" \
    && printf 'ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=%s\n' "$archives" >> "$runner_env.new" \
    && chmod 0644 "$runner_env.new" && mv -- "$runner_env.new" "$runner_env"; then
    for pin in "${done_pins[@]}"; do
      printf 'action-archive:%s\t%s/%s/%s.tar.gz\n' "$pin" "$archives" "$(tr / _ <<< "${pin%@*}")" "${pin#*@}"
    done
  else
    ((${#done_pins[@]} == 0)) || echo 'bake_network_guards: runner .env failed; action archives not baked' >&2
    rm -rf -- "$archives"
    rm -f -- "$runner_env.new"
  fi
  return 0
}
# The baked-tools manifest a job's steps read (baked-tools.sh), written last: a job never sees a tool that is only
# partly there. The profile's bake may have added entries to baked_entries.
write_baked_tools() {
  local manifest="${CI_SERVER_BAKED_TOOLS:-${CI_SERVER_BAKE_ROOT:-/opt/ci}/baked-tools.json}" guard
  while IFS= read -r guard; do
    [[ -n "$guard" ]] && baked_entries+=("$guard")
  done < <(bake_network_guards)
  mkdir -p "$(dirname "$manifest")" && chmod 0755 "$(dirname "$manifest")"
  if ((${#baked_entries[@]})); then
    printf '%s\n' "${baked_entries[@]}" | jq -Rn '{v: 1, tools: ([inputs | split("\t") | {(.[0]): .[1]}] | add)}'
  else
    echo '{"v":1,"tools":{}}'
  fi > "$manifest.new" && chmod 0644 "$manifest.new" && mv -- "$manifest.new" "$manifest" \
    && echo "write_baked_tools: baked $(jq -r '.tools | keys | join(" ")' "$manifest")" \
    || echo 'write_baked_tools: manifest not written; the image carries no baked toolchain list' >&2
}
write_baked_tools
# Service-container images the profile lists, by tag. Each bake pulls the tag for amd64 through the registry mirror,
# so the image holds what the tag points at that day, and records the digest it resolved to in baked-tools.json as
# `image@<tag>`. The runner's Initialize containers then finds every layer in the image: its `docker pull <tag>` only
# asks the mirror for the tag's manifest, and `docker create` needs no network at all.
# Optional: a failed pull, a tag already in the store, or a pulled image whose platform or digest does not check out
# leaves that image out ("not baked") and the build goes on. A job naming an image that is not here pulls it as before.
docker_repository() {
  local name="${1%@*}"
  [[ "${name##*/}" != *:* ]] || name="${name%:*}"
  name="${name#docker.io/}"
  printf '%s\n' "${name#library/}"
}
bake_prepull_images() {
  local pins="${CI_SERVER_PREPULL_IMAGES:?CI_SERVER_PREPULL_IMAGES names the profile prepull list}"
  local manifest="${CI_SERVER_BAKED_TOOLS:-${CI_SERVER_BAKE_ROOT:-/opt/ci}/baked-tools.json}"
  local tags tag repo platform digest line base entries=() baked=()
  tags="$(jq -er '.[].tag | select(type == "string" and length > 0)' "$pins")" \
    || { echo "bake_prepull_images: cannot read $pins; nothing baked" >&2; return 0; }
  while IFS= read -r tag; do
    if docker image inspect "$tag" > /dev/null 2>&1; then
      echo "bake_prepull_images: $tag is already in the image store; not baked" >&2
      continue
    fi
    repo="$(docker_repository "$tag")" platform='' digest=''
    if docker pull --quiet --platform linux/amd64 "$tag" > /dev/null \
      && platform="$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$tag")" && [[ "$platform" == linux/amd64 ]]; then
      while IFS= read -r line; do
        [[ "$line" =~ @(sha256:[0-9a-f]{64})$ && "$(docker_repository "$line")" == "$repo" ]] && digest="${BASH_REMATCH[1]}"
      done < <(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$tag")
    fi
    if [[ -n "$digest" ]] \
      && [[ "$(docker image inspect --format '{{.Id}}' "$repo@$digest")" == "$(docker image inspect --format '{{.Id}}' "$tag")" ]]; then
      entries+=("image@$tag"$'\t'"$digest")
      baked+=("$tag@$digest")
    else
      echo "bake_prepull_images: $tag failed${platform:+ (platform $platform)}${digest:+ (digest $digest)}; not baked" >&2
      docker image rm "$tag" > /dev/null 2>&1 || true
    fi
  done <<< "$tags"
  if ((${#entries[@]})); then
    base="$(cat "$manifest" 2> /dev/null)" || base='{"v":1,"tools":{}}'
    printf '%s\n' "${entries[@]}" | jq -Rn --argjson base "$base" '$base | .tools += ([inputs | split("\t") | {(.[0]): .[1]}] | add)' > "$manifest.new" \
      && chmod 0644 "$manifest.new" && mv -- "$manifest.new" "$manifest" \
      || { rm -f -- "$manifest.new"; echo "bake_prepull_images: digests not recorded in $manifest" >&2; }
  fi
  echo "bake_prepull_images: baked ${baked[*]:-nothing}"
  return 0
}
if ((${#prepull_images[@]})); then
  printf '%s\n' "${prepull_images[@]}" | jq -Rn '[inputs | {tag: .}]' > "$scratch/prepull-images.json"
  CI_SERVER_PREPULL_IMAGES="$scratch/prepull-images.json" bake_prepull_images
fi
runuser -u ci -- sudo --non-interactive true

# Explicit image-builder config only, and only for a profile with a rust_target_base installer. The archive and
# installer are source-bound before provisioning; install verifies the archive pin and writes readiness last.
bake_terminal_rust_base() {
  local staged="${CI_SERVER_BAKE_INPUTS:-/usr/local/lib/ci-firecracker-build}" digest
  [[ -f "$staged/terminal-rust-base.json" ]] || return 0
  digest="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sha256"])' "$staged/terminal-rust-base.json")"
  python3 "$staged/terminal-rust-base.py" install "$staged/terminal-rust-base.tar.gz" "$digest"
  # The payload is no longer needed once installed; retaining it doubles the base.
  rm -- "$staged/terminal-rust-base.tar.gz"
}
bake_terminal_rust_base

export PATH="/home/ci/.cargo/bin:/home/ci/.local/bin:$PATH"
# Match the ordinary ci-job service PATH, rather than root's provisioning PATH.
job_path=/home/ci/.cargo/bin:/home/ci/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# One job, then the VM and its disk are destroyed: keep the job's writes in the guest's own RAM (already
# reserved for the VM) instead of writing them out. The host writes back everything a guest sends it within
# seconds, so what the guest holds back is what never reaches the NVMe. Measured in a guest on
# this kernel: the expiry alone changes nothing, the ratios (of available memory, so they shrink as the job's
# memory grows) keep a few GB, and turning the periodic flusher off (dirty_writeback_centisecs=0) removes the
# flush of a job's first seconds that otherwise happens at the first 5 s tick. Dirty data is then written only
# past the background ratio, on memory pressure, or by an fsync. Read by systemd-sysctl at boot, so it is in
# effect in every VM and in the snapshots taken after a boot.
write_guest_writeback_sysctl() {
  local dir="${CI_SERVER_SYSCTL_DIR:-/etc/sysctl.d}"
  cat > "$dir/91-ci-server-writeback.conf" <<'EOF'
# Written by guest-setup.sh. The guest is ephemeral.
vm.dirty_expire_centisecs=60000
vm.dirty_background_ratio=40
vm.dirty_ratio=60
vm.dirty_writeback_centisecs=0
EOF
  chmod 0644 "$dir/91-ci-server-writeback.conf"
}
# Services that cost boot time or CPU in a one-job guest. Docker and containerd stay enabled.
mask_slim_guest_units() {
  systemctl mask \
    snapd.service snapd.socket snapd.seeded.service snapd.apparmor.service snapd.autoimport.service \
    snapd.core-fixup.service snapd.recovery-chooser-trigger.service \
    ModemManager.service udisks2.service unattended-upgrades.service \
    apport.service apport-autoreport.timer apport-autoreport.path apport-autoreport.service \
    plymouth-start.service plymouth-read-write.service plymouth-quit.service plymouth-quit-wait.service \
    plymouth-switch-root.service plymouth-halt.service plymouth-reboot.service plymouth-poweroff.service \
    cloud-init.service cloud-init-local.service cloud-config.service cloud-final.service cloud-init-hotplugd.socket \
    motd-news.service motd-news.timer \
    apt-daily.service apt-daily.timer apt-daily-upgrade.service apt-daily-upgrade.timer \
    fwupd.service fwupd-refresh.service fwupd-refresh.timer \
    man-db.service man-db.timer \
    dpkg-db-backup.service dpkg-db-backup.timer e2scrub_all.timer e2scrub_reap.service fstrim.timer \
    update-notifier-download.timer update-notifier-motd.timer ua-timer.timer pollinate.service \
    multipathd.service multipathd.socket lvm2-monitor.service iscsid.service iscsid.socket open-iscsi.service \
    getty@tty1.service
  mkdir -p /etc/cloud
  touch /etc/cloud/cloud-init.disabled
}
# The snap store. Wherever snapd is enabled it contacts api.snapcraft.io as the guest boots and keeps retrying while
# the job runs, and masks only hold while every snap unit is listed. No CI tool comes from a snap, so the
# image carries no snapd at all; lxd-installer only installs the lxd snap on demand. The purge also removes the
# ubuntu-server metapackage, which depends on snapd; the packages it pulled in stay installed.
remove_snapd() {
  local installed=() pkg
  for pkg in snapd lxd-installer; do
    if dpkg-query -W -f='${db:Status-Abbrev}' "$pkg" 2>/dev/null | grep -q '^[a-z][^n]'; then installed+=("$pkg"); fi
  done
  if ((${#installed[@]})); then apt-get purge -y "${installed[@]}"; fi
  rm -rf -- /var/lib/snapd /var/cache/snapd /var/snap /snap
}
# Fail the build if anything of snapd is left: a package (installed or only its config files), its files or seed, or a
# snap or lxd-installer unit that is not masked to /dev/null. CI_SERVER_ROOTFS checks a mounted rootfs instead of /.
assert_no_snapd() {
  local root="${CI_SERVER_ROOTFS:-}" found=() path
  if [[ -f "$root/var/lib/dpkg/status" ]]; then
    while IFS= read -r path; do found+=("package $path"); done < <(awk -v RS='' '
      /(^|\n)Package: (snapd|lxd-installer)\n/ && !/\nStatus: [^\n]*not-installed(\n|$)/ {
        match($0, /Package: [^\n]+/); print substr($0, RSTART + 9, RLENGTH - 9)
      }' "$root/var/lib/dpkg/status")
  fi
  for path in /usr/bin/snap /usr/lib/snapd /var/lib/snapd /var/cache/snapd /var/snap /snap; do
    if [[ -e "$root$path" || -L "$root$path" ]]; then found+=("path $path"); fi
  done
  while IFS= read -r path; do
    [[ -L "$path" && "$(readlink "$path")" == /dev/null ]] && continue
    found+=("unit ${path#"$root"}")
  done < <(find "$root/etc/systemd/system" "$root/usr/lib/systemd/system" -maxdepth 2 \( -name 'snap*' -o -name 'lxd-installer*' \) 2>/dev/null | LC_ALL=C sort)
  if ((${#found[@]})); then
    echo 'snapd: the image must carry no snapd (it calls the snap store at boot); found:' >&2
    printf '  %s\n' "${found[@]}" >&2
    return 1
  fi
  echo 'snapd: no package, files or unmasked units in the image'
}
probe_loopback() {
  local probe_timeout="${CI_SERVER_LOOPBACK_PROBE_TIMEOUT_SECONDS:-10}"
  [[ "$probe_timeout" =~ ^[1-9][0-9]*$ ]] || { echo 'loopback probe timeout must be positive seconds' >&2; return 1; }
  timeout --kill-after=5 "${probe_timeout}s" runuser -u ci -- env HOME=/home/ci PATH="$job_path" /usr/bin/python3 /usr/local/lib/ci-server/guest_loopback_probe.py
}
load_balloon_driver() {
  # Free-page reporting returns freed guest memory to the host. Fail the build if this kernel lacks the driver.
  modinfo --set-version "$(uname -r)" virtio_balloon > /dev/null
  printf 'virtio_balloon\n' > /etc/modules-load.d/ci-firecracker-balloon.conf
}
# Host-local services (git mirror, Actions cache). The guest agent publishes the mirror's rules at
# /run/ci-hostcache/gitconfig when the mirror answers as the runner starts, for a job to hand to the git commands
# that fetch (`git -c include.path=...`). Nothing may include them, or rewrite a URL any other way, from a config
# every git command reads: `git remote get-url origin` expands insteadOf, and code and tests derive the repository
# from origin. A system include is also out of reach of a job: Turbo's strict env mode strips GIT_CONFIG_NOSYSTEM
# from every task it runs. Fail the build if a system gitconfig does either.
assert_no_system_git_rewrites() {
  local rewrites status=0
  rewrites="$(git config --system --get-regexp '^(include|includeif)\.|^url\..*\.(push)?insteadof$' 2>&1)" || status=$?
  # 1 is "no such key", which is also what a missing or empty file gives. 0 is a match; anything else (a malformed
  # or unreadable file) means git could not say, so the build does not pass on it.
  [[ "$status" == 1 ]] || { printf 'the image must not rewrite git URLs system-wide (git config exit %s):\n%s\n' "$status" "$rewrites" >&2; return 1; }
}
# `*.localhost` is loopback (RFC 6761). The Ubuntu runners answer it through systemd-resolved; this guest's resolver is a
# plain resolv.conf naming public servers (firecracker_guest_agent.py), which know no such name, so a Terminal test that
# looks up remote-<machine>-<port>.localhost failed with ENOTFOUND. nss-myhostname answers `localhost`, every
# `*.localhost` and the machine's own name without asking DNS; every other name still goes to /etc/hosts, then DNS.
# The package's postinst appends it after dns, where a `*.localhost` lookup reaches the public resolvers first, so the
# line is written here, after every package is in. rebuild_plan_probe.py `static` checks the same line in the image.
order_hosts_lookup() {
  local nsswitch="${CI_SERVER_NSSWITCH:-/etc/nsswitch.conf}"
  [[ "$(grep -c '^[[:space:]]*hosts:' "$nsswitch")" == 1 ]] || { echo "$nsswitch must have exactly one hosts: line" >&2; return 1; }
  sed -i 's/^[[:space:]]*hosts:.*$/hosts:          files myhostname dns/' "$nsswitch"
}
# After setup: a `*.localhost` name (the second is the one remote-proxy.test.ts looks up) must answer 127.0.0.1 and
# nothing but loopback, and an ordinary name must still come from DNS: github.com is in no hosts file and nss-myhostname
# does not answer it, so an address that is not loopback came from DNS. That lookup is retried, as a download would be.
check_hosts_lookup() {
  local getent="${CI_SERVER_GETENT:-getent}" nsswitch="${CI_SERVER_NSSWITCH:-/etc/nsswitch.conf}" name answer addresses attempt
  echo "hosts lookup: $nsswitch has '$(grep '^[[:space:]]*hosts:' "$nsswitch" | tr -s ' \t' ' ')'"
  for name in foo.localhost remote-550e8400e29b41d4a716446655440000-4173.localhost; do
    answer="$("$getent" ahosts "$name")" || { echo "hosts lookup: $name does not resolve; it must be loopback" >&2; return 1; }
    addresses="$(awk '{print $1}' <<<"$answer" | LC_ALL=C sort -u)"
    if ! grep -qx '127\.0\.0\.1' <<<"$addresses" || grep -qvxE '127\.0\.0\.1|::1' <<<"$addresses"; then
      echo "hosts lookup: $name answered '${addresses//$'\n'/ }'; it must be 127.0.0.1 and nothing but loopback" >&2
      return 1
    fi
    echo "hosts lookup: $name -> ${addresses//$'\n'/ }"
  done
  for attempt in 1 2 3; do
    if answer="$("$getent" hosts github.com)"; then break; fi
    echo "hosts lookup: github.com did not resolve (attempt $attempt of 3)" >&2
    ((attempt < 3)) || return 1
    sleep "${CI_SERVER_LOOKUP_RETRY_SECONDS:-5}"
  done
  addresses="$(awk '{print $1}' <<<"$answer" | LC_ALL=C sort -u)"
  if [[ -z "$addresses" ]] || grep -qE '^(127\.|::1$|0\.0\.0\.0$|::$)' <<<"$addresses"; then
    echo "hosts lookup: github.com answered '${addresses//$'\n'/ }'; it must come from DNS, not loopback" >&2
    return 1
  fi
  echo "hosts lookup: github.com -> ${addresses//$'\n'/ } (DNS)"
}
assert_no_system_git_rewrites
write_guest_writeback_sysctl
remove_snapd
mask_slim_guest_units
load_balloon_driver
loopback_tools="$(probe_loopback)"
order_hosts_lookup
check_hosts_lookup
# The profile's readiness, checked as the job user: pnpm answers the pin, Docker answers.
if [[ "$need_pnpm" == true ]]; then
  [[ "$(runuser -u ci -- env HOME=/home/ci PATH="$job_path" pnpm --version)" == "$pnpm_version" ]] \
    || { echo "readiness: pnpm does not answer $pnpm_version for the job user" >&2; exit 1; }
fi
if [[ "$need_docker" == true ]]; then
  runuser -u ci -- docker info --format '{{.ServerVersion}}' > /dev/null || { echo 'readiness: Docker does not answer the job user' >&2; exit 1; }
fi
# The PostgreSQL clients and gh, unless the profile carries none (readiness.clients false).
client_tools='{}'
if [[ "$need_clients" != false ]]; then
  client_tools="$(runuser -u ci -- env HOME=/home/ci PATH="$job_path" /usr/bin/python3 /usr/local/lib/ci-server/guest_client_probe.py)"
fi
# What the image carries: the base, then each toolchain the profile installed.
tool_versions="$(
  printf 'kernel\t%s\n' "$(uname -r)"
  printf 'runner\t%s\n' "$runner_version"
  printf 'git\t%s\n' "$(git --version)"
  [[ -z "$node_version" ]] || printf 'node\t%s\n' "$(node --version)"
  [[ "$want_pnpm" != true ]] || printf 'pnpm\t%s\n' "$(pnpm --version)"
  if [[ "$want_docker" == true ]]; then
    printf 'docker\t%s\n' "$(docker --version)"
    printf 'buildx\t%s\n' "$(docker buildx version)"
    printf 'compose\t%s\n' "$(docker compose version)"
  fi
)"
jq -Rn --argjson clients "$client_tools" --argjson loopback "$loopback_tools" --arg virtualization "$virtualization" --arg profile "$profile_name" \
  '{instanceType: "virtual-machine", virtualization: $virtualization, profile: $profile}
   + ([inputs | split("\t") | {(.[0]): .[1]}] | add) + $clients + $loopback' <<< "$tool_versions" > /etc/ci-server-image.json
dpkg-query -W > /etc/ci-server-packages.tsv
# The image has never registered a runner, mounted host data, or received auth.
[[ ! -e /opt/runner/.runner && ! -e /opt/runner/.credentials ]]
ln -s /opt/runner /opt/actions-runner
rm -f /root/ci-server-guest-setup.sh
apt-get clean
rm -rf /var/lib/apt/lists/* /root/.cache /root/.local/share/pnpm
truncate -s 0 /etc/machine-id
rm -f /var/lib/systemd/random-seed
# Last, after every apt call above: nothing may have brought snapd back.
assert_no_snapd
