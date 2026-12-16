#!/usr/bin/env bash
# Installs the CI uplink watch as a root system service and 60 s timer. Merging the source installs nothing.
#   sudo install-uplink-watch.sh install [--start] [--enable] [--config PATH]   copy the script and units, reload systemd
#   sudo install-uplink-watch.sh uninstall [--config PATH]   stop and disable the timer, remove what install wrote
# The names (the library directory, state directory, settings file, title) come from the deployment's config.json:
# --config or CI_RUNNERS_CONFIG, required. install copies uplink_watch.py, ci_names.py and the resolved names
# (names.json) to the library directory (uplink_libdir) and the two units to /etc/systemd/system.
# It enables or starts the timer only on request. Rollback: `systemctl disable --now ci-server-uplink-watch.timer`.
# Check it first, as any user: python3 -I uplink_watch.py run --dry-run
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# A test seam: install under a scratch root with a fake systemctl instead of the real host. Only under it may the
# config be left out, for the default names.
destdir=${UPLINK_WATCH_DESTDIR:-}
systemctl=${UPLINK_WATCH_SYSTEMCTL:-systemctl}
config=${CI_RUNNERS_CONFIG:-}
unit_dir=/etc/systemd/system
usage() { sed -n '3,4p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2; }
[[ ${EUID} -eq 0 || -n $destdir ]] || { echo 'install-uplink-watch: run as root (sudo): it writes system units' >&2; exit 1; }
(( $# >= 1 )) || usage
command=$1
shift
start=0
enable=0
while (( $# )); do
  case $1 in
    --start) [[ $command == install ]] || usage; start=1 ;;
    --enable) [[ $command == install ]] || usage; enable=1 ;;
    --config) (( $# >= 2 )) || usage; config=$2; shift ;;
    *) usage ;;
  esac
  shift
done
[[ $command == install || $command == uninstall ]] || usage
names() { python3 -I "$here/ci_names.py" "$@" ${config:+--config "$config"}; }
if [[ -z $config && -z $destdir ]]; then
  echo 'install-uplink-watch: no config: set CI_RUNNERS_CONFIG or --config to the deployment config.json (it names the paths); nothing changed' >&2
  exit 1
fi
[[ -z $config || -r $config ]] || { echo "install-uplink-watch: the config $config is not readable; nothing changed" >&2; exit 1; }
# Every name is resolved, and both units rendered, before anything is written: a refused config changes nothing.
libdir=$(names get uplink_libdir) || { echo "install-uplink-watch: the config is refused (above); nothing changed" >&2; exit 1; }
state=$(names get uplink_state)
case $command in
  install)
    service=$(names render "$here/ci-server-uplink-watch.service")
    timer=$(names render "$here/ci-server-uplink-watch.timer")
    resolved=$(names json)
    # A syntax check that writes nothing beside the sources (py_compile would write __pycache__ into the package).
    python3 -B -I -c 'import sys; [compile(open(path, "rb").read(), path, "exec") for path in sys.argv[1:]]' \
      "$here/uplink_watch.py" "$here/ci_names.py"
    install -d -m 0755 "$destdir$libdir" "$destdir$unit_dir"
    # The names first: the watch reads them from beside itself.
    install -m 0644 "$here/ci_names.py" "$destdir$libdir/ci_names.py"
    printf '%s\n' "$resolved" > "$destdir$libdir/names.json"
    chmod 0644 "$destdir$libdir/names.json"
    install -m 0755 "$here/uplink_watch.py" "$destdir$libdir/uplink_watch.py"
    printf '%s\n' "$service" | sed "s|@LIBDIR@|$libdir|g" > "$destdir$unit_dir/ci-server-uplink-watch.service"
    chmod 0644 "$destdir$unit_dir/ci-server-uplink-watch.service"
    printf '%s\n' "$timer" > "$destdir$unit_dir/ci-server-uplink-watch.timer"
    chmod 0644 "$destdir$unit_dir/ci-server-uplink-watch.timer"
    "$systemctl" daemon-reload
    if (( enable )); then "$systemctl" enable ci-server-uplink-watch.timer; fi
    if (( start )); then "$systemctl" start ci-server-uplink-watch.timer; fi
    echo "Installed ci-server-uplink-watch; timer started=$start enabled=$enable."
    echo "Watch it: journalctl -u ci-server-uplink-watch.service -f; state: /var/lib/$state/state.json"
    ;;
  uninstall)
    "$systemctl" disable --now ci-server-uplink-watch.timer || true
    rm -f "$destdir$unit_dir/ci-server-uplink-watch.service" "$destdir$unit_dir/ci-server-uplink-watch.timer" \
      "$destdir$libdir/uplink_watch.py" "$destdir$libdir/ci_names.py" "$destdir$libdir/names.json"
    rm -rf -- "$destdir$libdir/__pycache__"  # the watch's import of ci_names.py caches its bytecode there
    rmdir "$destdir$libdir" 2>/dev/null || true
    "$systemctl" daemon-reload
    echo "Removed ci-server-uplink-watch (state kept in /var/lib/$state)."
    ;;
esac
