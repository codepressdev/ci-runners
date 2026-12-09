import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error

import cancelled_runs

# The default names' labels (ci_names.DEFAULT): what a sweep without --config recognises.
FAST = ["self-hosted", "Linux", "X64", "ci-runners-fast"]
MEDIUM = ["self-hosted", "Linux", "X64", "ci-runners-medium"]
HOSTED = ["blacksmith-2vcpu-ubuntu-2404-arm"]
CONCURRENCY = "Canceling since a higher priority waiting request for CI-refs/pull/1/merge exists"
BY_PERSON = "The run was canceled by @someone."
TIMEOUT = "The job has exceeded the maximum execution time of 10m0s"
RUN_ID = 4242
CANCEL_AT = "2026-12-01T09:22:56Z"
NOW = cancelled_runs.parse_time(CANCEL_AT) + 901


def job(job_id, name, status, conclusion=None, labels=FAST, runner="", created="2026-12-01T09:13:03Z",
        completed=None):  # fmt: skip
    return {
        "id": job_id, "name": name, "status": status, "conclusion": conclusion, "labels": labels,
        "runner_name": runner, "created_at": created, "completed_at": completed,
        "check_run_url": f"https://api.github.com/repos/o/r/check-runs/{job_id}",
    }  # fmt: skip


def observed_jobs():
    """A cancelled run while the server is down: shards cancelled by their timeout on dead runners,
    a report job cancelled with the run, ci-gate (if: always()) still queued on a server label."""
    return [
        job(1, "Python Backend Test (Shard 2/9)", "completed", "cancelled", MEDIUM, "fc-ci-0e25",
            "2026-12-01T08:47:55Z", "2026-12-01T09:08:53Z"),  # fmt: skip
        job(2, "ci-gate", "queued"),
        job(3, "ci-cost-report / report", "completed", "cancelled", completed=CANCEL_AT),
    ]


class FakeGithub:
    def __init__(self, runs, jobs, annotations):
        self.runs, self.job_map, self.notes = runs, jobs, annotations
        self.cancelled, self.annotation_reads, self.job_reads = [], 0, 0

    def active_runs(self):
        return self.runs

    def jobs(self, run_id):
        self.job_reads += 1
        return self.job_map[run_id]

    def annotations(self, job):
        self.annotation_reads += 1
        return [{"message": m} for m in self.notes.get(job["id"], [])]

    def force_cancel(self, run_id):
        self.cancelled.append(run_id)


def run(status="queued", updated=CANCEL_AT, run_id=RUN_ID):
    return {"id": run_id, "status": status, "updated_at": updated, "path": ".github/workflows/ci.yml"}


def sweep(github, now=NOW, deadline=900.0, dry_run=False):
    with contextlib.redirect_stderr(io.StringIO()) as err:
        released = cancelled_runs.sweep(github, now, deadline, dry_run)
    return released, [json.loads(line) for line in err.getvalue().splitlines()]


class SweepTests(unittest.TestCase):
    def test_the_observed_cancelled_run_is_force_cancelled_once_the_deadline_passes(self):
        github = FakeGithub([run()], {RUN_ID: observed_jobs()}, {3: [CONCURRENCY], 1: [TIMEOUT]})
        released, events = sweep(github)
        self.assertEqual(released, [RUN_ID])
        self.assertEqual(github.cancelled, [RUN_ID])
        self.assertEqual(events[-1]["event"], "cancelled_run_force_cancelled")
        self.assertEqual(events[-1]["waiting"], ["ci-gate"])

    def test_a_run_cancelled_by_a_person_counts_the_same(self):
        github = FakeGithub([run()], {RUN_ID: observed_jobs()}, {3: [BY_PERSON]})
        self.assertEqual(sweep(github)[0], [RUN_ID])

    def test_nothing_happens_before_the_deadline(self):
        github = FakeGithub([run(updated="2026-12-01T09:00:00Z")], {RUN_ID: observed_jobs()}, {3: [CONCURRENCY]})
        released, events = sweep(github, now=NOW - 2)
        self.assertEqual((released, github.cancelled), ([], []))
        self.assertEqual(events[-1]["reason"], "within_deadline")

    def test_the_deadline_counts_from_the_newest_waiting_job_not_only_the_cancellation(self):
        jobs = observed_jobs()
        jobs[1]["created_at"] = "2026-12-01T09:30:00Z"  # created after the cancellation
        github = FakeGithub([run(updated="2026-12-01T09:00:00Z")], {RUN_ID: jobs}, {3: [CONCURRENCY]})
        self.assertEqual(sweep(github)[0], [])
        self.assertEqual(sweep(github, now=NOW + 3600)[0], [RUN_ID])

    def test_a_run_whose_jobs_only_timed_out_is_never_force_cancelled(self):
        jobs = observed_jobs()
        jobs[2]["conclusion"] = "failure"  # no job cancelled with the run
        github = FakeGithub([run()], {RUN_ID: jobs}, {1: [TIMEOUT]})
        released, events = sweep(github, now=NOW + 86_400)
        self.assertEqual((released, github.cancelled), ([], []))
        self.assertEqual(events[-1]["reason"], "not_cancelled")

    def test_a_running_run_is_never_force_cancelled_nor_its_annotations_read(self):
        jobs = observed_jobs()
        jobs.append(job(4, "Python Backend Test (Shard 3/9)", "in_progress", labels=MEDIUM, runner="fc-ci-1"))
        github = FakeGithub([run(status="in_progress")], {RUN_ID: jobs}, {3: [CONCURRENCY]})
        released, _ = sweep(github, now=NOW + 86_400)
        self.assertEqual((released, github.cancelled, github.annotation_reads), ([], [], 0))

    def test_a_queued_job_already_assigned_a_runner_keeps_the_run(self):
        jobs = observed_jobs()
        jobs[1]["runner_name"] = "fc-ci-abc"
        github = FakeGithub([run()], {RUN_ID: jobs}, {3: [CONCURRENCY]})
        self.assertEqual(sweep(github)[0], [])

    def test_a_cancelled_run_waiting_on_a_hosted_label_is_left_to_github(self):
        jobs = observed_jobs()
        jobs[1]["labels"] = HOSTED
        github = FakeGithub([run()], {RUN_ID: jobs}, {3: [CONCURRENCY]})
        self.assertEqual(sweep(github)[0], [])

    def test_a_recently_updated_run_costs_no_job_read(self):
        github = FakeGithub([run(updated="2026-12-01T09:37:00Z")], {RUN_ID: observed_jobs()}, {3: [CONCURRENCY]})
        self.assertEqual(sweep(github)[0], [])
        self.assertEqual(github.job_reads, 0)

    def test_a_run_whose_reads_fail_is_skipped_and_the_next_run_is_still_released(self):
        class Flaky(FakeGithub):
            def jobs(self, run_id):
                if run_id == 1:
                    raise cancelled_runs.GithubError(404, "/repos/o/r/actions/runs/1/jobs")
                return super().jobs(run_id)

        github = Flaky([run(run_id=1), run()], {RUN_ID: observed_jobs()}, {3: [CONCURRENCY]})
        released, events = sweep(github)
        self.assertEqual((released, github.cancelled), ([RUN_ID], [RUN_ID]))
        self.assertIn({"event": "cancelled_run_read_failed", "run": 1, "status": 404,
                       "path": "/repos/o/r/actions/runs/1/jobs"}, events)  # fmt: skip

    def test_dry_run_logs_and_changes_nothing(self):
        github = FakeGithub([run()], {RUN_ID: observed_jobs()}, {3: [CONCURRENCY]})
        released, events = sweep(github, dry_run=True)
        self.assertEqual((released, github.cancelled), ([RUN_ID], []))
        self.assertEqual(events[-1]["event"], "cancelled_run_would_force_cancel")

    def test_a_completed_run_is_kept(self):
        self.assertEqual(cancelled_runs.decide(run(status="completed"), observed_jobs(), 0.0, NOW, 900)[1],
                         "run_not_active")  # fmt: skip


class DeadlineTests(unittest.TestCase):
    def test_the_deadline_reads_its_env_var_with_the_production_default(self):
        self.assertEqual(cancelled_runs.deadline_from_env({}), 900.0)
        self.assertEqual(cancelled_runs.deadline_from_env({cancelled_runs.DEADLINE_ENV: "30"}), 30.0)
        for bad in ("", "x", "0", "-5"):
            self.assertEqual(cancelled_runs.deadline_from_env({cancelled_runs.DEADLINE_ENV: bad}), 900.0)


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class MainTests(unittest.TestCase):
    def test_a_github_failure_warns_and_still_exits_zero(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 502, "bad", {}, None)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cancelled_runs.main(["--repo", "o/r"], opener=opener, now=lambda: NOW, env={"GH_TOKEN": "t"})
        self.assertEqual(code, 0)
        self.assertIn("::warning::", out.getvalue())
        events = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
        self.assertEqual(events[-1], {"event": "cancelled_runs_failed", "status": 502,
                                      "path": "/repos/o/r/actions/runs?status=queued&per_page=100&page=1"})  # fmt: skip

    def test_the_real_client_force_cancels_through_the_rest_api(self):
        calls = []
        now_run = {**run(), "head_branch": "b"}
        replies = {
            "/repos/o/r/actions/runs?status=queued&per_page=100&page=1": {"workflow_runs": [now_run]},
            "/repos/o/r/actions/runs?status=in_progress&per_page=100&page=1": {"workflow_runs": []},
            f"/repos/o/r/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100&page=1": {"jobs": observed_jobs()},
            "/repos/o/r/check-runs/3/annotations": [{"message": CONCURRENCY}],
            f"/repos/o/r/actions/runs/{RUN_ID}/force-cancel": None,
        }

        def opener(request, timeout):
            path = request.full_url.removeprefix(cancelled_runs.API)
            calls.append((request.get_method(), path))
            body = replies[path]
            return Reply(b"" if body is None else json.dumps(body).encode())

        with contextlib.redirect_stderr(io.StringIO()):
            code = cancelled_runs.main(["--repo", "o/r"], opener=opener, now=lambda: NOW, env={"GH_TOKEN": "t"})
        self.assertEqual(code, 0)
        self.assertIn(("POST", f"/repos/o/r/actions/runs/{RUN_ID}/force-cancel"), calls)
        self.assertTrue(all(path.startswith("/repos/o/r/") for _, path in calls))

    def serve(self, argv, labels=FAST, repo="o/r"):
        """main(argv) against a GitHub holding the cancelled run of observed_jobs() in `repo`, its waiting job on
        `labels`: (exit status, the calls made, the logged events)."""
        calls, jobs = [], observed_jobs()
        jobs[1]["labels"] = labels
        for one in jobs:
            one["check_run_url"] = one["check_run_url"].replace("/repos/o/r/", f"/repos/{repo}/")
        replies = {
            f"/repos/{repo}/actions/runs?status=queued&per_page=100&page=1": {"workflow_runs": [run()]},
            f"/repos/{repo}/actions/runs?status=in_progress&per_page=100&page=1": {"workflow_runs": []},
            f"/repos/{repo}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100&page=1": {"jobs": jobs},
            f"/repos/{repo}/check-runs/3/annotations": [{"message": CONCURRENCY}],
            f"/repos/{repo}/actions/runs/{RUN_ID}/force-cancel": None,
        }

        def opener(request, timeout):
            path = request.full_url.removeprefix(cancelled_runs.API)
            calls.append((request.get_method(), path, request.get_header("User-agent")))
            body = replies[path]
            return Reply(b"" if body is None else json.dumps(body).encode())

        with contextlib.redirect_stderr(io.StringIO()) as err:
            code = cancelled_runs.main(argv, opener=opener, now=lambda: NOW, env={"GH_TOKEN": "t"})
        return code, calls, [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]

    def config(self, tmp, **raw):
        path = Path(tmp) / "config.json"
        path.write_text(json.dumps({"repositories": ["acme/widgets"], **raw}))
        return str(path)

    def test_without_a_config_the_default_names_label_prefix_is_a_server_label(self):
        code, calls, _ = self.serve(["--repo", "o/r"], labels=FAST)
        self.assertEqual(code, 0)
        self.assertIn(("POST", f"/repos/o/r/actions/runs/{RUN_ID}/force-cancel", "ci-runners-route-guard"), calls)
        # Another deployment's label is not this server's: its run is left alone.
        other = ["self-hosted", "Linux", "X64", "acme-ci-fast"]
        code, calls, events = self.serve(["--repo", "o/r"], labels=other)
        self.assertEqual(code, 0)
        self.assertFalse(any(method == "POST" for method, _path, _agent in calls))
        self.assertEqual(events[-1]["released"], [])

    def test_a_config_with_the_codepress_prefix_recognises_its_labels_and_names_the_repository(self):
        codepress = ["self-hosted", "Linux", "X64", "codepress-ci-fast"]
        with tempfile.TemporaryDirectory() as tmp:
            path = self.config(tmp, name_prefix="codepress")
            code, calls, _ = self.serve(["--config", path], labels=codepress, repo="acme/widgets")
            self.assertEqual(code, 0)
            cancel = f"/repos/acme/widgets/actions/runs/{RUN_ID}/force-cancel"
            self.assertIn(("POST", cancel, "codepress-ci-route-guard"), calls)
            # The default names' labels are not that deployment's server labels.
            code, calls, _ = self.serve(["--config", path], labels=FAST, repo="acme/widgets")
            self.assertEqual(code, 0)
            self.assertFalse(any(method == "POST" for method, _path, _agent in calls))

    def test_a_missing_or_refused_config_is_named_makes_no_request_and_still_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            refused = Path(tmp) / "refused.json"
            refused.write_text(json.dumps({"name_prefix": "acme"}))  # no repositories
            for argv, code in ((["--config", str(Path(tmp) / "absent.json")], "missing_config"),
                               (["--config", str(refused)], "missing_repositories"),
                               ([], "missing_repositories")):
                with self.subTest(argv=argv):
                    status, calls, events = self.serve(argv)
                    self.assertEqual((status, calls), (0, []))
                    self.assertEqual((events[-1]["event"], events[-1]["code"]), ("cancelled_runs_failed", code))

    def test_an_annotation_url_outside_the_repository_is_never_read_and_the_run_is_kept(self):
        github = cancelled_runs.Github("o/r", "t", opener=lambda *_a, **_k: self.fail("no request expected"))
        for url in ("https://api.github.com/repos/other/r/check-runs/3",
                    "https://evil.example/repos/o/r/check-runs/3",
                    "https://api.github.com/repos/o/r/check-runs/3/../../../other",
                    None):  # fmt: skip
            self.assertEqual(github.annotations({"check_run_url": url}), [])
        jobs = observed_jobs()
        for other in jobs:  # the same check runs, served from another repository
            other["check_run_url"] = other["check_run_url"].replace("/repos/o/r/", "/repos/other/r/")
        self.assertIsNone(cancelled_runs.cancelled_at(github, jobs))


if __name__ == "__main__":
    unittest.main()
