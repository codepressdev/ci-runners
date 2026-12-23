# The router action

The route variables ([hosted-fallback.md](hosted-fallback.md)) send every job of a class to the host while it is healthy. The router goes one step further: at the start of each run it asks the scheduler, class by class, whether the run's jobs would start sooner on the host or on GitHub-hosted runners, and routes them there.

The router is a GitHub Action, published as [`codepressdev/ci-route`](https://github.com/codepressdev/ci-route). It is plain Node.js with no dependencies. It posts the run's job counts to the scheduler's `/place` with a GitHub Actions OIDC token, and writes one `route_<class>` output per class: `server`, `hosted`, or empty. The step never fails.

## What the host needs

1. A public URL. GitHub-hosted runners call `/place`, so the scheduler must be reachable at `public_url` ([tunnels-and-polling.md](tunnels-and-polling.md)). In polling mode `/place` is served only once `public_url` is set.
2. An audience of your own in `config.json`. Without it every `/place` request is refused (401):

   ```json
   "router_oidc": { "audience": "acme-ci" }
   ```

3. Each repository's numeric ids, so a token must carry them as well as the name (`gh api repos/acme/widgets --jq '.id, .owner.id'`):

   ```json
   "repositories": [
     { "repository": "acme/widgets", "repository_id": 1001, "repository_owner_id": 1002 }
   ]
   ```

   An entry without `repository_id` is checked by name only, and the scheduler logs a warning.

4. Optionally, the `router` section. Its keys and defaults:

   | Key                    | Default       | Meaning                                                          |
   | ---------------------- | ------------- | ---------------------------------------------------------------- |
   | `enabled`              | true          | Whether `/place` answers placement requests                      |
   | `max_wait_s`           | 480           | Longest expected wait before a run is sent to a hosted runner    |
   | `hosted_daily_job_cap` | null (no cap) | Most jobs sent to hosted runners per UTC day                     |
   | `promise_ttl_s`        | 300           | Seconds a placed job that has not arrived still counts as demand |
   | `wait_percentile`      | 0.5           | Which of a run's jobs the expected wait describes, from 0 to 1   |
   | `decision_retention_s` | 172800        | Seconds a decision is kept, so a rerun gets the same answer      |

   A repository entry with `"hosted": false` always gets `server` for its local classes.

Re-run `install.sh` after changing the config.

## Inputs

| Input              | Required | Default                                                            | Meaning                                                                                                                                                                                                                                                                    |
| ------------------ | -------- | ------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `jobs`             | yes      |                                                                    | The job table: a JSON object of class to job count, such as `{"small": 4, "medium": 1}`. Each class gets a `route_<class>` output.                                                                                                                                         |
| `place_url`        | yes      |                                                                    | `<public_url>/place`. Must be `https`; plain `http` only to `127.0.0.1`, `::1` or `localhost`.                                                                                                                                                                             |
| `audience`         | yes      |                                                                    | The value of `router_oidc.audience` in the host's config.                                                                                                                                                                                                                  |
| `stage`            | no       | empty                                                              | A name for a later placement call in the same run (a lowercase job id), so it gets its own decision. Leave it empty for the run's first call.                                                                                                                              |
| `trusted_events`   | no       | `push schedule workflow_dispatch repository_dispatch pull_request` | Event names whose runs may ask, added to the default list by exact name (space or comma separated). A `pull_request` counts only when its head and base are this repository and the head is not a fork. `pull_request_target` is never trusted, and naming it is an error. |
| `tolerant_classes` | no       | empty                                                              | Classes whose malformed answer empties only that class's route (space or comma separated), such as a remote pool's classes. By default a malformed answer for any class empties every route.                                                                               |

Outputs:

- `route_<class>` for each class in `jobs`: `server`, `hosted`, or empty.
- `reasons`: a JSON object of the scheduler's reason for each answered class, `{}` when placement is unavailable.

Every output is empty, with a warning in the log, when an input is invalid, the event is not trusted, the job lacks `id-token: write`, the call fails or takes more than 15 seconds in all, or the answer is malformed. A call that got no answer, a 429 or a 5xx is tried once more within those 15 seconds. An empty route means "decide without the router".

## In a workflow

The route job runs on a GitHub-hosted runner and needs `id-token: write`. Pin the action to a commit:

```yaml
jobs:
  route:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      id-token: write
    outputs:
      small: ${{ steps.route.outputs.route_small }}
      medium: ${{ steps.route.outputs.route_medium }}
    steps:
      - id: route
        uses: codepressdev/ci-route@<commit sha>
        with:
          jobs: '{"small": 4, "medium": 1}'
          place_url: https://ci.example.com/place
          audience: acme-ci

  test:
    needs: route
    runs-on: ${{ needs.route.outputs.small == 'hosted' && 'ubuntu-latest' || fromJSON(vars.RUNNER_LINUX_SMALL || '"ubuntu-latest"') }}
    steps:
      - run: echo "on ${{ runner.name }}"

  build:
    needs: route
    runs-on: ${{ needs.route.outputs.medium == 'hosted' && 'ubuntu-latest' || fromJSON(vars.RUNNER_LINUX_MEDIUM || '"ubuntu-latest"') }}
    steps:
      - run: echo "on ${{ runner.name }}"
```

This combines the router with the route variables:

- `hosted`: the job goes to the hosted label.
- `server`, or empty: the job follows the route variable, which the route guard unsets when the host is unhealthy. So an unhealthy host still sends jobs to hosted runners, whatever the router said, and a router that cannot answer changes nothing.

The counts in `jobs` should match the jobs the run really starts on each class: the scheduler counts them as coming demand for `promise_ttl_s`. The classes `/place` answers for are the host's own placement classes: `small`, `medium` and `large` (a `fast` job is placed with `small`).

## Protocol

The action posts `{"v": 1, "run_id", "run_attempt", "workflow", "stage"?, "counts": {class: n}}` with `Authorization: Bearer <OIDC token>`. The scheduler answers `{"routes": {class: {"route", "expected_wait_s", "reason"}}}`. The action's own README has the full rules.
