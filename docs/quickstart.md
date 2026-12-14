# Quickstart: a clean Ubuntu 24.04 machine to the first job

This takes one x86_64 machine running Ubuntu 24.04 with KVM to running GitHub Actions jobs in single-use Firecracker VMs. The examples use the prefix `acme`, the repository `acme/widgets` (id 1001) and an App with id 1001. Use your own values.

You need:

- an x86_64 machine with Ubuntu 24.04, `/dev/kvm` and root access;
- at least 16 GiB of memory and about 25 GB of free disk on the root filesystem ([sizing.md](sizing.md) has bigger setups);
- outbound HTTPS to GitHub, `cloud-images.ubuntu.com` and the package registries your jobs use;
- admin rights on the repository, and the right to create a GitHub App for its owner.

A public URL is optional. Without one the scheduler polls GitHub for jobs ([tunnels-and-polling.md](tunnels-and-polling.md)).

## 1. Check KVM

```sh
test -c /dev/kvm && echo "kvm ok"
grep -c -E 'vmx|svm' /proc/cpuinfo   # more than 0: the CPU has hardware virtualization
```

If `/dev/kvm` is missing, turn on hardware virtualization (VT-x or AMD-V) in the firmware, or use a cloud VM type with nested virtualization. Then load the module (`sudo modprobe kvm_intel`, or `kvm_amd`) and check again.

## 2. Install the tools and clone the package

```sh
sudo apt-get update
sudo apt-get install -y git python3 openssl curl jq qemu-utils gpgv e2fsprogs \
  initramfs-tools-core xfsprogs iptables iproute2 ubuntu-cloudimage-keyring conntrack
sudo git clone https://github.com/codepressdev/ci-runners.git /opt/ci-runners
cd /opt/ci-runners
```

Keep the package somewhere the CI user can read, such as `/opt/ci-runners` (mode 0755). `install.sh` runs some installers as that user and refuses with `package_not_readable` otherwise. If a command is still missing later, the first-image step names it and its Ubuntu package.

## 3. Create the GitHub App

Follow [github-app.md](github-app.md): register the App, note its id, download its private key, and install it on `acme/widgets`. In webhook mode, keep the webhook secret too.

## 4. Make the CI user and put the key in place

The services run as the CI user, which is named after `name_prefix`. Make it now, with the same commands `install.sh` uses, so the key can belong to it before anything starts:

```sh
sudo groupadd --system acme
sudo useradd --system --gid acme --create-home --home-dir /home/acme --shell /usr/sbin/nologin acme
sudo install -d -m 0755 /etc/acme-ci
sudo install -o acme -g acme -m 0400 app.pem /etc/acme-ci/app.pem
rm app.pem
```

## 5. Write config.json

Start from the example. Every key is described in `config.schema.json`, and `linux/ci_runtime_config.py` and `linux/host_settings.py` explain them at length.

```sh
sudo cp config.example.json /etc/acme-ci/config.json
sudo editor /etc/acme-ci/config.json
```

```json
{
  "repositories": [{ "repository": "acme/widgets", "repository_id": 1001 }],
  "name_prefix": "acme",
  "names": { "title": "Acme" },
  "github_app": { "app_id": 1001, "private_key_path": "/etc/acme-ci/app.pem" },
  "scheduler": {
    "queued_poll_s": 15,
    "warm": { "small": 1, "medium": 0, "large": 0, "fast": 0 }
  },
  "route_guard": {
    "enabled": false,
    "classes": ["small"],
    "route_variables": { "RUNNER_LINUX_SMALL": "small" }
  },
  "host": {
    "image_copy": "sparse",
    "class_shapes": { "small": [1, 2] },
    "mem_reserve_gib": 2,
    "builder_memory_gib": 4,
    "require_global_host_cidr": false,
    "large_host_checks": false
  },
  "hostcache": {
    "repository_ids": [1001],
    "cache_max_gib": 5,
    "proxy_max_gib": 5,
    "turbo_max_gib": 5
  },
  "uplink_watch": { "iface": "eth0" },
  "install": { "sudo_commands": [] }
}
```

What to set:

- `repositories`: the repositories this host serves, the primary first. `repository_id` is GitHub's numeric id: `gh api repos/acme/widgets --jq .id`.
- `github_app`: the App id and the key path from step 4.
- `route_guard.route_variables`: required. It names the repository variables the route guard owns, each mapped to a class. The guard refuses to start without it (`missing_route_variables`). Keep `enabled` false for now; step 10 turns it on.
- `hostcache.repository_ids`: the repositories the Actions cache serves, by id. Leave it out if every `repositories` entry has a `repository_id`; with neither, `install.sh` refuses (`missing_hostcache_repository_ids`).
- `host`: the machine's size. The values above are for a 16 GiB machine; leave the section out on a large server. See [sizing.md](sizing.md).
- `uplink_watch.iface`: the network interface of the uplink, from `ip route show default`. Leave the section out to skip the uplink watch.
- `install.sudo_commands` and `install.polkit_units`: what the CI user may run as root, and which units it may start and stop. The defaults (no sudo commands; the four host cache units) are enough.
- `scheduler.poll_workflows`: optional. It names workflow files whose runs hold this host's jobs, so they are watched closely from their start. Polling mode reads every workflow anyway.

**Polling or webhook.** The config above has no `webhook` and no `public_url`, so the scheduler polls: a queued job is seen within `scheduler.queued_poll_s` (15 s). For webhook delivery, add both and give the scheduler the webhook secret:

```json
  "public_url": "https://ci.example.com",
  "webhook": { "secret_path": "/etc/acme-ci/webhook-secret", "port": 8787 }
```

```sh
sudo install -o acme -g acme -m 0400 webhook-secret /etc/acme-ci/webhook-secret
```

GitHub must then reach the listener through a tunnel or proxy: see [tunnels-and-polling.md](tunnels-and-polling.md).

## 6. Run doctor

```sh
sudo ./doctor --config /etc/acme-ci/config.json
sudo ./doctor --config /etc/acme-ci/config.json --fix
```

Each line is `OK`, `WARN`, `FAIL` or `FIXED`, with the fix for anything wrong. `--fix` makes the two host pieces it can (the VM slice and IPv4 forwarding). Fix the rest by hand and run it again. Before the install, three results are expected:

- `FAIL slice`: the VM slice does not exist yet; `--fix` makes it (`FIXED slice`), and so does the install.
- `FAIL firecracker`: there is no Firecracker yet; the install downloads the pinned one.
- `WARN reflink`: fcd's volume does not exist yet; the install makes it.

Everything else (`config`, `kvm`, `host_memory`, `host_address`, `app_key`, `app_installed`, `delivery`, `ports`) should be `OK`. Add `--json` for machine-readable output.

## 7. Install

Look at the plan first, then install. The dry run prints every file it would write, keep or remove and every command it would run, and changes nothing on the machine:

```sh
sudo FCD_VOLUME_SIZE=40G ./install.sh --config /etc/acme-ci/config.json --dry-run
sudo FCD_VOLUME_SIZE=40G ./install.sh --config /etc/acme-ci/config.json
```

`install.sh` checks the config, sets up the CI user (kvm group, lingering), writes the VM slice, IPv4 forwarding, the polkit rule and the settings files, copies the config to `/home/acme/ci-server/config.json`, builds a first guest image when there is none, and installs fcd, the scheduler, the host caches, the route guard and the uplink watch. The first image takes a while: it downloads Ubuntu's cloud image and builds the image in a VM. `linux/ci_install.py` lists every step.

`FCD_VOLUME_SIZE` sizes fcd's copy-on-write volume, a sparse file at `/var/lib/fcd.img` (default 1200G). Keep it at that default path on the root filesystem. A volume file under another mount, such as a cloud machine's resource disk at `/mnt`, makes the loop mount depend on that mount, and fcd fails to start when the mount is late or missing. `linux/fcd/install-fcd.sh` lists its other `FCD_*` settings; `install.sh` passes them through.

Re-running `install.sh` is safe: every step is skipped, or leaves the machine as it was, when nothing changed. A failed step names itself; fix it and run the same command again.

## 8. Run doctor again

```sh
sudo ./doctor --config /home/acme/ci-server/config.json
```

Every check should now be `OK`. To look at the services:

```sh
sudo systemctl status acme-fcd.service 'ci-hostcache@*'
sudo systemctl --user -M acme@ status ci-server-scheduler ci-server-route-guard ci-server-scheduler-recover.timer
sudo journalctl _SYSTEMD_USER_UNIT=ci-server-scheduler.service -n 50
curl -s http://127.0.0.1:8787/health
```

The scheduler restarts 2 s after any exit, up to 10 starts in 300 s. A crash loop past that leaves it `failed`; `ci-server-scheduler-recover.timer` starts it again once it has been failed for 300 s and logs each attempt (`scheduler_recover` in its journal, `/home/acme/ci-server/sched/recoveries.jsonl`). A stopped scheduler is left alone. To keep a failed one down, disable it or create `/home/acme/ci-server/sched/no-auto-recover`.

## 9. Send a job to the host

Jobs reach the host by asking for its labels: `self-hosted`, `Linux`, `X64` and `acme-ci-<class>`. Read them from the route variable, with a GitHub-hosted fallback, so a job goes to GitHub-hosted runners whenever the variable is unset:

```yaml
jobs:
  test:
    runs-on: ${{ fromJSON(vars.RUNNER_LINUX_SMALL || '"ubuntu-latest"') }}
    steps:
      - uses: actions/checkout@v4
      - run: node --version
```

The route guard sets `RUNNER_LINUX_SMALL` to `["self-hosted","Linux","X64","acme-ci-small"]` while the host is healthy and unsets it when it is not ([hosted-fallback.md](hosted-fallback.md)). To also place each run by expected wait, add the router job from [router-action.md](router-action.md).

The first image comes from the minimal profile: Ubuntu 24.04, the Actions runner, Node LTS and git, with no Docker daemon and no pnpm. Build your own toolchain into the image with a profile ([upgrade-and-uninstall.md](upgrade-and-uninstall.md)).

## 10. Turn the route guard on

1. Set `"enabled": true` under `route_guard` in `/etc/acme-ci/config.json`.
2. Re-run the install, which copies the config and restarts the guard:

   ```sh
   sudo FCD_VOLUME_SIZE=40G ./install.sh --config /etc/acme-ci/config.json
   ```

3. Check what the guard sees and whether it may write:

   ```sh
   sudo -u acme python3 /home/acme/ci-server/guard/bin/route_guard.py check --root /home/acme/ci-server
   ```

After 10 minutes of good health (`route_guard.restore_after_s`, 600 s) the guard sets the routes in `route_guard.classes`. `gh variable list --repo acme/widgets` shows them.

## 11. Watch /status

The scheduler's status page is on the machine at `http://127.0.0.1:8787/status` (port `webhook.port` or `scheduler.port` when set). From another machine, forward the port over SSH:

```sh
ssh -L 8787:127.0.0.1:8787 admin@192.0.2.10
```

Then open `http://127.0.0.1:8787/status` and push a commit. The job shows as queued, then running in a VM, then finished. `/status.json` is the same view as JSON (`schemas/status.v1.schema.json`).

Below the route guard, a **Host cache** line shows the four `ci-hostcache@` units. A failed unit is a red banner naming it: guests then fetch from GitHub instead, so jobs still run, only slower. A stopped unit, or a git mirror whose copy of `ci_runtime_config.py` differs from the scheduler's, is a warning; re-run `install.sh` (or, as root, `linux/hostcache/install-hostcache.sh`) to bring the copies together. `/status.json` carries the same in its `hostcache` section.

## Next

- [sizing.md](sizing.md): settings for bigger machines and how many VMs fit.
- [hosted-fallback.md](hosted-fallback.md): how the routes move jobs to GitHub-hosted runners, and the off-host guard.
- [upgrade-and-uninstall.md](upgrade-and-uninstall.md): upgrades, image rebuilds, custom profiles and removal.
- [../SECURITY.md](../SECURITY.md): what this runtime is and is not safe for.
