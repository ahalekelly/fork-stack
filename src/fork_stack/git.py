"""A fork's generated main and the stack of branches it merges, shared by the forks' scripts.

A manifest lists the upstream tag main is built on, then one `branch  parent...` entry per
branch, merged onto the tag in this order. A parent is the tag or an earlier branch; a branch
with several parents merges the later ones onto the first, below its own commits. `#` starts a
comment.

Fork runs git in the fork's checkout and in scratch worktrees, logging every command:
- replay merges branch tips onto the tag, as main.
- restack moves each branch onto its parents' new tips, recreating its parent merges. A branch
  whose parent left the manifest moves onto that parent's nearest listed ancestor; one left
  without commits of its own drops out.
- Each merge and cherry-pick is a step. A conflict is resolved by rerere when the fork enables
  it, and files in `regenerated` are rebuilt by their command from the base side's copy; any
  other conflict raises Conflict and stays checked out in its worktree for a person to resolve
  and commit, or to skip (`git cherry-pick --skip`) when upstream already has the commit. The
  next run takes what they left as the step's result and finishes the step from there; a
  cherry-pick whose every commit was skipped ends at its start, so restack drops the branch.
  Finished steps are kept under refs/fork-stack/<worktree>/ by their inputs until
  `remove` drops the worktree, so a rerun repeats no step whose inputs are unchanged.
"""

import hashlib
import shlex
import subprocess
from pathlib import Path

FINISH = {"merge": ("git", "commit", "--no-edit"), "cherry-pick": ("git", "cherry-pick", "--continue")}


def read_manifest(path):
    """The base tag and the (branch, parents) entries in merge order."""
    lines = [line.split("#", 1)[0].split() for line in Path(path).read_text().splitlines()]
    (base, *extra), *entries = [fields for fields in lines if fields]
    seen = [base]
    for branch, *parents in entries:
        if extra or not parents:
            raise ValueError(f"{path}: the first entry is a tag, the rest are `branch  parent...`")
        if branch in seen:
            raise ValueError(f"{path} lists {branch} twice")
        if later := [p for p in parents if p in [b for b, *_ in entries] and p not in seen]:
            raise ValueError(f"{path}: {branch}'s parent {later[0]} must be listed before it")
        seen.append(branch)
    return base, [(branch, parents) for branch, *parents in entries]


def write_manifest(path, base, entries):
    """Rewrite the manifest's base and entries, keeping comments on the lines that stay; new
    entries go last. Parents on the old base move to the new one."""
    path = Path(path)
    old_base, old_entries = read_manifest(path)
    parents = dict(entries)
    lines = []
    for line in path.read_text().splitlines(keepends=True):
        entry, hash, comment = line.partition("#")
        fields = entry.split()
        if fields == [old_base]:
            line = line.replace(old_base, base, 1)
        elif fields:
            if fields[0] not in parents:
                continue
            new = [fields[0], *(base if p == old_base else p for p in parents[fields[0]])]
            if new != fields:
                line = "  ".join(new) + (f"  {hash}{comment}" if hash else "\n")
        lines.append(line)
    listed = [branch for branch, _ in old_entries]
    lines += [f"{branch}  {'  '.join(p)}\n" for branch, p in entries if branch not in listed]
    path.write_text("".join(lines))


class Conflict(RuntimeError):
    """A merge or rebase step whose conflicts rerere and regeneration left."""

    def __init__(self, step, branch, files, worktree):
        super().__init__(f"{step} conflicts in {', '.join(files)}; the conflicted checkout is {worktree}")
        self.step, self.branch, self.files, self.worktree = step, branch, files, worktree


class Fork:
    def __init__(self, repo, log, rerere, regenerated, env):
        """`regenerated` maps a conflicted file to the command that rebuilds it."""
        self.repo, self.log, self.rerere, self.regenerated = repo, log, rerere, regenerated
        # cherry-pick --continue and conflicted merge commits keep git's message. The repo's
        # hooks lint whatever a replay stages, and a failing hook would leave a step unresumable.
        # Config travels in the environment: other agents run git in the shared checkout, so a
        # write to its .git/config would race them for the lock.
        self.env = {**env, "GIT_EDITOR": "true", "GIT_CONFIG_COUNT": "2",
                    "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
                    "GIT_CONFIG_KEY_1": "rerere.enabled", "GIT_CONFIG_VALUE_1": str(rerere).lower()}

    def command(self, *args, cwd=None):
        self.attempt(*args, cwd=cwd).check_returncode()

    def attempt(self, *args, cwd=None):
        """Run a logged command and hand back its result to callers that tolerate failure."""
        with self.log.open("a") as output:
            output.write(f"\n$ {shlex.join(map(str, args))}\n")
            output.flush()
            return subprocess.run(list(map(str, args)), cwd=cwd or self.repo, env=self.env,
                                  stdout=output, stderr=subprocess.STDOUT)

    def capture(self, *args, cwd=None):
        result = subprocess.run(list(map(str, args)), cwd=cwd or self.repo, env=self.env,
                                capture_output=True, text=True)
        if result.returncode:
            with self.log.open("a") as output:
                output.write(result.stdout + result.stderr)
            result.check_returncode()
        return result.stdout

    def commit(self, ref, cwd=None):
        return self.capture("git", "rev-parse", "--verify", f"{ref}^{{commit}}", cwd=cwd).strip()

    def is_ancestor(self, ancestor, commit, cwd=None):
        return not self.attempt("git", "merge-base", "--is-ancestor", ancestor, commit, cwd=cwd).returncode

    def checkout(self, worktree, commit):
        """Point worktree, created if missing, at a clean detached commit, keeping its ignored
        build output. rerere keeps resolutions in the shared .git/rr-cache, so a resolution
        committed in any worktree replays in later steps when the fork enables it."""
        if not Path(worktree).exists():
            self.command("git", "worktree", "prune")
            self.command("git", "worktree", "add", "--detach", worktree, commit)
            return
        for operation in ("merge", "cherry-pick", "rebase"):
            self.attempt("git", operation, "--quit", cwd=worktree)
        self.command("git", "checkout", "--detach", "--force", commit, cwd=worktree)
        self.command("git", "clean", "--force", "-d", cwd=worktree)

    def settle(self, worktree, step):
        """Stage a step that stopped on conflicts once rerere and regeneration resolve all of
        them; otherwise return the files left for a person."""
        conflicted = self.capture("git", "diff", "--name-only", "--diff-filter=U", cwd=worktree).split()
        if not conflicted:
            raise RuntimeError(f"{step} failed without conflicts; see {self.log}")
        remaining = (self.capture("git", "rerere", "remaining", cwd=worktree).split()
                     if self.rerere else conflicted)
        if unresolved := [name for name in remaining if name not in self.regenerated]:
            return unresolved
        for name in set(conflicted) & set(self.regenerated):
            self.command("git", "checkout", "--ours", name, cwd=worktree)
            self.command(*self.regenerated[name], cwd=worktree)
        self.command("git", "add", *conflicted, cwd=worktree)
        return []

    def git_paths(self, worktree, *names):
        """The worktree's own git-dir paths for names such as MERGE_HEAD."""
        return [Path(line) for line in self.capture(
            "git", "rev-parse", "--path-format=absolute", *(a for n in names for a in ("--git-path", n)),
            cwd=worktree).split()]

    def apply(self, worktree, start, name, branch, *command):
        """Run one git merge or cherry-pick command in worktree checked out at start and return
        the resulting commit. The result is cached under refs/fork-stack/<worktree>/ by its
        inputs, and a step that stopped on a conflict resumes from what a person left in
        worktree, so a rerun never redoes a step and never discards a resolution."""
        key = hashlib.sha1(" ".join([start, *command]).encode()).hexdigest()
        ref = f"refs/fork-stack/{Path(worktree).name}/{key}"
        if done := self.capture("git", "for-each-ref", "--format=%(objectname)", ref).strip():
            return done
        marker = self.git_paths(worktree, "fork-stack-step")[0] if Path(worktree).exists() else None
        if (marker is not None and marker.exists() and marker.read_text() == key
                and self.resumable(worktree, start, command[1])):
            # The person's resolution stands; finish a cherry-pick sequence they committed into.
            failed = self.unfinished(worktree) and self.attempt(*FINISH[command[1]], cwd=worktree).returncode
        else:
            self.checkout(worktree, start)
            marker = self.git_paths(worktree, "fork-stack-step")[0]
            failed = self.attempt(*command, cwd=worktree).returncode
        while failed:
            if unresolved := self.settle(worktree, name):
                marker.write_text(key)  # Hands the step to a person: the next run takes what they leave.
                raise Conflict(name, branch, unresolved, worktree)
            failed = self.attempt(*FINISH[command[1]], cwd=worktree).returncode
        tip = self.commit("HEAD", cwd=worktree)
        self.command("git", "update-ref", ref, tip)
        marker.unlink(missing_ok=True)
        return tip

    def resumable(self, worktree, start, operation):
        """Whether worktree holds a person's resolution of the step: a commit past start, the
        step's conflict, or, for a cherry-pick, start itself after they skipped every commit.
        An aborted merge is redone instead, since dropping it would silently lose a branch."""
        return self.is_ancestor(start, "HEAD", cwd=worktree) and (
            operation == "cherry-pick" or self.commit("HEAD", cwd=worktree) != start or self.unfinished(worktree))

    def unfinished(self, worktree):
        """Whether a merge or cherry-pick is underway in worktree."""
        return any(p.exists() for p in self.git_paths(worktree, "MERGE_HEAD", "CHERRY_PICK_HEAD", "sequencer"))

    def remove(self, worktree):
        """Drop a scratch worktree, if a step created it, and the step results cached for it."""
        if Path(worktree).exists():
            self.command("git", "worktree", "remove", "--force", worktree)
        for ref in self.capture("git", "for-each-ref", "--format=%(refname)",
                                f"refs/fork-stack/{Path(worktree).name}/").split():
            self.command("git", "update-ref", "-d", ref)

    def merged(self, base, ref):
        """The branch tips ref merges onto base, read from its first-parent chain; None when
        ref is not such a chain of merges."""
        commits = [line.split() for line in self.capture(
            "git", "rev-list", "--first-parent", "--parents", "--reverse", f"{base}..{ref}").splitlines()]
        if any(len(commit) != 3 for commit in commits) or commits and commits[0][1] != base:
            return None
        return [commit[2] for commit in commits]

    def replay(self, worktree, base, tips):
        """Merge each (branch, tip) onto base as `merge <last path segment>`, leaving worktree
        checked out at the result; returns it."""
        head = base
        for branch, tip in tips:
            if self.is_ancestor(tip, head):
                raise RuntimeError(f"{branch} adds nothing to the base and the branches before it; "
                                   "remove it from the manifest")
            head = self.apply(worktree, head, f"merging {branch}", branch,
                             "git", "merge", "--no-ff", "-m", f"merge {branch.rsplit('/', 1)[-1]}", tip)
        self.checkout(worktree, head)
        return head

    def restack(self, worktree, base, base_commit, entries, ref):
        """Move each (branch, parents) entry, read through ref(branch), onto its parents'
        new tips and base_commit for the tag base, yielding (branch, new tip), or
        (branch, None) for a branch left without commits of its own."""
        old = {branch: self.commit(ref(branch)) for branch, _ in entries}
        new = {}
        for branch, parents in entries:
            onto, upstreams = [], []
            for parent in parents:
                if parent == base:
                    onto.append(base_commit)
                    upstreams.append(base_commit)
                    continue
                if parent not in new:  # Left the manifest: stand in its nearest listed ancestor.
                    listed = [b for b in new if self.is_ancestor(old[b], ref(parent))]
                    nearest = max(listed, key=lambda b: int(self.capture("git", "rev-list", "--count", old[b])),
                                  default=None)
                    onto.append(base_commit if nearest is None else new[nearest])
                else:
                    onto.append(new[parent])
                upstreams.append(self.fork_point(ref(parent), old[branch]))
            if all(p in new or p == base for p in parents) and all(
                    self.is_ancestor(commit, old[branch]) for commit in onto):
                new[branch] = old[branch]
                yield branch, old[branch]
                continue
            own = self.capture("git", "rev-list", "--reverse", "--topo-order", "--no-merges", old[branch],
                               "--not", *upstreams).split()
            merges = self.capture("git", "rev-list", "--merges", old[branch], "--not", *upstreams).split()
            if len(merges) != len(parents) - 1:
                raise RuntimeError(f"{branch} has merges besides its parent merges; make it linear")
            tip = onto[0]
            for parent, commit in zip(parents[1:], onto[1:]):
                tip = self.apply(worktree, tip, f"merging {parent} into {branch}", branch,
                                "git", "merge", "--no-ff", "-m", f"Merge {parent} into {branch}", commit)
            if own:
                tip = self.apply(worktree, tip, f"restacking {branch}", branch, "git", "cherry-pick", "--empty=drop", *own)
            new[branch] = tip
            yield branch, None if tip == onto[0] else tip

    def fork_point(self, ref, commit):
        """Where commit forked from ref, by ref's reflog; ref's tip when the reflog cannot say."""
        result = subprocess.run(["git", "merge-base", "--fork-point", ref, commit], cwd=self.repo,
                                env=self.env, capture_output=True, text=True)
        return result.stdout.strip() if not result.returncode else self.commit(ref)

    def push(self, remote, *updates):
        """Force-push (branch, expected, new) updates together, each leased on the commit the
        caller expects the remote to hold."""
        self.command("git", "push", "--atomic", remote,
                     *(f"--force-with-lease=refs/heads/{branch}:{expected}" for branch, expected, _ in updates),
                     *(f"{new}:refs/heads/{branch}" for branch, _, new in updates))
