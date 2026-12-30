# ci-runners

> **This repository is a mirror.** ci-runners is developed in CodePress's
> monorepo and synced here, one commit per upstream change. Issues and pull
> requests are welcome: a maintainer ports an accepted pull request upstream,
> and the next sync brings it here. See [CONTRIBUTING.md](./CONTRIBUTING.md).
> Licensed under [Apache-2.0](./LICENSE); [NOTICE](./NOTICE) lists the
> third-party software it downloads and their licenses.

> **Work in progress.** Our CI server switched to this package in December 2026. The live copies in `scripts/ci-linux-server/` stay while other live tools still read them (`drift.json` maps each to its copy here); the live Mac VM pool copy in `scripts/ci-macbook-vm/` was removed, all but `guest-firewall/`.

The CI runner runtime, on its way to open source as `codepressdev/ci-runners`:

- GitHub Actions jobs in single-use Firecracker VMs on a Linux host;
- a scheduler with admission control and a predicted-wait router, with hosted runners as overflow;
- a Tart VM pool on Apple-silicon machines.

It started as a copy of the live code at the commit in `drift.json`. It now runs for any repository from its config alone, with no CodePress defaults (see Configuration), and its guest image is built from a toolchain profile (see Guest images). It installs on a host with one command (`install.sh`), checks a host with another (`doctor`), and the docs in `docs/` take a team from a clean machine to running jobs. None of it touches the live paths.

## Install

On an x86_64 Ubuntu 24.04 machine with KVM, from a clone of this repository that the CI user can read (for example `/opt/ci-runners`), with a `config.json` written from `config.example.json`:

```sh
sudo ./doctor --config /etc/acme-ci/config.json --fix   # checks the host and the config, and says how to fix each problem
sudo ./install.sh --config /etc/acme-ci/config.json     # installs everything; safe to re-run
```

[docs/quickstart.md](docs/quickstart.md) walks through it from a clean machine to the first job. The other docs:

- [docs/github-app.md](docs/github-app.md): the GitHub App, its exact permissions and a manifest to register it ([docs/github-app-manifest.json](docs/github-app-manifest.json)).
- [docs/tunnels-and-polling.md](docs/tunnels-and-polling.md): webhook delivery through a tunnel, or polling with no public URL.
- [docs/hosted-fallback.md](docs/hosted-fallback.md): the route variables, `runs-on` with a hosted fallback, and the off-host guard.
- [docs/router-action.md](docs/router-action.md): the `codepressdev/ci-route` action that places each run by expected wait.
- [docs/sizing.md](docs/sizing.md): what to set on a 16 GiB machine, a 64 GiB machine and a large server.
- [docs/upgrade-and-uninstall.md](docs/upgrade-and-uninstall.md): upgrades, image rebuilds, custom profiles and removal.
- [docs/mac-pool.md](docs/mac-pool.md): the Tart pool for Apple-silicon machines.
- [docs/ec2-spot.md](docs/ec2-spot.md): one single-use EC2 spot instance per job, with on-demand fallback, on x86_64 or arm64 (AWS Graviton) instance types, either picked by AWS or tried in the class's own order (`type_order`, see Instance type order there) (an optional provider plugin).
- [SECURITY.md](SECURITY.md): who the runtime is for, its known limits, and how to report a vulnerability.

`schemas/` holds versioned JSON Schemas for the files the runtime writes (`/status.json`, the job timelines and the route guard's state and flips).

## Layout

| Folder                  | Copied from                                                                                                                                                                                                                                  |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `linux/`                | `scripts/ci-linux-server/`: `fcd/`, the scheduler and its modules, `ci-maint`, the route guard with `cancelled_runs.py`, `hostcache/`, the guest agent, the image builder, `uplink_watch.py`, the install scripts and units, and their tests |
| `mac/ci-macbook-vm/`    | `scripts/ci-macbook-vm/` (since removed there, all but `guest-firewall/`), now config-driven (see `mac/README.md`)                                                                                                                           |
| `mac/ci-macbook-linux/` | `scripts/ci-macbook-linux/pool-governor.mjs`, with its test and fixtures                                                                                                                                                                     |

`mac/` keeps the two folder names because the pool imports `../ci-macbook-linux/pool-governor.mjs` and its installer copies both folders.

The closed parts are not copied: the reporter, `remote_hosts.py`, the scorecard, the pilots, `pool.py`, `image-rebuild/` and the analysis tools. No package file refers to them: the remote hosts plug in as a provider plugin, and the scorecard is a file the scheduler reads only when config names it. `linux/boundary_test.py` checks that no package file loads anything from outside the package, by `import`, `importlib` or a file path.

## Configuration

Everything the runtime needs to know about a deployment is in its `config.json` (`linux/ci_runtime_config.py` documents each key). Nothing defaults to another deployment's values.

| Key                              | Without it                                                                                                                                                                                                          |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `repositories`                   | Required. A config without it is refused at load with `missing_repositories`.                                                                                                                                       |
| `public_url`                     | The route guard does not probe the public `/health`, and `route_guard.py offhost-probe` refuses to run (`missing_public_url`). In polling mode `/place` is off.                                                     |
| `webhook`                        | The scheduler runs in polling mode (see Without a public webhook URL).                                                                                                                                              |
| `route_guard.route_variables`    | The route guard owns no route and refuses to start (`missing_route_variables`).                                                                                                                                     |
| `router_oidc.audience`           | Every `/place` request is refused; local classes run as before.                                                                                                                                                     |
| `providers.plugins`              | The scheduler drives only its local fcd pool, and every `/host/*` request answers 404.                                                                                                                              |
| `scorecard.path`                 | No hosted-runner comparison file is read.                                                                                                                                                                           |
| `scheduler.agent_ceiling_cgroup` | No agent memory ceiling is read or reserved.                                                                                                                                                                        |
| `host.mode`                      | The classes decide: a controller-only host when no class has provider `local`, else a pool host (see Controller-only mode).                                                                                         |
| `host`                           | The large server's sizes: 80 GiB guest disks, full image copies, the host's public /32 required, the large-host checks on (see A first image on a small machine).                                                   |
| `name_prefix`, `names`           | The names below use the prefix `ci-runners`.                                                                                                                                                                        |
| `hostcache`                      | The host caches keep their default caps (100, 60 and 50 GiB) and the Actions cache serves each `repositories` entry's `repository_id`; with neither ids, `install.sh` refuses (`missing_hostcache_repository_ids`). |
| `uplink_watch`                   | `install.sh` does not install the uplink watch. With the section and no `iface`, the watch uses the default route's interface.                                                                                      |
| `install`                        | No sudoers drop-in, and the polkit rule lets the CI user start, stop and restart the four host cache units only.                                                                                                    |
| `scheduler.poll_workflows`       | Optional. The demand poll learns each workflow once a run of it holds a server job; polling mode reads every workflow anyway.                                                                                       |
| `scheduler.work_folder`          | Runners work in `_work` under their directory. An absolute path (`/home/runner/_work`) is used as given; `..` is refused (`invalid_work_folder`). See docs/ec2-spot.md, The runner's work folder.                   |

The off-host route guard (`route_guard.py offhost-probe` and `offhost-unset`) runs on a hosted runner without the server's config, so it takes `--config` with a copy that lists at least `repositories`, `public_url` and `route_guard.route_variables`. Without `--config` it fails with a named error and exit status 2, and it never reports the server stale or unsets a route.

### Without a public webhook URL

A host that GitHub cannot reach (no tunnel, no public URL) leaves `webhook` and `public_url` out of `config.json`. The scheduler then runs in polling mode:

- **Reading demand.** Every `scheduler.queued_poll_s` seconds (default 15), the scheduler lists every configured repository's queued, running and held workflow runs and reads all of their jobs, whatever their workflow. In webhook mode GitHub sends each queued job instead, and this read never runs.
- **Workflows to poll.** `scheduler.poll_workflows` is optional in both modes and empty by default. It names workflow files (under `.github/workflows`) whose runs hold this server's jobs, for example `["ci.yml"]`, so the demand poll reads their runs every `scheduler.poll_s` seconds (3 s) from the moment they start. Any other workflow is added once a run of it with a server job is seen, and the queued poll above reads every workflow's jobs anyway. It must be a list of names (`invalid_poll_workflows`).
- **Expected start delay.** A queued job is seen within one interval (15 s by default) of GitHub listing it as queued, plus at most one scheduler tick (`scheduler.tick_s`, 1 s). The interval runs from the start of one read to the start of the next, so a slow read does not stretch it. From then on it is served exactly as a delivered job: a warm runner takes it at once, or a VM boots for it. A job in a run the scheduler's demand poll already reads (a new run, or a workflow it has seen run a server job) is often seen within `scheduler.poll_s` (3 s), the same as in webhook mode.
- **API use per repository.** Each interval costs 4 run listings (one per status: queued, in progress, waiting, pending; one more request per further 30 runs of a status) and one job listing per active run (one more per further 100 jobs). With the default interval that is 960 + 240 × R requests an hour for R active runs. Every request is ETag-conditional: an answer that has not changed is a 304, which does not count against GitHub's rate limit. A repository with 10 runs that all change every interval uses at most 3,360 counted requests an hour, and an idle one uses none. The App's installation limit is at least 5,000 an hour and is shared by every repository it serves, so lengthen `queued_poll_s` when you serve many busy repositories. The demand poll, the reconcile (every 300 s) and runner checks run in both modes, as before.
- **Rate limits.** A rate-limit answer (403 or 429 with `x-ratelimit-remaining: 0`, or with `retry-after`) holds every timed read, and every other request, until GitHub's reset time. With no reset time given, the hold lasts one minute. The scheduler logs `github_rate_limited` once per hold, with the reset, and starts reading again afterwards.
- **Listener.** The listener on `127.0.0.1` (port 8787, or `scheduler.port`) serves `/status`, `/status.json` and `/health` only. It answers every webhook delivery 404. It serves `/place` only once `public_url` is set, because hosted runners need a public URL to reach it. A provider plugin's `/host/*` routes are served as its config says.

Set `webhook` (`{"secret_path": ..., "port": ...}`) to go back to webhook mode, which makes exactly the requests it made before polling mode existed (`linux/scheduler_polling_test.py` compares them with a recording from before).

### Names

One `name_prefix` names everything the runtime puts on a host (`linux/ci_names.py`): the service user and group, the systemd slices, the fcd unit, the libexec, state and runtime directories, fcd's TAP alias and firewall tag, and the runner label prefix (`<prefix>-ci-<class>`, or `<prefix>-<class>` when the prefix already has a `ci` word). `names` overrides any one of them by its field name. The default prefix is `ci-runners`. The unit files are templates with `{{field}}` placeholders, which the installers render from the config (`python3 linux/ci_names.py units DIR --config config.json`). A daemon that does not read `config.json` (fcd, the host caches, the uplink watch, the image builder's helper) reads the `names.json` its installer wrote beside it.

A deployment that sets `"name_prefix": "codepress"` and `"names": {"title": "CodePress"}` gets exactly the names our live CI uses today: `linux/names_live_test.py` renders every unit and label that way and compares them with the live copies (it is skipped where the live copies are absent, as in the public mirror).

### Provider plugins

A class's `provider` is `local` (the fcd pool) or the provider a plugin names. `providers.plugins` lists them: `{"module": ..., "path": ..., "provider": ..., "settings": {...}}`. The scheduler imports the module by name (with `path`, if given, first on the import path) and calls its `create(context)`, which returns the fleet the scheduler drives for that provider. The fleet's `routes()` adds endpoints under `/host/` to the scheduler's listener. `linux/providers.py` documents the contract. Remote hosts (`remote_hosts.py`) stay closed and plug in this way, with their token issuer and key set URL in the plugin's own `settings`. A plugin provider's classes, their labels and any `spill` from a local class are all config; the package ships none.

A fleet that stops acting on demand restarts the scheduler. The `ec2_spot` provider's `stall_after_s` setting (default 300 seconds; 0 turns it off) is how long a class may have queued demand, room under `max_instances` (and in the shared vCPU pool, when it is on), no launch backoff and no launch attempt before it counts as stalled. The scheduler then logs one `scheduler_stall` JSON line with a snapshot of the fleet's state (per class demand, live instances, room, backoff, last attempt and last error; the pending launches; the last AWS and GitHub errors), answers `/health` with 503 and `{"stalled": true, ...}`, and exits with status 75, so systemd starts it again with fresh state. A second stall within 900 seconds of that exit keeps the scheduler up with `/health` at 503, for an off-host check to act on, instead of looping restarts. [docs/ec2-spot.md](docs/ec2-spot.md) (Stall check) has the details.

### Controller-only mode

A deployment whose classes all belong to plugin providers (no class has provider `local`) runs no fcd pool. Its host is a controller: a small machine with no KVM that runs only the scheduler and the route guard, while the plugin's fleet runs the jobs. `host.mode` says which a host is: `"pool"` (the local fcd pool) or `"controller"`. Unset, the classes decide. A contradiction is refused when the config loads: `"controller"` beside a local class is `controller_mode_local_class` (a config without `classes` has the four local default classes), `"pool"` with no local class is `pool_mode_without_local_class`, and any other value is `invalid_host_mode`.

On a controller:

- **The scheduler** has no `local` provider: it never asks fcd for metrics or adoption, and `/status.json` lists only the plugin providers.
- **The route guard** never probes fcd. It reads the plugin fleet's health from the scheduler's `/status.json` `remote` instead: `"healthy": true` is healthy, `false` is `plugin_fleet_unhealthy[:<reason>]`, a missing `remote` is `plugin_fleet_missing`, and a missing or non-boolean `healthy` is `plugin_fleet_health_invalid`. Each is waited out for `unhealthy_s`, as fcd's `degraded` is. A plugin class's route is set to that class's own labels. On a pool host every route keeps the label set it had before (`<prefix>-ci-<class>`), a plugin class's included.
- **`install.sh`** makes the user, lingering, the sudoers drop-in and the config copy, then installs the scheduler, the route guard and (with `uplink_watch`) the uplink watch. It adds no kvm group, VM slice, IPv4 forwarding, host caches, image or fcd, and it writes the polkit rule only when `install.polkit_units` is set.
- **`doctor`** prints a `mode` line and checks the config, the uplink interface, the App key and installations, delivery and the listener's port. It skips the KVM, Firecracker, volume, slice, forwarding, memory, address and host cache checks.

### The primary repository

The first entry of `repositories` is the primary repository. Every listed repository may ask `/place` for placement, gets runners minted for its jobs, and is served by priority (`priority`, `max_vms`, `min_vms`, `hosted`). Some things are the primary's alone:

- **Warm runners.** Idle runners are registered ahead of demand for the primary only. Another repository's job gets a VM minted for it when it arrives. Warm runners are also kept only while the primary is known to run no fork pull request workflows.
- **Plugin providers and spill.** Jobs of a plugin provider's classes (remote hosts) and spills to them are served for the primary only.
- **The route guard.** The guard sets and unsets the primary's repository variables. Its off-host commands act on the primary too.
- **The main health signals.** The latency windows, runner events and never-online breaker that the route guard and `/health` read are the primary's. Another repository keeps its own signals, so its failures never pull the primary's routes or hold back its runners, and they do not show in the guard's view.
- **Failures.** A failed GitHub call for the primary fails the step, as before. Another repository's failure is logged and backed off on its own.

A deployment with one repository is not affected by any of this. A deployment with several should list the one whose health decides the routes first. Per-repository warm runners would be a later feature.

## Guest images

Each job's VM boots from a guest image the image builder (`linux/firecracker_image.py`) makes from the dated Ubuntu 24.04 cloud image. What the image carries beyond the base guest (the job user, the Actions runner, the guest agent and its hardening) comes from a toolchain profile, a directory that `linux/image_profile.py` documents in full:

| File           | What it holds                                                                                                                                                                                                                            |
| -------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `profile.json` | The inputs the image carries (files under the profile, or under its `input_root`), the toolchains (apt packages, Node, pnpm, Docker), the images to prepull, the action archives, the readiness it asks of a guest, and the drift inputs |
| `bake.sh`      | Run as root in the builder guest after the profile's toolchains are in, before the runner and the readiness checks                                                                                                                       |

Readiness comes from the profile: whether a ready guest runs Docker (the guest agent then starts it and runs a smoke container), whether pnpm must answer the config's pin, and the pattern the guest kernel release must match. The builder reads nothing for an image but its own sources and what the profile names; an input the profile names that is missing stops the build before any download, naming it.

`linux/profiles/minimal/` is the public profile: Ubuntu 24.04, the Actions runner, Node LTS and git, with no pnpm and no Docker daemon.

To build an image from a profile on a host with the root helper installed (`firecracker_host.py` with its `ci_names.py` and `names.json` in the libexec directory):

```sh
sudo python3 -B linux/build_image.py --profile linux/profiles/minimal --release-date 20261201 \
  --runner-version <version> --runner-sha256 <sha256> \
  --firecracker /usr/local/bin/firecracker --firecracker-sha256 <sha256> \
  --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg --work /var/lib/ci-runners-firecracker-build/images/new
```

It downloads the cloud image, its kernel and initrd and their signed checksum lists, checks each against the keyring, writes the config and runs every stage (prepare, install, build, snapshot, check). `--dry-run` prints what it would read, download and write, and touches nothing. A profile that installs pnpm also takes `--pnpm-version` and `--pnpm-sha256`.

Two options are for later builds:

- `--scratch-gib small=6,medium=12,large=24` bakes an empty second drive of that many GiB into each named class's snapshot (a class not named has none) and records it in the class manifest as `scratch`. fcd's RAM scratch (`FCD_SCRATCH=1`) can only reach a restored VM through that drive, since a drive cannot be added to a restored VM. Until scratch is on in fcd, the drive is a sparse placeholder file no guest mounts. A bad value stops the build before any download.
- `--rust-target-base <absolute path> --rust-target-base-sha256 <sha256>`, given together, bake a pinned Rust target-cache archive into the image for a profile that declares `rust_target_base` (its installer). A profile without it, or a file that does not hash to the pin, stops the build before any download. The archive's digest is recorded in the image manifest as `rust_target_base`.

### Optional runner completion diagnostics

Guest sampling and host recording default off. During an approved window, the host operator can create an empty root-owned regular file with mode `0600` beside the daemon settings. Append `.runner-phases` to the installation’s `fcd_env_file`. The default is `/etc/default/ci-runners-fcd.runner-phases`. With the CodePress prefix the path is `/etc/default/codepress-fcd.runner-phases`. fcd checks metadata only. The settings path must be on the local root filesystem. Links, mount crossings, non-root owners, group- or world-writable files or ancestors, and unavailable cached lookups disable collection. The host needs Linux x86-64 or arm64 with cached `openat2` resolution and `statx` without attribute synchronization. Use a local root filesystem with coherent metadata.

The guest advertises `runner_phases: true` in its own successful `ready` reply. Only for a capable VM does fcd check the marker at job assignment, even if the VM has been warm for minutes. An off job stays off. Older peers keep the original status request. Enabling later affects new assignments only. Removing, replacing or invalidating the marker revokes enrolled jobs at the next check, including a final check at destruction. An outstanding read may finish. Recreating the marker cannot re-enroll that job. No restart or separate image build is needed.

While enrollment remains valid, fcd includes `runner_phases: true` on the existing five-second status poll with its two-second timeout. Only that literal opt-in starts a background read or returns observations. At most one read runs at a time. Fast reads can ride the same reply. Status never waits and drops optional data first at the frame limit. A slow read may miss the last poll.

At the start of destruction, fcd writes one `runner_phases` journal event per still-enrolled VM with the host’s `vm`, up to 32 cumulative `[name, epoch_ms]` pairs in `phases`, and `truncated`. Destruction never waits for a sample.

- The runner's UTC clock resolves whole seconds. Times are multiples of 1,000 milliseconds. Ties preserve observed order with listener exit last. A tie gives no subsecond duration.
- `queue_shutdown`, `queue_signal` and `background_stopped` precede the console, files, results and timeline drains. Each can have a verbose `_draining` start and an informational `_drained` end. `queues_drained` follows disposal. `queue_error` records a shutdown exception.
- `completion_attempt` marks entry to the completion loop. A worker's `run_service_retry_error` precedes inner request backoff. The same message can cover other RunServer operations and reveals neither cause nor outcome. A retry can recover without any outer `completion_error`. The listener's `worker_exit` means the worker finished. HTTP acknowledgement and individual retry starts are unobservable here. None of these observations proves success.
- Missing `worker_exit` sets `truncated`, including for an empty list. Earlier phases may still be missing with exit present. The guest checks at most 64 directory entries and the last 8 KiB of up to two recent files each for Worker and Runner. It skips ambiguous launch-second lines, partial lines and unavailable data. Rotation, cache misses and unsupported nonblocking reads can lose evidence.

Treat the trace as untrusted. Never use it to infer job state, schedule work or decide when to destroy a VM. Report the number of VMs, empty samples, truncated traces and usable endpoint pairs before reporting durations. Exclude truncated traces from complete-duration estimates and require both endpoints in valid order. Operators estimate about 88% of VMs may be destroyed before runner exit. Slower phases can be easier to sample and traces with exit can be unrepresentative.

## A first image on a small machine

`linux/bootstrap.py` takes a clean KVM machine to a first guest image and fcd's assets, with no earlier build, on a host with 16 GiB of memory and about 25 GB of free disk, behind NAT, in a private VPC or on Tailscale (polling mode needs no public URL either):

```sh
sudo python3 -B linux/bootstrap.py --config linux/bootstrap.config.json --host-setup --work /var/tmp/ci-bootstrap
sudo CI_RUNNERS_CONFIG=linux/bootstrap.config.json FCD_VOLUME_SIZE=40G bash linux/fcd/install-fcd.sh
```

It checks the machine first (root, `/dev/kvm`, cgroup v2, the commands it runs), and refuses with the fix when one is missing. It then downloads and checks every input before it installs anything: Firecracker and the Actions runner against the sha256 in `linux/bootstrap.pins.json`, and the dated Ubuntu 24.04 cloud image, kernel and initrd against Ubuntu's signed checksum lists. A wrong checksum or a bad signature stops it, naming the file. Next it installs: with `--host-setup`, the CI user and group, the slice and IPv4 forwarding when they are missing; the root helper with `ci_names.py` and `names.json` beside it; and a `host-policy.json` listing each of the host's own addresses. Then it builds the image from the minimal profile through `build_image.py` (prepare, install, build) and puts it where `install-fcd.sh` reads it. `--dry-run` prints all of this and changes nothing. `linux/bootstrap-smoke.sh` runs the whole thing on a fresh machine and boots one VM, which is what the manual `CI runners bootstrap smoke` workflow does on a GitHub-hosted runner.

A small machine says so in its config's `host` section (`linux/host_settings.py` documents each key). `linux/bootstrap.config.json` is one:

| Key                        | Without it                                                     | In bootstrap.config.json                                                      |
| -------------------------- | -------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `rootfs_size_gib`          | The profile's (minimal: 8), else 80                            | The minimal profile's 8                                                       |
| `image_copy`               | `full`: every byte written                                     | `sparse`: `cp --reflink=auto --sparse=always`                                 |
| `class_shapes`             | fcd's shapes (small is 2 vCPUs, 8 GiB)                         | small at 1 vCPU and 2 GiB                                                     |
| `mem_reserve_gib`          | 48                                                             | 2                                                                             |
| `require_global_host_cidr` | true: the host's public /32 is listed                          | false: the host's private addresses are enough                                |
| `large_host_checks`        | true: the root helper refuses a small host                     | false: each failed check is a warning in the helper's answer                  |
| `builder_memory_gib`       | 8: each VM the root helper boots, the image builder's included | 4; bootstrap refuses a host with less memory than this plus `mem_reserve_gib` |

`require_global_host_cidr`, `large_host_checks` and `builder_memory_gib` reach the root helper (and the first, fcd) in `host-policy.json`. A config with no `host` section behaves exactly as our live CI does today, and `linux/host_settings_live_test.py` checks that against the live copies, with our settings written out in `linux/host_settings.live-config.json`.

## Mac pool

`mac/` runs each job in a single-use Tart VM on any Apple-silicon Mac, for any repository, from one config file with no CodePress defaults. `mac/README.md` covers its prerequisites, config, golden images, pf guest firewall, heartbeat variable, removal, and the third-party licenses of what it downloads (Tart and Softnet under FSL-1.1-ALv2, and the macOS guest under Apple's license).

## Tests

```sh
pnpm test            # from this folder: both suites
pnpm run test:linux  # python3 -m unittest over linux/, linux/fcd and linux/hostcache
pnpm run test:node   # node --test over the Mac pool and the drift report
```

The Linux suites need Linux for some tests, as the live ones do.

## Leak gate

Both package folders are mirrored to public repositories, so `scripts/ci-runners-leak-check.mjs` (it stays in the monorepo) checks every file in them: no organization or internal hosts, no address outside the documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`) and the guest ranges, no email, App id, repository, run or job id, server interface name, private doc path, issue reference, secret, or binary file. `pnpm test` in each package runs it over that package's folder first:

```sh
node scripts/ci-runners-leak-check.mjs                     # from the repository root: both packages
pnpm run test:leak                                         # from this folder
```

A finding names the file, line and rule, never the value. Use documentation values in tests and comments (`acme/<repo>`, `example.com`, small synthetic ids). A line that must keep a match ends with `leak-check: allow <reason>`; a binary file needs an entry with a reason in the script's `BINARY_ALLOW`.

## Drift from the live copies

`drift.json` maps every package file to the live file it came from, with the baseline commit. Until the switchover, fixes land in the live copies first, so:

```sh
node scripts/ci-runners-drift.mjs                         # live commits since the baseline not yet ported
node scripts/ci-runners-drift.mjs --live-diff origin/main # a package PR must list no live path here
```

After carrying a live change over (or deciding it is not needed), add its commit to `ported` in `drift.json`. A commit that changes a live file and its package copy together needs no entry. `shared_live` names the live files the repository's checks make every new workflow edit (the runner-label inventory): `--live-diff` skips them, and their live commits show in the report like any other. No package test compares a live file with its copy, so a pull request that changes only live files never fails these packages' tests, and nothing here runs on ordinary pull requests. On every push to `main` that touches a mapped live file, `.github/workflows/ci-runners-drift.yml` refreshes one tracking issue with the list. It blocks no pull request. The switchover needs the list empty.
