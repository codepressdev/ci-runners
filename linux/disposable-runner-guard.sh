#!/usr/bin/env bash
# Refuse to run a root CI job anywhere but a disposable runner.
#
# Usage: disposable-runner-guard.sh
#
# Run it as the first step of a job that does things as root, such as creating
# and deleting OS accounts or writing /etc/sudoers.d. Such a job may only run
# where the whole machine is thrown away after the job:
#   - a GitHub-hosted runner (RUNNER_ENVIRONMENT=github-hosted), or
#   - a server Firecracker guest: a single-use VM booted from the image that
#     firecracker_image_builder.py builds (backend "firecracker"). Only that
#     builder writes /etc/ci-firecracker-image.json; no other machine, such as
#     another self-hosted runner or a developer's computer, carries it. The
#     builder runs with UMask=0077, so in the guest the file is 0600 root:root
#     and the job user reads it through its passwordless sudo.
# Every other runner is refused with a non-zero exit before the job does
# anything as root.
#
# CI_FIRECRACKER_IMAGE_MARKER overrides the marker path, for the unit test
# (disposable_runner_guard_test.py) only.
set -euo pipefail

marker="${CI_FIRECRACKER_IMAGE_MARKER:-/etc/ci-firecracker-image.json}"
environment="${RUNNER_ENVIRONMENT:-unset}"

if [[ "$environment" == github-hosted ]]; then
  echo "disposable runner: GitHub-hosted"
  exit 0
fi

backend=""
if [[ -f "$marker" && ! -L "$marker" ]]; then
  if [[ -r "$marker" ]]; then
    contents="$(cat -- "$marker" 2>/dev/null || true)"
  else
    contents="$(sudo -n cat -- "$marker" 2>/dev/null || true)"
  fi
  backend="$(printf '%s' "$contents" | python3 -c 'import json, sys
try:
    value = json.load(sys.stdin).get("backend", "")
except Exception:
    value = ""
print(value if isinstance(value, str) else "")' 2>/dev/null || true)"
fi

if [[ "$backend" == firecracker ]]; then
  echo "disposable runner: server Firecracker guest ($marker, runner '${RUNNER_NAME:-unknown}')"
  exit 0
fi

echo "::error::This job creates OS accounts as root; it runs only on a disposable runner: GitHub-hosted, or a server Firecracker guest carrying $marker (got RUNNER_ENVIRONMENT '$environment', no Firecracker guest marker)."
exit 1
