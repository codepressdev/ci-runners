#!/usr/bin/env bash
# Job-step helpers for CI server VMs (fc-ci-* runners). Each subcommand answers with its exit status and does
# nothing else, so a step that asks first and acts second behaves exactly as before on any other runner.
#
#   vm                          0 on a CI server VM
#   packages-installed PKG...   0 on a CI server VM when dpkg reports every PKG as installed
#   baked-pnpm-store            prints the baked pnpm store directory and exits 0 when this VM's image has one
#   baked-pnpm-closure NODE     prints the pnpm store and cache directories as KEY=value lines (for $GITHUB_ENV) and
#                               exits 0 when this VM's image holds the dependency closure, built under NODE's major: the
#                               store with pnpm's global virtual store filled and built, and the cache dir with the
#                               lockfile's verification
#   link-pnpm-metadata CACHE URL  on a CI server VM, gives the registry at URL the packuments the bake cached under
#                               registry.npmjs.org (below); always exits 0
#   user-runtime-dir DIR        on a CI server VM whose job has no XDG_RUNTIME_DIR, makes DIR private (0700) and prints
#                               XDG_RUNTIME_DIR=DIR (for $GITHUB_ENV); exits 1 when there is nothing to do
#   keep-pnpm-metadata-off-disk CACHE [FAMILY]  on a CI server VM with RAM scratch, or a Terminal CI job, mounts each packument
#                               directory under the pnpm cache dir CACHE read-only for the rest of the job and prints one
#                               line per directory; always exits 0
#
# The image bakes the Tauri build packages (guest-setup.sh), so the terminal job's `apt-get update` and its
# install of nothing were pure writes: package lists and caches, about 0.6 GB of dirty pages per job.
set -euo pipefail

vm() { [[ "${RUNNER_NAME:-}" == fc-ci-* ]]; }

case "${1:-}" in
  vm)
    vm
    ;;
  packages-installed)
    shift
    vm && (($# > 0)) || exit 1
    # Names dpkg does not know print nothing and exit 1; a package that is only half there is not "installed".
    status="$(dpkg-query -W -f='${db:Status-Status}\n' "$@" 2>/dev/null)" || exit 1
    [[ "$(grep -c . <<<"$status")" == "$#" && -z "$(grep -v '^installed$' <<<"$status")" ]]
    ;;
  baked-pnpm-store)
    # guest-setup.sh writes the marker last, so a store that is only partly there is never used.
    store="${CI_SERVER_PNPM_STORE:-/opt/ci/pnpm-store}"
    vm && [[ -f "$store/.ci-baked.json" ]] || exit 1
    printf '%s\n' "$store"
    ;;
  baked-pnpm-closure)
    # guest-setup.sh (bake_pnpm_closure) writes this marker after the store's own, once the virtual store and the cache
    # dir are complete, so a closure that is only partly there is never used and the job installs as before.
    # pnpm names a built package's directory after the Node major it was built under, so the closure only serves a job
    # whose Node major is one the marker lists (`node`): under any other, every package with an install script would be
    # built again into the store at each install, which is slower than the plain store. The job passes the Node it asks
    # setup-node for; a missing or malformed version is "no".
    store="${CI_SERVER_PNPM_STORE:-/opt/ci/pnpm-store}"
    cache="${CI_SERVER_PNPM_CACHE:-/opt/ci/pnpm-cache}"
    major="${2:-}"
    major="${major#v}" major="${major%%.*}"
    [[ "$major" =~ ^[0-9]+$ ]] || exit 1
    vm && [[ -f "$store/.ci-baked.json" && -f "$store/.ci-closure.json" && -d "$cache" ]] || exit 1
    jq -e --arg major "$major" '(.node // []) | map(split(".")[0]) | index($major) != null' "$store/.ci-closure.json" > /dev/null 2>&1 || exit 1
    printf 'pnpm_config_store_dir=%s\npnpm_config_cache_dir=%s\n' "$store" "$cache"
    ;;
  link-pnpm-metadata)
    # pnpm keeps a registry's packuments in a directory named after its host and port. The image bakes them from
    # registry.npmjs.org, and a guest reaches the registry through the host npm cache (172.31.250.1:8803), whose packuments
    # pnpm would not find there: a lockfile that differs from the baked one then downloads all 3,000 of them again (830 MB, which
    # pnpm writes to the cache dir). Linked under the host cache's name, pnpm asks for them conditionally and gets a 304.
    cache="${2:-}" registry="${3:-}"
    vm && [[ -d "$cache" && "$registry" =~ ^https?://([A-Za-z0-9.-]+)(:([0-9]+))?(/|$) ]] || exit 0
    name="${BASH_REMATCH[1]}${BASH_REMATCH[3]:++${BASH_REMATCH[3]}}"
    [[ "$name" != registry.npmjs.org ]] || exit 0
    while IFS= read -r baked; do
      [[ -e "$(dirname "$baked")/$name" ]] || ln -s registry.npmjs.org "$(dirname "$baked")/$name" 2>/dev/null || true
    done < <(find "$cache" -maxdepth 3 -type d -name registry.npmjs.org 2>/dev/null)
    ;;
  keep-pnpm-metadata-off-disk)
    # A lockfile that is not the baked one is verified against the supply-chain policies, which asks the registry for the
    # packument of every entry. The host npm cache never compares a client's If-None-Match with a copy it holds (it sends
    # the file with a 200), so pnpm replaces every cached packument it verified: about 650 MB of the baked cache dir
    # written to the VM's image disk by each job, which scratch does not cover (the cache dir lives under /opt/ci).
    # Nothing reads those files again: the VM is destroyed with the job, and a later pnpm in the job verifies against
    # the registry itself. pnpm skips a refresh it cannot write (the install passes, the verification still runs), so
    # with the packument directories read-only the writes never happen. Terminal's small VMs also need this when
    # scratch is off; the packument cache has the same disposable lifetime in either case.
    cache="${2:-}"
    vm && [[ ( "${CI_SCRATCH:-}" == on || "${3:-}" == terminal ) && -d "$cache" ]] || exit 0
    while IFS= read -r -d '' dir; do
      if sudo -n mount --bind "$dir" "$dir" 2>/dev/null; then
        if sudo -n mount -o remount,bind,ro "$dir" 2>/dev/null; then
          echo "The pnpm packument cache $dir is read-only for this job; pnpm's refresh of it stays off the image disk"
        else
          sudo -n umount "$dir" 2>/dev/null || true
        fi
      fi
    done < <(find "$cache" -maxdepth 2 -type d \( -name metadata -o -name metadata-full \) -print0 2>/dev/null)
    ;;
  user-runtime-dir)
    # An Ubuntu runner's login session gives the job user XDG_RUNTIME_DIR; a CI server VM's runner (started by the guest
    # agent, not a login) had none until the agent set it, and `systemd-analyze --user` then fails with "Failed to
    # initialize manager". This covers images baked before the agent did; an image that sets it is left alone.
    dir="${2:-}"
    vm && [[ -z "${XDG_RUNTIME_DIR:-}" && "$dir" == /* ]] || exit 1
    # Checked before chmod, which would follow a planted symlink to whatever it names.
    [[ ! -L "$dir" ]] && mkdir -p -m 700 "$dir" && [[ -d "$dir" && ! -L "$dir" && -O "$dir" ]] && chmod 700 "$dir" || exit 1
    printf 'XDG_RUNTIME_DIR=%s\n' "$dir"
    ;;
  *)
    echo "usage: job-helpers.sh vm | packages-installed PKG... | baked-pnpm-store | baked-pnpm-closure NODE | link-pnpm-metadata CACHE URL | keep-pnpm-metadata-off-disk CACHE | user-runtime-dir DIR" >&2
    exit 2
    ;;
esac
