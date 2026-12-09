#!/bin/bash
# Run once with sudo (cli.mjs install-firewall prints the hash-checked
# command). Installs the anchor, its apply script and a boot LaunchDaemon as
# root-owned files, loads it now, and prints the active anchor rules.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
src=$(cd "$(dirname "$0")" && pwd)
dest="@FIREWALL_DIR@"
plist="/Library/LaunchDaemons/@FIREWALL_PLIST@"
/sbin/pfctl -nf "$src/tart-guests.pf.conf" -a @FIREWALL_ANCHOR@
install -d -o root -g wheel -m 755 "$dest"
install -o root -g wheel -m 644 "$src/tart-guests.pf.conf" "$dest/tart-guests.pf.conf"
install -o root -g wheel -m 755 "$src/apply.sh" "$dest/apply.sh"
install -o root -g wheel -m 644 "$src/@FIREWALL_PLIST@" "$plist"
launchctl bootout system/@FIREWALL_LABEL@ 2>/dev/null || true
launchctl bootstrap system "$plist"
/bin/sh "$dest/apply.sh"
echo "anchor @FIREWALL_ANCHOR@:"
/sbin/pfctl -a @FIREWALL_ANCHOR@ -s rules
