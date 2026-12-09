#!/bin/bash
# Runs inside the Linux golden build VM (cirruslabs/ubuntu 24.04 arm64) as its
# admin user, piped over `tart exec -i <vm> /bin/bash -s`. golden.mjs prepends
# the PIN_* exports from pins.json. Every download is checked against its
# pinned SHA-256.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

fetch() { # url sha256 dest
  curl -fsSL --retry 3 -o "$3" "$1"
  echo "$2  $3" | sha256sum -c - >/dev/null
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Download stall guards, the same values the Linux server guests bake
# (scripts/ci-linux-server/guest-setup.sh bake_network_guards). A GitHub
# fetch on these guests sometimes stops moving bytes and waits out the kernel's
# TCP timeout: actions/checkout's `git fetch --depth=1` hung 10+ min with
# `curl 56 Recv failure: Connection timed out`, then the retry took seconds.
# - git (system gitconfig, so the runner's job steps see it): abort a transfer
#   moving under 1000 B/s for 60 s, so checkout's own retry starts after ~1 min.
# - curl (the runner user's ~/.curlrc): bound connect/TLS to 30 s and apply the
#   same low-speed abort. A job curl that expects a minute of near silence must
#   pass `-q` (skip .curlrc) or its own --speed-time.
# Arguments: the runner user's home, the system gitconfig path, then an
# optional command prefix (sudo) for the gitconfig write.
bake_network_guards() {
  local home="$1" gitconfig="$2"
  shift 2
  printf '%s\n' '# guest-provision-linux.sh bake_network_guards: end stalled downloads instead of waiting minutes.' \
    'connect-timeout = 30' 'speed-limit = 1000' 'speed-time = 60' >"$home/.curlrc"
  chmod 0644 "$home/.curlrc"
  "$@" git config --file "$gitconfig" http.lowSpeedLimit 1000
  "$@" git config --file "$gitconfig" http.lowSpeedTime 60
  "$@" chmod 0644 "$gitconfig"
}

# Grow the root filesystem to the disk size `tart set --disk-size` gave it.
sudo growpart /dev/vda 1 >/dev/null 2>&1 || true
sudo resize2fs /dev/vda1 >/dev/null 2>&1 || true

sudo apt-get update -qq
sudo apt-get install -y -qq build-essential git pkg-config unzip zip xz-utils >/dev/null

sudo mkdir -p /opt/codepress
sudo chown "$(id -u):$(id -g)" /opt/codepress

fetch "$PIN_NODE_URL" "$PIN_NODE_SHA256" "$work/node.tar.gz"
mkdir -p "/opt/codepress/node-v$PIN_NODE_VERSION"
tar -xzf "$work/node.tar.gz" -C "/opt/codepress/node-v$PIN_NODE_VERSION" --strip-components 1
ln -sfn "/opt/codepress/node-v$PIN_NODE_VERSION" /opt/codepress/node

fetch "$PIN_PNPM_URL" "$PIN_PNPM_SHA256" "$work/pnpm.tar.gz"
mkdir -p "/opt/codepress/pnpm-$PIN_PNPM_VERSION"
tar -xzf "$work/pnpm.tar.gz" -C "/opt/codepress/pnpm-$PIN_PNPM_VERSION"
ln -sfn "/opt/codepress/pnpm-$PIN_PNPM_VERSION/pnpm" /opt/codepress/node/bin/pnpm

fetch "$PIN_RUSTUP_URL" "$PIN_RUSTUP_SHA256" "$work/rustup-init"
chmod +x "$work/rustup-init"
"$work/rustup-init" -y --no-modify-path --profile minimal \
  --default-toolchain "$PIN_RUST_TOOLCHAIN" >/dev/null

fetch "$PIN_RUNNER_URL" "$PIN_RUNNER_SHA256" "$work/runner.tar.gz"
rm -rf "$HOME/codepress-runner"
mkdir -p "$HOME/codepress-runner"
tar -xzf "$work/runner.tar.gz" -C "$HOME/codepress-runner"
sudo "$HOME/codepress-runner/bin/installdependencies.sh" >/dev/null

# The single entry point the host controller calls; see guest-provision.sh.
mkdir -p "$HOME/ci"
cat >"$HOME/ci/start-runner" <<'RUNNER'
#!/bin/bash
set -euo pipefail
config=$(head -c 131072)
[[ "$config" =~ ^[A-Za-z0-9+/=]+$ ]] || { echo "invalid_jit_config" >&2; exit 64; }
cd "$HOME/codepress-runner"
exec /usr/bin/env -i \
  HOME="$HOME" USER="$(id -un)" LOGNAME="$(id -un)" SHELL=/bin/bash LANG=C.UTF-8 \
  PATH="/opt/codepress/node/bin:$HOME/.cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
  ACTIONS_RUNNER_INPUT_JITCONFIG="$config" \
  ./run.sh
RUNNER
chmod 755 "$HOME/ci/start-runner"

# After every provisioning download, so only job traffic gets the guards.
bake_network_guards "$HOME" /etc/gitconfig sudo

# Disposable guest: no SSH, no unattended upgrades racing a job for apt.
sudo systemctl disable --now ssh.service ssh.socket >/dev/null 2>&1 || true
sudo systemctl disable --now unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer >/dev/null 2>&1 || true
sudo apt-get clean
# Every clone generates its own machine-id on first boot.
sudo truncate -s 0 /etc/machine-id
sudo rm -f /var/lib/dbus/machine-id

export PATH="/opt/codepress/node/bin:$HOME/.cargo/bin:$PATH"
printf 'node %s\npnpm %s\n%s\n%s\n' "$(node --version)" "$(pnpm --version)" "$(rustc --version)" "$(df -h / | tail -1)"
