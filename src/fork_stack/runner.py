"""Keep a fork's generated main current, from a timer and from commands run by hand.

A Runner owns the fork's checkout and its state directory. Runs and commands take the
directory's run.lock before they touch the checkout, the manifest or state.json, so each waits
for the others. Branches are read from origin and tags from upstream, so a branch must be pushed
before a run sees it.

- update_main rebuilds main when a manifest branch moved or the manifest changed. A conflict
  leaves main as it was and notifies, then waits a day or until a branch or the manifest changes.
- advance moves main and the manifest onto the newest upstream release tag that contains the
  current tag, once main rebuilds on it cleanly. Otherwise main stays on its tag and the conflict
  or failed check notifies once; the release is retried when the branches or the release change,
  or daily.
- ship adds a branch to the end of the manifest and rebuilds main; rebase restacks every branch
  onto a new tag, drops the ones left empty, and pushes them with main.
- watch_release notifies once when main's release run fails, or when none starts within an hour.
- watch_workflow does the same for a workflow a release run or a person starts, rerunning jobs that
  got no runner or hit a GitHub server error.
- timer runs a fork's timer steps, notifying about a step that has failed for an hour, then daily.

Each rebuilt main passes the fork's checks in its worktree before it is force-pushed. The fork
words every notice: Runner hands each one to its notify callable.
"""

import fcntl
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
import traceback
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fork_stack.actions import Actions
from fork_stack.git import Conflict, Fork, read_manifest, write_manifest

MAIN = "main"
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
# How long the timer reruns jobs that get no runner before it reports them; a retired runner
# label looks just like a shortage. GitHub allows 50 attempts, about 16 hours of reruns.
STARVED_LIMIT = timedelta(hours=12)
# Upstream for its tags; every origin branch, since the manifest may name any of them.
FETCHES = (("upstream", "--tags"), ("--prune", "origin", "+refs/heads/*:refs/remotes/origin/*"))


def now():
    return datetime.now(timezone.utc)


def elapsed(at):
    return now() - datetime.fromisoformat(at)


class CheckFailed(RuntimeError):
    """A check command failed on an assembled main."""


class Notice:
    """Something a person should act on. `conflict` is the Conflict it reports, if any."""
    conflict = None


@dataclass(frozen=True)
class MainConflict(Notice):
    """Rebuilding main from the manifest stops at a conflict; main is unchanged."""
    conflict: Conflict


@dataclass(frozen=True)
class ReleaseHeld(Notice):
    """Main can't move from base onto the upstream release; reason ends with a newline."""
    base: str
    release: str
    reason: str
    conflict: Conflict | None


@dataclass(frozen=True)
class ReleaseRunFailed(Notice):
    """Main's release run finished without success; run is gh's databaseId, conclusion and url."""
    main: str
    run: dict


@dataclass(frozen=True)
class NoReleaseRun(Notice):
    """No release run has started for main within an hour of first seeing it."""
    main: str


@dataclass(frozen=True)
class WorkflowFailed(Notice):
    """A watched workflow's newest run failed; starved when no runner took its jobs for STARVED_LIMIT."""
    workflow: str
    run: dict
    starved: bool


@dataclass(frozen=True)
class StepFailing(Notice):
    """A timer step has failed for an hour; tail is the end of the step's log."""
    step: str
    failure: str
    tail: str


class Runner(Fork):
    def __init__(self, *, repo, manifest, state_dir, github_repo, release_workflow, upstream_branch, release_tag,
                 regenerated, env, checks, notify):
        """Settings:
        - upstream_branch: upstream's branch, such as upstream/main, that branches must not merge.
        - release_tag: a compiled pattern matching the whole of each upstream release tag.
        - regenerated: maps a file to the command that rebuilds it when it conflicts.
        - env: variables added to this process's environment for every command.
        - checks: (directory in the worktree, command) pairs that must pass before main is pushed.
        - notify(runner, notice): words a Notice for a person and delivers it.
        """
        super().__init__(repo, state_dir / "run.log", rerere=True, regenerated=regenerated, env={**os.environ, **env})
        self.manifest, self.state_dir = manifest, state_dir
        self.release_workflow, self.upstream_branch, self.release_tag = release_workflow, upstream_branch, release_tag
        self.checks, self.notifier = checks, notify
        self.actions = Actions(self, github_repo)
        self.step = "startup"
        self.reported = set()

    @contextmanager
    def locked(self):
        """Hold the lock that runs and commands take to use the checkout, the manifest, and the
        state, which it loads."""
        with (self.state_dir / "run.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Waiting for another run to finish", file=sys.stderr)
                fcntl.flock(lock, fcntl.LOCK_EX)
            # Claude Code's sandbox can leave a 0-byte .git/config.lock in a repo an agent starts
            # in, and Git never clears a leftover lock, so every run would fail until removed.
            cutoff = time.time() - 600
            git_dir = self.repo / ".git"
            for stale in (*git_dir.glob("*.lock"), *(git_dir / "refs").rglob("*.lock")):
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()
                    print(f"removed stale lock {stale}", file=sys.stderr)
            path = self.state_dir / "state.json"
            self.state = json.loads(path.read_text()) if path.exists() else {}
            yield

    def save(self):
        path = self.state_dir / "state.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, indent=2) + "\n")
        temporary.replace(path)

    def notify(self, notice):
        """Hand notice to the fork's notify. A run reports each conflicting branch once, though both
        the release and the base rebuild stop at it."""
        self.step = "notify"
        if notice.conflict is not None:
            if notice.conflict.branch in self.reported:
                return
            self.reported.add(notice.conflict.branch)
        self.notifier(self, notice)

    def fetch(self):
        self.step = "fetch"
        for args in FETCHES:
            self.command("git", "fetch", "--quiet", *args)

    def manifest_tips(self, branches):
        return [(branch, self.commit(f"origin/{branch}")) for branch in branches]

    def assemble(self, worktree, base, tips):
        """Build main in worktree: merge each (branch, tip) onto base in order, then run the
        checks. Returns the commit."""
        for branch, tip in tips:
            # Maintainers can push to a branch that heads an upstream PR, merging upstream's branch into it.
            if not self.is_ancestor(self.capture("git", "merge-base", tip, self.upstream_branch).strip(), base):
                raise RuntimeError(
                    f"{branch} carries upstream commits newer than the manifest's tag, likely a merge of "
                    f"{self.upstream_branch}. If it heads an upstream PR, leave it to the PR: push its last tip "
                    "without the merge as a new branch and list that in the manifest instead. Otherwise rebase "
                    "it onto the tag, dropping the merge.")
        head = self.replay(worktree, base, tips)
        for directory, command in self.checks:
            if self.attempt(*command, cwd=Path(worktree) / directory).returncode:
                raise CheckFailed(f"`{shlex.join(command)}` fails in {directory}")
        return head

    def push_main(self, base, *updates):
        """Push updates, main's among them, after the base tag, so builds of main can `git describe`
        it from the fork's own tags."""
        self.command("git", "push", "origin", f"refs/tags/{base}")
        self.push("origin", *updates)

    def update_main(self):
        """Rebuild main from the manifest when origin/main no longer merges each branch's pushed
        tip onto the base, moving it onto a new upstream release first if there is one."""
        self.step = "manifest"
        self.log = self.state_dir / "rebuild.log"
        self.log.write_text("")
        base, entries = read_manifest(self.manifest)
        tips = self.manifest_tips(branch for branch, _ in entries)
        if self.advance(base, entries, tips):
            return
        if self.merged(self.commit(base), self.commit(f"origin/{MAIN}")) == [tip for _, tip in tips]:
            return
        inputs = self.inputs(base, tips)
        failure = self.state.get("integration_failure")
        if failure is not None and failure["inputs"] == inputs and elapsed(failure["at"]) < DAY:
            return
        try:
            self.rebuild(self.state_dir / "integration", base, tips)
        except Conflict as conflict:
            # Saved first, so a failed notify still holds this conflict back for a day.
            self.state["integration_failure"] = {"inputs": inputs, "at": now().isoformat()}
            self.save()
            self.notify(MainConflict(conflict))
            return
        finally:
            self.remove(self.state_dir / "integration")
        self.pushed()

    def advance(self, base, entries, tips):
        """Move main and the manifest onto the newest upstream release that contains base, when
        main rebuilds there; returns whether it did. Releases older than base, when base is one,
        are not candidates. A release that conflicts with a branch or fails the rebuild's checks
        holds main on its base until the branches or the release change, or a day passes, and
        notifies once per release and failure. Any other failure, a failed push say, holds
        nothing: it fails the step, and the next run retries it."""
        release = next((tag for tag in self.capture("git", "tag", "--contains", base, "--sort=-v:refname").split()
                        if self.release_tag.fullmatch(tag)), base)
        if release == base:
            return False
        inputs = self.inputs(release, tips)
        held = self.state.get("held_release")
        if held is not None and held["inputs"] == inputs and elapsed(held["at"]) < DAY:
            return False
        worktree = self.state_dir / "release"
        try:
            try:
                self.step = "rebuild main"
                head = self.assemble(worktree, self.commit(release), tips)
            except (Conflict, CheckFailed) as failure:
                reason = (f"{failure.step} conflicts in:\n" + "".join(f"- {name}\n" for name in failure.files)
                          if isinstance(failure, Conflict) else f"the rebuild's checks fail: {failure}\n")
                if held is None or (held["release"], held["reason"]) != (release, reason):
                    self.notify(ReleaseHeld(base, release, reason, failure if isinstance(failure, Conflict) else None))
                self.state["held_release"] = {"inputs": inputs, "release": release, "reason": reason,
                                              "at": now().isoformat()}
                self.save()
                return False
            self.step = "push main"
            self.push_main(release, (MAIN, self.commit(f"origin/{MAIN}"), head))
            write_manifest(self.manifest, release, entries)
            self.state.pop("held_release", None)
            self.pushed()
        finally:
            self.remove(worktree)
        print(f"{MAIN} moved onto upstream {release}", file=sys.stderr)
        return True

    def inputs(self, base, tips):
        return hashlib.sha1(" ".join([self.commit(base), *(tip for _, tip in tips)]).encode()).hexdigest()

    def rebuild(self, worktree, base, tips):
        """Merge tips onto the base tag in worktree, check the result, push it as main, and return it."""
        self.step = "rebuild main"
        head = self.assemble(worktree, self.commit(base), tips)
        self.step = "push main"
        self.push_main(base, (MAIN, self.commit(f"origin/{MAIN}"), head))
        return head

    def check_out_main(self):
        self.step = "check out main"
        if self.capture("git", "status", "--porcelain", "--untracked-files=no"):
            raise RuntimeError(f"{self.repo} has uncommitted edits; the timer owns it, so move them to a worktree")
        self.command("git", "checkout", "--quiet", "-B", MAIN, f"origin/{MAIN}")

    def pushed(self):
        self.state.pop("integration_failure", None)
        self.save()

    def release_run(self, main):
        self.step = "release run"
        return self.actions.run(self.release_workflow, main)

    def remote_main(self):
        return self.capture("git", "ls-remote", "origin", f"refs/heads/{MAIN}").split()[0]

    def retried(self, run, main):
        """Whether a finished run on main leaves its release to another run: a newer main's run, when
        that main cancelled it or the run starved, or else a rerun of its starved jobs or GitHub server
        errors, up to three attempts, since commands wait for this run."""
        if run["conclusion"] == "cancelled":
            return self.remote_main() != main
        if self.actions.starved(run):
            reason = "No runner took some jobs"
        elif self.actions.server_error(run):
            reason = "GitHub returned a server error"
        else:
            return False
        if self.actions.attempt(run) >= 3:
            return False
        if self.remote_main() == main:
            self.actions.rerun(run, reason)
        return True

    def rerun_starved(self, run, main):
        """Whether a finished run on main starved within STARVED_LIMIT, so a rerun or a newer main's
        run has its release."""
        if not self.actions.starved(run) or elapsed(run["createdAt"]) >= STARVED_LIMIT:
            return False
        if self.remote_main() == main:
            self.actions.rerun(run, "No runner took some jobs")
        return True

    def watch_release(self, main):
        """Rerun the jobs that got no runner in main's release run until STARVED_LIMIT, and notify once
        when that run fails, or none starts within an hour of first seeing main."""
        if self.state.get("release_checked") == main:
            return
        if self.state.get("main_seen", {}).get("commit") != main:
            self.state["main_seen"] = {"commit": main, "at": now().isoformat()}
            self.save()
        run = self.release_run(main)
        if run:
            if run["status"] != "completed" or self.rerun_starved(run, main) or self.retried(run, main):
                return
            if run["conclusion"] != "success":
                self.notify(ReleaseRunFailed(main, run))
        elif elapsed(self.state["main_seen"]["at"]) < HOUR:
            return
        else:
            self.notify(NoReleaseRun(main))
        self.state["release_checked"] = main
        self.save()

    def watch_workflow(self, workflow, step):
        """Rerun the jobs that got no runner in workflow's newest run, and those that hit a GitHub
        server error, up to three attempts, and notify once when that run fails otherwise or has
        starved for STARVED_LIMIT. For workflows a release run or a person starts, so no command
        waits for them; runs that skip every job don't count."""
        self.step = step
        run = next((run for run in self.actions.recent(workflow) if run["conclusion"] != "skipped"), None)
        checked = self.state.setdefault("app_release_checked", {})
        if not run or run["status"] != "completed" or checked.get(workflow) == run["databaseId"]:
            return
        starved = self.actions.starved(run)
        if starved and now() - datetime.fromisoformat(run["createdAt"]) < STARVED_LIMIT:
            self.actions.rerun(run, "No runner took some jobs")
            return
        if not starved and self.actions.server_error(run) and self.actions.attempt(run) < 3:
            self.actions.rerun(run, "GitHub returned a server error")
            return
        if run["conclusion"] == "failure":
            self.notify(WorkflowFailed(workflow, run, starved))
        checked[workflow] = run["databaseId"]
        self.save()

    def ship(self, branch=None, *parents):
        """Add branch on parents to the end of the manifest when it is new, then rebuild main
        from the manifest, verify and push it, and return it. A main that is already current,
        say from a rebuild another ship ran meanwhile, is returned as is.

        Branches are read from origin, so a stale local branch in this checkout cannot
        ship old code. A conflict stays in the ship worktree for a person to resolve.
        """
        self.log = self.state_dir / "ship.log"
        if branch is not None:
            with self.locked():
                self.fetch()
                base, entries = read_manifest(self.manifest)
                if branch not in dict(entries):
                    if not self.is_ancestor(self.commit(base), f"origin/{branch}"):
                        raise SystemExit(
                            f"{branch} does not contain {base}, the tag main is built on. Rebase it onto"
                            f" {base} (or its manifest parent), push it, and ship it again.")
                    write_manifest(self.manifest, base, [*entries, (branch, list(parents))])
        with self.locked():
            self.log.write_text("")
            self.fetch()
            base, entries = read_manifest(self.manifest)
            base_commit = self.commit(base)
            tips = self.manifest_tips(branch for branch, _ in entries)
            main = self.commit(f"origin/{MAIN}")
            if self.merged(base_commit, main) == [tip for _, tip in tips]:
                print(f"{MAIN} already merges every manifest branch at its pushed tip")
                return main
            if self.advance(base, entries, tips):
                return self.commit(f"origin/{MAIN}")
            worktree = self.state_dir / "ship"
            head = self.rebuild(worktree, base, tips)
            self.remove(worktree)
            self.pushed()
            return head

    def rebase(self, new_base):
        """Restack every manifest branch onto the upstream tag new_base, rebuild main on
        it, force-push them all together, and move the manifest.

        Branches left empty, because upstream merged them, leave the manifest, and their
        children take their parents. A conflict stays in the rebase worktree for a person
        to resolve. Returns main. After a push that landed without the manifest moving, a rerun
        finds the branches already restacked and finishes the move.
        """
        with self.locked():
            self.log = self.state_dir / "rebase.log"
            self.log.write_text("")
            self.fetch()
            base, entries = read_manifest(self.manifest)
            base_commit = self.commit(new_base)
            old = dict(self.manifest_tips(branch for branch, _ in entries))
            worktree = self.state_dir / "rebase"
            rebased = {branch: tip for branch, tip in self.restack(
                worktree, base, base_commit, entries, lambda branch: f"refs/remotes/origin/{branch}") if tip}
            for branch, tip in rebased.items():
                if tip == old[branch]:
                    continue
                # A conflict resolution that takes the branch's old file silently reverts upstream code.
                fork = self.capture("git", "merge-base", base_commit, old[branch]).strip()
                ranges = [f"{fork}..{old[branch]}", f"{base_commit}..{tip}"]
                pairs = self.capture("git", "range-diff", "--no-color", "-s", *ranges,
                                     "--", *(f":!{name}" for name in self.regenerated)).splitlines()
                # `!` marks a changed commit; `>` one too changed for range-diff to pair with its original.
                changed = [pair for pair in pairs if pair.split()[2] in "!>"]
                if changed:
                    print(f"Restacking changed {len(changed)} of {branch}'s commits; check that each keeps only its "
                          f"own changes and upstream's survive: git range-diff {' '.join(ranges)}")
            main = self.commit(f"origin/{MAIN}")
            head = self.assemble(worktree, base_commit, list(rebased.items()))
            self.push_main(new_base, *((branch, old[branch], tip) for branch, tip in rebased.items() if tip != old[branch]),
                           (MAIN, main, head))
            parents = {}
            for branch, branch_parents in entries:
                parents[branch] = list(dict.fromkeys(
                    grand for parent in branch_parents
                    for grand in (parents[parent] if parent in parents and parent not in rebased else [parent])))
            write_manifest(self.manifest, new_base, [(branch, parents[branch]) for branch in rebased])
            self.pushed()
            for branch, _ in entries:
                if branch not in rebased:
                    print(f"{branch} is empty on {new_base} and left the manifest")
            self.remove(worktree)
            return head

    def timer(self, run):
        """Call run(self) under the lock with a fresh log, as the fork's timer does, and return the
        exit status. A failed step notifies once it has failed for an hour, then daily."""
        with self.locked():
            try:
                self.log.write_text("")
                run(self)
                if self.state.pop("failure", None):
                    self.save()
            except Exception:
                failure = traceback.format_exc()
                print(failure, file=sys.stderr)
                self.report(failure)
                return 1
        return 0

    def report(self, failure):
        """Notify about a step that has failed for an hour, then daily; a network blip passes quietly."""
        last = self.state.get("failure")
        if last is None or last["step"] != self.step:
            self.state["failure"] = {"step": self.step, "since": now().isoformat(), "notified": None}
            self.save()
            return
        if elapsed(last["since"]) < HOUR or last["notified"] and elapsed(last["notified"]) < DAY:
            return
        tail = ""
        if self.log.exists():
            with self.log.open() as output:
                tail = "".join(deque(output, maxlen=80))
        self.notify(StepFailing(self.step, failure, tail))
        self.state["failure"] = {**last, "notified": now().isoformat()}
        self.save()
