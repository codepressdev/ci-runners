#!/usr/bin/env bash
# Root explicitly builds a new native image; serving assets remain untouched.
set -euo pipefail
exec python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/firecracker_image.py" "$@"
