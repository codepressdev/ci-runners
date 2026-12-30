#!/usr/bin/env bash
# Installs the CI scheduler as a user service of the CI user: no root.
# Merging the source installs nothing. This copies scheduler.py, github_app.py,
# status_page.py, host_samples.py, live_resources.py, dynamic_admission.py,
# placement.py, router_oidc.py, ci_classes.py, ci_runtime_config.py, ci_names.py, capacity.py,
# providers.py, reclaim_retry.py, maintenance_hold.py, host_settings.py, scheduler_recover.py and route_guard.py (its
# stall rule, for /health; the guard itself runs from <root>/guard/bin, install-route-guard.sh), and the ec2_spot
# provider plugin's runtime modules (ec2_spot/__init__.py, provider.py, vcpu_pool.py and aws.py; not its tests, fake_ec2.py, the
# image builder or the instance agent), under <root>/sched/bin, and writes the unit and its recovery timer
# (ci-server-scheduler-recover.timer, which starts a scheduler its start limit left failed again after a cool-down);
# it starts or enables the two only on request.
#   install-scheduler.sh [--start] [--enable] [--config PATH]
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
    --config) (( $# >= 2 )) || { echo "usage: install-scheduler.sh [--start] [--enable] [--config PATH]" >&2; exit 2; }; config=$2; shift ;;
    *) echo "usage: install-scheduler.sh [--start] [--enable] [--config PATH]" >&2; exit 2 ;;
  esac
  shift
done
[[ -f $root/config.json ]] || { echo "missing $root/config.json (repositories, github_app, webhook)" >&2; exit 1; }
[[ -r $config ]] || { echo "install-scheduler: the config $config is not readable (set CI_RUNNERS_CONFIG or --config)" >&2; exit 1; }
[[ -S ${FCD_SOCKET:-/run/fcd.sock} ]] || echo "warning: fcd is not listening; install-fcd.sh comes first" >&2
# The names are checked (and the unit rendered) before anything is replaced: a refused config installs nothing.
unit=$(python3 -I "$here/ci_names.py" render "$here/ci-server-scheduler.service" --config "$config") \
  || { echo "install-scheduler: $config is refused (above); nothing installed" >&2; exit 1; }
recover_unit=$(python3 -I "$here/ci_names.py" render "$here/ci-server-scheduler-recover.service" --config "$config") \
  || { echo "install-scheduler: $config is refused (above); nothing installed" >&2; exit 1; }
recover_timer=$(python3 -I "$here/ci_names.py" render "$here/ci-server-scheduler-recover.timer" --config "$config") \
  || { echo "install-scheduler: $config is refused (above); nothing installed" >&2; exit 1; }
# A syntax check that writes nothing: py_compile writes __pycache__ beside the sources, which a package checkout the
# CI user cannot write to (root's /opt/ci-runners) refuses.
python3 -B -I -c 'import sys; [compile(open(path, "rb").read(), path, "exec") for path in sys.argv[1:]]' \
  "$here/scheduler.py" "$here/github_app.py" "$here/status_page.py" "$here/host_samples.py" "$here/live_resources.py" "$here/dynamic_admission.py" "$here/placement.py" "$here/router_oidc.py" "$here/ci_classes.py" "$here/ci_runtime_config.py" "$here/ci_names.py" "$here/capacity.py" "$here/providers.py" "$here/reclaim_retry.py" "$here/maintenance_hold.py" "$here/host_settings.py" "$here/scheduler_recover.py" "$here/route_guard.py" \
  "$here/ec2_spot/__init__.py" "$here/ec2_spot/provider.py" "$here/ec2_spot/vcpu_pool.py" "$here/ec2_spot/aws.py"
install -d -m 0700 "$root/sched" "$root/sched/bin" "$root/sched/bin/ec2_spot"
# New modules first: a restart mid-install must never load a module whose import is not there yet.
install -m 0644 "$here/ci_names.py" "$root/sched/bin/ci_names.py"
install -m 0644 "$here/ci_classes.py" "$root/sched/bin/ci_classes.py"
install -m 0644 "$here/host_settings.py" "$root/sched/bin/host_settings.py"
install -m 0644 "$here/ci_runtime_config.py" "$root/sched/bin/ci_runtime_config.py"
install -m 0644 "$here/capacity.py" "$root/sched/bin/capacity.py"
install -m 0644 "$here/providers.py" "$root/sched/bin/providers.py"
install -m 0644 "$here/reclaim_retry.py" "$root/sched/bin/reclaim_retry.py"
# The ec2_spot plugin (docs/ec2-spot.md), importable from beside the scheduler by its own `module` entry and by a
# deployment's override module (`from ec2_spot.provider import Ec2SpotFleet`). Its package file last.
install -m 0644 "$here/ec2_spot/aws.py" "$root/sched/bin/ec2_spot/aws.py"
install -m 0644 "$here/ec2_spot/vcpu_pool.py" "$root/sched/bin/ec2_spot/vcpu_pool.py"
install -m 0644 "$here/ec2_spot/provider.py" "$root/sched/bin/ec2_spot/provider.py"
install -m 0644 "$here/ec2_spot/__init__.py" "$root/sched/bin/ec2_spot/__init__.py"
install -m 0644 "$here/github_app.py" "$root/sched/bin/github_app.py"
install -m 0644 "$here/status_page.py" "$root/sched/bin/status_page.py"
install -m 0644 "$here/host_samples.py" "$root/sched/bin/host_samples.py"
install -m 0644 "$here/live_resources.py" "$root/sched/bin/live_resources.py"
install -m 0644 "$here/dynamic_admission.py" "$root/sched/bin/dynamic_admission.py"
install -m 0644 "$here/placement.py" "$root/sched/bin/placement.py"
install -m 0644 "$here/router_oidc.py" "$root/sched/bin/router_oidc.py"
install -m 0644 "$here/maintenance_hold.py" "$root/sched/bin/maintenance_hold.py"
install -m 0644 "$here/route_guard.py" "$root/sched/bin/route_guard.py"
install -m 0755 "$here/scheduler_recover.py" "$root/sched/bin/scheduler_recover.py"
install -m 0755 "$here/scheduler.py" "$root/sched/bin/scheduler.py"
unit_dir=$HOME/.config/systemd/user
install -d -m 0755 "$unit_dir"
printf '%s\n' "$unit" | sed "s|@ROOT@|$root|g" > "$unit_dir/ci-server-scheduler.service"
printf '%s\n' "$recover_unit" | sed "s|@ROOT@|$root|g" > "$unit_dir/ci-server-scheduler-recover.service"
printf '%s\n' "$recover_timer" > "$unit_dir/ci-server-scheduler-recover.timer"
systemctl --user daemon-reload
if (( enable )); then systemctl --user enable ci-server-scheduler.service ci-server-scheduler-recover.timer; fi
if (( start )); then
  systemctl --user restart ci-server-scheduler.service
  systemctl --user start ci-server-scheduler-recover.timer
fi
echo "Installed ci-server-scheduler under $root/sched; started=$start enabled=$enable."
# The git mirror loads its own copy of ci_runtime_config.py, which root's hostcache/install-hostcache.sh installs. This
# installer runs as the CI user and cannot replace it (nor restart the mirror's system unit), so it says when the copies
# differ: a stale copy once refused a newer config.json and kept the mirror down unseen. /status shows it too. The
# directory is the config's `hostcache_libexec` (ci_names.py); install.sh runs install-hostcache.sh right after this.
hostcache_libexec=${HOSTCACHE_LIBEXEC:-$(python3 -I "$here/ci_names.py" get hostcache_libexec --config "$config")}
if [[ -f $hostcache_libexec/ci_runtime_config.py ]] && ! cmp -s "$here/ci_runtime_config.py" "$hostcache_libexec/ci_runtime_config.py"; then
  echo "warning: the git mirror's $hostcache_libexec/ci_runtime_config.py differs from the one just installed; as root, run: bash $here/hostcache/install-hostcache.sh" >&2
fi
