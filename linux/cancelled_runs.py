#!/usr/bin/env python3
"""Force-cancel cancelled runs that only wait on the CI server. Stdlib only.

When a run is cancelled (by a person, or by `cancel-in-progress` for a newer push), GitHub
still runs its `if: always()` jobs, and the run is not finished until they finish. ci.yml's
`ci-gate` is one, on a server label. When the server is down, no runner ever takes it, so
the cancelled run stays "queued" and keeps its concurrency group: the newer run of the same
branch waits behind it until a person force-cancels it, for as long as the server is down.
Unsetting the routes does not help: a job keeps the labels it was created with.

This runs as the last step of the off-host route guard workflow's probe job, on a hosted
runner, so it works while the server is dead. A run is force-cancelled only when all of these hold:

- GitHub itself says the run was cancelled: one of its cancelled jobs carries GitHub's
  cancellation annotation ("Canceling since a higher priority waiting request ... exists" or
  "The run was canceled by @..."). A job that timed out also reads `cancelled`, but carries a
  different message, so a run with timed-out jobs is never taken for a cancelled one;
- every job of the run that has not finished is `queued` on a server label set
  (`self-hosted` plus a `<label_prefix>-<class>` label, the label prefix from `--config`'s names,
  ci_names.py; without `--config`, the default names') with no runner. A run with any job
  running, or waiting on a hosted label, is left alone;
- the cancellation and every such job are older than the deadline,
  `CI_CANCELLED_RUN_DEADLINE_S` (900 s, above a busy server's slowest usual job start), so a
  healthy server always gets the chance to run the job first.

`--repo` names the repository to sweep; it defaults to `--config`'s primary repository.

Force-cancelling ends the run as `cancelled`; its required `ci-gate` check is then cancelled,
never passed. Every decision is one JSON line on stderr. The command always exits 0: the
guard workflow's conclusion is the off-host probe's strike count (route_guard.py
`previous_run_failed`), which this must not change.
"""

import argparse
import calendar
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

import ci_names
import ci_runtime_config

API = "https://api.github.com"
DEADLINE_ENV = "CI_CANCELLED_RUN_DEADLINE_S"
DEFAULT_DEADLINE_S = 900.0
# The run statuses a cancelled run that still waits on an always() job is listed under.
ACTIVE_STATUSES = ("queued", "in_progress")
# The start of a server class's runner label without --config: the default names' `<label_prefix>-`.
SERVER_LABEL_PREFIX = ci_names.DEFAULT.label_prefix + "-"
# GitHub's annotation on a job it cancelled because the whole run was cancelled.
CANCEL_MARKERS = ("Canceling since a higher priority waiting request", "The run was canceled by")
ANNOTATION_READS_PER_RUN = 5  # cancelled jobs whose annotations are read, newest first
RUNS_PER_PAGE = 100
MAX_PAGES = 5


def log(event, **fields):
    print(json.dumps({"event": event, **fields}, default=str), file=sys.stderr, flush=True)


def parse_time(value):
    if not value:
        return None
    try:
        return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


def deadline_from_env(env=os.environ):
    raw = env.get(DEADLINE_ENV)
    if raw in (None, ""):
        return DEFAULT_DEADLINE_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_DEADLINE_S
    return value if value > 0 else DEFAULT_DEADLINE_S


def waits_on_server(job, label_prefix=SERVER_LABEL_PREFIX):
    """Queued on an exact server label set with no runner: only the server can take it. `label_prefix` is the
    start of a server class's label, `<label_prefix>-`."""
    labels = job.get("labels") or []
    return (
        job.get("status") == "queued"
        and not job.get("runner_name")
        and "self-hosted" in labels
        and any(isinstance(label, str) and label.startswith(label_prefix) for label in labels)
    )


def is_cancel_annotation(message):
    return isinstance(message, str) and message.startswith(CANCEL_MARKERS)


def decide(run, jobs, cancelled_at, now, deadline_s, label_prefix=SERVER_LABEL_PREFIX):
    """("force_cancel" | "keep", reason). `cancelled_at` is when GitHub's cancellation
    annotation says the run was cancelled, or None when no job carries one."""
    if run.get("status") not in ACTIVE_STATUSES:
        return "keep", "run_not_active"
    unfinished = [job for job in jobs if job.get("status") != "completed"]
    if not unfinished:
        return "keep", "nothing_unfinished"
    if not all(waits_on_server(job, label_prefix) for job in unfinished):
        return "keep", "running_or_not_server"
    if cancelled_at is None:
        return "keep", "not_cancelled"
    started = [parse_time(job.get("created_at")) for job in unfinished]
    if any(t is None for t in started):
        return "keep", "unreadable_time"
    waited_since = max([cancelled_at, *started])
    if now - waited_since < deadline_s:
        return "keep", "within_deadline"
    return "force_cancel", "cancelled_run_waits_on_server"


class GithubError(Exception):
    def __init__(self, status, path):
        super().__init__(f"{status} on {path}")
        self.status, self.path = status, path


class Github:
    def __init__(self, repo, token, opener=urllib.request.urlopen, user_agent=ci_names.DEFAULT.user_agent):
        self.repo, self.token, self.opener, self.user_agent = repo, token, opener, user_agent

    def request(self, method, path):
        url = path if path.startswith("https://") else f"{API}{path}"
        request = urllib.request.Request(
            url,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": self.user_agent,
            },
        )
        try:
            with self.opener(request, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            raise GithubError(error.code, url.removeprefix(API)) from None
        except (OSError, http.client.HTTPException):
            raise GithubError(None, url.removeprefix(API)) from None
        try:
            return json.loads(body) if body else None
        except ValueError:
            raise GithubError(None, url.removeprefix(API)) from None

    def pages(self, path, key):
        items = []
        for page in range(1, MAX_PAGES + 1):
            sep = "&" if "?" in path else "?"
            chunk = (self.request("GET", f"{path}{sep}per_page={RUNS_PER_PAGE}&page={page}") or {}).get(key) or []
            items.extend(chunk)
            if len(chunk) < RUNS_PER_PAGE:
                break
        return items

    def active_runs(self):
        runs = {}
        for status in ACTIVE_STATUSES:
            for run in self.pages(f"/repos/{self.repo}/actions/runs?status={status}", "workflow_runs"):
                runs[run["id"]] = run
        return list(runs.values())

    def jobs(self, run_id):
        return self.pages(f"/repos/{self.repo}/actions/runs/{run_id}/jobs?filter=latest", "jobs")

    def annotations(self, job):
        """The job's check-run annotations. Every other path here is built from `self.repo`; this
        URL comes from GitHub, so it is read only when it is a check run of the same repository."""
        url = job.get("check_run_url")
        prefix = f"{API}/repos/{self.repo}/check-runs/"
        if not isinstance(url, str) or not url.startswith(prefix) or not url[len(prefix):].isdigit():
            return []
        return self.request("GET", f"{url}/annotations") or []

    def force_cancel(self, run_id):
        self.request("POST", f"/repos/{self.repo}/actions/runs/{run_id}/force-cancel")


def cancelled_at(github, jobs):
    """When GitHub cancelled the run, from the newest cancelled job carrying its annotation."""
    cancelled = [job for job in jobs if job.get("conclusion") == "cancelled"]
    cancelled.sort(key=lambda job: parse_time(job.get("completed_at")) or 0, reverse=True)
    for job in cancelled[:ANNOTATION_READS_PER_RUN]:
        if any(is_cancel_annotation(note.get("message")) for note in github.annotations(job)):
            return parse_time(job.get("completed_at"))
    return None


def sweep(github, now, deadline_s, dry_run=False, label_prefix=SERVER_LABEL_PREFIX):
    """Look at every active run once; returns the ids force-cancelled (or that would be)."""
    released = []
    for run in github.active_runs():
        updated = parse_time(run.get("updated_at"))
        # A run that changed within the deadline cannot have waited that long since its
        # cancellation; skipping it keeps the sweep to a few reads.
        if updated is None or now - updated < deadline_s:
            continue
        try:
            jobs = github.jobs(run["id"])
            unfinished = [job for job in jobs if job.get("status") != "completed"]
            if not unfinished or not all(waits_on_server(job, label_prefix) for job in unfinished):
                continue
            when = cancelled_at(github, jobs)
        except GithubError as error:
            # One run deleted mid-sweep, or a 5xx on its reads, must not cost every later run
            # its release; this run is looked at again on the next tick.
            log("cancelled_run_read_failed", run=run["id"], status=error.status, path=error.path)
            continue
        action, reason = decide(run, jobs, when, now, deadline_s, label_prefix)
        fields = dict(run=run["id"], workflow=run.get("path"), branch=run.get("head_branch"),
                      waiting=[job.get("name") for job in unfinished], reason=reason)  # fmt: skip
        if action != "force_cancel":
            log("cancelled_run_kept", **fields)
            continue
        if dry_run:
            log("cancelled_run_would_force_cancel", **fields)
        else:
            github.force_cancel(run["id"])
            log("cancelled_run_force_cancelled", **fields)
        released.append(run["id"])
    return released


def main(argv=None, opener=urllib.request.urlopen, now=time.time, env=os.environ):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", help="a copy of the server's config.json: its names' label prefix and repository")
    parser.add_argument("--repo", help="default: the config's primary repository")
    parser.add_argument("--dry-run", action="store_true", help="log what would be force-cancelled, change nothing")
    args = parser.parse_args(argv)
    names, repo = ci_names.DEFAULT, args.repo
    try:
        if args.config:
            raw = ci_runtime_config.read(args.config)
            names = ci_names.from_config(raw)
            repo = repo or ci_runtime_config.repositories(raw)[0]
        if not repo:
            raise ci_runtime_config.RuntimeConfigError("missing_repositories", "pass --repo or --config")
    except OSError as error:
        log("cancelled_runs_failed", code="missing_config", detail=f"{args.config}: {error.strerror or error}")
        return 0
    except (ci_names.NamesError, ci_runtime_config.RuntimeConfigError) as error:
        log("cancelled_runs_failed", code=error.code, detail=str(error))
        return 0
    token = env.get("GH_TOKEN")
    if not token:
        log("cancelled_runs_failed", detail="GH_TOKEN is empty")
        return 0
    deadline_s = deadline_from_env(env)
    try:
        released = sweep(Github(repo, token, opener, names.user_agent), now(), deadline_s, args.dry_run,
                         names.label_prefix + "-")
    except GithubError as error:
        log("cancelled_runs_failed", status=error.status, path=error.path)
        print(f"::warning::cancelled-run sweep failed: {error.status} on {error.path}", flush=True)
        return 0
    log("cancelled_runs_swept", deadline_s=deadline_s, released=released, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
