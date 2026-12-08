import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fork_stack import runner as runner_module
from fork_stack.git import Conflict, read_manifest
from fork_stack.runner import (DAY, HOUR, CheckFailed, MainConflict, NoReleaseRun, ReleaseHeld, ReleaseRunFailed,
                               Runner, StepFailing)

NOW = datetime(2026, 9, 5, tzinfo=timezone.utc)
MAIN = "a" * 40


def make_runner(root, events):
    return Runner(
        repo=root / "repo", manifest=root / "manifest.txt", state_dir=root / "state", github_repo="example/fork",
        release_workflow="Release", upstream_branch="upstream/main", release_tag=re.compile(r"v\d+\.\d+\.\d+"),
        regenerated={"lock.txt": ("sh", "-c", "echo regenerated > lock.txt")}, env={"FORK_STACK_TEST": "1"},
        checks=[(".", ("true",)), ("sub", ("test", "-f", "marker.txt"))],
        notify=lambda runner, notice: events.append(notice))


class TimerTests(unittest.TestCase):
    """Drive timer runs against fake git and gh output, with a rebuild that fails on demand."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "state").mkdir()
        (self.root / "repo/.git").mkdir(parents=True)
        self.now = NOW
        self.events = []
        self.runs = [{"databaseId": 7, "status": "completed", "conclusion": "success", "url": "u"}]
        self.jobs = []
        self.remote_main = MAIN
        self.fail_step = None
        self.rebuilds = 0
        self.attempt = 1
        self.reruns = []

        self.dispatches = []

        def capture(runner, *args, cwd=None):
            if args[:3] == ("gh", "workflow", "run"):
                self.dispatches.append(args)
                return ""
            if args[:3] == ("gh", "run", "list"):
                self.check("release run")
                return json.dumps(self.runs)
            if args[:3] == ("gh", "run", "view"):
                return json.dumps({"jobs": self.jobs})
            if args[:2] == ("gh", "api") and args[2].startswith("repos/example/fork/actions/runs/"):
                return f"{self.attempt}\n"
            if args[:3] == ("gh", "run", "rerun"):
                self.reruns.append(args)
                return ""
            if args[:2] == ("git", "ls-remote"):
                return f"{self.remote_main}\trefs/heads/main\n"
            self.assertEqual(args[:3], ("git", "rev-parse", "--verify"))
            return MAIN + "\n"

        def update_main(runner):
            runner.step = "manifest"
            self.check("manifest")
            if self.fail_step == "rebuild main":
                self.rebuilds += 1
                runner.step = "rebuild main"
                raise subprocess.CalledProcessError(1, "check")

        for item in (patch.object(runner_module, "now", lambda: self.now),
                     patch.object(Runner, "capture", capture),
                     patch.object(Runner, "fetch", lambda runner: setattr(runner, "step", "fetch") or self.check("fetch")),
                     patch.object(Runner, "update_main", update_main)):
            item.start()
            self.addCleanup(item.stop)

    def check(self, step):
        if self.fail_step == step:
            raise subprocess.CalledProcessError(1, step)

    def run_timer(self, after=timedelta()):
        self.now += after

        def run(runner):
            runner.fetch()
            runner.update_main()
            runner.watch_release(runner.commit("origin/main"))

        return make_runner(self.root, self.events).timer(run)

    def test_an_old_release_is_refreshed_once_and_the_new_run_reported(self):
        def run(runner):
            runner.watch_release(runner.commit("origin/main"))
            runner.refresh_release(timedelta(days=60))

        timer = lambda: make_runner(self.root, self.events).timer(run)
        built = (NOW - timedelta(days=59)).isoformat()
        self.runs = [{"databaseId": 7, "status": "completed", "conclusion": "success", "url": "u",
                      "createdAt": built, "updatedAt": built}]
        timer()
        self.assertEqual(self.dispatches, [])
        self.now += timedelta(days=2)
        timer()
        self.assertEqual(self.dispatches, [("gh", "workflow", "run", "Release", "-R", "example/fork", "--ref", "main")])
        # Until GitHub lists the dispatched run, the old one does not count.
        self.now += timedelta(minutes=10)
        timer()
        self.assertEqual((len(self.dispatches), self.events, self.state().get("release_checked")), (1, [], None))
        started = self.now.isoformat()
        self.runs = [{"databaseId": 8, "status": "completed", "conclusion": "failure", "url": "https://run/8",
                      "createdAt": started, "updatedAt": started}]
        self.jobs = [{"name": "Build", "conclusion": "failure", "steps": [{}]}]
        timer()
        self.now += timedelta(days=3)
        timer()
        self.assertEqual((len(self.dispatches), self.events), (1, [ReleaseRunFailed(MAIN, self.runs[0])]))

    def test_a_run_still_going_is_not_refreshed(self):
        built = (NOW - timedelta(days=90)).isoformat()
        self.runs = [{"databaseId": 7, "status": "in_progress", "conclusion": "", "url": "u",
                      "createdAt": built, "updatedAt": built}]
        make_runner(self.root, self.events).timer(lambda runner: (runner.watch_release(MAIN),
                                                                  runner.refresh_release(timedelta(days=60))))
        self.assertEqual(self.dispatches, [])

    def kinds(self):
        return [type(notice) for notice in self.events]

    def state(self):
        path = self.root / "state/state.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def test_failed_run_is_reported_once(self):
        self.runs = [{"databaseId": 7, "status": "completed", "conclusion": "failure", "url": "https://run/7"}]
        self.jobs = [{"name": "Tests", "conclusion": "failure", "steps": [{}]}]
        self.assertEqual(self.run_timer(), 0)
        self.assertEqual(self.run_timer(), 0)
        self.assertEqual(self.events, [ReleaseRunFailed(MAIN, self.runs[0])])

    def test_run_in_progress_or_successful_is_quiet(self):
        self.runs = [{"databaseId": 7, "status": "in_progress", "conclusion": "", "url": "u"}]
        self.run_timer()
        self.assertNotIn("release_checked", self.state())
        self.runs = [{"databaseId": 7, "status": "completed", "conclusion": "success", "url": "u"}]
        self.run_timer()
        self.assertEqual(self.state()["release_checked"], MAIN)
        self.assertEqual(self.events, [])

    def test_cancelled_run_reports_unless_main_moved(self):
        self.runs = [{"databaseId": 7, "status": "completed", "conclusion": "cancelled", "url": "u"}]
        self.remote_main = "b" * 40
        self.run_timer()
        self.assertEqual(self.events, [])
        self.remote_main = MAIN
        self.run_timer()
        self.assertEqual(self.kinds(), [ReleaseRunFailed])

    def test_jobs_no_runner_took_rerun_unless_main_moved(self):
        self.runs = [{"databaseId": 7, "status": "completed", "conclusion": "failure", "url": "u"}]
        self.jobs = [{"name": "Build macOS arm64", "conclusion": "cancelled", "steps": []},
                     {"name": "Publish release", "conclusion": "skipped", "steps": []}]
        self.remote_main = "b" * 40
        self.run_timer()
        self.assertEqual((self.reruns, self.events), ([], []))
        self.remote_main = MAIN
        self.run_timer()
        self.assertEqual(self.reruns, [("gh", "run", "rerun", 7, "-R", "example/fork", "--failed")])
        self.assertEqual(self.events, [])
        self.attempt = 3
        self.run_timer()
        self.assertEqual((len(self.reruns), self.kinds()), (1, [ReleaseRunFailed]))

    def test_missing_run_reports_after_an_hour(self):
        self.runs = []
        self.run_timer()
        self.assertEqual(self.events, [])
        self.run_timer(HOUR)
        self.run_timer(HOUR)
        self.assertEqual(self.events, [NoReleaseRun(MAIN)])

    def test_other_failures_report_after_an_hour_then_daily(self):
        self.fail_step = "fetch"
        self.assertEqual(self.run_timer(), 1)
        self.run_timer(timedelta(minutes=50))
        self.assertEqual(self.events, [])
        self.run_timer(timedelta(minutes=10))
        self.run_timer(timedelta(hours=10))
        self.assertEqual([(type(n), n.step) for n in self.events], [(StepFailing, "fetch")])
        self.assertIn("CalledProcessError", self.events[0].failure)
        self.run_timer(DAY)
        self.assertEqual(len(self.events), 2)
        self.fail_step = None
        self.run_timer()
        self.assertNotIn("failure", self.state())
        self.fail_step = "fetch"
        self.run_timer(HOUR)
        self.assertEqual(len(self.events), 2)

    def test_failed_rebuild_retries_every_run_and_reports_after_an_hour(self):
        self.fail_step = "rebuild main"
        self.assertEqual(self.run_timer(), 1)
        self.run_timer(timedelta(minutes=50))
        self.assertEqual((self.rebuilds, self.events), (2, []))
        self.run_timer(timedelta(minutes=10))
        self.assertEqual((self.rebuilds, [n.step for n in self.events]), (3, ["rebuild main"]))


class NotifyTests(unittest.TestCase):
    def test_a_conflicting_branch_is_reported_once_per_run(self):
        events = []
        runner = make_runner(Path("/nonexistent"), events)
        conflict = Conflict("merging feat/x", "feat/x", ["a.ts"], Path("/w"))
        runner.notify(MainConflict(conflict))
        runner.notify(ReleaseHeld("v1.0.0", "v1.1.0", "reason\n", conflict))
        runner.notify(NoReleaseRun(MAIN))
        self.assertEqual(events, [MainConflict(conflict), NoReleaseRun(MAIN)])
        self.assertEqual(runner.step, "notify")


class ManifestTests(unittest.TestCase):
    """Rebuild main, ship, and rebase against real git repositories. The regenerated lock.txt
    gets a marker, and the checks pass while sub/marker.txt exists."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        environment = patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"})
        environment.start()
        self.addCleanup(environment.stop)
        (self.root / "state").mkdir()
        self.manifest_path = self.root / "manifest.txt"
        self.events = []
        self.clock = NOW
        clock = patch.object(runner_module, "now", lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.upstream = self.root / "upstream"
        self.git(self.root, "init", "--quiet", "--initial-branch=main", self.upstream)
        self.write(self.upstream, {"app.txt": "one\ntwo\nthree\n", "lock.txt": "base\n", "sub/marker.txt": "\n",
                                   "sub/keep.txt": "\n"}, "upstream", tag="v1.0.0")
        self.git(self.root, "init", "--quiet", "--bare", "--initial-branch=main", self.root / "origin.git")
        self.git(self.upstream, "push", "--quiet", self.root / "origin.git", "main")
        self.work = self.root / "work"
        self.git(self.root, "clone", "--quiet", self.root / "origin.git", self.work)
        self.git(self.work, "remote", "add", "upstream", self.upstream)
        self.git(self.work, "fetch", "--quiet", "upstream", "--tags")
        self.repo = self.root / "repo"
        self.git(self.root, "clone", "--quiet", self.root / "origin.git", self.repo)
        self.git(self.repo, "remote", "add", "upstream", self.upstream)

    def runner(self):
        return make_runner(self.root, self.events)

    def git(self, cwd, *args):
        return subprocess.run(["git", *map(str, args)], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, repo, files, message, tag=None):
        for name, content in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(content)
        self.git(repo, "add", "--all")
        self.git(repo, "commit", "--quiet", "-m", message)
        if tag:
            self.git(repo, "tag", tag)
        return self.git(repo, "rev-parse", "HEAD")

    def branch(self, name, start, files):
        """Push a one-commit branch on start to origin and return its tip."""
        self.git(self.work, "checkout", "--quiet", "-B", name, start)
        tip = self.write(self.work, files, name)
        self.git(self.work, "push", "--quiet", "--force", "origin", name)
        return tip

    def manifest(self, base, *entries):
        """Each entry is a branch on base, or `branch parent...`."""
        self.manifest_path.write_text("# Fork main\n" + base + "\n" + "".join(
            f"{entry if ' ' in entry else f'{entry} {base}'}  # note\n" for entry in entries))

    def read_manifest(self):
        return read_manifest(self.manifest_path)

    def origin(self, ref):
        return self.git(self.root / "origin.git", "rev-parse", ref)

    def merged_tips(self):
        """The second parents along origin main's first-parent chain, oldest first."""
        return [line.split()[2] for line in self.git(
            self.root / "origin.git", "rev-list", "--first-parent", "--parents", "--reverse",
            f"{self.git(self.upstream, 'rev-parse', 'v1.0.0')}..main").splitlines()]

    def update(self):
        runner = self.runner()
        state = self.root / "state/state.json"
        runner.state = json.loads(state.read_text()) if state.exists() else {}
        runner.fetch()
        runner.update_main()
        return runner

    def test_rebuild_merges_the_manifest_once(self):
        first = self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        second = self.branch("fix/two", "v1.0.0", {"two.txt": "2\n"})
        self.manifest("v1.0.0", "feat/one", "fix/two")
        runner = self.update()
        self.assertEqual(self.merged_tips(), [first, second])
        self.assertEqual(self.git(self.root / "origin.git", "log", "-1", "--format=%s", "main"), "merge two")
        # The push moves the remote-tracking branch that the release watch reads.
        self.assertEqual(runner.commit("origin/main"), self.origin("main"))
        main = self.origin("main")
        self.update()
        self.assertEqual(self.origin("main"), main)
        self.assertEqual(self.events, [])
        # Other agents' git commands hold the checkout's config lock at times, so a rebuild never writes it.
        with self.assertRaises(subprocess.CalledProcessError):
            self.git(self.repo, "config", "rerere.enabled")

    def test_failed_check_keeps_main(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        main = self.origin("main")
        self.git(self.work, "checkout", "--quiet", "feat/one")
        self.git(self.work, "rm", "--quiet", "sub/marker.txt")
        self.git(self.work, "commit", "--quiet", "-m", "drop marker")
        self.git(self.work, "push", "--quiet", "origin", "feat/one")
        with self.assertRaisesRegex(CheckFailed, "`test -f marker.txt` fails in sub"):
            self.update()
        self.assertEqual(self.origin("main"), main)

    def test_checkout_follows_main_and_refuses_edits(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        runner = self.update()
        (self.repo / "app.txt").write_text("edited\n")
        with self.assertRaises(RuntimeError):
            runner.check_out_main()
        self.git(self.repo, "checkout", "--", "app.txt")
        runner.check_out_main()
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.origin("main"))
        self.assertTrue((self.repo / "one.txt").exists())

    def test_regenerated_file_conflict_is_regenerated(self):
        self.branch("feat/one", "v1.0.0", {"lock.txt": "one\n"})
        self.branch("feat/two", "v1.0.0", {"lock.txt": "two\n"})
        self.manifest("v1.0.0", "feat/one", "feat/two")
        self.update()
        self.assertEqual(self.git(self.root / "origin.git", "show", "main:lock.txt"), "regenerated")

    def test_conflict_keeps_main_and_a_recorded_resolution_replays(self):
        self.branch("feat/one", "v1.0.0", {"app.txt": "one\nTWO\nthree\n"})
        second = self.branch("feat/two", "v1.0.0", {"app.txt": "one\nzwei\nthree\n"})
        self.manifest("v1.0.0", "feat/one", "feat/two")
        main = self.origin("main")
        runner = self.update()
        self.assertEqual(self.origin("main"), main)
        self.assertEqual([(type(n), n.conflict.step, n.conflict.files) for n in self.events],
                         [(MainConflict, "merging feat/two", ["app.txt"])])
        self.assertIn("integration_failure", runner.state)
        self.update()  # The same inputs wait a day.
        self.assertEqual(len(self.events), 1)
        with self.assertRaises(Conflict):
            self.runner().ship()
        checkout = self.root / "state/ship"
        (checkout / "app.txt").write_text("one\nTWO zwei\nthree\n")
        self.git(checkout, "commit", "--quiet", "--all", "--no-edit")
        self.runner().ship()
        self.assertEqual(self.merged_tips()[1], second)
        self.assertEqual(self.git(self.root / "origin.git", "show", "main:app.txt"), "one\nTWO zwei\nthree")
        self.assertFalse(checkout.exists())

    def test_ship_appends_a_new_branch_and_returns_a_current_main(self):
        first = self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        second = self.branch("feat/two", "v1.0.0", {"two.txt": "2\n"})
        self.runner().ship("feat/two", "v1.0.0")
        self.assertEqual(self.merged_tips(), [first, second])
        self.assertEqual(self.read_manifest(), ("v1.0.0", [("feat/one", ["v1.0.0"]), ("feat/two", ["v1.0.0"])]))
        self.assertIn("feat/one v1.0.0  # note\n", self.manifest_path.read_text())
        main = self.git(self.root / "origin.git", "rev-parse", "main")
        self.assertEqual(self.runner().ship("feat/two", "v1.0.0"), main)
        self.assertEqual(self.merged_tips(), [first, second])

    def test_branch_with_nothing_new_fails_loudly(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.git(self.work, "push", "--quiet", "origin", "v1.0.0^{commit}:refs/heads/feat/empty")
        self.manifest("v1.0.0", "feat/one", "feat/empty")
        with self.assertRaisesRegex(RuntimeError, "feat/empty adds nothing"):
            self.update()

    def test_rebase_moves_branches_stacks_and_drops_merged_ones(self):
        first = self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.branch("feat/stacked", first, {"stacked.txt": "s\n"})
        self.branch("fix/upstreamed", "v1.0.0", {"fix.txt": "f\n"})
        self.branch("feat/lock", "v1.0.0", {"lock.txt": "lock\n"})
        self.manifest("v1.0.0", "feat/one", "feat/stacked feat/one", "fix/upstreamed", "feat/lock")
        self.update()
        self.write(self.upstream, {"fix.txt": "f\n", "lock.txt": "newer\n"}, "upstream fix", tag="v1.1.0")
        with redirect_stdout(io.StringIO()) as output:
            self.runner().rebase("v1.1.0")
        self.assertNotIn("Restacking changed", output.getvalue())
        self.assertEqual(self.read_manifest(), ("v1.1.0", [("feat/one", ["v1.1.0"]), ("feat/stacked", ["feat/one"]),
                                                           ("feat/lock", ["v1.1.0"])]))
        base = self.git(self.upstream, "rev-parse", "v1.1.0")
        one = self.origin("feat/one")
        self.assertEqual(self.git(self.root / "origin.git", "rev-parse", "feat/one^"), base)
        self.assertEqual(self.git(self.root / "origin.git", "rev-parse", "feat/stacked^"), one)
        self.assertEqual(self.git(self.root / "origin.git", "show", "feat/lock:lock.txt"), "regenerated")
        self.assertEqual(self.origin("fix/upstreamed"), self.git(self.work, "rev-parse", "fix/upstreamed"))
        tips = self.git(self.root / "origin.git", "rev-list", "--first-parent", "--parents", "--reverse",
                        f"{base}..main").splitlines()
        self.assertEqual([line.split()[2] for line in tips],
                         [one, self.origin("feat/stacked"), self.origin("feat/lock")])

    def test_rebase_recreates_parent_merges_and_skips_unlisted_parents(self):
        one = self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        two = self.branch("feat/two", "v1.0.0", {"two.txt": "2\n"})
        self.branch("feat/mid", one, {"mid.txt": "m\n"})
        self.git(self.work, "merge", "--quiet", "--no-ff", "-m", "Merge feat/two into feat/both", two)
        self.git(self.work, "checkout", "--quiet", "-B", "feat/both")
        self.write(self.work, {"both.txt": "b\n"}, "both")
        self.git(self.work, "push", "--quiet", "origin", "feat/both")
        self.git(self.repo, "fetch", "--quiet", "origin")
        # feat/mid left the manifest, so feat/both drops its commit and stands on feat/one.
        self.manifest("v1.0.0", "feat/one", "feat/two", "feat/both feat/mid feat/two")
        self.write(self.upstream, {"later.txt": "l\n"}, "release", tag="v1.1.0")
        self.runner().rebase("v1.1.0")
        parents = self.git(self.root / "origin.git", "rev-parse", "feat/both^^1", "feat/both^^2").split()
        self.assertEqual(parents, [self.origin("feat/one"), self.origin("feat/two")])
        self.assertEqual(self.git(self.root / "origin.git", "log", "-1", "--format=%s", "feat/both^"),
                         "Merge feat/two into feat/both")
        files = self.git(self.root / "origin.git", "ls-tree", "--name-only", "feat/both").split()
        self.assertEqual([name for name in files if name.endswith(".txt")],
                         ["app.txt", "both.txt", "later.txt", "lock.txt", "one.txt", "two.txt"])

    def test_rebase_keeps_a_resolution_however_far_it_reaches(self):
        """A person's resolution may edit files the conflict did not touch; reruns keep it whole,
        including after a later branch conflicts."""
        self.write(self.upstream, {"app.txt": "a\nb\nc\nd\ne\n"}, "longer", tag="v1.0.1")
        self.git(self.work, "fetch", "--quiet", "upstream", "--tags")
        self.branch("feat/rename", "v1.0.1", {"app.txt": "A\nb\nc\nd\ne\n", "other.txt": "use new\n"})
        self.branch("feat/second", "v1.0.1", {"app.txt": "a\nb\nc\nd\nE\n"})
        self.manifest("v1.0.1", "feat/rename", "feat/second")
        self.update()
        # The release edits app.txt under both branches and adds another use of the old name.
        self.write(self.upstream, {"app.txt": "1\nb\nc\nd\n5\n", "extra.txt": "use old\n"}, "release", tag="v1.1.0")
        worktree = self.root / "state/rebase"
        with self.assertRaisesRegex(Conflict, "restacking feat/rename conflicts in app.txt"):
            self.runner().rebase("v1.1.0")
        self.write(worktree, {"app.txt": "A1\nb\nc\nd\n5\n", "extra.txt": "use new\n", "patches/new.patch": "p\n"},
                   "resolved")
        with self.assertRaisesRegex(Conflict, "restacking feat/second conflicts in app.txt"):
            self.runner().rebase("v1.1.0")
        self.write(worktree, {"app.txt": "1\nb\nc\nd\nE5\n"}, "resolved")
        with redirect_stdout(io.StringIO()) as output:
            self.runner().rebase("v1.1.0")
        self.assertIn("Restacking changed 1 of feat/rename's commits", output.getvalue())
        self.assertIn("Restacking changed 1 of feat/second's commits", output.getvalue())
        rename = self.origin("feat/rename")
        self.assertEqual(self.git(self.root / "origin.git", "show", f"{rename}:app.txt"), "A1\nb\nc\nd\n5")
        self.assertEqual(self.git(self.root / "origin.git", "show", f"{rename}:extra.txt"), "use new")
        self.assertEqual(self.git(self.root / "origin.git", "show", f"{rename}:patches/new.patch"), "p")
        self.assertEqual(self.git(self.root / "origin.git", "show", "main:extra.txt"), "use new")
        self.assertFalse(worktree.exists())
        self.assertEqual(self.git(self.repo, "for-each-ref", "refs/fork-stack/"), "")

    def test_ship_keeps_a_merge_resolution_however_far_it_reaches(self):
        self.branch("feat/one", "v1.0.0", {"app.txt": "one\nTWO\nthree\n"})
        self.branch("feat/two", "v1.0.0", {"app.txt": "one\nzwei\nthree\n"})
        self.manifest("v1.0.0", "feat/one", "feat/two")
        with self.assertRaises(Conflict):
            self.runner().ship()
        checkout = self.root / "state/ship"
        self.write(checkout, {"app.txt": "one\nTWO zwei\nthree\n", "note.txt": "merged\n"}, "resolved")
        self.runner().ship()
        self.assertEqual(self.git(self.root / "origin.git", "show", "main:note.txt"), "merged")
        self.assertEqual(self.git(self.root / "origin.git", "show", "main:app.txt"), "one\nTWO zwei\nthree")

    def test_a_branch_that_merged_unreleased_upstream_commits_holds_main(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        main = self.origin("main")
        self.write(self.upstream, {"later.txt": "l\n"}, "unreleased")
        self.git(self.work, "fetch", "--quiet", "upstream")
        self.git(self.work, "merge", "--quiet", "--no-edit", "upstream/main")
        self.git(self.work, "push", "--quiet", "origin", "feat/one")
        with self.assertRaisesRegex(RuntimeError, "feat/one carries upstream commits newer than the manifest's tag"):
            self.update()
        self.assertEqual(self.origin("main"), main)

    def test_main_moves_from_a_nightly_onto_the_first_release_that_contains_it(self):
        self.write(self.upstream, {"nightly.txt": "1\n"}, "nightly", tag="v1.1.0-nightly.1")
        self.git(self.work, "fetch", "--quiet", "upstream", "--tags")
        tip = self.branch("feat/one", "v1.1.0-nightly.1", {"one.txt": "1\n"})
        self.manifest("v1.1.0-nightly.1", "feat/one")
        self.write(self.upstream, {"nightly.txt": "2\n"}, "nightly", tag="v1.1.0-nightly.2")
        self.update()
        self.assertEqual(self.read_manifest()[0], "v1.1.0-nightly.1")
        release = self.write(self.upstream, {"nightly.txt": "3\n"}, "release", tag="v1.1.0")
        self.update()
        self.assertEqual(self.read_manifest(), ("v1.1.0", [("feat/one", ["v1.1.0"])]))
        self.assertEqual(self.git(self.root / "origin.git", "rev-parse", "main^1", "main^2").split(), [release, tip])
        self.assertEqual(self.origin("refs/tags/v1.1.0"), release)
        self.assertEqual(self.events, [])

    def test_a_release_that_conflicts_holds_main_and_notifies_once_per_release(self):
        self.branch("feat/one", "v1.0.0", {"app.txt": "one\nTWO\nthree\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        main = self.origin("main")
        self.write(self.upstream, {"app.txt": "one\nzwei\nthree\n"}, "release", tag="v1.1.0")
        self.update()
        self.update()
        self.write(self.upstream, {"later.txt": "l\n"}, "release", tag="v1.2.0")
        self.update()
        self.assertEqual((self.origin("main"), self.read_manifest()[0]), (main, "v1.0.0"))
        reason = "merging feat/one conflicts in:\n- app.txt\n"
        self.assertEqual([(type(n), n.release, n.reason) for n in self.events],
                         [(ReleaseHeld, "v1.1.0", reason), (ReleaseHeld, "v1.2.0", reason)])
        self.git(self.work, "fetch", "--quiet", "upstream", "--tags")
        tip = self.branch("feat/one", "v1.2.0", {"app.txt": "one\nTWO zwei\nthree\n"})
        self.update()
        self.assertEqual(self.read_manifest()[0], "v1.2.0")
        self.assertEqual(self.git(self.root / "origin.git", "rev-parse", "main^2"), tip)
        self.assertEqual(len(self.events), 2)

    def test_a_failed_push_holds_no_release(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        hook = self.root / "origin.git/hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.write(self.upstream, {"later.txt": "l\n"}, "release", tag="v1.1.0")
        runner = self.runner()
        runner.state = {}
        runner.fetch()
        with self.assertRaises(subprocess.CalledProcessError):
            runner.update_main()
        self.assertEqual(runner.step, "push main")
        self.assertNotIn("held_release", runner.state)
        self.assertFalse((self.root / "state/release").exists())
        hook.unlink()
        self.update()
        self.assertEqual((self.read_manifest()[0], self.events), ("v1.1.0", []))

    def test_a_release_moves_the_manifest_before_cleanup(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        self.write(self.upstream, {"later.txt": "l\n"}, "release", tag="v1.1.0")
        with patch.object(Runner, "remove", side_effect=OSError("cleanup failed")), self.assertRaises(OSError):
            self.update()
        self.assertEqual(self.read_manifest()[0], "v1.1.0")

    def test_a_git_failure_holds_no_release(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        self.write(self.upstream, {"later.txt": "l\n"}, "release", tag="v1.1.0")
        with patch.object(Runner, "replay", side_effect=subprocess.CalledProcessError(128, "git")), \
                self.assertRaises(subprocess.CalledProcessError):
            self.update()
        self.assertNotIn("held_release", json.loads((self.root / "state/state.json").read_text()))
        self.assertEqual(self.events, [])
        self.update()
        self.assertEqual(self.read_manifest()[0], "v1.1.0")

    def test_a_held_release_is_retried_daily_and_notifies_once(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        self.git(self.upstream, "rm", "--quiet", "sub/marker.txt")
        self.git(self.upstream, "commit", "--quiet", "-m", "release")
        self.git(self.upstream, "tag", "v1.1.0")
        held = self.update().state["held_release"]
        self.assertIn("the rebuild's checks fail", held["reason"])
        self.clock += HOUR
        self.assertEqual(self.update().state["held_release"], held)
        self.clock += DAY
        retried = self.update().state["held_release"]
        self.assertEqual((retried["reason"], retried["at"]), (held["reason"], self.clock.isoformat()))
        self.assertEqual([(type(n), n.release) for n in self.events], [(ReleaseHeld, "v1.1.0")])
        self.assertEqual(self.read_manifest()[0], "v1.0.0")

    def test_rebase_writes_the_manifest_before_cleanup_and_a_rerun_after_a_lost_push_converges(self):
        self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        fix = self.branch("fix/upstreamed", "v1.0.0", {"fix.txt": "f\n"})
        self.branch("feat/child", fix, {"child.txt": "c\n"})
        self.manifest("v1.0.0", "feat/one", "fix/upstreamed", "feat/child fix/upstreamed")
        self.update()
        self.write(self.upstream, {"fix.txt": "f\n"}, "upstream fix", tag="v1.1.0")
        expected = ("v1.1.0", [("feat/one", ["v1.1.0"]), ("feat/child", ["v1.1.0"])])
        with patch.object(Runner, "remove", side_effect=OSError("cleanup failed")), self.assertRaises(OSError):
            self.runner().rebase("v1.1.0")
        self.assertEqual(self.read_manifest(), expected)
        pushed = {ref: self.origin(ref) for ref in ("main", "feat/one", "fix/upstreamed", "feat/child")}
        self.assertEqual(self.origin("feat/child^"), self.git(self.upstream, "rev-parse", "v1.1.0"))
        # The push landed, but the command died before writing the manifest.
        self.manifest("v1.0.0", "feat/one", "fix/upstreamed", "feat/child fix/upstreamed")
        with redirect_stdout(io.StringIO()):
            self.runner().rebase("v1.1.0")
        self.assertEqual(self.read_manifest(), expected)
        self.assertEqual({ref: self.origin(ref) for ref in pushed}, pushed)
        self.assertFalse((self.root / "state/rebase").exists())

    def test_main_moves_onto_the_newest_release_that_contains_its_tag(self):
        tip = self.branch("feat/one", "v1.0.0", {"one.txt": "1\n"})
        self.manifest("v1.0.0", "feat/one")
        self.update()
        main = self.origin("main")
        # A release cut from a branch that never had v1.0.0.
        self.git(self.upstream, "checkout", "--quiet", "--orphan", "other")
        self.write(self.upstream, {"other.txt": "o\n"}, "other line", tag="v2.0.0")
        self.update()
        self.assertEqual((self.origin("main"), self.read_manifest()[0]), (main, "v1.0.0"))
        self.git(self.upstream, "checkout", "--quiet", "main")
        release = self.write(self.upstream, {"later.txt": "l\n"}, "release", tag="v1.1.0")
        self.update()
        self.assertEqual(self.read_manifest()[0], "v1.1.0")
        self.assertEqual(self.git(self.root / "origin.git", "rev-parse", "main^1", "main^2").split(), [release, tip])
        self.assertEqual(self.events, [])


if __name__ == "__main__":
    unittest.main()
