# Hosted fallback: the route variables

Jobs choose their runner with repository variables, and the route guard on the host sets or unsets those variables. When the host is healthy a job runs on it; when it is not, the job runs on a GitHub-hosted runner. A broken host never blocks CI.

## The variables

`route_guard.route_variables` in `config.json` names the variables the guard owns, each mapped to a class:

```json
"route_guard": {
  "enabled": true,
  "classes": ["small", "medium"],
  "route_variables": {
    "RUNNER_LINUX_SMALL": "small",
    "RUNNER_LINUX_MEDIUM": "medium"
  }
}
```

The section is required: without `route_variables` the guard refuses to start (`missing_route_variables`). The variable names must start with `RUNNER_`.

Each variable has one of two states in the primary repository (the first `repositories` entry):

- **Set**: the class's labels on this host, as a compact JSON array. With `name_prefix` `acme` that is `["self-hosted","Linux","X64","acme-ci-small"]`.
- **Unset**: the job uses its fallback.

`route_guard.classes` lists the classes (or single variable names) the guard turns on while the host is healthy. A variable not covered by it stays unset.

## In a workflow

Read the variable with a GitHub-hosted fallback:

```yaml
jobs:
  test:
    runs-on: ${{ fromJSON(vars.RUNNER_LINUX_SMALL || '"ubuntu-latest"') }}
  build:
    runs-on: ${{ fromJSON(vars.RUNNER_LINUX_MEDIUM || '"ubuntu-latest"') }}
```

When the variable is set, `fromJSON` turns it into the label array. When it is unset, it turns `"ubuntu-latest"` into the string `ubuntu-latest`. Use whatever hosted label fits each class, including a larger runner your organization has.

In a public repository, keep pull requests from forks on hosted runners:

```yaml
runs-on: ${{ github.event.pull_request.head.repo.fork && 'ubuntu-latest' || fromJSON(vars.RUNNER_LINUX_SMALL || '"ubuntu-latest"') }}
```

See [../SECURITY.md](../SECURITY.md) for why.

GitHub reads `vars.*` when a workflow run is created. A flip moves the runs created after it; runs already created keep the labels they got.

## What the guard does

The guard runs as the user service `ci-server-route-guard`. It does nothing until `route_guard.enabled` is true. Every `route_guard.tick_s` (15 s) it reads the scheduler's `/status.json`, fcd's health and, when `public_url` is set, `<public_url>/health`. Then:

- **Unset every route** when the scheduler, fcd or the tunnel has been unhealthy for `unhealthy_s` (60 s), or at once when jobs start slowly (p95 over `latency_p95_max_s`, 30 s, with enough samples), a queued job has had no runner for `queued_unserved_s` (90 s), or runners of a class keep failing to come online.
- **Set the routes back** after `restore_after_s` (600 s) of unbroken health. This is also how long the first "on" takes after you enable the guard.
- **Keep the routes** when a class is only full. Its jobs wait on the host for room; only ill health sends them to hosted runners. On a controller-only host a plugin class is full when its fleet reports that a limit holds its starts back (`remote.classes.<class>.full_age_s` in `/status.json`), while it is live and still gives jobs to runners (or, when classes share the limit, any of them does). A launch backoff counts as full only when it follows a brief launch failure. An unhealthy fleet or a class that has stopped taking jobs is not full, and a full class does not excuse another one whose jobs wait: those unset the routes. [EC2 spot](ec2-spot.md#a-full-class) has the exact rule.
- **Notice a host that is up but has stopped starting jobs,** when `route_guard.stall_mode` is set (default `"off"`): a job of a regular class has waited over `stall_wait_s` (300 s) and no regular class has started one for `stall_no_start_s` (420 s). `"report"` only records what it would do, in `guard/stall-report.jsonl` and on `/status`; `"act"` unsets every route until the host has proven itself for `restore_after_s`, and a maintenance hold does not cut that short. Run `"report"` for a day and compare it with `linux/stall_replay.py compare` first.
- **Warn, and keep the routes,** when the root filesystem (`route_guard.root_path`, `/`) has less than `root_free_warn_gb` (476.5 GB) free: `state.json` and `/status` show `root_free_low:<free>GB:warn=<threshold>GB` under `warnings`. Only below `root_free_critical_gb` (5 GB), for `unhealthy_s`, is it a health reason that unsets the routes. Lower `root_free_warn_gb` on a host with a smaller root.

It writes "on" only after a successful read of the variables in the same tick, and reads every write back. A guard that cannot reach GitHub changes nothing. `linux/route_guard.py` documents every rule and setting.

To see what it sees and whether it may write:

```sh
sudo -u acme python3 /home/acme/ci-server/guard/bin/route_guard.py check --root /home/acme/ci-server
```

Its live view is `/home/acme/ci-server/guard/state.json`, and every flip is a line in `/home/acme/ci-server/guard/flips.jsonl` (both described in `schemas/`). The status page shows them too.

## Planned maintenance

A maintenance hold keeps CI on the host through a short planned window, such as an upgrade or an image swap. While it lasts, the guard does not turn routes off and turns them back on if they are off, and the scheduler starts no new VM. Runs queue on the host and wait.

```sh
sudo -u acme /home/acme/ci-server/guard/bin/ci-maint --root /home/acme/ci-server hold --reason upgrade --max 30m
sudo -u acme /home/acme/ci-server/guard/bin/ci-maint --root /home/acme/ci-server release
```

A hold ends by itself after `--max` (at most one hour).

## The off-host guard

A guard on the host cannot see the whole host die. The off-host guard is a scheduled workflow on a GitHub-hosted runner that probes `<public_url>/health` every five minutes. When the probe fails twice in a row, it unsets every route. It never sets one. It needs a `public_url` (webhook mode, or polling mode with a tunnel); in polling mode without one there is nothing to probe, so unset the routes by hand if the host goes down (below).

It reads a copy of the host's config with only what it needs. Commit it to the repository, for example as `.github/ci-runners.json`:

```json
{
  "repositories": ["acme/widgets"],
  "name_prefix": "acme",
  "public_url": "https://ci.example.com",
  "route_guard": {
    "route_variables": {
      "RUNNER_LINUX_SMALL": "small",
      "RUNNER_LINUX_MEDIUM": "medium"
    }
  }
}
```

Set it up once:

1. Add a repository variable `CI_APP_ID` with the App id.
2. Add an environment `ci-route-guard` that deploys from the default branch only, with a secret `CI_APP_PRIVATE_KEY` holding the App's private key. An environment secret keeps the key out of every other job.
3. Add the workflow as `.github/workflows/ci-route-guard.yml`. The probe reads that workflow's earlier runs to count strikes; with another file name, pass `--workflow <name>`.

```yaml
name: CI route guard (off-host)

on:
  schedule:
    - cron: "*/5 * * * *"
  workflow_dispatch:

permissions: {}

concurrency:
  group: ci-route-guard
  cancel-in-progress: false

jobs:
  probe:
    runs-on: ubuntu-latest
    timeout-minutes: 7
    permissions:
      actions: write # cancelled_runs.py force-cancels runs; the probe only reads runs
      checks: read
      contents: read
    outputs:
      confirmed: ${{ steps.probe.outputs.confirmed }}
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/checkout@v4
        with:
          repository: codepressdev/ci-runners
          ref: <commit sha>
          path: .ci-runners
          persist-credentials: false
      - name: Probe the host through the tunnel
        id: probe
        timeout-minutes: 3
        env:
          GH_TOKEN: ${{ github.token }}
        run: python3 .ci-runners/linux/route_guard.py offhost-probe --config .github/ci-runners.json
      - name: Force-cancel cancelled runs that only wait on the host
        if: always()
        continue-on-error: true
        timeout-minutes: 2
        env:
          GH_TOKEN: ${{ github.token }}
        run: python3 .ci-runners/linux/cancelled_runs.py --config .github/ci-runners.json

  unset:
    needs: probe
    if: ${{ always() && needs.probe.outputs.confirmed == 'true' }}
    runs-on: ubuntu-latest
    timeout-minutes: 5
    environment: ci-route-guard
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/checkout@v4
        with:
          repository: codepressdev/ci-runners
          ref: <commit sha>
          path: .ci-runners
          persist-credentials: false
      - name: Unset every route
        env:
          CI_APP_ID: ${{ vars.CI_APP_ID }}
          CI_APP_PRIVATE_KEY: ${{ secrets.CI_APP_PRIVATE_KEY }}
        run: python3 .ci-runners/linux/route_guard.py offhost-unset --config .github/ci-runners.json
```

Keep this workflow on hosted labels only: it must run while the host is down.

A host can also be up, start no jobs, and have its own guard down. With `route_guard.offhost_stall_mode` in the copy of the config, `offhost-probe` reads the `starts` block of `/health` for that case: `"report"` writes a notice and the job summary, `"act"` sets `confirmed` while the command still exits 0, and `"off"` (the default) reads nothing. It acts only on a stall that has lasted 5 minutes, outside a maintenance hold, when the host's guard has `stall_mode` `"act"` and has not written its state for 120 s. Give the probe step the current value of every route variable, one a line, as `ROUTES`; when all are blank there is nothing to unset.

`offhost-alert` keeps one GitHub issue open while such a stall, or one the host's guard acted on, has had the routes off for 15 minutes, and closes it when the routes are back. Run it after the probe with `if: steps.probe.outputs.confirmed != 'true'`, `continue-on-error: true`, `STARTS: ${{ steps.probe.outputs.starts }}`, and `issues: write` on the job. It learns when the routes went off, and that a stall was why, from the workflow's earlier runs (`--workflow`). So keep the job names `probe` and `unset` above, and let the run's title end in how the run found the routes, with every route variable in it: `run-name: CI route guard, routes ${{ (vars.A || vars.B) && 'set' || 'unset' }}`. Without that title it opens an issue only for a stall the host's guard, still running, acted on. `--guide <url>` adds a link for people whose run is stuck.

`offhost-unset` mints its own installation token for the primary repository with the Variables permission and nothing else, checks what GitHub issued, and revokes a token that carries more. It masks the token before using it.

`cancelled_runs.py` covers one more case. A cancelled run still runs its `if: always()` jobs; when one is queued on the host's labels and the host is down, the run never finishes and holds its concurrency group. The step force-cancels such a run once GitHub's own annotation says it was cancelled and its only unfinished jobs have waited on the host's labels for `CI_CANCELLED_RUN_DEADLINE_S` (900 s). It uses the workflow's token, which is why the probe job has `actions: write` and `checks: read`.

Without `--config`, or with a config that lacks what a command needs, both commands log the refusal by name (`missing_config`, `missing_public_url`, `missing_route_variables`, `missing_repositories`) and exit 2. They never guess. Classes your host config routes but the copy does not list can go in `route_guard.offhost_extra_routes` of the host config; the off-host guard unsets those too but never sets them.

## Unsetting the routes by hand

From the host, with the App's key:

```sh
sudo sh -c 'CI_APP_ID=1001 CI_APP_PRIVATE_KEY="$(cat /etc/acme-ci/app.pem)" \
  python3 -B /opt/ci-runners/linux/route_guard.py offhost-unset --config /home/acme/ci-server/config.json'
```

From any machine with the GitHub CLI and admin rights on the repository:

```sh
gh variable delete RUNNER_LINUX_SMALL --repo acme/widgets
gh variable delete RUNNER_LINUX_MEDIUM --repo acme/widgets
```

If the guard on the host is running and enabled, it sets the routes again after 10 minutes of health. Stop it first (`sudo systemctl --user -M acme@ stop ci-server-route-guard`), or set `route_guard.enabled` to false and re-run `install.sh`.
