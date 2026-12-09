#!/bin/sh
# Enable pf if needed and (re)load the Tart guest anchor. Run as root by the
# @FIREWALL_LABEL@ LaunchDaemon at boot and every 5 minutes,
# so a ruleset reload that drops the anchor, or a new host address for
# `self`, is picked up. On success it touches `applied`, which the pool
# controller can require to be fresh (guest_firewall_max_age_seconds).
# cli.mjs install-firewall fills in the names from the pool config.
set -eu
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
here="@FIREWALL_DIR@"
/sbin/pfctl -s info 2>/dev/null | grep -q '^Status: Enabled' || /sbin/pfctl -E >/dev/null 2>&1
/sbin/pfctl -q -a @FIREWALL_ANCHOR@ -f "$here/tart-guests.pf.conf"
/sbin/pfctl -a @FIREWALL_ANCHOR@ -s rules 2>/dev/null | grep -q '^block drop in quick on bridge100' \
  && /usr/bin/touch "$here/applied" && /bin/chmod 644 "$here/applied"
