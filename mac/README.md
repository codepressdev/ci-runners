# Mac pool: single-use Tart VMs on Apple silicon

Runs each GitHub Actions job in its own Tart VM on an Apple-silicon Mac, for any repository, from one config file. For every job the controller:

1. clones a stopped golden VM;
2. boots the clone headless, with no host folder shares, clipboard, audio or USB;
3. registers one just-in-time runner named after the clone;
4. hands the runner its config over the Tart guest agent;
5. deletes the VM and the runner registration when the job ends.

A host governor admits a new guest only while load, memory, swap and free disk allow it. Every few seconds the controller writes the pool's free slots to a repository variable, which your job router can read.

`ci-macbook-vm/` holds the controller, and `ci-macbook-linux/pool-governor.mjs` holds the governor it imports. One config file makes one pool, with either macOS guests or Linux arm64 guests. A macOS pool and a Linux pool can run side by side on one Mac, each with its own config and root folder.

## Prerequisites

- An Apple-silicon Mac on a macOS version that Tart supports, with room for the base image, the golden image and `max_guests` clones of `guest_disk_gib` each.
- Node.js 22 or later.
- The GitHub CLI (`gh`), signed in (`gh auth login`) as an account that can manage self-hosted runners and Actions variables on the repository. The controller runs `gh api` with that login.
- A repository runner group the runners may join: `runner_group_id`, which defaults to `1`, GitHub's default group.

The controller finds `gh` and `node` on `PATH` when you install it, or uses `gh_path` and `node_path` from the config. The installed config names both by absolute path, because the LaunchAgent runs with the system `PATH`.

## Config

Copy `ci-macbook-vm/pool.example.json` (macOS guests) or `ci-macbook-vm/pool-linux.example.json` (Linux guests) and edit it. Unknown keys are refused. A config without `repo`, `variable`, `labels` or `os` is refused with `Missing pool configuration: <key>`.

| Key                                                                                                | Required         | Default                           | Meaning                                                                                                                                                                                                                 |
| -------------------------------------------------------------------------------------------------- | ---------------- | --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `os`                                                                                               | yes              |                                   | `macos` or `linux`: the guest OS                                                                                                                                                                                        |
| `repo`                                                                                             | yes              |                                   | `owner/name`: the repository the runners register to                                                                                                                                                                    |
| `variable`                                                                                         | yes              |                                   | The repository variable the heartbeat writes, such as `CI_MAC_VM_POOL`                                                                                                                                                  |
| `labels`                                                                                           | yes              |                                   | Runner labels, starting with `self-hosted`. A job reaches the pool by asking for these labels                                                                                                                           |
| `runner_group_id`                                                                                  | no               | `1`                               | The runner group each runner joins                                                                                                                                                                                      |
| `runner_name_prefix`                                                                               | no               | `ci-vm`                           | Prefix for clone, runner and guest host names: `<prefix>-c-<16 hex>` for macOS guests and `<prefix>-l-<16 hex>` for Linux guests. The golden VM is `<prefix>-golden-<hash>`. Use lower-case letters, digits and hyphens |
| `launch_agent_prefix`                                                                              | no               | `local.ci-runners.mac-pool`       | The LaunchAgent label. A Linux-guest pool adds `.linux`                                                                                                                                                                 |
| `app_support_folder`                                                                               | no               | `ci-runners-mac-pool`             | The root folder is `~/Library/Application Support/<this>` unless you pass `--root`                                                                                                                                      |
| `guest_firewall_label`                                                                             | no               | `local.ci-runners.guest-firewall` | The guest firewall's LaunchDaemon label. Its folder is `/Library/Application Support/<label>`, and its pf anchor is `com.apple/<label with dots as hyphens>`                                                            |
| `gh_path`, `node_path`                                                                             | no               | found on `PATH` at install        | Absolute paths to `gh` and `node`                                                                                                                                                                                       |
| `network`                                                                                          | no               | `nat`                             | `nat` (Tart's shared NAT) or `softnet` (needs `install-softnet`)                                                                                                                                                        |
| `guest_cpu`, `guest_memory_gib`, `guest_disk_gib`                                                  | see the examples |                                   | Size of each guest                                                                                                                                                                                                      |
| `max_guests`                                                                                       | see the examples |                                   | Concurrent guests: at most 2 for macOS (Apple's license) and 4 for Linux                                                                                                                                                |
| `max_load5`, `load_hysteresis`, `memory_reserve_gib`, `max_swap_growth_gib`, `swap_window_seconds` | see the examples |                                   | Governor limits: no new guest above this load, below this free memory, or while swap grows                                                                                                                              |
| `min_free_disk_gib`                                                                                | no               | `30`                              | No new guest below this free disk on the root's volume                                                                                                                                                                  |
| `sample_seconds`, `heartbeat_seconds`, `metrics_retention_days`                                    | see the examples |                                   | Tick, heartbeat cadence and how long `metrics/` keeps a day                                                                                                                                                             |
| `boot_timeout_seconds`, `idle_timeout_seconds`, `job_deadline_seconds`                             | see the examples |                                   | Guest boot limit, how long a ready guest waits for a job, and the longest job                                                                                                                                           |
| `failure_backoff_seconds`, `registration_grace_seconds`                                            | no               | `120`, `600`                      | Pause after a failed guest, and how long an unconfirmed registration is looked for                                                                                                                                      |
| `guest_firewall_max_age_seconds`                                                                   | no               | off                               | Once set, no new guest unless the guest firewall applied its rules this recently                                                                                                                                        |

The example tuning suits a large Mac; lower `max_load5` and `memory_reserve_gib` on a smaller one.

### Which jobs reach the pool

The pool selects jobs by label only. A job whose `runs-on` matches the config's `labels` can take a free runner. Which jobs to send to the pool, and when to fall back to hosted runners, is your router's choice. It can read the heartbeat variable to decide. Nothing in this package names a particular job or workflow.

### Guarding root jobs

`ci-macbook-vm/disposable-runner-guard.sh` exits non-zero unless the job runs on a GitHub-hosted runner, a pool guest or a remote-host pool VM, so a job that works as root can run it as its first step. It admits a guest whose runner name and hostname are `<runner_name_prefix>-c-<16 hex>`. The guest has no copy of the pool config, so a workflow that uses the guard sets `CI_VM_RUNNER_NAME_PREFIX` to the pool's `runner_name_prefix`, for example from a repository variable, or passes `--config <file>` with a copy of the pool config, which wins over the variable. With neither, the guard uses the default prefix, `ci-vm`.

## Install

Run these as the user who will own the pool, from this folder or any copy of it:

```sh
cli=ci-macbook-vm/cli.mjs
node $cli install-tart     --config my-pool.json   # pinned Tart, checksum-verified
node $cli install-softnet  --config my-pool.json   # only for network: softnet; prints one sudo command
node $cli install-firewall --config my-pool.json   # prints one sudo command (see below)
node $cli golden           --config my-pool.json   # builds the golden VM once
node $cli launch-agent install --config my-pool.json
```

`launch-agent install` copies the pool's own files, the governor included, into `<root>/source`. It also writes `<root>/pool.json` from your config the first time. After that, `<root>/pool.json` is the host's copy: edit it there, and a later install keeps it. The LaunchAgent runs `<root>/source/ci-macbook-vm/cli.mjs run --root <root>` and restarts the controller after a crash, not after `stop`.

Day to day:

```sh
node $cli status --root <root>            # VMs, clones and active records
node $cli stop --root <root>              # drain: idle guests retire, busy ones finish
node $cli recover --root <root>           # retire clones and registrations a crash left
node $cli run --once --config my-pool.json  # one job in the foreground, for a first test
```

`<root>` is `~/Library/Application Support/<app_support_folder>`, or the `--root` you passed at install.

## Golden images

`golden` pulls the pinned base image named in `ci-macbook-vm/pins.json`, boots a build VM from it, and runs `guest-provision.sh` (macOS) or `guest-provision-linux.sh` (Linux) inside it. That script installs the pinned Node.js, pnpm, Rust toolchain and GitHub Actions runner, each checked against its SHA-256. The script also installs the `start-runner` entry point the controller calls. The result is saved as a stopped VM, `<runner_name_prefix>-golden-<hash>`, and recorded in `<root>/golden.json`.

The hash covers the base image, every guest pin, the provisioning script and the disk size. Changing any of them builds a new golden beside the old one. The controller starts using the new golden after `stop` and a restart. Delete the old one with Tart (`TART_HOME=<root>/tart-home <root>/tools/tart-<version>/tart.app/Contents/MacOS/tart delete <name>`).

To bump a pin, change `pins.json` with the new URL and its published SHA-256. The base images are referenced by digest.

## Guest firewall (pf)

Guests run on Tart's shared NAT, which otherwise lets them reach the host and your LAN. `guest-firewall/` adds a pf anchor that blocks every connection a guest starts towards the host's own addresses, private and CGNAT ranges, link-local, multicast, and all IPv6. Guests keep DHCP, DNS through the NAT gateway, and outbound IPv4 internet. Replies to connections the host starts (`tart exec`) still pass. The rules key on the vmnet bridge interfaces, so a guest cannot dodge them with a spoofed source address.

`install-firewall` fills the templates in `guest-firewall/` with the names from your config. It stages the result under `<root>/tools/guest-firewall` and prints one `sudo` command. That command copies the staged files into a root-only temporary folder, checks each file's SHA-256 there, and then installs:

- the anchor and `apply.sh` under `/Library/Application Support/<guest_firewall_label>/`;
- a LaunchDaemon that reapplies the anchor at boot and every 5 minutes, and touches `applied` each time.

Set `guest_firewall_max_age_seconds` (for example `900`) once it is installed: the controller then admits no guest unless `applied` is that fresh.

## Two macOS guests per machine

macOS refuses a third macOS guest, whichever program starts it. This pool and CodePress App therefore share one count: before a macOS guest or golden build starts, it takes a kernel lock on `0` or `1` in `~/Library/Application Support/CodePress/macos-guests/`, and the `tart run` process holds it until it ends. A crash frees the place, so there is nothing to clean up.

- The pool admits and publishes no more guests than there are free places. The decision reason is `macos_guests`.
- A guest that loses the last place ends as `no_capacity` before a runner is registered, and the next tick tries again.
- If the folder cannot be used, the controller logs why and counts only its own guests.
- Linux guests take no place, and a Linux pool never creates the folder.

## Heartbeat variable

Every `heartbeat_seconds`, the controller writes the repository variable named by `variable`, as JSON:

```json
{
  "v": 1,
  "at": 1800000000,
  "free": 1,
  "max": 2,
  "labels": ["self-hosted", "macOS", "ARM64", "mac-vm"]
}
```

- `at` is the Unix time of the write.
- `free` counts the ready idle guests plus the new guests the governor would admit now.
- `max` is `max_guests`.

Losing the last free slot is written at once, and every controller exit, a crash included, writes `free: 0`. A reader should treat a stale `at` (a few heartbeats old) as `free: 0`.

## Removal

```sh
node $cli launch-agent uninstall --root <root>   # stop the controller and remove the LaunchAgent
node $cli recover --root <root>                  # delete any clone and runner registration left behind
sudo /bin/bash <root>/tools/guest-firewall/uninstall.sh   # if you installed the firewall
sudo rm -f <root>/tools/bin/softnet              # if you installed Softnet
rm -rf <root>                                    # Tart, its VMs (golden included), logs and metrics
gh variable delete <variable> --repo <repo>      # the heartbeat variable
```

Removing the guest firewall leaves pf itself enabled.

## Third-party licenses

These scripts are Apache-2.0 and redistribute none of the following software. Each one is downloaded on your machine, at your request:

- **Tart** (`install-tart`) and **Softnet** (`install-softnet`) are downloaded from their GitHub releases at the versions and checksums in `pins.json`. Both are licensed under the Fair Source License, FSL-1.1-ALv2, which converts to Apache-2.0 two years after each release. Check that your use is a Permitted Purpose under that license.
- **The macOS guest** comes from the base image in `pins.json` and is under Apple's macOS software license agreement. That license allows macOS virtual machines only on Apple-branded hardware, and at most two per host. The controller refuses a macOS pool with `max_guests` above 2.
- **The Linux guest** base image and the tools that `guest-provision*.sh` installs (Node.js, pnpm, Rust, the GitHub Actions runner) are under their own licenses.

## Follow-up

- Authenticate as a GitHub App instead of a personal `gh` login, so the pool does not depend on one person's token.

## Tests

From `packages/ci-runners`: `pnpm run test:node`.
