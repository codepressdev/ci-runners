# The GitHub App

The scheduler, the route guard and the git mirror call GitHub as one GitHub App. They never use a person's login. This page lists exactly what the App needs and why, and shows how to register it from a manifest.

## Permissions

Each permission below is needed by the calls named beside it. Nothing else is needed.

| Permission (manifest key)         | Access         | What needs it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| --------------------------------- | -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Actions (`actions`)               | Read and write | The scheduler reads demand: `GET /repos/{owner}/{repo}/actions/runs?status=…` (queued, in progress, waiting, pending), `GET …/actions/runs/{run_id}/jobs?filter=latest`, `GET …/actions/runs/{run_id}` and `GET …/actions/jobs/{job_id}`. It is also what lets the App subscribe to `workflow_job`. Write is for the reclaim retry (config `retry`, on by default with the EC2 spot provider): it reads `GET …/actions/runs/{run_id}/attempts/{attempt}/jobs` and re-runs a job lost to a spot reclaim with `POST …/actions/runs/{run_id}/rerun-failed-jobs` or `POST …/actions/jobs/{job_id}/rerun`. With `retry` off, Read is enough. |
| Administration (`administration`) | Read and write | The scheduler registers one just-in-time runner per VM: `POST …/actions/runners/generate-jitconfig`. It lists and removes runners: `GET …/actions/runners` and `DELETE …/actions/runners/{runner_id}`. For a private repository it reads `GET …/actions/permissions/fork-pr-workflows-private-repos`; it keeps warm runners only once that answer says fork pull request workflows cannot run.                                                                                                                                                                                                                                          |
| Contents (`contents`)             | Read           | The git mirror fetches `https://github.com/{owner}/{repo}.git` with an installation token it asks for with `contents: read` only, limited to the mirrored repositories.                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Metadata (`metadata`)             | Read           | Every App has it. The scheduler reads `GET /repos/{owner}/{repo}` to learn whether the repository is private.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| Variables (`actions_variables`)   | Read and write | The route guard reads, sets and unsets the route variables: `GET …/actions/variables`, `GET …/actions/variables/{name}`, `POST …/actions/variables`, `PATCH …/actions/variables/{name}` and `DELETE …/actions/variables/{name}`. The off-host guard asks for a token with this permission alone (see [hosted-fallback.md](hosted-fallback.md)).                                                                                                                                                                                                                                                                                         |

These calls use the App's own token (a JWT signed with its private key) and need no permission: `GET /repos/{owner}/{repo}/installation` (to find the installation; `doctor` makes the same call), `POST /app/installations/{installation_id}/access_tokens` and `DELETE /installation/token` (the off-host guard revokes a token that came back broader than it asked for).

Not needed: Checks, Workflows, Pull requests, Secrets, Issues and every organization or account permission. The off-host guard workflow's force-cancel step (`cancelled_runs.py`) uses that workflow's own `GITHUB_TOKEN`, not the App. The Mac pool uses a `gh` login, not the App (see [mac-pool.md](mac-pool.md)).

In the App settings page the Variables permission is listed as **Variables** under Repository permissions. After you register the App, open its Permissions page and check that it shows Variables: Read and write. If it does not, set it there.

An App registered before the reclaim retry has Actions: Read. To turn the retry on, open the App's Permissions page, set Actions to Read and write, and save. GitHub then asks the installation's owner to approve the new permission; until they do, the installation keeps Read and every re-run call is refused with 403. `doctor` reports this as `retry_permission` while `retry` is on.

## Webhook events

Subscribe to **`workflow_job`** only. The scheduler's listener applies `workflow_job` deliveries for the configured repositories and drops every other event (a `ping` is answered 200). In polling mode the App takes no events at all.

## The manifest

[`github-app-manifest.json`](github-app-manifest.json) is the App for webhook mode:

```json
{
  "name": "Acme CI runners",
  "url": "https://example.com",
  "hook_attributes": {
    "url": "https://ci.example.com/webhook",
    "active": true
  },
  "redirect_url": "http://localhost:8000/",
  "public": false,
  "default_permissions": {
    "actions": "write",
    "actions_variables": "write",
    "administration": "write",
    "contents": "read",
    "metadata": "read"
  },
  "default_events": ["workflow_job"]
}
```

Change these before you use it:

- `name`: App names are unique across GitHub. Pick your own.
- `url`: your organization's home page.
- `hook_attributes.url`: `<public_url>/webhook`. The listener takes a delivery on any `POST` path except `/place` and `/host/…`, so `/webhook` is a convention, not a requirement.
- `redirect_url`: where GitHub sends your browser after you create the App. Nothing has to listen there; you copy a code from the address bar (step 4 below).

For **polling mode**, turn the webhook off and drop the events:

```json
  "hook_attributes": {
    "url": "https://example.com",
    "active": false
  },
  "default_events": []
```

`public: false` keeps the App installable only on the account that owns it.

## Register the App from the manifest

1. Make a copy of the manifest and edit it as above:

   ```sh
   cp docs/github-app-manifest.json /tmp/acme-app-manifest.json
   ```

2. Write a one-button form that posts it to GitHub. For an organization use `https://github.com/organizations/<org>/settings/apps/new`; for a personal account use `https://github.com/settings/apps/new`:

   ```sh
   python3 - /tmp/acme-app-manifest.json > /tmp/register-app.html <<'EOF'
   import html, json, sys
   manifest = json.dumps(json.load(open(sys.argv[1])))
   print('<form action="https://github.com/organizations/acme/settings/apps/new" method="post">'
         f'<input type="hidden" name="manifest" value="{html.escape(manifest)}">'
         '<button>Create the GitHub App</button></form>')
   EOF
   ```

3. Open `/tmp/register-app.html` in a browser on any machine where you are signed in to GitHub as an owner of the organization. Press the button, check the name, and create the App.
4. GitHub redirects to `http://localhost:8000/?code=<code>`. The page does not need to load. Copy the code; it expires in one hour.
5. Exchange the code for the App's credentials:

   ```sh
   curl -fsS -X POST https://api.github.com/app-manifests/<code>/conversions -o app.json
   jq -r .id app.json                   # the App id: github_app.app_id
   jq -r .slug app.json                 # the App's URL name
   jq -r .pem app.json > app.pem        # the private key
   jq -r .webhook_secret app.json > webhook-secret   # webhook mode only
   rm app.json                          # it also holds the client secret
   ```

You can also create the App by hand under Settings, Developer settings, GitHub Apps, New GitHub App, with the permissions and event in the tables above. Then copy the App id from its General page, generate a key under **Private keys**, and, for webhook mode, set a webhook secret of your own.

## Install the App

1. Open `https://github.com/apps/<slug>/installations/new`, or the App's settings page and **Install App**.
2. Choose the owner of your repositories, then **Only select repositories**, and pick each repository in config.json's `repositories`.

Every served repository must be in that one installation, so they share one owner: the scheduler, the route guard and the git mirror all mint tokens from the installation of the primary repository (the first `repositories` entry). `github_app.installation_id` is optional; without it the installation is looked up from the primary repository.

`doctor` checks the installation on each configured repository (`app_installed`), and, while `retry` is on, that the primary repository's installation has Actions: Read and write (`retry_permission`).

## Where the key goes

The key file is the path in `github_app.private_key_path`. It must be readable by the CI user (the config's `name_prefix`, for example `acme`) and nobody else, because the scheduler, the route guard and the host caches all run as that user. Make the user first ([quickstart.md](quickstart.md), step 4), then:

```sh
sudo install -d -m 0755 /etc/acme-ci
sudo install -o acme -g acme -m 0400 app.pem /etc/acme-ci/app.pem
rm app.pem
```

In webhook mode the secret goes to `webhook.secret_path` the same way:

```sh
sudo install -o acme -g acme -m 0400 webhook-secret /etc/acme-ci/webhook-secret
rm webhook-secret
```

The key can register runners on every repository of the installation (Administration: write). Install the App only on the repositories this host serves, keep the App private, and read [../SECURITY.md](../SECURITY.md) for what the key is exposed to on the host.

To rotate the key: generate a new one under **Private keys**, put it at the same path, restart the services (`sudo systemctl --user -M acme@ restart ci-server-scheduler ci-server-route-guard` and `sudo systemctl restart ci-hostcache@gitmirror`), then delete the old key in the App settings.
