#!/usr/bin/env bash
# Installs the CI route guard as a user service of the CI user: no root.
# Merging the source installs nothing. This copies route_guard.py, github_app.py, ci_runtime_config.py, ci_names.py
# and ci_classes.py under <root>/guard/bin and writes the unit; it starts or enables only on request.
# The guard does nothing until route_guard.enabled is true in <root>/config.json.
#   install-route-guard.sh [--start] [--enable] [--config PATH]
# The names (slice, title) come from the deployment's config.json: --config, else CI_RUNNERS_CONFIG, else
# <root>/config.json. <root> is CI_SERVER_ROOT, else ~/ci-server.
set -euo pipefail
[[ ${EUID} -ne 0 ]] || { echo 'run as the CI user, not root' >&2; exit 1; }
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=${CI_SERVER_ROOT:-$HOME/ci-server}
config=${CI_RUNNERS_CONFIG:-$root/config.json}
start=0
enable=0
while (( $# )); do
  case $1 in
    --start) start=1 ;;
    --enable) enable=1 ;;
    --config) (( $# >= 2 )) || { echo "usage: install-route-guard.sh [--start] [--enable] [--config PATH]" >&2; exit 2; }; config=$2; shift ;;
    *) echo "usage: install-route-guard.sh [--start] [--enable] [--config PATH]" >&2; exit 2 ;;
  esac
  shift
done
[[ -f $root/config.json ]] || { echo "missing $root/config.json (repositories, github_app, webhook)" >&2; exit 1; }
[[ -r $config ]] || { echo "install-route-guard: the config $config is not readable (set CI_RUNNERS_CONFIG or --config)" >&2; exit 1; }
# The names are checked (and the unit rendered) before anything is replaced: a refused config installs nothing.
unit=$(python3 -I "$here/ci_names.py" render "$here/ci-server-route-guard.service" --config "$config") \
  || { echo "install-route-guard: $config is refused (above); nothing installed" >&2; exit 1; }
# A syntax check that writes nothing: py_compile writes __pycache__ beside the sources, which a package checkout the
# CI user cannot write to (root's /opt/ci-runners) refuses.
python3 -B -I -c 'import sys; [compile(open(path, "rb").read(), path, "exec") for path in sys.argv[1:]]' \
  "$here/route_guard.py" "$here/maintenance_hold.py" "$here/github_app.py" "$here/ci_runtime_config.py" "$here/ci_classes.py" "$here/ci_names.py"
# The guard refuses to start on a config it refuses: say so now, with the loader's named error, before anything is replaced.
python3 -B -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import route_guard; route_guard.load_config(sys.argv[2], root=sys.argv[3])' \
  "$here" "$root/config.json" "$root" || { echo "route guard: $root/config.json is refused (above); nothing installed" >&2; exit 1; }
install -d -m 0700 "$root/guard" "$root/guard/bin"
# New modules first: a restart mid-install must never load a module whose import is not there yet.
install -m 0644 "$here/ci_names.py" "$root/guard/bin/ci_names.py"
install -m 0644 "$here/ci_runtime_config.py" "$root/guard/bin/ci_runtime_config.py"
install -m 0644 "$here/ci_classes.py" "$root/guard/bin/ci_classes.py"
install -m 0644 "$here/github_app.py" "$root/guard/bin/github_app.py"
install -m 0755 "$here/route_guard.py" "$root/guard/bin/route_guard.py"
install -m 0644 "$here/maintenance_hold.py" "$root/guard/bin/maintenance_hold.py"
install -m 0755 "$here/ci-maint" "$root/guard/bin/ci-maint"
unit_dir=$HOME/.config/systemd/user
install -d -m 0755 "$unit_dir"
printf '%s\n' "$unit" | sed "s|@ROOT@|$root|g" > "$unit_dir/ci-server-route-guard.service"
systemctl --user daemon-reload
if (( enable )); then systemctl --user enable ci-server-route-guard.service; fi
if (( start )); then systemctl --user restart ci-server-route-guard.service; fi
echo "Installed ci-server-route-guard under $root/guard; started=$start enabled=$enable."
echo "It changes nothing until route_guard.enabled is true in $root/config.json."
