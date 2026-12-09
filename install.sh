#!/usr/bin/env bash
# One installer for a Linux CI host (Ubuntu 24.04 with KVM): checks the config, makes the CI user, runs bootstrap when
# there is no image yet, then installs fcd, the scheduler, the host caches and the route guard. linux/ci_install.py
# documents every step. Re-running it is safe.
#   sudo ./install.sh --config /etc/acme-ci/config.json
#   ./install.sh --config config.example.json --dry-run [--root DIR]
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
command -v python3 >/dev/null || { echo 'install: python3 is required (apt-get install python3)' >&2; exit 2; }
exec python3 -B "$here/linux/ci_install.py" "$@"
