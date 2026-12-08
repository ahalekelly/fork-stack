# fork-stack

Keep a fork of someone else's project as a stack of single-concern branches, and generate the fork's `main` from them.

Each change lives on its own branch, so it can open as an upstream pull request. Nobody edits `main`: a manifest names an upstream tag and the branches, and fork-stack merges each branch onto the tag in order and force-pushes the result as `main`. When upstream cuts a new release, it moves `main` onto it if every branch still merges cleanly, and it can restack every branch onto a new tag.

It is a stdlib-only Python package (3.15+) that drives `git` and, for GitHub Actions, `gh`.

## The manifest

```
# Comments start with #.
v1.4.0
feat/dark-mode     v1.4.0
fix/crash-on-save  v1.4.0       # each entry is: branch  parent...
feat/themes        feat/dark-mode
feat/sync          v1.4.0  fix/crash-on-save
```

The first entry is the upstream tag `main` is built on. Each later line is an origin branch followed by its parents: the tag or branches listed above it. A branch with several parents merges the later ones onto the first, below its own commits. `main` merges each branch tip onto the tag in manifest order, as `merge <last path segment>`.

## How it works

The fork's checkout needs two remotes: `origin`, the fork, and `upstream`. Branches are always read from `origin`, so push a branch before shipping it.

- **Rebuild.** When a branch moves or the manifest changes, `main` is rebuilt in a scratch worktree, checked with the fork's commands, and force-pushed.
- **Conflicts.** git rerere replays recorded resolutions, and files the fork marks as regenerated (a lockfile, say) are rebuilt by a command instead of merged. Any other conflict stops the rebuild and stays checked out in its worktree. Resolve it and commit there, then rerun: the run continues from what you left, keeps every step it already finished, and rerere records the resolution for later rebuilds.
- **Upstream releases.** The newest upstream tag that matches the fork's release pattern and contains the manifest's tag replaces it once `main` rebuilds on it cleanly. Otherwise `main` stays put, the fork is notified once, and the release is retried when a branch changes, or daily.
- **Restack.** `rebase <tag>` moves every branch onto a new tag, stacked branches onto their rebased parents, drops branches upstream has merged, and pushes them all with `main`.
- **Releases.** Each push to `main` can start a release workflow. fork-stack reruns jobs that got no runner or hit a GitHub server error, and notifies when the run fails or never starts. For builds that expire, such as TestFlight's, `refresh_release` starts the workflow again on an unchanged `main` once its last successful run is old enough; the workflow needs a `workflow_dispatch` trigger and, per GitHub's docs, must exist on the repository's default branch.
- **Failures.** A step that keeps failing notifies once it has failed for an hour, then daily.

## Using it from a fork's script

A fork has a short script that holds its settings and the steps of one timer run. Depend on a pinned commit with a [PEP 723](https://peps.python.org/pep-0723/) header and run it with `uv run`:

```python
# /// script
# requires-python = ">=3.15"
# dependencies = ["fork-stack @ git+https://github.com/ahalekelly/fork-stack@<commit>"]
# ///
import re
import sys
from pathlib import Path

from fork_stack import runner


def notify(fork, notice):
    match notice:
        case runner.MainConflict(conflict=conflict):
            message = f"Rebuilding main stops at {conflict.step}, which conflicts in {conflict.files}"
        case runner.ReleaseHeld(release=release, reason=reason):
            message = f"main can't move onto {release}: {reason}"
        case runner.ReleaseRunFailed(run=run):
            message = f"main's release run failed: {run['url']}"
        case runner.NoReleaseRun(main=main):
            message = f"No release run started for {main}"
        case runner.StepFailing(step=step, failure=failure):
            message = f"{step} keeps failing:\n{failure}"
    print(message)  # Or send it wherever a person will see it.


fork = runner.Runner(
    repo=Path.home() / "src/app", manifest=Path(__file__).with_name("app-main.txt"),
    state_dir=Path.home() / ".local/state/app-main", github_repo="you/app", release_workflow="Release",
    upstream_branch="upstream/main", release_tag=re.compile(r"v\d+\.\d+\.\d+"),
    regenerated={"package-lock.json": ("npm", "install", "--package-lock-only")}, env={},
    checks=[(".", ("npm", "ci")), (".", ("npm", "test"))], notify=notify)


def run(fork):
    fork.fetch()
    fork.update_main()
    fork.check_out_main()
    fork.watch_release(fork.commit("origin/main"))


fork.state_dir.mkdir(parents=True, exist_ok=True)
match sys.argv[1:]:
    case []:
        raise SystemExit(fork.timer(run))
    case ["ship", *branch]:
        fork.ship(*branch)
    case ["rebase", tag]:
        fork.rebase(tag)
```

Run it from a timer every few minutes for the automatic steps, and by hand for `ship <branch> <parent>...` and `rebase <tag>`. Runs and commands share a lock, so they never use the checkout at once.

The package's modules:

- `fork_stack.git`: the manifest format and the git engine (replay, restack, conflict resume, push).
- `fork_stack.runner`: `Runner`, the steps above, and the notices it hands to `notify`.
- `fork_stack.actions`: GitHub Actions runs through `gh`: find, inspect and rerun them.
- `fork_stack.ota`: an over-the-air install page for an iPhone app released as an IPA on GitHub.

## Development

```
uv run python -m unittest discover -s tests
```
