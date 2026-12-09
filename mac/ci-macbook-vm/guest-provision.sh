#!/bin/bash
# Runs inside the golden build VM as the image's admin user, piped over
# `tart exec -i <vm> /bin/bash -s`. golden.mjs prepends the PIN_* exports from
# pins.json. Every download is checked against its pinned SHA-256.
set -euo pipefail

fetch() { # url sha256 dest
  curl -fsSL --retry 3 -o "$3" "$1"
  echo "$2  $3" | shasum -a 256 -c - >/dev/null
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Command-line tools: the base image ships them (Homebrew requires them).
xcode-select -p >/dev/null

# `tart set --disk-size` (pool.json guest_disk_gib) grows the disk image, not
# the APFS container on it. The base's Tart guest agent (`--run-daemon`)
# grows the boot container on boot and moves the recovery container to the
# end, possibly after the agent already answers exec. Wait for that, and fail
# the build if the container never reaches the disk's end (less the ~6 GB of
# ISC and recovery containers), so a golden never claims space it cannot use.
store=$(diskutil info -plist / | plutil -extract APFSPhysicalStores.0.APFSPhysicalStore raw -o - -)
[[ "$store" =~ ^disk[0-9]+s[0-9]+$ ]] || { echo "apfs_store_unknown: $store" >&2; exit 65; }
size_of() { diskutil info -plist "$1" | plutil -extract TotalSize raw -o - -; }
disk_bytes=$(size_of "${store%s*}")
for attempt in $(seq 1 60); do
  container_bytes=$(size_of "$store")
  (( disk_bytes - container_bytes < 8 * 1024 * 1024 * 1024 )) && break
  (( attempt == 60 )) && { echo "apfs_container_not_grown: $container_bytes of $disk_bytes" >&2; exit 65; }
  sleep 2
done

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

# The single entry point the host controller calls. It reads the one-use JIT
# config from stdin and hands it to the runner through the environment, so it
# never appears in argv or on disk. The runner exits after its one job.
mkdir -p "$HOME/ci"
cat >"$HOME/ci/start-runner" <<'EOF'
#!/bin/bash
set -euo pipefail
config=$(head -c 131072)
[[ "$config" =~ ^[A-Za-z0-9+/=]+$ ]] || { echo "invalid_jit_config" >&2; exit 64; }
cd "$HOME/codepress-runner"
exec /usr/bin/env -i \
  HOME="$HOME" USER="$(id -un)" LOGNAME="$(id -un)" SHELL=/bin/zsh LANG=en_US.UTF-8 \
  PATH="/opt/codepress/node/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
  ACTIONS_RUNNER_INPUT_JITCONFIG="$config" \
  ./run.sh
EOF
chmod 755 "$HOME/ci/start-runner"

# The controller uses only the Tart guest agent; nothing needs SSH.
sudo launchctl disable system/com.openssh.sshd || true
sudo launchctl bootout system/com.openssh.sshd 2>/dev/null || true
# No background updates inside a disposable guest.
sudo softwareupdate --schedule off >/dev/null 2>&1 || true

# The host's guest firewall drops all guest IPv6, but vmnet still gives the
# guest an IPv6 default route. A client that races both families can take the
# dead path: Zig's parallel package fetch in the Ghostty build then fails with
# TlsInitializationFailed. Turn IPv6 off on every network service so
# clients only see IPv4. Clones keep this setting.
while IFS= read -r service; do
  sudo networksetup -setv6off "${service#\*}"
  networksetup -getinfo "${service#\*}" | grep -qx "IPv6: Off" ||
    { echo "guest_ipv6_not_off: $service" >&2; exit 65; }
done < <(networksetup -listallnetworkservices | tail -n +2)

export PATH="/opt/codepress/node/bin:$HOME/.cargo/bin:$PATH"
printf 'node %s\npnpm %s\n%s\n' "$(node --version)" "$(pnpm --version)" "$(rustc --version)"
df -h / | tail -1
