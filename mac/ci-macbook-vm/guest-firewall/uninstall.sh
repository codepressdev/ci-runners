#!/bin/bash
# Run with sudo to remove the Tart guest firewall (pf itself stays enabled).
# cli.mjs install-firewall stages this beside install.sh.
set -uo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
launchctl bootout system/@FIREWALL_LABEL@ 2>/dev/null
/sbin/pfctl -a @FIREWALL_ANCHOR@ -F all 2>/dev/null
rm -f "/Library/LaunchDaemons/@FIREWALL_PLIST@"
rm -rf "@FIREWALL_DIR@"
echo "removed"
