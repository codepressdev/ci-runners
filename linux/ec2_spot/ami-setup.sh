#!/usr/bin/env bash
# Runs only on the EC2 image builder instance that build_ami.py launches, as root, from its user data; never on a
# controller or a runner. It turns a fresh Ubuntu 24.04 instance into the image the ec2_spot provider's instances boot
# from: the job user, the toolchain profile's apt packages, Node, pnpm and Docker (image_profile.py), then the profile's
# bake.sh, the pinned Actions runner, the instance agent and its unit, the profile's prepull images and its readiness.
# It names no architecture itself: build.json's `arch_names` (build_ami.py --arch) gives the kernel's, Debian's and the
# downloads' names, checked against `uname -m` and `dpkg --print-architecture`, and its pins are that arch's.
# Usage: ami-setup.sh PAYLOAD_DIR   (the unpacked user data payload: build.json, agent.py, ci-spot-agent.service and
# the profile's files under inputs/, with profile.json and bake.sh under inputs/profile/)
# On failure it writes the step that failed to PAYLOAD_DIR/failed-step; the user data names it in the console marker.
set -Eeuo pipefail
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
payload="$(cd "$1" && pwd)"
step=start
# EXIT, not ERR: a bake.sh that calls `exit 1` fires no ERR trap.
trap 'status=$?; ((status == 0)) || printf "%s\n" "$step" > "$payload/failed-step"' EXIT

step=os
# shellcheck source=/dev/null
source /etc/os-release
[[ "$EUID" == 0 && "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] \
  || { echo 'ami-setup: needs root on an Ubuntu 24.04 instance' >&2; false; }

# One value of build.json or the profile by its dotted key: a string or number as it is, a boolean as true/false, a
# list one item per line, null or a missing key as nothing.
json_value() {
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
' "$1" "$2"
}
json_list() {
  local value
  value="$(json_value "$2" "$3")"
  IFS=$'\n' read -r -d '' -a "$1" <<< "$value" || true
}
build_json="$payload/build.json"
staged_inputs="$payload/inputs"
profile_json="$staged_inputs/profile/profile.json"
profile_name="$(json_value "$profile_json" name)"
job_user="$(json_value "$build_json" job_user)"
runner_dir="$(json_value "$build_json" runner_dir)"
architecture="$(json_value "$build_json" architecture)"
uname_arch="$(json_value "$build_json" arch_names.uname)"
deb_arch="$(json_value "$build_json" arch_names.deb)"
download_arch="$(json_value "$build_json" arch_names.download)"
agent_path="$(json_value "$build_json" agent_path)"
runner_version="$(json_value "$build_json" runner.version)"
runner_sha="$(json_value "$build_json" runner.sha256)"
pnpm_version="$(json_value "$build_json" pnpm.version)"
pnpm_sha="$(json_value "$build_json" pnpm.sha256)"
want_docker="$(json_value "$profile_json" toolchains.docker)"
want_pnpm="$(json_value "$profile_json" toolchains.pnpm)"
need_docker="$(json_value "$profile_json" readiness.docker)"
need_pnpm="$(json_value "$profile_json" readiness.pnpm)"
need_clients="$(json_value "$profile_json" readiness.clients)"  # empty (absent) means true
# The Node pin of this arch, which build_ami.py resolved from the profile (toolchains.node).
node_version="$(json_value "$build_json" node.version)"
node_sha="$(json_value "$build_json" node.sha256)"
profile_apt=() prepull_images=()
json_list profile_apt "$profile_json" toolchains.apt
json_list prepull_images "$profile_json" prepull_images
# The instance is of the arch the build was planned for: the base image's, which build_ami.py checked.
[[ -n "$uname_arch" && "$(uname -m)" == "$uname_arch" && "$(dpkg --print-architecture)" == "$deb_arch" ]] \
  || { echo "ami-setup: needs a $architecture instance ($uname_arch, $deb_arch)" >&2; false; }
[[ "$download_arch" =~ ^[a-z0-9_]+$ ]] || false
[[ "$runner_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$runner_sha" =~ ^[a-f0-9]{64}$ ]] || false
[[ -z "$node_version" || "$node_sha" =~ ^[a-f0-9]{64}$ ]] || false
[[ "$want_pnpm" != true || ( "$pnpm_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$pnpm_sha" =~ ^[a-f0-9]{64}$ ) ]] || false
echo "ami-setup: profile $profile_name on $architecture (docker=$want_docker pnpm=$want_pnpm node=${node_version:-none})"

scratch="$(mktemp -d /tmp/ci-runners-ami.XXXXXX)"
chmod 0755 "$scratch"
cd "$scratch"
download() { curl --fail --location --silent --show-error --retry 5 --retry-all-errors "$1" -o "$2"; printf '%s  %s\n' "$3" "$2" | sha256sum --check --strict; }

step=apt
# Ubuntu's automatic upgrades start at first boot and hold apt's lock; stop them for the build and in the image (a
# single-use runner instance has no use for them), and wait for any lock they still hold.
systemctl disable --now apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service > /dev/null 2>&1 || true
apt_get() { apt-get -o DPkg::Lock::Timeout=600 "$@"; }
mkdir -p /etc/needrestart/conf.d
printf '%s\n' '# ci-runners: list only; never restart services after apt (ami-setup.sh).' "\$nrconf{restart} = 'l';" \
  > /etc/needrestart/conf.d/90-ci-runners-list-only.conf
apt_get update
# What the runner, the agent (python3, iptables) and the downloads below need.
apt_get install -y --no-install-recommends ca-certificates curl gnupg sudo git git-lfs jq unzip zip xz-utils \
  python3 iptables iproute2 openssh-client
if ((${#profile_apt[@]})); then
  apt_get install -y --no-install-recommends "${profile_apt[@]}"
fi

step=job-user
# The unprivileged user the agent runs the runner as. No sudo here: a profile that wants it adds it in bake.sh.
id -u "$job_user" > /dev/null 2>&1 || useradd --create-home --shell /bin/bash "$job_user"

step=node
if [[ -n "$node_version" ]]; then
  # The official Linux builds link libatomic.so.1, which a profile without a compiler toolchain does not pull in.
  apt_get install -y --no-install-recommends libatomic1
  download "https://nodejs.org/dist/v$node_version/node-v$node_version-linux-$download_arch.tar.xz" "node-$node_version.tar.xz" "$node_sha"
  tar -xJf "node-$node_version.tar.xz" --strip-components=1 -C /usr/local
  [[ "$(node --version)" == "v$node_version" ]]
fi

step=pnpm
if [[ "$want_pnpm" == true ]]; then
  download "https://github.com/pnpm/pnpm/releases/download/v$pnpm_version/pnpm-linux-$download_arch.tar.gz" pnpm.tar.gz "$pnpm_sha"
  install -d /opt/pnpm
  tar -xzf pnpm.tar.gz -C /opt/pnpm
  ln -sfn /opt/pnpm/pnpm /usr/local/bin/pnpm
  [[ "$(pnpm --version)" == "$pnpm_version" ]]
fi

step=docker
if [[ "$want_docker" == true ]]; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $VERSION_CODENAME
Components: stable
Architectures: $deb_arch
Signed-By: /etc/apt/keyrings/docker.asc
EOF
  apt_get update
  apt_get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  usermod --append --groups docker "$job_user"
  systemctl enable docker.service containerd.service
  systemctl start docker.service
fi

step=bake
# The profile's own bake, sourced: every function and variable above is available to it (staged_inputs, job_user,
# runner_dir, node_version, pnpm_version, deb_arch, download_arch, download, apt_get).
# shellcheck source=/dev/null
source "$staged_inputs/profile/bake.sh"
cd "$scratch"

step=runner
download "https://github.com/actions/runner/releases/download/v$runner_version/actions-runner-linux-$download_arch-$runner_version.tar.gz" runner.tar.gz "$runner_sha"
install -d -o "$job_user" -g "$job_user" "$runner_dir"
tar -xzf runner.tar.gz -C "$runner_dir"
chown -R "$job_user:$job_user" "$runner_dir"
"$runner_dir/bin/installdependencies.sh"

step=agent
# The agent and its unit, enabled but not started: it runs at the first boot of an instance launched from the image.
install -d -m 0755 "$(dirname "$agent_path")"
install -m 0755 "$payload/agent.py" "$agent_path"
install -m 0644 "$payload/ci-spot-agent.service" /etc/systemd/system/ci-spot-agent.service
systemctl daemon-reload
systemctl enable ci-spot-agent.service

step=prepull
# Service-container images the profile lists, by tag, for this arch. A tag that does not pull is left out ("not baked")
# and the build goes on: a job naming it pulls it as before.
for tag in "${prepull_images[@]}"; do
  if docker pull --quiet --platform "linux/$deb_arch" "$tag" > /dev/null; then
    echo "ami-setup: baked $tag"
  else
    echo "ami-setup: $tag did not pull; not baked" >&2
  fi
done

step=readiness
if [[ "$need_docker" == true ]]; then
  runuser -u "$job_user" -- docker info --format '{{.ServerVersion}}'
fi
if [[ "$need_pnpm" == true ]]; then
  [[ "$(runuser -u "$job_user" -- pnpm --version)" == "$pnpm_version" ]]
fi
if [[ "$need_clients" != false ]]; then
  for tool in psql pg_isready gh; do
    runuser -u "$job_user" -- bash -lc "command -v $tool" > /dev/null || { echo "ami-setup: $tool is missing" >&2; false; }
  done
fi
[[ -x "$runner_dir/run.sh" && -x "$agent_path" ]]
systemctl is-enabled ci-spot-agent.service > /dev/null

step=record
install -m 0644 "$build_json" /etc/ci-runners-image.json

step=clean
# The package lists stay: a job's `apt-get install` works without an update first.
apt-get clean
rm -rf "$scratch"
# A new machine id at each instance's first boot, not the builder's in every instance.
truncate -s 0 /etc/machine-id
rm -f /var/lib/dbus/machine-id
step=done
echo "ami-setup: done"
