"""A GitHub repository's Actions runs, read and rerun with gh.

A run is gh's JSON for it: at least databaseId, status, conclusion and url.
"""

import json
import re
import sys

# A GitHub server error in a failed job's log, from `gh` or git.
SERVER_ERROR = re.compile(r"HTTP 50[0234]|returned error: 50[0234]")
# gh and git errors that pass on their own.
TRANSIENT_ERROR = re.compile(SERVER_ERROR.pattern + r"|connection reset|i/o timeout|TLS handshake timeout"
                                                    r"|Could not resolve host|error connecting to")


class Actions:
    def __init__(self, fork, repo):
        """Runs gh through fork's logged commands against repo, `owner/name`."""
        self.fork, self.repo = fork, repo

    def run(self, workflow, commit):
        """The newest run of workflow on commit, or None, with createdAt."""
        runs = json.loads(self.fork.capture("gh", "run", "list", "-R", self.repo, "-w", workflow, "--commit", commit,
                                            "--limit", "1", "--json", "databaseId,status,conclusion,url,createdAt"))
        return runs[0] if runs else None

    def recent(self, workflow):
        """Workflow's 20 newest runs, newest first, with createdAt."""
        return json.loads(self.fork.capture("gh", "run", "list", "-R", self.repo, "-w", workflow, "--limit", "20",
                                            "--json", "databaseId,status,conclusion,url,createdAt"))

    def latest_success(self, workflow):
        """The newest successful run of workflow, or None, with its completion time."""
        runs = json.loads(self.fork.capture("gh", "run", "list", "-R", self.repo, "-w", workflow,
                                            "--status", "success", "--limit", "1", "--json", "updatedAt"))
        return runs[0] if runs else None

    def has_active_run(self, workflow):
        """Whether any run of workflow is waiting to start or in progress."""
        return any(json.loads(self.fork.capture("gh", "run", "list", "-R", self.repo, "-w", workflow,
                                               "--status", status, "--limit", "1", "--json", "databaseId"))
                   for status in ("requested", "pending", "queued", "waiting", "in_progress"))

    def dispatch(self, workflow, ref):
        """Start workflow on a branch or tag through its workflow_dispatch trigger. GitHub documents
        this for workflows that exist on the default branch."""
        self.fork.capture("gh", "workflow", "run", workflow, "-R", self.repo, "--ref", ref)

    def jobs(self, run):
        return json.loads(self.fork.capture("gh", "run", "view", run["databaseId"], "-R", self.repo,
                                            "--json", "jobs"))["jobs"]

    def failed_jobs(self, run):
        return [job for job in self.jobs(run) if job["conclusion"] in ("failure", "cancelled", "timed_out")]

    def job_log(self, job):
        """A job's whole log. `gh run view --log-failed` refuses a run whose other jobs still run."""
        return self.fork.capture("gh", "api", f"repos/{self.repo}/actions/jobs/{job['databaseId']}/logs")

    def starved(self, run):
        """Whether a finished run failed only because GitHub gave up on queued jobs for want of
        runners. Such jobs end cancelled with no steps after about 15 minutes, mostly macOS ones."""
        if run["conclusion"] != "failure":
            return False
        return not any(job["conclusion"] in ("failure", "timed_out") or job["conclusion"] == "cancelled" and job["steps"]
                       for job in self.jobs(run))

    def server_error(self, run):
        """Whether a finished run failed on a GitHub server error, which a rerun usually clears."""
        return run["conclusion"] == "failure" and bool(SERVER_ERROR.search(
            self.fork.capture("gh", "run", "view", run["databaseId"], "-R", self.repo, "--log-failed")))

    def attempt(self, run):
        return int(self.fork.capture("gh", "api", f"repos/{self.repo}/actions/runs/{run['databaseId']}",
                                     "--jq", ".run_attempt"))

    def rerun(self, run, reason):
        print(f"{reason} in {run['url']}; rerunning its failed jobs", file=sys.stderr)
        self.fork.capture("gh", "run", "rerun", run["databaseId"], "-R", self.repo, "--failed")
