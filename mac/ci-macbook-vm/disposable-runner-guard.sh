#!/usr/bin/env bash
# Refuse to run a root macOS CI job anywhere but a disposable runner.
#
# Usage: disposable-runner-guard.sh [--config <pool.json>]
#
# Run it as the first step of a job that does things as root, such as creating
# and deleting Directory Services accounts or writing /etc/sudoers.d. Such a job
# may only run where the whole machine is thrown away after the job:
#   - a GitHub-hosted runner (RUNNER_ENVIRONMENT=github-hosted), or
#   - a single-use guest of the Mac VM pool (mac/ci-macbook-vm/). The
#     controller names the JIT runner after the clone (<prefix>-c-<16 hex>),
#     sets the guest's hostname to that name, and passes no host directory
#     share. The guest kernel reports kern.hv_vmm_present=1. All four must hold.
#   - a single-use VM of a remote-host pool's macOS class. Only the CI
#     scheduler mints those JIT runners, names them fc-ci-<32 hex vm id>, and
#     hands them only to enrolled hosts, which run each in a throwaway VM. The
#     guest kernel reports kern.hv_vmm_present=1 and no host directory share is
#     mounted. All three must hold; the host sets the guest's hostname, so it is
#     not checked.
# A pool's host runner and any developer Mac fail at least the hypervisor and
# name checks and are refused with a non-zero exit before the job does anything
# as root.
#
# <prefix> is the pool config's runner_name_prefix. The guard runs inside the
# guest, which has no copy of the host's pool config, so it reads the prefix
# from, in this order:
#   1. --config <pool.json>: runner_name_prefix in that JSON file (a file
#      without it means the pool default, ci-vm). Read with plutil, or python3
#      where plutil is absent; with neither, the guard refuses.
#   2. CI_VM_RUNNER_NAME_PREFIX in the environment, for example set from a
#      repository variable.
#   3. ci-vm, the pool's default runner_name_prefix.
# A prefix the pool would refuse (pool.mjs: ^[a-z][a-z0-9-]{0,23}$) is refused.
set -euo pipefail

DEFAULT_PREFIX=ci-vm

refuse() {
  echo "::error::$1"
  exit 1
}

config=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --config)
      [[ $# -ge 2 && -n "$2" ]] || refuse "disposable-runner-guard: --config needs a pool config file"
      config="$2"
      shift 2
      ;;
    --config=*)
      config="${1#--config=}"
      [[ -n "$config" ]] || refuse "disposable-runner-guard: --config needs a pool config file"
      shift
      ;;
    *) refuse "disposable-runner-guard: unknown argument '$1' (usage: disposable-runner-guard.sh [--config <pool.json>])" ;;
  esac
done

# runner_name_prefix from a pool config file, or the default when the file has none. Fails when the file cannot be read.
config_prefix() {
  local file="$1" value
  [[ -f "$file" && -r "$file" ]] || return 1
  if command -v plutil >/dev/null 2>&1; then
    if value="$(plutil -extract runner_name_prefix raw -o - "$file" 2>/dev/null)"; then
      printf '%s' "$value"
      return 0
    fi
    # A file plutil reads without the key: the pool's default. One it cannot read falls through to python3.
    if plutil -lint -s "$file" >/dev/null 2>&1; then
      printf '%s' "$DEFAULT_PREFIX"
      return 0
    fi
  fi
  command -v python3 >/dev/null 2>&1 || return 1
  python3 -I -c '
import json, sys
with open(sys.argv[1]) as f:
    config = json.load(f)
if not isinstance(config, dict):
    sys.exit(1)
value = config.get("runner_name_prefix", sys.argv[2])
sys.stdout.write(value if isinstance(value, str) else json.dumps(value))
' "$file" "$DEFAULT_PREFIX" 2>/dev/null
}

# Sets prefix to the pool's runner_name_prefix, validated; refuses the job when it cannot be read or is not one the
# pool accepts. Not run in a subshell, so its refusal ends the guard.
read_pool_prefix() {
  local value source
  if [[ -n "$config" ]]; then
    source="runner_name_prefix in $config"
    value="$(config_prefix "$config")" \
      || refuse "disposable-runner-guard: cannot read runner_name_prefix from '$config' (needs a readable JSON file, and plutil or python3)"
  elif [[ -n "${CI_VM_RUNNER_NAME_PREFIX:-}" ]]; then
    source="CI_VM_RUNNER_NAME_PREFIX"
    value="$CI_VM_RUNNER_NAME_PREFIX"
  else
    source="the default"
    value="$DEFAULT_PREFIX"
  fi
  [[ "$value" =~ ^[a-z][a-z0-9-]{0,23}$ ]] \
    || refuse "disposable-runner-guard: $source '$value' is not a pool runner_name_prefix (a lower-case letter, then up to 23 lower-case letters, digits or hyphens)"
  prefix="$value"
}

environment="${RUNNER_ENVIRONMENT:-unset}"
name="${RUNNER_NAME:-}"

if [[ "$environment" == github-hosted ]]; then
  echo "disposable runner: GitHub-hosted"
  exit 0
fi

vmm="$(sysctl -n kern.hv_vmm_present 2>/dev/null || true)"
host="$(hostname 2>/dev/null || true)"
host="${host%%.*}"
reasons=()
if [[ "$name" =~ ^fc-ci-[0-9a-f]{32}$ ]]; then
  kind="remote-host pool VM"
else
  kind="Mac VM pool guest"
  read_pool_prefix
  [[ "$name" =~ ^${prefix}-c-[0-9a-f]{16}$ ]] || reasons+=("runner name '${name:-unset}' is not a pool clone (${prefix}-c-<16 hex>) or a remote-host pool runner (fc-ci-<32 hex>)")
  [[ -n "$name" && "$host" == "$name" ]] || reasons+=("hostname '${host:-unreadable}' does not match the runner name")
fi
[[ "$vmm" == 1 ]] || reasons+=("kern.hv_vmm_present is '${vmm:-unreadable}', not 1: not a virtual machine")
[[ ! -e "/Volumes/My Shared Files" ]] || reasons+=("a host directory share is mounted")

if [[ ${#reasons[@]} -eq 0 ]]; then
  echo "disposable runner: $kind ($name)"
  exit 0
fi

echo "::error::This job creates OS accounts as root; it runs only on a disposable runner: GitHub-hosted, a Mac VM pool guest, or a remote-host pool VM (got RUNNER_ENVIRONMENT '$environment'; $(IFS=';'; echo "${reasons[*]}"))."
exit 1
