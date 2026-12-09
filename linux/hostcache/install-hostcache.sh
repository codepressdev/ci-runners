#!/usr/bin/env bash
# Root operator installation of the CI host-local services (git mirror on :8801, Actions cache on :8802, npm
# registry cache on :8803, Turborepo remote cache on :8804, all on the loopback alias 172.31.250.1 that fcd opens to the VMs;
# FCD_HOST_SERVICE_PORTS in fcd's settings file must list every port). Nothing in the repository installs
# or runs this. Re-running is safe: it replaces the code and restarts the services; the data is kept.
#   sudo CI_RUNNERS_CONFIG=<the deployment's config.json> bash linux/hostcache/install-hostcache.sh
# The names (the CI user, the libexec directory, the settings file, the unit's title) come from that config.json
# (name_prefix, names; ci_names.py), which is required. The resolved names are written beside the installed services as
# names.json, with ci_names.py; the services read them from there.
#
# Settings live in the settings file (hostcache_env_file, /etc/default/<prefix>-hostcache; created with defaults,
# never overwritten), for example:
#   HOSTCACHE_GITHUB_APP_CONFIG=<root>/config.json   # required: the mirror's GitHub App, and the repositories it mirrors
#   HOSTCACHE_CACHE_MAX_GIB=150
#   HOSTCACHE_TURBO_MAX_GIB=50
# HOSTCACHE_SEED=<dir> copies <dir>/{git,cache,proxy,turbo} into the data directory first (warm start; only into
# directories that are still empty).
# Roll back one service by stopping its unit (for Turbo: systemctl disable --now ci-hostcache@turbo; guests that start afterwards probe
# the port, get no answer and keep Turbo's own configuration). Roll back all: systemctl disable --now ci-hostcache@gitmirror
# ci-hostcache@actions_cache ci-hostcache@cacheproxy ci-hostcache@turbo; rm the unit and the libexec directory
# (hostcache_libexec); guests then use GitHub directly (they probe the services at job start).
set -euo pipefail
[[ ${EUID} -eq 0 ]] || { echo 'install-hostcache: root operator required' >&2; exit 1; }
die() { echo "install-hostcache: $*" >&2; exit 1; }

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# The names first: every other default below is one of them.
config=${CI_RUNNERS_CONFIG:-}
[[ -n $config ]] || die 'CI_RUNNERS_CONFIG must name the deployment config.json (it names the user and paths); nothing changed'
[[ -r $config ]] || die "the config $config (CI_RUNNERS_CONFIG) is not readable; nothing changed"
[[ -f $src/../ci_names.py ]] || die 'ci_names.py not found next to the hostcache directory'
names() { python3 -I "$src/../ci_names.py" "$@" --config "$config"; }
names_json=$(names json) || die "the config $config is refused (above); nothing changed"
unit_text=$(names render "$src/ci-hostcache@.service") || die 'cannot render ci-hostcache@.service (above); nothing changed'
fields=$(python3 -I -c 'import json, sys; names = json.loads(sys.argv[1]); print("\n".join(names[f] for f in sys.argv[2:]))' \
  "$names_json" hostcache_libexec hostcache_env_file user root)
{ read -r libexec; read -r settings; read -r name_user; read -r name_root; } <<<"$fields"
data=/var/lib/ci-hostcache  # the services default to <data>/git and <data>/cache; the unit lets them write only here
user=${HOSTCACHE_USER:-$name_user}
for tool in python3 git systemctl ip install curl ss; do command -v "$tool" >/dev/null || die "missing command: $tool"; done
id -u "$user" >/dev/null || die "user $user does not exist"
python3 -I -c 'import sqlite3, ssl' || die 'python3 needs sqlite3'
[[ -f $src/../github_app.py ]] || die 'github_app.py not found next to the hostcache directory'
[[ -f $src/../ci_runtime_config.py ]] || die 'ci_runtime_config.py not found next to the hostcache directory'

# The git mirror fetches only with the CI GitHub App's token and refuses to start without it. The settings file
# names the App config (HOSTCACHE_GITHUB_APP_CONFIG); when it does not, the installer adds the pool's config.json,
# but only after checking that file has a github_app block, and before replacing anything, so a host it cannot set
# up keeps its running mirror.
app_config=$name_root/config.json
add_app_config=no
if [[ -e $settings ]]; then
  configured=$(sed -n 's/^HOSTCACHE_GITHUB_APP_CONFIG=//p' "$settings" | tail -n 1 | tr -d "\"'")
  if [[ -n $configured ]]; then app_config=$configured; else add_app_config=yes; fi
fi
python3 -I -c 'import json, sys; app = json.load(open(sys.argv[1])).get("github_app") or {}; sys.exit(0 if app.get("app_id") and app.get("private_key_path") else 1)' "$app_config" \
  || die "$app_config has no github_app block (app_id, private_key_path): the git mirror would refuse to start; set HOSTCACHE_GITHUB_APP_CONFIG in $settings to a config.json that has one"
# Nor is there a default repository: unless the settings file names them (HOSTCACHE_GIT_REPOS), that config.json must
# list the repositories the mirror serves.
if [[ ! -e $settings ]] || ! grep -q '^HOSTCACHE_GIT_REPOS=' "$settings"; then
  python3 -I -c 'import json, sys; raw = json.load(open(sys.argv[1])); sys.exit(0 if raw.get("repositories") or (raw.get("git_mirror") or {}).get("repositories") else 1)' "$app_config" \
    || die "$app_config lists no repositories: the git mirror would refuse to start; list them there (repositories) or set HOSTCACHE_GIT_REPOS in $settings"
fi
if [[ $add_app_config == yes ]]; then
  [[ -z $(tail -c 1 "$settings") ]] || echo >> "$settings"  # keep the last line whole
  printf 'HOSTCACHE_GITHUB_APP_CONFIG=%s\n' "$app_config" >> "$settings"
  echo "install-hostcache: added HOSTCACHE_GITHUB_APP_CONFIG=$app_config to $settings (the git mirror's GitHub App)"
fi

install -d -m 0755 "$libexec"
# The names first: the services read them from beside themselves.
install -m 0644 "$src/../ci_names.py" "$libexec/"
printf '%s\n' "$names_json" > "$libexec/names.json.tmp"
chmod 0644 "$libexec/names.json.tmp"
mv -f -- "$libexec/names.json.tmp" "$libexec/names.json"
install -m 0644 "$src/gitmirror.py" "$src/actions_cache.py" "$src/cacheproxy.py" "$src/../github_app.py" "$src/../ci_runtime_config.py" "$libexec/"
# the unit runs <instance>.py: ci-hostcache@turbo. It imports gitmirror.py from this directory (the caller lookup).
install -T -m 0644 "$src/turbo_cache.py" "$libexec/turbo.py"
install -d -o "$user" -g "$user" -m 0750 "$data" "$data/git" "$data/cache" "$data/proxy" "$data/turbo"
if [[ -n ${HOSTCACHE_SEED:-} ]]; then
  for part in git cache proxy turbo; do
    if [[ -d $HOSTCACHE_SEED/$part && -z $(ls -A "$data/$part") ]]; then
      cp -a --reflink=auto "$HOSTCACHE_SEED/$part/." "$data/$part/"
      chown -R "$user:$user" "$data/$part"
    fi
  done
fi
[[ -e $settings ]] || printf 'HOSTCACHE_GITHUB_APP_CONFIG=%s\nHOSTCACHE_CACHE_MAX_GIB=100\nHOSTCACHE_PROXY_MAX_GIB=60\nHOSTCACHE_TURBO_MAX_GIB=50\n' "$app_config" > "$settings"
printf '%s\n' "$unit_text" > /etc/systemd/system/ci-hostcache@.service
chmod 0644 /etc/systemd/system/ci-hostcache@.service
systemctl daemon-reload
# An instance started by hand (the same scripts) holds the port: stop it so the unit can take over.
managed=" $(systemctl show -p MainPID --value ci-hostcache@gitmirror ci-hostcache@actions_cache ci-hostcache@cacheproxy ci-hostcache@turbo 2>/dev/null | tr '\n' ' ') "
for port in 8801 8802 8803 8804; do
  for pid in $(ss -H -ltnp "sport = :$port" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u); do
    if [[ $managed != *" $pid "* ]] && tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -Eq 'hostcache/(gitmirror|actions_cache|cacheproxy|turbo_cache)\.py'; then
      echo "install-hostcache: stopping the hand-started instance on :$port (pid $pid)"
      kill "$pid" || true
    fi
  done
done
sleep 1
# One service at a time: a restart drains that service's requests in flight (up to HOSTCACHE_DRAIN_SECONDS) and the
# next waits until it answers again, so guests lose at most one service at once and fall back to GitHub for it.
# A service that does not answer stops the installer before it restarts the next one, so one broken restart never
# takes the other services down with it.
for service_port in gitmirror:8801 actions_cache:8802 cacheproxy:8803 turbo:8804; do
  service=${service_port%%:*}
  systemctl enable "ci-hostcache@$service.service"
  started=$SECONDS
  systemctl restart "ci-hostcache@$service.service"
  drained=$((SECONDS - started))
  answered=no
  for _ in $(seq 1 30); do
    if curl -fsS -m 2 "http://172.31.250.1:${service_port#*:}/healthz" >/dev/null 2>&1; then answered=yes; break; fi
    sleep 1
  done
  if [[ $answered != yes ]]; then
    systemctl --no-pager status "ci-hostcache@$service.service" >&2 || true
    die "ci-hostcache@$service NOT answering after $((SECONDS - started))s on 172.31.250.1:${service_port#*:}; stopped before restarting the remaining services (see journalctl -u ci-hostcache@$service)"
  fi
  echo "install-hostcache: restarted ci-hostcache@$service (stop and drain ${drained}s, answering after $((SECONDS - started))s)"
done
for _ in $(seq 1 30); do
  if curl -fsS -m 2 http://172.31.250.1:8801/healthz >/dev/null 2>&1 && curl -fsS -m 2 http://172.31.250.1:8802/healthz >/dev/null 2>&1 && curl -fsS -m 2 http://172.31.250.1:8803/healthz >/dev/null 2>&1 && curl -fsS -m 2 http://172.31.250.1:8804/healthz >/dev/null 2>&1; then
    echo 'install-hostcache: all four services answer'
    exit 0
  fi
  sleep 1
done
systemctl --no-pager status ci-hostcache@gitmirror.service ci-hostcache@actions_cache.service ci-hostcache@cacheproxy.service ci-hostcache@turbo.service >&2 || true
die 'a service does not answer on 172.31.250.1; see journalctl -u ci-hostcache@gitmirror -u ci-hostcache@actions_cache -u ci-hostcache@cacheproxy -u ci-hostcache@turbo'
