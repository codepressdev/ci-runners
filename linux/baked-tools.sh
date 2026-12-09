#!/usr/bin/env bash
# Toolchain bake query for CI server VMs (fc-ci-* runners). Answers with its exit status and does nothing else, so a
# job step that asks first and acts second runs exactly as before on any other runner, and on a VM whose image
# predates the bake.
#
#   baked TOOL VERSION   prints where this VM's image keeps TOOL at exactly VERSION and exits 0; exits 1 otherwise
#
# guest-setup.sh writes /opt/ci/baked-tools.json last, so a tool that is only partly there is never listed. A version
# that differs from the one asked for is a miss: the job downloads what it asked for, never the baked one.
set -euo pipefail

case "${1:-}" in
  baked)
    [[ $# == 3 ]] || { echo "usage: baked-tools.sh baked TOOL VERSION" >&2; exit 2; }
    tool="$2" version="$3"
    [[ "${RUNNER_NAME:-}" == fc-ci-* ]] || exit 1
    [[ "$tool" =~ ^[a-z][a-z0-9-]*$ && "$version" =~ ^[0-9A-Za-z][0-9A-Za-z._+-]*$ ]] || exit 1
    manifest="${CI_SERVER_BAKED_TOOLS:-/opt/ci/baked-tools.json}"
    [[ -f "$manifest" ]] || exit 1
    path="$(jq -er --arg key "$tool@$version" 'if .v == 1 then .tools[$key] else empty end | select(type == "string" and length > 0)' "$manifest" 2>/dev/null)" || exit 1
    [[ -e "$path" ]] || exit 1
    printf '%s\n' "$path"
    ;;
  *)
    echo "usage: baked-tools.sh baked TOOL VERSION" >&2
    exit 2
    ;;
esac
