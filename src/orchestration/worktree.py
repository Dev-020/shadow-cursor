"""
Git worktree isolation for the orchestration engine (#038) — mechanizes
the AI warehouse's `worktree-claims.md` §4 (lifecycle) and §6 (Windows platform invariants).

Git plumbing ported from the warehouse's `tool/backlog-cli`
(`backlog-cli/task.py`): atomic branch-is-the-claim semantics
(creating `claim/<run_id>/<worker_id>` is a ref-atomic operation; two simultaneous claimers can
never both win), content-level dirt checks (`git diff`/`git ls-files`, not `--porcelain`, because
`core.autocrlf` makes byte-level status reporting lie), `MergeLock`, and the Windows
readonly-attribute/rmtree dance. `task.py` manages a long-lived human backlog; this manages a
scheduler's ephemeral per-worker worktrees — same protocol, different substrate and lifetime
(mirrors `ledger.py`'s own citation, plan [D5]).

#038 O3 C1, the git foundation (plan §4 Component C, §2 "Git concurrency"):
  - **One git runner** (`_run_git`). Every command that changes repo metadata runs under an
    in-process, per-repo `threading.RLock` keyed on the repo's git common dir (`repo_lock()`),
    held per command. Read-only commands run with `--no-optional-locks` and retry once, briefly,
    on a known transient error. Nothing else retries: Phase 4's retry loops masked concurrent
    metadata writes, which the lock now prevents.
  - `hooks_off=True` points `core.hooksPath` at an app-owned empty directory (`hooks_off_dir()`)
    rather than trusting an empty `core.hooksPath=` value on Git for Windows.
  - Claims are keyed by **worker** and namespaced by run: branch `claim/<run_id>/<worker_id>`,
    worktree `<worktree_root>/<run_id>/<worker_id>`, branched from the tip of the run's recorded
    base branch (Q8), never from HEAD.
  - `MergeLock` records its owner's PID and process start time, reclaims a dead owner's (or a
    reused PID's) lock without racing another reclaimer, and waits a bounded time on a live one
    before raising `MergeLockBusy`.
  - A merge this module starts (`merge_or_abort`) is aborted when it fails: `MERGE_HEAD` is never
    left behind, in a worktree or in the primary tree.

#038 O3 C2, the close operation (plan §4 Component C, §2 Task/Worker tables, Q4, Q8, Q10):
  - `close(run_id, worker_id, ...)` is the one path by which a worker's work lands in the run's
    base branch: pre-checks, sync and verify, then inside the per-repo git lock and `merge.lock`
    the compare-and-set to CLOSING, the merge of the recorded `tip_sha`, and the outcome. It
    changes statuses only in its step 4, records events, returns a `CloseResult`, and messages
    no one (the scheduler, O4a, turns the result into mail). `retry_close` is `close` again.
  - Closes run one at a time per repo, first come first served (`close_queue`, a ticket lock
    keyed like the git lock), across all four steps.
  - `is_merged` decides merged-ness by the second parent of a merge commit on the base branch,
    never by a branch name or a commit message.
  - No git runs inside a `ledger.transaction()` field callable: git happens outside, and its
    result is recorded afterwards.

#038 O3 C3, chores and teardown (plan §4 Component C):
  - Chores (`open_chore`/`close_chore`) are the orchestrator's own writes to the target repo: a
    branch `chore/<run_id>/c<n>` with its worktree, landed through the same close queue and
    steps, without the scope check (Q2) and without statuses: the intent and outcome are events.
  - `teardown(run_id, worker_id | chore_id)` is separate from the close and runs after the
    process has stopped. It removes the worktree and the branch only when `is_merged` confirms
    the recorded tip or the outcome was `no_changes`; otherwise it keeps them and reports. A
    removal that fails after a merge is "merged, cleanup pending", not an error.
  - `merge_to_main` and `sync_from_main` are gone: the close replaced both.

#038 O3 fix step F (review of C1-C3):
  - Teardown and abandon only ever remove the claim's own `<worktree_root>/<run_id>/<claim_id>`
    directory (`_claim_dir_problem`, `_remove_worktree_dir`), never the primary tree; teardown
    also keeps a worktree holding uncommitted work.
  - After verify, the worktree must still be clean and at the verified tip. A failure after
    `git merge` returns is checked with `is_merged` before any status is put back; a merge that
    exists is never reported as `merge_failed`.
  - Every git command is bounded by `OrchestrationConfig.git_timeout_sec`; `repo_key` is cached.

The five Windows invariants from §6, all ported rather than rediscovered:
  1. Content dirt vs byte dirt (`core.autocrlf`) — see `content_dirt()`.
  2. Never `git stash` to clear a merge refusal — `close()` returns `awaiting_user` instead;
     dirty files in the primary tree may belong to a concurrent session.
  3. Windows directory locks — every git command and the rmtree in `teardown()`/`abandon()` run
     with the *primary* repo root as cwd, never the worktree being removed.
  4. ReadOnly file attributes — `_force_rmtree()` strips `stat.S_IWRITE` before `rmdir`.
  5. Reflog vs commit timestamps — `claim_age_days()` reads the reflog, not `git log -1` (which
     returns the parent commit's timestamp on a freshly branched claim).

AGENTS.md invariant #6 (Primary Tree Invariant): a worker's cwd is its worktree, and it can
never write the primary tree. This module enforces that mechanically by construction — a
worker process is spawned with the worktree as its cwd (see worker.py); nothing here ever runs
a worker's own commands against the repo root.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from src.orchestration import ledger, policy
from src.orchestration.models import CloseIntent, TaskStatus, TransitionSource, WorkerState

logger = logging.getLogger(__name__)

BRANCH_PREFIX = "claim/"


class WorktreeError(Exception):
    """User-facing worktree error without a stack trace."""


class MergeFailed(WorktreeError):
    """A `git merge` this module started failed and was aborted (`merge_or_abort`): no
    `MERGE_HEAD` is left behind. `conflicts` lists the files git reported as unmerged before the
    abort (empty when the merge failed for another reason, e.g. an untracked file in the way);
    `output` is git's own message."""

    def __init__(self, message: str, *, conflicts: list[str], output: str):
        super().__init__(message)
        self.conflicts = conflicts
        self.output = output


class MergeLockBusy(WorktreeError):
    """`merge.lock` is held by a live owner and was not released within the wait bound
    (`OrchestrationConfig.merge_lock_wait_sec`). The close maps this to `awaiting_lock` (O3 C2).
    `owner` is the lock file's parsed record (or `{"raw": ...}` when it could not be parsed)."""

    def __init__(self, message: str, *, owner: dict | None):
        super().__init__(message)
        self.owner = owner


# ---------------------------------------------------------------------------
# The git runner (#038 O3 C1): one path for every git command
# ---------------------------------------------------------------------------

# N3 (#038 O3 fix step F): an allowlist of the subcommands that only *read* repo metadata.
# Everything else is a write and runs under the per-repo lock: holding the lock around a read only
# serializes it, while a write outside the lock is the race the lock exists to close. `worktree`,
# `branch`, `symbolic-ref`, `reflog`, `config` and `tag` are reads only in the forms
# `_is_metadata_write()` recognizes by their arguments.
_READ_SUBCOMMANDS = frozenset({
    "rev-parse", "rev-list", "diff", "diff-tree", "diff-index", "diff-files", "ls-files", "ls-tree",
    "show-ref", "for-each-ref", "merge-base", "cat-file", "log", "show", "status", "describe",
    "name-rev", "grep", "blame", "shortlog", "check-ignore", "check-attr", "check-ref-format",
    "var", "version", "help", "count-objects", "show-branch", "cherry", "range-diff",
})
_BRANCH_READ_FLAGS = frozenset({
    "--list", "-l", "--show-current", "--contains", "--no-contains", "--merged", "--no-merged",
    "--points-at", "-a", "--all", "-r", "--remotes",
})
_BRANCH_WRITE_FLAGS = frozenset({
    "-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-u", "--set-upstream-to",
    "--unset-upstream", "--edit-description", "-f", "--force", "-t", "--track", "--no-track",
    "--create-reflog",
})
_CONFIG_READ_FLAGS = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"})
# Git's own options before the subcommand that take the next argument as their value.
_GLOBAL_OPTS_WITH_VALUE = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix",
    "--list-cmds", "--attr-source",
})

# stderr fragments that mark a read-only command's failure as transient: another git process
# briefly holding a lock file, or a Windows sharing violation (antivirus, an indexer).
_TRANSIENT_READ_MARKERS = (
    "index.lock",
    "permission denied",
    "resource temporarily unavailable",
    "device or resource busy",
)
_READ_RETRY_DELAY_SEC = 0.1


def _strip_global_options(args: Sequence[str]) -> list[str]:
    """`args` without git's leading global options (`-C <path>`, `-c <k=v>`, `--git-dir=<d>`,
    `--no-pager`, ...), so the subcommand comes first."""
    rest = list(args)
    while rest and rest[0].startswith("-"):
        opt = rest.pop(0)
        if opt in _GLOBAL_OPTS_WITH_VALUE and rest:
            rest.pop(0)
    return rest


def _is_metadata_write(args: Sequence[str]) -> bool:
    """Whether a git command (its arguments after `git`) changes repo metadata and so must run
    under the per-repo lock. N3: an allowlist of reads -- a subcommand this function does not
    know is a write. Leading global options (`-C <path>` and the like) are skipped first."""
    rest = _strip_global_options(args)
    if not rest:
        return True
    sub, rest = rest[0], rest[1:]
    positional = [a for a in rest if not a.startswith("-")]
    if sub == "worktree":
        return not (rest and rest[0] == "list")
    if sub == "branch":
        if any(a in _BRANCH_WRITE_FLAGS or a.split("=", 1)[0] in _BRANCH_WRITE_FLAGS for a in rest):
            return True
        if not rest or any(a in _BRANCH_READ_FLAGS for a in rest):
            return False
        return True  # a positional creates a branch; an unknown flag errs toward write
    if sub == "symbolic-ref":
        return len(positional) >= 2 or any(a in ("-d", "--delete") for a in rest)
    if sub == "reflog":
        return bool(rest) and rest[0] in ("expire", "delete", "drop")  # else show/exists/<ref>
    if sub == "config":
        return not any(a in _CONFIG_READ_FLAGS for a in rest)
    if sub == "tag":
        return not (not rest or any(a in ("-l", "--list") for a in rest))
    return sub not in _READ_SUBCOMMANDS


# Live check (issue 13): a Ctrl + C in the app's console reached git and the close's verify, which
# shared that console: a verify in flight died of KeyboardInterrupt and was recorded as the worker's
# verify_failed, and a git killed mid-merge can leave index.lock behind. On Windows every child
# this module starts gets its own hidden console and process group (as the agent sessions and
# run_command already do), so only the app sees the console's Ctrl + C and its shutdown decides
# what happens to work in flight. Elsewhere, start_new_session does the same.
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000


def _detached() -> dict:
    """The Popen/run keyword arguments that keep a child out of the app's console signals."""
    if os.name == "nt":
        return {"creationflags": _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW}
    return {"start_new_session": True}


def _exec(cmd: list[str], cwd: str | Path | None, timeout_sec: float | None = None) -> subprocess.CompletedProcess:
    """Runs one git command. N6: bounded by `OrchestrationConfig.git_timeout_sec` (or
    `timeout_sec`); on timeout the process tree is killed and `WorktreeError` is raised."""
    if timeout_sec is None:
        from src.config import ORCHESTRATION_CONFIG

        timeout_sec = ORCHESTRATION_CONFIG.git_timeout_sec
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_detached(),
    )
    try:
        out, err = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=10)
        raise WorktreeError(
            f"{' '.join(cmd[:6])}{' ...' if len(cmd) > 6 else ''} timed out after {timeout_sec:g}s "
            f"in {cwd or os.getcwd()} and was killed"
        ) from None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _is_transient(proc: subprocess.CompletedProcess) -> bool:
    err = (proc.stderr or "").lower()
    return any(marker in err for marker in _TRANSIENT_READ_MARKERS)


def _run_git(
    args: Sequence[str], *, cwd: str | Path | None = None, hooks_off: bool = False
) -> subprocess.CompletedProcess:
    """The one git runner. Metadata writes hold `repo_lock(cwd)` for the command; reads run with
    `--no-optional-locks` (no opportunistic index refresh write that could collide with a
    concurrent writer) and retry once, briefly, on a known transient error. `hooks_off` adds
    `-c core.hooksPath=<hooks_off_dir()>`. Returns the completed process; never raises on a
    non-zero exit (the wrappers below decide)."""
    args = list(args)
    if not args:
        raise ValueError("_run_git needs a git subcommand")
    write = _is_metadata_write(args)
    prefix: list[str] = []
    if hooks_off:
        prefix += ["-c", f"core.hooksPath={hooks_off_dir().as_posix()}"]
    if not write:
        prefix.append("--no-optional-locks")
    cmd = ["git", *prefix, *args]
    if write:
        with repo_lock(cwd):
            return _exec(cmd, cwd)
    proc = _exec(cmd, cwd)
    if proc.returncode != 0 and _is_transient(proc):
        time.sleep(_READ_RETRY_DELAY_SEC)
        proc = _exec(cmd, cwd)
    return proc


def _git(*args: str, cwd: str | Path | None = None, check: bool = True, hooks_off: bool = False) -> str:
    proc = _run_git(args, cwd=cwd, hooks_off=hooks_off)
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git {' '.join(args)} failed:\n{err}")
    return proc.stdout.strip()


def _git_ok(*args: str, cwd: str | Path | None = None) -> bool:
    return _run_git(args, cwd=cwd).returncode == 0


def hooks_off_dir() -> Path:
    """The app-owned empty directory `hooks_off=True` points `core.hooksPath` at:
    `OrchestrationConfig.git_hooks_off_dir`, or `%LOCALAPPDATA%\\ShadowCursor\\git-hooks-off`.
    Created on first use. Fails closed: a file in it would run as a hook, so a non-empty
    directory raises instead of running git with hooks silently back on."""
    from src.config import ORCHESTRATION_CONFIG

    configured = ORCHESTRATION_CONFIG.git_hooks_off_dir
    if configured:
        path = Path(configured)
    else:
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        path = Path(base) / "ShadowCursor" / "git-hooks-off"
    path.mkdir(parents=True, exist_ok=True)
    if any(path.iterdir()):
        raise WorktreeError(
            f"the hooks-off directory {path} is not empty; anything in it would run as a git "
            "hook. Empty it (it is app-owned and should never hold files)."
        )
    return path.resolve()


# ---------------------------------------------------------------------------
# The per-repo lock
# ---------------------------------------------------------------------------

_REPO_LOCKS: dict[str, threading.RLock] = {}
_REPO_LOCKS_GUARD = threading.Lock()
# N7 (#038 O3 fix step F): normalized cwd -> repo key, so a lookup doesn't spawn
# `git rev-parse` every time. Only successful lookups are cached: a directory that is not a
# repository yet may become one (or be a worktree provisioned later).
_REPO_KEY_CACHE: dict[str, str] = {}


def repo_key(repo: str | Path | None = None) -> str:
    """The per-repo lock's key: `os.path.normcase` of the absolute git common dir, so the
    primary tree and every one of its worktrees share one key. A directory that is not (or is no
    longer) inside a repository falls back to its own normalized absolute path. Cached by the
    normalized cwd (N7): a directory's common dir does not change while it exists."""
    cwd = os.path.normcase(os.path.abspath(str(repo) if repo else os.getcwd()))
    cached = _REPO_KEY_CACHE.get(cwd)
    if cached is not None:
        return cached
    try:
        key = os.path.normcase(str(git_dir(repo)))
    except (WorktreeError, OSError):
        return cwd
    _REPO_KEY_CACHE[cwd] = key
    return key


def repo_lock(repo: str | Path | None = None) -> threading.RLock:
    """The in-process lock around every git command that changes `repo`'s metadata. Reentrant,
    so a caller that must hold it across several commands (the close's steps 3–4, O3 C2) can
    still call the runner inside. Cross-process exclusion for the primary tree is `MergeLock`'s
    job, not this lock's."""
    key = repo_key(repo)
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = _REPO_LOCKS[key] = threading.RLock()
        return lock


# ---------------------------------------------------------------------------
# Git plumbing (ported from task.py)
# ---------------------------------------------------------------------------


def repo_root(cwd: str | Path | None = None) -> Path:
    return Path(_git("rev-parse", "--show-toplevel", cwd=cwd)).resolve()


def git_dir(cwd: str | Path | None = None) -> Path:
    """The git *common* dir (shared by the primary tree and all its worktrees), absolute."""
    out = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=cwd)
    return Path(out).resolve()


def current_branch(repo: str | Path | None = None) -> str:
    """The branch checked out in `repo` (plan Q8: recorded on the run at start as its base
    branch). Raises `WorktreeError` on a detached HEAD: a run cannot start there."""
    proc = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo)
    if proc.returncode != 0 or not proc.stdout.strip():
        err = (proc.stderr or "").strip()
        raise WorktreeError(
            f"{repo or os.getcwd()} is on a detached HEAD (or not a repository); check out a "
            f"branch first.{(chr(10) + err) if err else ''}"
        )
    return proc.stdout.strip()


def _git_dirt_lines(args: list[str], cwd: str | Path) -> list[str]:
    """Like `_git(..., check=False)`, but a failing command raises instead of returning "" --
    [#053] item 1: `""` is indistinguishable from "nothing changed", so a git error (no `HEAD`
    yet, an `index.lock` held by a concurrent git process, a transient filesystem error) must
    not read as a clean tree."""
    proc = _run_git(args, cwd=cwd)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git {' '.join(args)} failed while checking {cwd} for dirt:\n{err}")
    return proc.stdout.strip().splitlines()


def content_dirt(cwd: str | Path, *pathspec: str, untracked: bool = True) -> str:
    """Content-level dirt (invariant 1): `git status --porcelain` reports false modifications on
    Windows with `core.autocrlf=true` because of line-ending conversion. This compares content
    (`git diff --name-only HEAD`) and lists untracked files separately instead.

    Fails closed ([#053] item 1): raises `WorktreeError` rather than reporting a clean tree when
    either git command itself fails. A gate that decides whether to overwrite (`close`)
    or destroy (`abandon`) work must not treat "the check failed" the same as "there is nothing
    to protect".
    """
    sep = ["--", *pathspec] if pathspec else []
    changed = _git_dirt_lines(["diff", "--name-only", "HEAD", *sep], cwd)
    others: list[str] = []
    if untracked:
        others = _git_dirt_lines(["ls-files", "--others", "--exclude-standard", *sep], cwd)
    lines = [f" M {p}" for p in changed if p.strip()] + [f"?? {p}" for p in others if p.strip()]
    return "\n".join(lines)


def branch_exists(branch: str, cwd: str | Path | None = None) -> bool:
    return _git_ok("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=cwd)


def _branch_is_merged(branch: str, cwd: str | Path | None = None) -> bool:
    """True if every commit on `branch` is already reachable from HEAD -- the same condition
    `git branch -d` itself refuses to violate. Checked ahead of time so `abandon()` can refuse
    before touching the worktree directory, not after."""
    return _git_ok("merge-base", "--is-ancestor", branch, "HEAD", cwd=cwd)


def commits_ahead(repo: str | Path, base_ref: str, branch: str) -> int:
    """#038 O7 (decision 14): how many commits `branch` has that `base_ref` doesn't
    (`git rev-list --count base..branch`). Read-only. Raises `WorktreeError` when git can't say."""
    out = _git("rev-list", "--count", f"refs/heads/{base_ref}..refs/heads/{branch}", cwd=repo)
    try:
        return int(out.strip() or 0)
    except ValueError as exc:
        raise WorktreeError(f"git rev-list --count gave {out!r} for {base_ref}..{branch}") from exc


def _require_repo(repo: str | Path | None, caller: str) -> str | Path:
    if repo is None or (isinstance(repo, str) and not repo.strip()):
        raise WorktreeError(f"{caller} requires a target repository")
    return repo


def claim_branches(repo: str | Path | None = None) -> list[str]:
    """#038 issue 20: every `claim/*` branch in the repository, as its short name
    (`claim/run-0020/w-run-0020-2`), sorted. Read-only. Raises `WorktreeError` when git can't say."""
    root = repo_root(_require_repo(repo, "claim_branches"))
    proc = _run_git(["for-each-ref", "--format=%(refname)", f"refs/heads/{BRANCH_PREFIX}"], cwd=root)
    if proc.returncode != 0:
        raise WorktreeError(f"git for-each-ref refs/heads/{BRANCH_PREFIX} failed in {root}:\n{(proc.stderr or '').strip()}")
    refs = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return sorted(ref[len("refs/heads/"):] for ref in refs if ref.startswith(f"refs/heads/{BRANCH_PREFIX}"))


def parse_claim_branch(branch: str) -> tuple[str, str] | None:
    """`(run_id, worker_id)` for `claim/<run_id>/<worker_id>` when both are plain claim ids, else
    None (a `claim/*` branch this engine didn't name)."""
    if not isinstance(branch, str) or not branch.startswith(BRANCH_PREFIX):
        return None
    parts = branch[len(BRANCH_PREFIX):].split("/")
    if len(parts) != 2:
        return None
    try:
        return (parts[0], parts[1]) if branch_name(parts[0], parts[1]) == branch else None
    except WorktreeError:
        return None


def merge_in_progress(cwd: str | Path) -> bool:
    """Whether `cwd` (a primary tree or a worktree: each has its own) has a `MERGE_HEAD`."""
    return _git_ok("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=cwd)


def merge_or_abort(cwd: str | Path, rev: str, *, message: str, no_ff: bool = False) -> None:
    """Runs `git merge [--no-ff] -m <message> <rev>` in `cwd` with hooks off. On failure it lists
    the conflicted files, runs `git merge --abort`, and raises `MergeFailed` -- never leaving
    `MERGE_HEAD` (or conflict markers) behind for the next command in that tree ([N1], salvaged
    from `67b500a`). Holds the per-repo lock across the merge and the abort, so no other metadata
    write lands between them. If the abort itself leaves a merge in progress, raises a plain
    `WorktreeError` saying so. A merge that times out (N6, `OrchestrationConfig.git_timeout_sec`)
    is killed and goes through the same abort."""
    args = ["merge", *(["--no-ff"] if no_ff else []), "-m", message, rev]
    with repo_lock(cwd):
        try:
            proc = _run_git(args, cwd=cwd, hooks_off=True)
        except WorktreeError as exc:  # the merge timed out and was killed
            proc = subprocess.CompletedProcess(args, -1, "", str(exc))
        if proc.returncode == 0:
            return
        output = (proc.stderr or proc.stdout).strip()
        unmerged = _run_git(["diff", "--name-only", "--diff-filter=U", "-z"], cwd=cwd)
        conflicts = [p for p in unmerged.stdout.split("\0") if p] if unmerged.returncode == 0 else []
        _run_git(["merge", "--abort"], cwd=cwd, hooks_off=True)
        if merge_in_progress(cwd):
            raise WorktreeError(
                f"git merge {rev} failed in {cwd} and `git merge --abort` did not clear it; "
                f"MERGE_HEAD is still present. Resolve it there by hand.\n{output}"
            )
    raise MergeFailed(f"git {' '.join(args)} failed in {cwd} (aborted):\n{output}", conflicts=conflicts, output=output)


def worktree_list(cwd: str | Path | None = None, *, check: bool = False) -> list[dict[str, str]]:
    """`git worktree list --porcelain`, parsed; the first entry is the primary (main) worktree.
    `check=True` raises `WorktreeError` when git fails, instead of returning an empty list: a
    guard deciding what may be removed must not read "git failed" as "checked out nowhere"."""
    out = _git("worktree", "list", "--porcelain", cwd=cwd, check=check)
    found: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():
            if current:
                found.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    if current:
        found.append(current)

    result = []
    for entry in found:
        branch = entry.get("branch", "")
        branch_short = branch[len("refs/heads/") :] if branch.startswith("refs/heads/") else branch
        result.append({"path": entry.get("worktree", "").replace("\\", "/"), "branch": branch_short})
    return result


def branch_created_at(branch: str, cwd: str | Path | None = None) -> str | None:
    """Invariant 5: reflog creation timestamp, not `git log -1` (the parent commit's timestamp
    on a freshly branched claim, which could be days or weeks old)."""
    out = _git("reflog", "show", "--date=iso", branch, cwd=cwd, check=False)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return None
    stamp = lines[-1]
    start, end = stamp.find("@{"), stamp.find("}")
    if start == -1 or end == -1:
        return None
    return stamp[start + 2 : end].strip()


def claim_age_days(run_id: str, worker_id: str, *, repo: str | Path | None = None) -> float | None:
    """Days since claim/<run_id>/<worker_id> was created, via the reflog (invariant 5). The
    stale-claim report: a caller lists claims and flags the old ones."""
    branch = branch_name(run_id, worker_id)
    root = repo_root(_require_repo(repo, "claim_age_days"))
    created = branch_created_at(branch, cwd=root)
    if not created:
        return None
    text = created.strip().replace(" ", "T", 1)
    for cut in ("+", "-"):
        idx = text.find(cut, 11)
        if idx != -1:
            text = text[:idx].strip()
            break
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (datetime.now() - when).total_seconds() / 86400.0


# ---------------------------------------------------------------------------
# Windows filesystem invariants (ported from task.py)
# ---------------------------------------------------------------------------


def _clear_readonly(root: str | Path) -> None:
    """Invariant 4: certain package managers and IDE plugins set Windows ReadOnly attributes."""
    for dirpath, dirnames, filenames in os.walk(str(root)):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            try:
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
    try:
        os.chmod(str(root), stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _force_rmtree(path: str | Path) -> None:
    def on_error(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            pass

    _clear_readonly(path)
    shutil.rmtree(str(path), onerror=on_error)
    if os.path.lexists(str(path)):
        # on_error swallows what it cannot fix (a file another process holds open): say so, or a
        # caller would delete the claim branch and orphan the half-removed directory.
        raise OSError(f"{path} could not be removed completely; something still holds a file there")


# ---------------------------------------------------------------------------
# MergeLock (#054 item 5: a stale-aware, cross-process lock on the primary tree)
# ---------------------------------------------------------------------------


def _process_identity(pid: int) -> tuple[str, int | None]:
    """("dead" | "alive" | "unknown", start_time). `start_time` is the process creation time
    (Windows: `GetProcessTimes`' FILETIME, 100 ns ticks) and pins the identity of a live process,
    so a PID the OS has since reused for another process is told apart from the original owner.
    "unknown" means the process exists but cannot be queried (another user's): treated as alive."""
    if not isinstance(pid, int) or pid <= 0:
        return ("dead", None)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        process_query_limited_information = 0x1000
        still_active = 259
        error_access_denied = 5

        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            if ctypes.get_last_error() == error_access_denied:
                return ("unknown", None)
            return ("dead", None)  # ERROR_INVALID_PARAMETER: no process has this PID
        try:
            code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != still_active:
                return ("dead", None)  # exited; a handle someone still holds keeps the PID alive
            creation, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return ("unknown", None)
            return ("alive", (creation.dwHighDateTime << 32) | creation.dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ("dead", None)
    except PermissionError:
        return ("unknown", None)
    return ("alive", None)


_OWN_IDENTITY: tuple[int, int | None] | None = None


def _own_identity() -> tuple[int, int | None]:
    global _OWN_IDENTITY
    pid = os.getpid()
    if _OWN_IDENTITY is None or _OWN_IDENTITY[0] != pid:
        _OWN_IDENTITY = (pid, _process_identity(pid)[1])
    return _OWN_IDENTITY


def _parse_lock_record(raw: str) -> dict | None:
    """The lock file's owner record, or None if it cannot be parsed. Also reads the pre-O3
    format (the owner's bare PID, no start time), so a lock an older build left behind can still
    be reclaimed once its owner is dead."""
    text = raw.strip()
    if text.isdigit():
        return {"pid": int(text), "start_time": None, "nonce": None}
    try:
        record = json.loads(text)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("pid"), int):
        return None
    start = record.get("start_time")
    if start is not None and not isinstance(start, int):
        return None
    return record


# N2 (#038 O3 fix step F): the nonces of the `merge.lock` acquisitions this process holds right
# now. A lock file naming this very process (same PID and start time) whose nonce is not here was
# left by a release whose remove failed: nobody holds it, so it is reclaimable. Changed only under
# the lock's guard file.
_HELD_NONCES: set[str] = set()


def _owner_is_gone(record: dict) -> bool:
    """A lock is stale when its owner is dead, or its PID now belongs to a process with a
    different start time (PID reuse), or it names this process but no acquisition in this
    process holds it (N2: a release whose remove failed). A live owner, or one that cannot be
    queried, is not."""
    pid, own_start = _own_identity()
    if record["pid"] == pid and record.get("start_time") == own_start and own_start is not None:
        return record.get("nonce") not in _HELD_NONCES
    state, start = _process_identity(record["pid"])
    if state == "dead":
        return True
    recorded = record.get("start_time")
    return state == "alive" and recorded is not None and start is not None and start != recorded


@contextlib.contextmanager
def _os_file_lock(path: Path, timeout_sec: float = 10.0) -> Iterator[None]:
    """A short OS-level exclusive lock on `path` (a persistent guard file, never deleted). The OS
    releases it when its holder dies, so unlike `merge.lock` itself it can never go stale. It
    serializes `MergeLock`'s create-inspect-reclaim-release steps, which is what makes two
    concurrent reclaimers of one stale lock produce exactly one owner. Byte-range locks are per
    file handle on Windows (and `flock` per open file description on POSIX), so threads of one
    process exclude each other too."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + timeout_sec
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise WorktreeError(f"could not lock {path} within {timeout_sec:.0f}s")
                    time.sleep(0.005)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


# N2: the one retry in this module outside the read runner -- a brief one, for the remove at
# release (a Windows sharing violation from a scanner or an indexer).
_RELEASE_REMOVE_ATTEMPTS = 3
_RELEASE_REMOVE_DELAY_SEC = 0.05


class MergeLock:
    """Process-exclusive lockfile in the git common dir (§4.5 step 3: only one session may merge
    into the primary tree at a time).

    - **Atomic acquisition:** `O_CREAT | O_EXCL`. The file records the owner's PID, its process
      start time and a per-acquisition nonce.
    - **Stale check** (#054 item 5): a lock whose owner is dead, or whose PID now belongs to a
      process with a different start time, is reclaimed. Each reclaimed record is appended to
      `self.reclaimed` and passed to `on_reclaim` so the caller can log an event.
    - **No reclaim race:** creation, inspection, reclaim and release all run under a short OS
      lock on `<lock>.guard` (`_os_file_lock`), and a reclaim re-reads the file under it before
      deleting, so two reclaimers of one stale lock produce exactly one owner.
    - **Bounded wait:** a live owner's lock is polled for up to `wait_sec` (default
      `OrchestrationConfig.merge_lock_wait_sec`); past that, `MergeLockBusy`.
    - A lock file that cannot be parsed is never reclaimed (it may be another tool's); it is
      waited on like a live owner's, and the `MergeLockBusy` message names the file. The
      exception is an **empty** file (N1): it can only be an acquirer that died between the
      create and the write, both under the guard, so it is reclaimed.
    - A record naming this process with no in-process holder (N2: a release whose remove
      failed) is reclaimed too, rather than waited on by its own process.
    """

    def __init__(
        self,
        lock_path: Path,
        *,
        wait_sec: float | None = None,
        poll_sec: float = 0.05,
        on_reclaim: Callable[[dict], None] | None = None,
    ):
        self.path = Path(lock_path)
        self.guard_path = self.path.with_name(self.path.name + ".guard")
        self.wait_sec = wait_sec
        self.poll_sec = poll_sec
        self.on_reclaim = on_reclaim
        self.reclaimed: list[dict] = []
        self._nonce: str | None = None

    def acquire(self) -> "MergeLock":
        if self._nonce is not None:
            raise WorktreeError(f"{self.path} is already held by this MergeLock")
        if self.wait_sec is None:
            from src.config import ORCHESTRATION_CONFIG

            wait = ORCHESTRATION_CONFIG.merge_lock_wait_sec
        else:
            wait = self.wait_sec
        deadline = time.monotonic() + max(0.0, float(wait))
        pid, start = _own_identity()
        while True:
            owner: dict | None = None
            reclaimed_now: dict | None = None
            acquired = False
            with _os_file_lock(self.guard_path):
                try:
                    fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    raw = _read_text(self.path)
                    if raw is not None:
                        record = _parse_lock_record(raw)
                        if record is None and not raw.strip():
                            # N1: an empty lock. Create and write both happen under the guard,
                            # so no live acquirer is ever seen mid-write: its creator died
                            # between the two. Reclaimable.
                            record = {"pid": None, "start_time": None, "nonce": None, "raw": ""}
                            stale = True
                        else:
                            stale = record is not None and _owner_is_gone(record)
                        if stale:
                            try:
                                os.remove(str(self.path))
                                reclaimed_now = record
                            except FileNotFoundError:
                                pass
                            except PermissionError:
                                owner = record
                        else:
                            owner = record if record is not None else {"raw": raw}
                except PermissionError:
                    # Windows: the name is still in delete-pending state from a just-released
                    # lock, or a scanner holds it open. Treated as busy for this poll.
                    owner = {"raw": "<unavailable>"}
                else:
                    nonce = uuid.uuid4().hex
                    payload = json.dumps({
                        "pid": pid,
                        "start_time": start,
                        "nonce": nonce,
                        "acquired_at": datetime.now(timezone.utc).isoformat(),
                    })
                    try:
                        os.write(fd, payload.encode("utf-8"))
                    except BaseException:
                        os.close(fd)
                        with contextlib.suppress(OSError):
                            os.remove(str(self.path))
                        raise
                    os.close(fd)
                    self._nonce = nonce
                    _HELD_NONCES.add(nonce)
                    acquired = True
            if reclaimed_now is not None:
                self._record_reclaim(reclaimed_now)
                continue  # compete for the freed lock at once, no sleep
            if acquired:
                return self
            if owner is None:
                continue  # the file vanished between the create and the read: try again now
            if time.monotonic() >= deadline:
                raise MergeLockBusy(
                    f"another merge is in progress: {self.path} is held by "
                    f"{owner.get('pid', owner.get('raw'))!r} and was not released within "
                    f"{wait:g}s. Retry later; remove the file by hand only if no merge is running.",
                    owner=owner,
                )
            time.sleep(self.poll_sec)

    def _record_reclaim(self, record: dict) -> None:
        self.reclaimed.append(record)
        logger.warning("reclaimed a stale %s left by pid %s", self.path, record.get("pid"))
        if self.on_reclaim is not None:
            self.on_reclaim(record)

    def release(self) -> None:
        """Removes the lock file only if it is still this acquisition's (nonce match). N2: the
        remove is retried briefly (Windows: a scanner may hold the file for a moment); if it
        still fails, the record is left naming this process with no holder, which the next
        acquire in this process reclaims instead of waiting on itself."""
        if self._nonce is None:
            return
        nonce, self._nonce = self._nonce, None
        with _os_file_lock(self.guard_path):
            _HELD_NONCES.discard(nonce)
            raw = _read_text(self.path)
            record = _parse_lock_record(raw) if raw is not None else None
            if record is None or record.get("nonce") != nonce:
                logger.warning("%s was no longer held by this process at release; left as is", self.path)
                return
            for attempt in range(_RELEASE_REMOVE_ATTEMPTS):
                try:
                    os.remove(str(self.path))
                    return
                except FileNotFoundError:
                    return
                except OSError as exc:
                    if attempt + 1 == _RELEASE_REMOVE_ATTEMPTS:
                        logger.error("could not remove %s at release: %s", self.path, exc)
                    else:
                        time.sleep(_RELEASE_REMOVE_DELAY_SEC)

    def __enter__(self) -> "MergeLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Lifecycle (§4): claims keyed by worker, namespaced by run
# ---------------------------------------------------------------------------

_CLAIM_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _check_claim_id(value: str, what: str) -> None:
    """Run and worker ids become a ref component and a directory name: refuse anything that is
    not a plain token (no separators, no `..`, no `.lock` suffix git would reject)."""
    if not isinstance(value, str) or not _CLAIM_ID_RE.fullmatch(value) or ".." in value or value.endswith(".lock"):
        raise WorktreeError(f"invalid {what} {value!r} for a claim")


def branch_name(run_id: str, worker_id: str) -> str:
    """`claim/<run_id>/<worker_id>`. [B3] Namespaced by run: a failed, aborted or stopped
    attempt keeps its worktree on purpose, so a bare id could let one run adopt or merge another
    run's leftover claim. Keyed by worker, not task (plan §4 C): a worker owns a task set."""
    _check_claim_id(run_id, "run id")
    _check_claim_id(worker_id, "worker id")
    return f"{BRANCH_PREFIX}{run_id}/{worker_id}"


def default_worktree_root(repo: str | Path | None = None) -> Path:
    """§3 requires worktrees to live outside the primary project tree. This puts them under
    `%LOCALAPPDATA%\\ShadowCursor\\worktrees\\<repo-name>\\`, next to `runs/` and `engines/`,
    rather than in the `<project-parent>/worktrees/` the protocol's topology diagram sketches
    (user, 2026-09-20).

    Compliant with the rule, not a deviation: the rule is "outside the primary tree", and the
    diagram's sibling directory is one way to satisfy it. Chosen here because every other piece
    of this engine's runtime state already lives under `%LOCALAPPDATA%\\ShadowCursor`, and because
    `<project-parent>` is the folder that holds the repository.

    The protocol's own stated reason (file indexers double-indexing) was filed as a warehouse
    issue on 2026-09-18 — `_inbox/ISS-20260918-worktree-location-rule-assumes-a-cloud-synced-vaul.md`
    — since its real driver was a vault's Google Drive sync. The reasons that do bind here are
    specific to a code repo and rule out putting worktrees *inside* it: an unignored worktree makes
    `content_dirt()` report the primary tree dirty, so `close()` would refuse every merge;
    and `verify()` runs `python -m pytest -q` from the repo root, where `worktrees` is not in
    pytest's default `norecursedirs`, so each worktree's copy of the suite would be collected too.

    Scoped by repository directory name so two repositories cannot collide on the same ids;
    `provision()` further scopes each worktree under its run id.
    """
    root = repo_root(_require_repo(repo, "default_worktree_root"))
    base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
    return (Path(base) / "ShadowCursor" / "worktrees" / root.name).resolve()


def _worktree_for_branch(root: str | Path, branch: str) -> Path | None:
    for entry in worktree_list(root):
        if entry["branch"] == branch:
            return Path(entry["path"])
    return None


def worktree_path_for(run_id: str, worker_id: str, *, repo: str | Path | None = None) -> Path | None:
    return _worktree_for_branch(repo_root(_require_repo(repo, "worktree_path_for")), branch_name(run_id, worker_id))


def worktree_paths_by_branch(repo: str | Path | None = None) -> dict[str, Path]:
    """Review nit N6 (#038 issue 20): every branch checked out in a tree of the repository, mapped
    to that tree's path, from one `git worktree list --porcelain`. The same answer as
    `worktree_path_for` for each branch (the first tree git lists holding it), for many branches
    at the price of one git call. Read-only; {} when git can't say."""
    paths: dict[str, Path] = {}
    for entry in worktree_list(repo_root(_require_repo(repo, "worktree_paths_by_branch"))):
        if entry["branch"] and entry["branch"] not in paths:
            paths[entry["branch"]] = Path(entry["path"])
    return paths


def _fold(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_within(inner: str | Path, outer: str | Path) -> bool:
    """Whether `inner` is `outer` or lies inside it (paths folded for Windows)."""
    a, b = _fold(inner), _fold(outer)
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # different drives
        return False


def _claim_checkouts(root: str | Path, branch: str) -> list[tuple[Path, bool]]:
    """Every tree `git worktree list` shows holding `branch`, as `(path, is_primary)`. The first
    entry git lists is the primary (main) worktree."""
    return [
        (Path(entry["path"]), idx == 0)
        for idx, entry in enumerate(worktree_list(root, check=True))
        if entry["branch"] == branch
    ]


# Live check (issue 15): a run's chores live in their own folder, `<worktree_root>/<run>/chores/`,
# apart from its workers' worktrees (`<worktree_root>/<run>/<worker_id>`). An AGY session reads its
# folder grants only when it starts, so the orchestrator is granted the chores folder once, up
# front, and every chore it opens later is inside it.
CHORES_DIR = "chores"


def claim_dir(worktree_root: str | Path, run_id: str, claim_id: str) -> Path:
    """A claim's own worktree directory: `<worktree_root>/<run>/<worker_id>` for a worker, and
    `<worktree_root>/<run>/chores/<chore_id>` for a chore."""
    base = Path(worktree_root) / run_id
    return (base / CHORES_DIR / claim_id) if _is_chore_id(claim_id) else (base / claim_id)


def _claim_dir_problem(
    root: Path, branch: str, run_id: str, claim_id: str, worktree_root: str | Path | None
) -> tuple[Path | None, str | None]:
    """B1 (#038 O3 fix step F): `(path, None)` when `branch` is checked out nowhere (`path` None)
    or only in the claim's own directory, which is then safe to remove; `(path, reason)` when it
    is checked out anywhere else, and nothing may be removed.

    The claim's own directory is exactly `claim_dir(worktree_root, run_id, claim_id)`
    (`<worktree_root>/<run_id>/<claim_id>`, or `.../<run_id>/chores/<chore_id>` for a chore). With
    no `worktree_root` given, the registered path must still end that way. Either way it must be a *linked*
    worktree (never git's main worktree), must not be the primary tree, the git common dir, or
    contain either, and, if it exists, must hold a `.git` *file* (a linked worktree's marker)."""
    checkouts = _claim_checkouts(root, branch)
    if not checkouts:
        return None, None
    if len(checkouts) > 1:
        where = ", ".join(str(p) for p, _ in checkouts)
        return checkouts[0][0], f"{branch} is checked out in more than one place ({where})"
    path, is_primary = checkouts[0]
    if is_primary:
        return path, f"{branch} is checked out in the primary tree {path}, not in its own worktree"
    resolved = path.resolve()
    primary = Path(worktree_list(root)[0]["path"] or root).resolve()
    guarded = [primary, Path(root).resolve()]
    with contextlib.suppress(WorktreeError, OSError):
        guarded.append(git_dir(root))
    for protected in guarded:
        if _is_within(protected, resolved):
            return path, f"{path} is (or contains) the repository at {protected}; never removed"
    if worktree_root is not None:
        expected = claim_dir(worktree_root, run_id, claim_id).resolve()
        if _fold(resolved) != _fold(expected):
            return path, f"{branch} is checked out at {path}, not in the claim's own directory {expected}"
    else:
        tail = [CHORES_DIR, claim_id] if _is_chore_id(claim_id) else [claim_id]
        parts = [run_id, *tail]
        names = [p.name for p in reversed([resolved, *resolved.parents][:len(parts)])]
        if len(names) != len(parts) or any(_fold(a) != _fold(b) for a, b in zip(names, parts)):
            return path, f"{branch} is checked out at {path}, not in a <worktree_root>/{'/'.join(parts)} directory"
    if resolved.exists() and not (resolved / ".git").is_file():
        return path, f"{path} is not a linked worktree (no .git file); never removed"
    return path, None


def _remove_worktree_dir(root: Path, path: Path) -> None:
    """`_force_rmtree` for a claim's worktree directory, with B1's last-chance guard: never the
    primary tree, the git common dir, or anything containing either."""
    resolved = path.resolve()
    guarded = [Path(root).resolve()]
    with contextlib.suppress(WorktreeError, OSError):
        guarded.append(git_dir(root))
    with contextlib.suppress(WorktreeError, OSError, IndexError):
        guarded.append(Path(worktree_list(root)[0]["path"]).resolve())
    for protected in guarded:
        if _is_within(protected, resolved):
            raise WorktreeError(f"refusing to remove {path}: it is (or contains) the repository at {protected}")
    _force_rmtree(resolved)


def provision(
    run_id: str,
    worker_id: str,
    *,
    repo: str | Path,
    base_branch: str,
    worktree_root: str | Path | None = None,
) -> Path:
    """§4.1: atomically creates `claim/<run_id>/<worker_id>` at the tip of `base_branch` (the
    run's recorded base branch, plan Q8 -- never HEAD) and checks it out into
    `<worktree_root>/<run_id>/<worker_id>`.

    "The branch is the claim" (protocol §1): creating the branch is ref-atomic, so of two
    provisions of the same claim exactly one wins and the other gets a `WorktreeError`. In
    process, the checks and the `worktree add` run under the per-repo lock, so the loser fails
    on the pre-check instead of racing git; across processes, git's ref atomicity decides.
    """
    root = repo_root(_require_repo(repo, "provision"))
    branch = branch_name(run_id, worker_id)
    if not isinstance(base_branch, str) or not base_branch.strip():
        raise WorktreeError(f"provision needs the run's base branch, got {base_branch!r}")
    wt_root = Path(worktree_root) if worktree_root is not None else default_worktree_root(root)
    target_dir = (wt_root / run_id / worker_id).resolve()

    with repo_lock(root):
        base_sha = _base_tip(root, base_branch)
        if branch_exists(branch, cwd=root):
            raise WorktreeError(f"worker {worker_id!r} of {run_id} is already claimed: branch {branch} exists")
        _add_worktree(root, branch, target_dir, base_sha)
    return target_dir


def _base_tip(root: Path, base_branch: str) -> str:
    proc = _run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{base_branch}^{{commit}}"], cwd=root)
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise WorktreeError(f"base branch {base_branch!r} does not exist in {root}")
    return sha


def _add_worktree(root: Path, branch: str, target_dir: Path, base_sha: str) -> None:
    """`git worktree add -b <branch> <target_dir> <base_sha>`, for a caller that holds the repo
    lock and has checked that `branch` does not exist."""
    if target_dir.exists():
        raise WorktreeError(f"{target_dir} already exists on disk but has no claim branch")
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    proc = _run_git(["worktree", "add", "-b", branch, str(target_dir), base_sha], cwd=root)
    if proc.returncode != 0:
        # Cleanup, not a retry: `worktree add -b` can create the ref before failing later in the
        # same invocation. The ref did not exist when the caller checked, under this lock, so a
        # ref with no worktree behind it now is this call's own leftover.
        if branch_exists(branch, cwd=root) and _worktree_for_branch(root, branch) is None:
            _run_git(["branch", "-D", branch], cwd=root)
        err = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git worktree add for {branch} failed:\n{err}")


def adopt(run_id: str, worker_id: str, *, repo: str | Path | None = None) -> Path:
    """§4.6: resume a crashed session by locating its existing worktree."""
    root = repo_root(_require_repo(repo, "adopt"))
    branch = branch_name(run_id, worker_id)
    if not branch_exists(branch, cwd=root):
        raise WorktreeError(f"worker {worker_id!r} of {run_id} is not claimed (branch {branch} does not exist)")
    path = worktree_path_for(run_id, worker_id, repo=root)
    if path is None:
        raise WorktreeError(
            f"branch {branch} exists but has no active worktree; "
            f"recreate it with: git worktree add <path> {branch}"
        )
    return path


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kills a shell-launched command and everything it started (a timed-out verify)."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True, stdin=subprocess.DEVNULL, creationflags=_CREATE_NO_WINDOW,
        )
    else:
        import signal

        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


NO_VERIFY_OUTPUT = "No verify command: this folder is trusted with no tests."


def run_verify(
    worktree_path: str | Path, command: str | None = None, *, timeout_sec: float | None = None
) -> tuple[bool, str]:
    """§4.4 / plan §4 C step 2: runs the verification gate inside the worktree and returns
    `(passed, output)`, stdout and stderr interleaved. `command` defaults to
    `OrchestrationConfig.verify_command` (app config, never the repo) and `timeout_sec` to
    `OrchestrationConfig.verify_timeout_sec`. If `command` is an empty or whitespace-only
    string, verification is skipped immediately with `(True, NO_VERIFY_OUTPUT)` without
    starting a process. A timeout kills the command's process tree and counts as a failure."""
    if isinstance(command, str) and not command.strip():
        return True, NO_VERIFY_OUTPUT

    from src.config import ORCHESTRATION_CONFIG

    if command is None:
        command = ORCHESTRATION_CONFIG.verify_command
    if timeout_sec is None:
        timeout_sec = ORCHESTRATION_CONFIG.verify_timeout_sec
    verify_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SC_")}
    verify_env["GIT_TERMINAL_PROMPT"] = "0"
    verify_env["GIT_OPTIONAL_LOCKS"] = "0"
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=str(worktree_path),
        env=verify_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_detached(),
    )
    try:
        out, _ = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out = ""
        return False, f"{out or ''}\n[verify timed out after {timeout_sec:g}s and was killed]"
    return proc.returncode == 0, out or ""


def verify(worktree_path: str | Path, command: str | None = None) -> bool:
    """§4.4: run the verification gate inside the worktree (`run_verify`, bounded by
    `OrchestrationConfig.verify_timeout_sec`). Returns True if verify passed (or was skipped
    with no command). Returns False for a failing command rather than raising -- a failing gate
    just means "don't merge yet", not an error in this module."""
    return run_verify(worktree_path, command)[0]


def _remove_claim(root: Path, branch: str, path: Path | None, *, force_branch_delete: bool) -> None:
    """Removes a claim's worktree directory and deletes its branch: `abandon()`'s mechanics
    (`teardown()` has its own gate and deletes by compare-and-set). §6 invariant 3: runs with the
    *primary* tree as cwd -- Windows refuses to delete a directory that is any process's cwd.

    `force_branch_delete` selects `git branch -D` over `-d`. `-d` refuses a branch whose commits
    are not reachable from the primary tree's HEAD -- the last-chance guard against destroying
    committed work that `content_dirt()` cannot see. That is checked *before* the directory is
    touched, so a refusal leaves both intact rather than a half-removed claim.

    If the directory cannot be removed (a held file handle: an editor, a running process, an
    antivirus scan -- invariant 4), this raises and leaves the branch: `provision()` refuses to
    reuse a directory that exists without a claim branch, so deleting the branch anyway would
    burn the claim for the rest of the run."""
    if branch_exists(branch, cwd=root) and not force_branch_delete and not _branch_is_merged(branch, cwd=root):
        raise WorktreeError(
            f"{branch} has commits not reachable from the current branch; refusing to delete it "
            "(or its worktree) rather than discard them. Pass force=True to discard anyway."
        )
    if path is not None and path.is_dir():
        try:
            _remove_worktree_dir(root, path)
        except Exception as exc:
            raise WorktreeError(
                f"could not remove worktree {path}: {exc}\n"
                f"The claim branch {branch} was left in place so the claim is not lost -- "
                "close whatever holds a file open there and retry."
            ) from exc
        _git("worktree", "prune", cwd=root, check=False)
    if branch_exists(branch, cwd=root):
        _git("branch", "-D" if force_branch_delete else "-d", branch, cwd=root)


def abandon(
    run_id: str,
    worker_id: str,
    *,
    repo: str | Path | None = None,
    force: bool = False,
    worktree_root: str | Path | None = None,
) -> None:
    """§4.7: release a claim without merging. Without `force`, refuses to destroy either kind of
    unmerged work: *uncommitted* changes in the worktree (`content_dirt()`, checked here) and
    *committed but unmerged* changes on the branch (`git branch -d`'s own refusal, inside
    `_remove_claim()`) -- `content_dirt()` alone cannot see the second kind, so `force` has to
    gate both or a finished-but-never-merged commit would be destroyed with no error and no
    prompt. An abandoned claim with no commits at all deletes cleanly either way.

    B1: only ever removes the claim's own directory, `<worktree_root>/<run_id>/<worker_id>`
    (`_claim_dir_problem`); if the branch is checked out anywhere else -- the primary tree
    included -- it refuses, `force` or not, and removes nothing.
    """
    root = repo_root(_require_repo(repo, "abandon"))
    branch = branch_name(run_id, worker_id)
    if not branch_exists(branch, cwd=root):
        raise WorktreeError(f"worker {worker_id!r} of {run_id} is not claimed")

    path, problem = _claim_dir_problem(root, branch, run_id, worker_id, worktree_root)
    if problem:
        raise WorktreeError(f"refusing to abandon {branch}: {problem}")
    if path is not None and path.is_dir() and not force:
        dirt = content_dirt(path)
        if dirt:
            raise WorktreeError(
                f"worktree {path} has uncommitted changes:\n{dirt}\nPass force=True to discard."
            )
    _remove_claim(root, branch, path, force_branch_delete=force)


# ---------------------------------------------------------------------------
# The close operation (#038 O3 C2, plan §4 Component C)
# ---------------------------------------------------------------------------

CLOSE_OUTCOMES = frozenset({
    "merged", "no_changes", "uncommitted", "out_of_scope", "awaiting_user", "conflicts",
    "verify_failed", "moved", "awaiting_lock", "merge_failed", "refused",
})

_VERIFY_TAIL_CHARS = 2000


@dataclass
class CloseResult:
    """What a close returns; O4a turns it into the worker's next turn. Only `merged` and
    `no_changes` change statuses (tasks COMPLETE, worker FINISHING); every other outcome leaves
    the tasks IN_PROGRESS and the worker WORKING. `files` lists what the outcome is about (the
    dirty, out-of-scope, protected, conflicted or in-the-way files). `tip_sha`/`base_sha` are
    the claim branch and base branch tips the close last looked at; `merge_sha` is set only for
    `merged`. `protected` (#038 O7 decision 17) is True only for the `awaiting_user` that waits
    because the diff touches Q10's protected paths (`files` lists them), never for a dirty or
    switched primary tree."""

    outcome: str
    files: list[str] = field(default_factory=list)
    message: str = ""
    merge_sha: str | None = None
    tip_sha: str | None = None
    base_sha: str | None = None
    protected: bool = False

    def __post_init__(self) -> None:
        if self.outcome not in CLOSE_OUTCOMES:
            raise ValueError(f"unknown close outcome {self.outcome!r}")


class CloseRecordFailed(WorktreeError):
    """Close step 4 finished its git work (a merge, or the decision that there was nothing to
    merge) but the transaction recording the outcome failed. The records are left CLOSING with
    their `close_intent`, so O4b's resume can finish the job with `is_merged`; this is raised
    rather than returned so the merge is never hidden behind an ordinary outcome."""

    def __init__(self, message: str, *, merge_sha: str | None, tip_sha: str, base_sha: str):
        super().__init__(message)
        self.merge_sha = merge_sha
        self.tip_sha = tip_sha
        self.base_sha = base_sha


class CloseQueue:
    """A first-come, first-served ticket lock: one close per repo at a time, served in arrival
    order (a bare `Lock` makes no ordering promise). A waiter interrupted before its turn gives
    its ticket up rather than stalling everyone behind it."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._next_ticket = 0
        self._serving = 0
        self._abandoned: set[int] = set()

    @property
    def issued(self) -> int:
        """Tickets handed out so far (for tests and diagnostics)."""
        with self._cond:
            return self._next_ticket

    def _advance(self) -> None:
        self._serving += 1
        while self._serving in self._abandoned:
            self._abandoned.discard(self._serving)
            self._serving += 1
        self._cond.notify_all()

    @contextlib.contextmanager
    def turn(self) -> Iterator[int]:
        with self._cond:
            ticket = self._next_ticket
            self._next_ticket += 1
            try:
                while self._serving != ticket:
                    self._cond.wait()
            except BaseException:
                if self._serving == ticket:
                    self._advance()
                else:
                    self._abandoned.add(ticket)
                raise
        try:
            yield ticket
        finally:
            with self._cond:
                self._advance()


_CLOSE_QUEUES: dict[str, CloseQueue] = {}
_CLOSE_QUEUES_GUARD = threading.Lock()


def close_queue(repo: str | Path) -> CloseQueue:
    """The close queue for `repo`, keyed like `repo_lock()` (the git common dir)."""
    key = repo_key(repo)
    with _CLOSE_QUEUES_GUARD:
        queue = _CLOSE_QUEUES.get(key)
        if queue is None:
            queue = _CLOSE_QUEUES[key] = CloseQueue()
        return queue


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tail(text: str, limit: int = _VERIFY_TAIL_CHARS) -> str:
    text = (text or "").rstrip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _rev(root: str | Path, ref: str) -> str:
    """The full commit SHA `ref` points at; raises `WorktreeError` if it doesn't resolve."""
    proc = _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=root)
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise WorktreeError(f"{ref} does not resolve to a commit in {root}")
    return sha


def _is_ancestor(root: str | Path, ancestor: str, descendant: str) -> bool:
    proc = _run_git(["merge-base", "--is-ancestor", ancestor, descendant], cwd=root)
    if proc.returncode in (0, 1):
        return proc.returncode == 0
    raise WorktreeError(f"git merge-base --is-ancestor failed in {root}:\n{(proc.stderr or '').strip()}")


def _merge_base(root: str | Path, a: str, b: str) -> str:
    proc = _run_git(["merge-base", a, b], cwd=root)
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise WorktreeError(f"{a} and {b} have no merge base in {root}")
    return sha


def _diff_files(root: str | Path, base_sha: str, tip_sha: str) -> list[str]:
    """Plan §4 C pre-check 3: the files the claim changed since it forked from the base."""
    proc = _run_git(["diff", "--name-only", "--no-renames", "-z", f"{base_sha}...{tip_sha}"], cwd=root)
    if proc.returncode != 0:
        raise WorktreeError(f"git diff {base_sha}...{tip_sha} failed in {root}:\n{(proc.stderr or '').strip()}")
    return [p for p in proc.stdout.split("\0") if p]


def _dirt_files(dirt: str) -> list[str]:
    return [line[3:] for line in dirt.splitlines() if len(line) > 3]


def _primary_tree(repo: str | Path) -> Path:
    """The primary tree (git's main worktree) of the repository `repo` belongs to, even when
    `repo` is one of its linked worktrees."""
    root = repo_root(_require_repo(repo, "_primary_tree"))
    entries = worktree_list(root)
    return Path(entries[0]["path"]).resolve() if entries and entries[0]["path"] else root


def is_merged(repo: str | Path, base_ref: str, tip_sha: str) -> str | None:
    """Plan §4 C step 5: the SHA of a merge commit on `base_ref` whose **second parent** is
    `tip_sha`, else None. Never a match on a branch name or a commit message: a commit that only
    says it merged something, a fast-forward, or a merge with `tip_sha` as its first parent does
    not count.

    None also for a `tip_sha` that doesn't resolve to a commit here (it can't have been merged).
    #038 O4b fix step F (S4): a `git rev-list` that fails raises `WorktreeError` -- git couldn't
    tell, which is not "not merged" -- so no caller reverts a close, or tears down a claim, on a
    transient git failure."""
    root = _primary_tree(repo)
    try:
        tip = _rev(root, tip_sha)
    except WorktreeError:
        return None
    ref = base_ref
    if not base_ref.startswith("refs/") and branch_exists(base_ref, cwd=root):
        ref = f"refs/heads/{base_ref}"
    proc = _run_git(["rev-list", "--merges", "--parents", "--ancestry-path", f"{tip}..{ref}"], cwd=root)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise WorktreeError(f"git rev-list failed in {root} ({proc.returncode}), so whether {tip} is merged into {base_ref} is unknown: {detail}")
    for line in proc.stdout.splitlines():
        shas = line.split()
        if len(shas) >= 3 and shas[2] == tip:
            return shas[0]
    return None


def is_ancestor(repo: str | Path, ancestor: str, descendant: str) -> bool:
    """Whether commit `ancestor` is an ancestor of (or equal to) `descendant`, read in `repo`'s
    primary tree. #038 O4b (decision 6): a CLOSING worker's recorded tip that is already in the
    recorded base SHA closed with nothing to merge (`no_changes`). Raises `WorktreeError` when git
    can't tell (an unknown commit, not a repository)."""
    return _is_ancestor(_primary_tree(repo), ancestor, descendant)


def settle_primary_tree(
    repo: str | Path,
    *,
    owned_tips=(),
    chore_runs=(),
    on_reclaim: Callable[[dict], None] | None = None,
    wait_sec: float | None = None,
) -> dict:
    """#038 O4b (decision 9, plan §4 D resume step 1): the primary-tree leftovers of a crash, in
    `repo`'s primary tree, before resume reconciles any worker. Returns what it found:

    - `merge_lock`: "free", "reclaimed" (a stale `merge.lock` was reclaimed; each reclaimed record
      also goes to `on_reclaim`, as in a close) or "busy: <why>" (a live owner holds it; the
      `MERGE_HEAD` step is skipped);
    - `merge_head`: the SHA of a leftover `MERGE_HEAD`, or None; `merge_head_action`: "none",
      "aborted" (it was `owned`, and `git merge --abort` cleared it), "left" (not owned: left
      alone for the user), "abort_failed" (owned, but the abort didn't clear it), or "skipped"
      (the lock was busy);
    - `index_lock`: the path of a leftover `index.lock` in the primary tree's git dir, or None. It
      is reported, **never deleted**.

    A `MERGE_HEAD` is owned when its SHA is one of `owned_tips` (the `tip_sha` of a recorded
    close intent on a CLOSING task) or the current tip of a chore branch of one of `chore_runs`
    (chores record no intent; their branch is the app's own). The check and the abort run under
    the per-repo lock and `merge.lock`, like a close's merge."""
    root = _primary_tree(repo)
    gdir = git_dir(root)
    found: dict = {"merge_lock": "free", "merge_head": None, "merge_head_action": "none", "index_lock": None}
    index_lock = gdir / "index.lock"
    if index_lock.exists():
        found["index_lock"] = str(index_lock)
    owned = {str(sha) for sha in owned_tips if sha}
    with repo_lock(root):
        lock = MergeLock(gdir / "merge.lock", wait_sec=wait_sec, on_reclaim=on_reclaim)
        try:
            lock.acquire()
        except MergeLockBusy as exc:
            found["merge_lock"] = f"busy: {exc}"
            if merge_in_progress(root):
                proc = _run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=root)
                found["merge_head"] = proc.stdout.strip() or None
            found["merge_head_action"] = "skipped"
            return found
        try:
            if lock.reclaimed:
                found["merge_lock"] = "reclaimed"
            proc = _run_git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=root)
            head = proc.stdout.strip() if proc.returncode == 0 else ""
            if not head:
                return found
            found["merge_head"] = head
            for run_id in chore_runs:
                prefix = f"refs/heads/{CHORE_PREFIX}{run_id}/"
                refs = _run_git(["for-each-ref", "--format=%(objectname)", prefix], cwd=root)
                if refs.returncode == 0:
                    owned.update(line.strip() for line in refs.stdout.splitlines() if line.strip())
            if head not in owned:
                found["merge_head_action"] = "left"
                return found
            _run_git(["merge", "--abort"], cwd=root, hooks_off=True)
            found["merge_head_action"] = "abort_failed" if merge_in_progress(root) else "aborted"
            return found
        finally:
            lock.release()


@dataclass
class _CloseContext:
    """What one close works on: a worker's claim (its task set, scope-checked, statuses changed in
    step 4) or a chore's (no tasks, no scope check, events only). `touches` is None for a chore:
    the orchestrator has full authority over the repo (Q2), so there is nothing to check against."""

    run_id: str
    claim_id: str
    kind: str  # "worker" | "chore"
    runs_root: str | Path | None
    base_branch: str
    branch: str
    task_ids: list[str] = field(default_factory=list)
    touches: list[str] | None = None
    root: Path = Path()
    worktree: Path = Path()

    @property
    def worker_id(self) -> str | None:
        return self.claim_id if self.kind == "worker" else None

    @property
    def label(self) -> str:
        return f"worker {self.claim_id}" if self.kind == "worker" else f"chore {self.claim_id}"


def _read_close_context(run_id: str, worker_id: str, runs_root) -> _CloseContext | CloseResult:
    """Pre-check 1 (no git): the run has a base branch, the worker is WORKING, and every task in
    its set is IN_PROGRESS and assigned to it."""

    def refuse(why: str) -> CloseResult:
        return CloseResult("refused", message=f"close refused for {worker_id} in {run_id}: {why}")

    try:
        run = ledger.get_run(run_id, runs_root=runs_root)
        worker = ledger.get_worker(run_id, worker_id, runs_root=runs_root)
    except ledger.LedgerError as exc:
        return refuse(str(exc))
    if not run.base_branch:
        return refuse("the run has no recorded base branch (plan Q8)")
    if worker.state != WorkerState.WORKING:
        return refuse(f"the worker is {worker.state.value}, not working")
    if not worker.task_ids:
        return refuse("the worker holds no tasks")
    touches: list[str] = []
    for task_id in worker.task_ids:
        try:
            task = ledger.get_task(run_id, task_id, runs_root=runs_root)
        except ledger.LedgerError as exc:
            return refuse(str(exc))
        if task.status != TaskStatus.IN_PROGRESS:
            return refuse(f"task {task_id} is {task.status.value}, not in_progress")
        if task.assignee not in (None, worker_id):
            return refuse(f"task {task_id} is assigned to {task.assignee}, not this worker")
        touches.extend(task.touches)
    return _CloseContext(
        run_id=run_id, claim_id=worker_id, kind="worker", runs_root=runs_root,
        base_branch=run.base_branch, branch=branch_name(run_id, worker_id),
        task_ids=list(worker.task_ids), touches=touches,
    )


def _read_chore_context(run_id: str, chore_id: str, runs_root) -> _CloseContext | CloseResult:
    """A chore's pre-check 1 (no git): a valid chore id, and a run with a base branch. There are
    no statuses to check: the chore's state is its branch plus the ledger's events."""

    def refuse(why: str) -> CloseResult:
        return CloseResult("refused", message=f"close refused for chore {chore_id} in {run_id}: {why}")

    try:
        branch = chore_branch_name(run_id, chore_id)
        run = ledger.get_run(run_id, runs_root=runs_root)
    except (WorktreeError, ledger.LedgerError) as exc:
        return refuse(str(exc))
    if not run.base_branch:
        return refuse("the run has no recorded base branch (plan Q8)")
    return _CloseContext(
        run_id=run_id, claim_id=chore_id, kind="chore", runs_root=runs_root,
        base_branch=run.base_branch, branch=branch,
    )


def _check_work(
    ctx: _CloseContext, allow_protected: bool, *, base_sha: str | None = None,
    approved_tip: str | None = None, synced: bool = False,
):
    """Pre-checks 2-5, run before the sync and again after it. Returns a `CloseResult` to stop
    with, or `(tip_sha, base_sha, files)` to go on. `base_sha` pins the base the sync merged
    (after the sync); otherwise the base branch's current tip is read. The protected check
    compares the fork point with the tip, so a pytest section changed only on the base side
    never counts against the worker. A chore skips the scope check (Q2) but not the protected
    one (Q10).

    #038 O7 review (B1): `approved_tip` binds `allow_protected` to the tip the user approved --
    protected paths pass only while the claim is still at that tip (after the sync (`synced`),
    also at the sync's own merge of the base into exactly that tip). A tip that moved waits for
    the user again (`awaiting_user`, protected), so an approval never covers commits the user
    never saw."""
    dirt = content_dirt(ctx.worktree)
    if dirt:
        return CloseResult(
            "uncommitted", files=_dirt_files(dirt),
            message=f"the worktree {ctx.worktree} has uncommitted work; commit or remove it first",
        )
    tip = _rev(ctx.root, f"refs/heads/{ctx.branch}")
    base = base_sha or _rev(ctx.root, f"refs/heads/{ctx.base_branch}")
    files = _diff_files(ctx.root, base, tip)
    if ctx.touches is not None:
        outside = policy.out_of_scope_files(files, ctx.touches)
        if outside:
            return CloseResult(
                "out_of_scope", files=outside, tip_sha=tip, base_sha=base,
                message="these files are outside the task set's touches (plan Q4); revert them, or "
                "ask the orchestrator to widen the scope",
            )
    fork = _merge_base(ctx.root, base, tip)
    protected = policy.protected_close_files(ctx.root, fork, tip, files)
    if protected and not allow_protected:
        return CloseResult(
            "awaiting_user", files=protected, tip_sha=tip, base_sha=base, protected=True,
            message="the diff touches protected paths (plan Q10); the user must approve this close",
        )
    if protected and not _tip_is_approved(ctx.root, tip, base, approved_tip, synced=synced):
        return CloseResult(
            "awaiting_user", files=protected, tip_sha=tip, base_sha=base, protected=True,
            message=f"the claim branch moved after the user approved its close (approved {approved_tip[:12]}, "
            f"now {tip[:12]}); the diff touches protected paths (plan Q10), so the user must approve it again",
        )
    return tip, base, files


def _tip_is_approved(root: str | Path, tip: str, base: str, approved_tip: str | None, *, synced: bool) -> bool:
    """#038 O7 review (B1): whether `allow_protected` covers `tip`. No `approved_tip` means an
    unbound allowance (a caller that passed none). Otherwise the tip must be the approved one, or,
    after the sync, the sync's merge commit whose parents are exactly the approved tip and `base`
    (the sync adds only the base's own changes)."""
    if approved_tip is None or tip == approved_tip:
        return True
    if not synced:
        return False
    proc = _run_git(["rev-list", "--parents", "-n", "1", tip], cwd=root)
    if proc.returncode != 0:
        return False
    return proc.stdout.split()[1:] == [approved_tip, base]


def _primary_tree_blocker(ctx: _CloseContext, files: list[str], tip: str, base: str) -> CloseResult | None:
    """Close step 3's checks, run inside both locks: a primary tree that isn't clean or isn't on
    the base branch, an untracked file the merge would overwrite, then a moved branch or base."""

    def wait(why: str, blocked: list[str] | None = None) -> CloseResult:
        return CloseResult("awaiting_user", files=blocked or [], tip_sha=tip, base_sha=base, message=why)

    root = ctx.root
    if merge_in_progress(root):
        return wait(f"the primary tree {root} has a merge in progress; finish or abort it there")
    try:
        on = current_branch(root)
    except WorktreeError:
        return wait(f"the primary tree {root} is on a detached HEAD, not {ctx.base_branch}")
    if on != ctx.base_branch:
        return wait(f"the primary tree {root} is on {on}, not the run's base branch {ctx.base_branch}")
    tracked_dirt = content_dirt(root, untracked=False)
    if tracked_dirt:
        return wait(
            f"the primary tree {root} has uncommitted changes to tracked files; commit or "
            "revert them there (never stashed: they may be someone else's)",
            _dirt_files(tracked_dirt),
        )
    listing = _run_git(["ls-files", "-z"], cwd=root)
    if listing.returncode != 0:
        raise WorktreeError(f"git ls-files failed in {root}:\n{(listing.stderr or '').strip()}")
    fold = os.path.normcase
    tracked = {fold(p) for p in listing.stdout.split("\0") if p}
    in_the_way = [f for f in files if fold(f) not in tracked and os.path.lexists(root / f)]
    if in_the_way:
        return wait(
            f"untracked files in the primary tree {root} would be overwritten by the merge; "
            "move or delete them there",
            in_the_way,
        )
    now_tip = _rev(root, f"refs/heads/{ctx.branch}")
    now_base = _rev(root, f"refs/heads/{ctx.base_branch}")
    if now_tip != tip or now_base != base:
        moved = []
        if now_tip != tip:
            moved.append(f"{ctx.branch} moved from {tip[:12]} to {now_tip[:12]}")
        if now_base != base:
            moved.append(f"{ctx.base_branch} moved from {base[:12]} to {now_base[:12]}")
        return CloseResult(
            "moved", tip_sha=tip, base_sha=base,
            message="; ".join(moved) + " after verify; close again to re-sync and re-verify",
        )
    return None


def _task_and_worker_ops(ctx: _CloseContext, expect_task, to_task, expect_worker, to_worker, task_fields=None):
    return [
        {"kind": "task", "ids": ctx.task_ids, "expect": expect_task, "to": to_task, "fields": dict(task_fields or {})},
        {"kind": "worker", "ids": [ctx.worker_id], "expect": expect_worker, "to": to_worker},
    ]


def _record_failed(ctx: _CloseContext, detail: str, *, merge_sha: str | None, tip: str, base: str, cause=None):
    """Logs `detail`, records it as an error event (best effort) and raises `CloseRecordFailed`:
    the records stay CLOSING with their close intent, for O4b's resume (`is_merged`)."""
    logger.error(detail)
    with contextlib.suppress(Exception):
        ledger.append_event(ctx.run_id, "error", detail, worker_id=ctx.worker_id, runs_root=ctx.runs_root)
    raise CloseRecordFailed(detail, merge_sha=merge_sha, tip_sha=tip, base_sha=base) from cause


def _merge_into_base(ctx: _CloseContext, tip: str, base: str, message: str) -> str | CloseResult:
    """Close step 4.3: `git merge --no-ff <tip>` in the primary tree. Returns the merge SHA, or a
    `merge_failed` result when the merge failed and **no merge exists**. S2 (#038 O3 fix step
    F): after `git merge` returns, any failure -- the merge's own, or reading `HEAD` afterwards --
    is checked against `is_merged(base_ref, tip)` before anyone reverts a status; a merge that
    exists, or one git reported done but that cannot be confirmed, raises `CloseRecordFailed`
    (records stay CLOSING with the intent). Statuses are never put back over a merge."""
    try:
        merge_or_abort(ctx.root, tip, message=message, no_ff=True)
    except WorktreeError as exc:
        try:
            found = is_merged(ctx.root, ctx.base_branch, tip)
        except Exception as check_exc:  # noqa: BLE001 -- can't tell: never revert blind
            _record_failed(
                ctx,
                f"close of {ctx.label} in {ctx.run_id}: the merge of {tip} failed ({exc}) and checking "
                f"whether it landed anyway failed too ({check_exc}). Records are left CLOSING with "
                "their close intent for resume.",
                merge_sha=None, tip=tip, base=base, cause=exc,
            )
        if found:
            _record_failed(
                ctx,
                f"close of {ctx.label} in {ctx.run_id}: the merge reported a failure ({exc}), but "
                f"{ctx.base_branch} has it as {found}. Records are left CLOSING with their close "
                "intent for resume.",
                merge_sha=found, tip=tip, base=base, cause=exc,
            )
        return CloseResult(
            "merge_failed", files=list(getattr(exc, "conflicts", None) or []), tip_sha=tip, base_sha=base,
            message=f"the merge into {ctx.base_branch} failed and was aborted: {exc}",
        )
    try:
        return _rev(ctx.root, "HEAD")
    except WorktreeError as exc:
        found = None
        with contextlib.suppress(Exception):
            found = is_merged(ctx.root, ctx.base_branch, tip)
        state = f"{ctx.base_branch} has it as {found}" if found else "it could not be confirmed with is_merged"
        _record_failed(
            ctx,
            f"close of {ctx.label} in {ctx.run_id}: git merged {tip} but reading the merge commit "
            f"failed ({exc}); {state}. Records are left CLOSING with their close intent for resume.",
            merge_sha=found, tip=tip, base=base, cause=exc,
        )


def _revert_to_working(ctx: _CloseContext, tip: str, base: str, failed: CloseResult) -> None:
    """Close step 4.5: after a failed merge (none exists), tasks CLOSING -> IN_PROGRESS and the
    worker CLOSING -> WORKING. N5 (#038 O3 fix step F): a fault in this transaction raises
    `CloseRecordFailed` -- the records stay CLOSING, and no merge exists."""
    try:
        ledger.transaction(
            ctx.run_id,
            _task_and_worker_ops(ctx, TaskStatus.CLOSING, TaskStatus.IN_PROGRESS, WorkerState.CLOSING, WorkerState.WORKING),
            source=TransitionSource.TOOL, runs_root=ctx.runs_root,
        )
    except Exception as exc:  # noqa: BLE001 -- surfaced as CloseRecordFailed, never swallowed
        _record_failed(
            ctx,
            f"close of {ctx.label} in {ctx.run_id}: the merge failed and no merge exists "
            f"({failed.message.splitlines()[0] if failed.message else 'merge_failed'}), but putting "
            f"the statuses back failed: {exc}. Tasks and worker are left CLOSING with their close "
            "intent; nothing was merged.",
            merge_sha=None, tip=tip, base=base, cause=exc,
        )


def _step4(ctx: _CloseContext, tip: str, base: str) -> CloseResult:
    """Close step 4, inside both locks: the compare-and-set to CLOSING, the merge (or the
    decision that there is nothing to merge), and the recorded outcome."""
    tool = TransitionSource.TOOL
    try:
        ledger.transaction(
            ctx.run_id,
            _task_and_worker_ops(ctx, TaskStatus.IN_PROGRESS, TaskStatus.CLOSING, WorkerState.WORKING, WorkerState.CLOSING),
            source=tool, runs_root=ctx.runs_root,
        )
    except ledger.IllegalTransition as exc:
        return CloseResult(
            "refused", tip_sha=tip, base_sha=base,
            message=f"the close lost its compare-and-set (a stop or cancel won); nothing merged: {exc}",
        )

    merge_sha: str | None = None
    try:
        nothing_new = _is_ancestor(ctx.root, tip, base)
    except WorktreeError as exc:  # no merge has run: put the statuses back
        failed = CloseResult(
            "merge_failed", tip_sha=tip, base_sha=base,
            message=f"could not tell whether {tip[:12]} has anything new over {ctx.base_branch}; nothing merged: {exc}",
        )
        _revert_to_working(ctx, tip, base, failed)
        return failed
    if not nothing_new:
        message = (
            f"Merge {ctx.branch} into {ctx.base_branch}\n\n"
            f"Run {ctx.run_id}, worker {ctx.worker_id}, tasks {', '.join(ctx.task_ids)}."
        )
        merged = _merge_into_base(ctx, tip, base, message)
        if isinstance(merged, CloseResult):  # the merge failed and none exists: put statuses back
            _revert_to_working(ctx, tip, base, merged)
            return merged
        merge_sha = merged

    outcome = "merged" if merge_sha else "no_changes"
    if merge_sha:
        text = f"close: merged {ctx.branch} ({tip}) into {ctx.base_branch} as {merge_sha}"
    else:
        text = f"close: {ctx.branch} ({tip}) has nothing new over {ctx.base_branch} ({base}); no merge"
    try:
        ledger.transaction(
            ctx.run_id,
            _task_and_worker_ops(
                ctx, TaskStatus.CLOSING, TaskStatus.COMPLETE, WorkerState.CLOSING, WorkerState.FINISHING,
                task_fields={"outcome": outcome, "closed_at": _now_iso()},
            ),
            source=tool, runs_root=ctx.runs_root,
            events=[{"category": "status", "text": text, "worker_id": ctx.worker_id}],
        )
    except Exception as exc:
        what = f"merged as {merge_sha}" if merge_sha else "found nothing to merge"
        _record_failed(
            ctx,
            f"close of {ctx.worker_id} in {ctx.run_id} {what}, but recording the outcome failed: "
            f"{exc}. Tasks and worker are left CLOSING with their close intent for resume.",
            merge_sha=merge_sha, tip=tip, base=base, cause=exc,
        )
    return CloseResult(outcome, tip_sha=tip, base_sha=base, merge_sha=merge_sha, message=text)


def close(
    run_id: str,
    worker_id: str,
    *,
    repo: str | Path,
    runs_root: str | Path | None = None,
    verify_command: str | None = None,
    allow_protected: bool = False,
    approved_tip: str | None = None,
) -> CloseResult:
    """Plan §4 Component C: lands a worker's committed work in the run's base branch, or says
    why not. Runs in `repo`'s close queue (one close per repo, in arrival order), in four steps:

    1. **Pre-checks:** the run has a base branch, the worker is WORKING and its tasks
       IN_PROGRESS (`refused`); no uncommitted work in the worktree (`uncommitted`); every
       changed file inside the tasks' `touches` (`out_of_scope`); no protected path, unless
       `allow_protected` (`awaiting_user`).
    2. **Sync and verify:** merge the base tip into the worktree (hooks off; `conflicts` after
       an abort), re-run pre-checks 2-5 on the synced diff, run `verify_command` (default
       `OrchestrationConfig.verify_command`, bounded by `verify_timeout_sec`; `verify_failed`),
       then record `close_intent` on every task, plus an event, in one transaction.
    3. **Per-repo git lock, then `merge.lock`** (`awaiting_lock` when busy): the primary tree
       must be clean (tracked files), on the base branch, and hold no untracked file the merge
       would overwrite (`awaiting_user`); the branch and base must still be at the recorded SHAs
       (`moved`).
    4. **Inside both locks:** tasks IN_PROGRESS -> CLOSING and worker WORKING -> CLOSING in one
       compare-and-set (`refused` if it loses); then either nothing new (`no_changes`) or `git
       merge --no-ff <tip_sha>` in the primary tree (`merged`; `merge_failed` after an abort,
       with the statuses put back). Tasks end COMPLETE and the worker FINISHING.

    Only step 4 changes statuses. A recording failure after the merge raises
    `CloseRecordFailed`. `retry_close` is this same call.

    `approved_tip` (#038 O7 review, B1) binds `allow_protected` to the claim tip the user
    approved: if the branch moved since, the close waits for the user again (`_check_work`)."""
    repo = _require_repo(repo, "close")
    with close_queue(repo).turn():
        return _close_in_queue(
            _read_close_context(run_id, worker_id, runs_root), repo=repo,
            verify_command=verify_command, allow_protected=allow_protected, approved_tip=approved_tip,
        )


def retry_close(
    run_id: str,
    worker_id: str,
    *,
    repo: str | Path,
    runs_root: str | Path | None = None,
    verify_command: str | None = None,
    allow_protected: bool = False,
    approved_tip: str | None = None,
) -> CloseResult:
    """Re-drives a close after `awaiting_user`, `awaiting_lock` or any other non-final outcome:
    `close()` again, from step 1. No timer, no waiting (plan §4 C). `approved_tip`: see `close`."""
    return close(
        run_id, worker_id, repo=repo, runs_root=runs_root, verify_command=verify_command,
        allow_protected=allow_protected, approved_tip=approved_tip,
    )


def _record_intent(ctx: _CloseContext, intent: CloseIntent) -> CloseResult | None:
    """Close step 2's last act. A worker's intent goes on every task of its set, with an event,
    in one transaction; a chore's is an event (no table, plan §4 C). Never runs git."""
    text = f"close intent: {ctx.branch} at {intent.tip_sha} onto {ctx.base_branch} at {intent.base_sha}"
    if ctx.kind == "chore":
        ledger.append_event(ctx.run_id, "status", f"chore {ctx.claim_id} {text}", runs_root=ctx.runs_root)
        return None
    try:
        ledger.transaction(
            ctx.run_id,
            [
                {"kind": "task", "ids": ctx.task_ids, "expect": TaskStatus.IN_PROGRESS, "fields": {"close_intent": intent}},
                {"kind": "worker", "ids": [ctx.claim_id], "expect": WorkerState.WORKING},
            ],
            source=TransitionSource.TOOL, runs_root=ctx.runs_root,
            events=[{"category": "status", "worker_id": ctx.claim_id, "text": text}],
        )
    except ledger.IllegalTransition as exc:
        return CloseResult("refused", tip_sha=intent.tip_sha, base_sha=intent.base_sha, message=f"close refused: {exc}")
    return None


def _chore_step4(ctx: _CloseContext, tip: str, base: str) -> CloseResult:
    """A chore's close step 4, inside both locks: the same merge as a worker's, with no statuses
    to compare-and-set; the outcome is an event. A failure to record a merge that happened raises
    `CloseRecordFailed`, as for a worker, so the merge is never hidden."""
    merge_sha: str | None = None
    if not _is_ancestor(ctx.root, tip, base):
        message = f"Merge {ctx.branch} into {ctx.base_branch}\n\nRun {ctx.run_id}, chore {ctx.claim_id}."
        merged = _merge_into_base(ctx, tip, base, message)  # S2: never merge_failed over a merge
        if isinstance(merged, CloseResult):
            return merged
        merge_sha = merged
    outcome = "merged" if merge_sha else "no_changes"
    if merge_sha:
        text = f"chore {ctx.claim_id} close: merged {ctx.branch} ({tip}) into {ctx.base_branch} as {merge_sha}"
    else:
        text = f"chore {ctx.claim_id} close: {ctx.branch} ({tip}) has nothing new over {ctx.base_branch} ({base}); no merge"
    try:
        ledger.append_event(ctx.run_id, "status", text, runs_root=ctx.runs_root)
    except Exception as exc:
        what = f"merged as {merge_sha}" if merge_sha else "found nothing to merge"
        detail = f"close of chore {ctx.claim_id} in {ctx.run_id} {what}, but recording the outcome failed: {exc}"
        logger.error(detail)
        raise CloseRecordFailed(detail, merge_sha=merge_sha, tip_sha=tip, base_sha=base) from exc
    return CloseResult(outcome, tip_sha=tip, base_sha=base, merge_sha=merge_sha, message=text)


def _verified_tree_changed(ctx: _CloseContext, tip: str, base: str) -> CloseResult | None:
    """S1 (#038 O3 fix step F): verify ran on the worktree's content, but the merge takes the
    recorded `tip`. So after verify, the worktree must still be clean (tracked files:
    `uncommitted`) and its `HEAD` must still be the tip that was verified (`moved`); otherwise
    what passed is not what would be merged."""
    dirt = content_dirt(ctx.worktree, untracked=False)
    if dirt:
        return CloseResult(
            "uncommitted", files=_dirt_files(dirt), tip_sha=tip, base_sha=base,
            message=f"tracked files in the worktree {ctx.worktree} changed while verify ran; what "
            "passed is not the commit that would be merged. Commit or revert them, then close again",
        )
    head = _rev(ctx.worktree, "HEAD")
    if head != tip:
        return CloseResult(
            "moved", tip_sha=tip, base_sha=base,
            message=f"the worktree's HEAD moved from the verified tip {tip[:12]} to {head[:12]} while "
            "verify ran; close again to re-sync and re-verify",
        )
    return None


def _close_in_queue(ctx, *, repo, verify_command, allow_protected, approved_tip=None) -> CloseResult:
    """Steps 1-4 of a close, for a worker's claim or a chore's, run inside `repo`'s close queue.
    `ctx` is pre-check 1's result: a `CloseResult` (refused) or the context to close."""
    if isinstance(ctx, CloseResult):
        return ctx
    ctx.root = _primary_tree(repo)
    if not branch_exists(ctx.branch, cwd=ctx.root):
        return CloseResult("refused", message=f"close refused: the claim branch {ctx.branch} does not exist")
    path = _worktree_for_branch(ctx.root, ctx.branch)
    if path is None or not path.is_dir():
        return CloseResult("refused", message=f"close refused: {ctx.branch} has no worktree")
    if _fold(path) == _fold(ctx.root):
        # The user checked the claim branch out in the primary tree: syncing and verifying there
        # would merge into, and run code in, the user's own checkout. Never close around it.
        return CloseResult(
            "awaiting_user",
            message=f"{ctx.branch} is checked out in the primary tree {ctx.root}; switch the primary "
            f"tree back to {ctx.base_branch}, then retry_close",
        )
    ctx.worktree = path

    # Step 1, pre-checks 2-5.
    checked = _check_work(ctx, allow_protected, approved_tip=approved_tip)
    if isinstance(checked, CloseResult):
        return checked
    tip, base, _files = checked

    # Step 2: sync the pinned base tip into the worktree, re-check, verify, record the intent.
    try:
        merge_or_abort(ctx.worktree, base, message=f"Sync {ctx.branch} with {ctx.base_branch} ({base[:12]})")
    except MergeFailed as exc:
        return CloseResult(
            "conflicts", files=exc.conflicts, tip_sha=tip, base_sha=base,
            message=f"syncing {ctx.base_branch} into the worktree conflicted (aborted); resolve it there: {exc.output}",
        )
    # B1: after the sync the approval covers the approved tip, or the sync's merge into it.
    checked = _check_work(ctx, allow_protected, base_sha=base, approved_tip=approved_tip, synced=True)
    if isinstance(checked, CloseResult):
        return checked
    tip, base, files = checked

    passed, output = run_verify(ctx.worktree, verify_command)
    if not passed:
        return CloseResult("verify_failed", tip_sha=tip, base_sha=base, message=_tail(output))
    after = _verified_tree_changed(ctx, tip, base)
    if after is not None:
        return after

    refused = _record_intent(ctx, CloseIntent(branch=ctx.branch, tip_sha=tip, base_ref=ctx.base_branch, base_sha=base))
    if refused is not None:
        return refused

    # Step 3: the per-repo git lock, then merge.lock (a reclaimed stale lock is logged).
    def on_reclaim(record: dict) -> None:
        with contextlib.suppress(Exception):
            ledger.append_event(
                ctx.run_id, "status",
                f"merge.lock reclaimed during the close of {ctx.label}: its owner (pid {record.get('pid')}) was gone",
                worker_id=ctx.worker_id, runs_root=ctx.runs_root,
            )

    with repo_lock(ctx.root):
        merge_lock = MergeLock(git_dir(ctx.root) / "merge.lock", on_reclaim=on_reclaim)
        try:
            merge_lock.acquire()
        except MergeLockBusy as exc:
            return CloseResult("awaiting_lock", tip_sha=tip, base_sha=base, message=str(exc))
        try:
            blocked = _primary_tree_blocker(ctx, files, tip, base)
            if blocked is not None:
                return blocked
            if ctx.kind == "chore":
                return _chore_step4(ctx, tip, base)
            return _step4(ctx, tip, base)
        finally:
            merge_lock.release()


# ---------------------------------------------------------------------------
# Chores (#038 O3 C3, plan §4 C): the orchestrator's own writes to the target repo
# ---------------------------------------------------------------------------

CHORE_PREFIX = "chore/"
_CHORE_ID_RE = re.compile(r"c[1-9][0-9]{0,8}")


def chore_branch_name(run_id: str, chore_id: str) -> str:
    """`chore/<run_id>/c<n>`. The branch is the chore's claim, as `claim/<run>/<worker>` is a
    worker's."""
    _check_claim_id(run_id, "run id")
    if not _is_chore_id(chore_id):
        raise WorktreeError(f"invalid chore id {chore_id!r} (expected c<n>)")
    return f"{CHORE_PREFIX}{run_id}/{chore_id}"


def _is_chore_id(claim_id: str) -> bool:
    return isinstance(claim_id, str) and _CHORE_ID_RE.fullmatch(claim_id) is not None


@dataclass(frozen=True)
class ChoreHandle:
    """An open chore: its branch and worktree. The chore's state lives in git (the branch is the
    claim) plus the ledger's events; there is no chore table (plan §4 C)."""

    run_id: str
    chore_id: str
    branch: str
    path: Path
    base_branch: str
    base_sha: str
    purpose: str


_CHORE_OPENED_RE = re.compile(r"chore (c[1-9][0-9]{0,8}) opened ")


def list_chores(run_id: str, *, repo: str | Path) -> list[tuple[str, Path]]:
    """#038 O6 (decision 2): the run's open chores as `(chore_id, worktree path)`, from git, not
    memory, so a restart finds them: the linked worktrees whose branch is `chore/<run_id>/c<n>`,
    in chore-number order. The primary tree is never one, whatever it has checked out. Raises
    WorktreeError when git can't list the worktrees (a caller granting folders must not read
    "git failed" as "no chores" and then widen anything; it may read it as "no chores" and grant
    less)."""
    _check_claim_id(run_id, "run id")
    root = _primary_tree(repo)
    prefix = f"{CHORE_PREFIX}{run_id}/"
    found: list[tuple[str, Path]] = []
    for entry in worktree_list(root, check=True)[1:]:
        branch = entry.get("branch", "")
        chore_id = branch[len(prefix):] if branch.startswith(prefix) else ""
        if not _is_chore_id(chore_id) or not entry.get("path"):
            continue
        path = Path(entry["path"])
        if _fold(path) == _fold(root):
            continue
        found.append((chore_id, path))
    return sorted(found, key=lambda item: int(item[0][1:]))


def _next_chore_number(root: Path, run_id: str, runs_root=None, wt_root: Path | None = None) -> int:
    """One more than the highest `c<n>` the run has ever used: the higher of its existing chore
    branches and its recorded `chore c<n> opened` events; then, given `wt_root`, past any
    `<wt_root>/<run>/chores/c<n>` folder that already exists on disk (S1, recorded as an event). S5 (#038 O3 fix step F): teardown
    deletes a chore's branch, so the branches alone would hand a torn-down chore's id to the next
    one, and the run's events would describe two chores under one id. The caller holds the
    per-repo lock, so two in-process openers can't allocate the same n; across processes,
    `worktree add -b` refuses an existing branch."""
    prefix = f"refs/heads/{CHORE_PREFIX}{run_id}/"
    proc = _run_git(["for-each-ref", "--format=%(refname)", prefix], cwd=root)
    if proc.returncode != 0:
        raise WorktreeError(f"git for-each-ref {prefix} failed in {root}:\n{(proc.stderr or '').strip()}")
    numbers = [
        int(ref[len(prefix) + 1:]) for ref in proc.stdout.split()
        if ref.startswith(prefix) and _is_chore_id(ref[len(prefix):])
    ]
    try:
        events = ledger.list_events(run_id, runs_root=runs_root)
    except ledger.LedgerError as exc:
        raise WorktreeError(f"cannot allocate a chore id: the run's events could not be read: {exc}") from exc
    for event in events:
        found = _CHORE_OPENED_RE.match(event.text or "")
        if found:
            numbers.append(int(found.group(1)[1:]))
    n = max(numbers, default=0) + 1
    if wt_root is None:
        return n
    # #038 live-check review (S1): the orchestrator's standing write grant on `<run>/chores/` lets
    # it create `chores/c<n>/...` before chore c<n> is opened. `_add_worktree` refuses an existing
    # folder, and nothing consumed the id, so every later open_chore would pick the same c<n> and
    # fail. An existing folder's id is skipped instead (with an event naming the folder) and the
    # folder is never deleted: it may hold the orchestrator's drafts. An open chore's own worktree
    # never comes up here -- its branch already put its number below `n`.
    registered: set[str] | None = None
    while (folder := claim_dir(wt_root, run_id, f"c{n}")).exists():
        if registered is None:
            registered = {_fold(e["path"]) for e in worktree_list(root) if e.get("path")}
        what = ("is registered as a git worktree" if _fold(folder) in registered
                else "exists on disk but is no chore's worktree")
        with contextlib.suppress(Exception):
            ledger.append_event(
                run_id, "status",
                f"chore id c{n} skipped: {folder} {what}; the folder is left untouched",
                runs_root=runs_root,
            )
        n += 1
    return n


def open_chore(
    run_id: str,
    *,
    repo: str | Path,
    base_branch: str,
    purpose: str,
    worktree_root: str | Path | None = None,
    runs_root: str | Path | None = None,
) -> ChoreHandle:
    """Plan §4 C: opens a worktree for one of the orchestrator's own writes to the target repo,
    on a new branch `chore/<run_id>/c<n>` at the tip of the run's base branch, in
    `<worktree_root>/<run_id>/chores/c<n>`. `n` is allocated under the per-repo lock from the run's
    existing chore branches and events, skipping any `c<n>` whose folder already exists on disk
    (left untouched, an event names it). The opening, with its purpose, is recorded as an event. Its work
    lands through `close_chore`, in the same close queue as a worker's."""
    if not isinstance(purpose, str) or not purpose.strip():
        raise WorktreeError("open_chore needs a purpose")
    _check_claim_id(run_id, "run id")
    try:
        run = ledger.get_run(run_id, runs_root=runs_root)
    except ledger.LedgerError as exc:
        raise WorktreeError(f"cannot open a chore: {exc}") from exc
    if not run.base_branch:
        raise WorktreeError(f"cannot open a chore: {run_id} has no recorded base branch (plan Q8)")
    if base_branch != run.base_branch:
        raise WorktreeError(
            f"cannot open a chore on {base_branch!r}: the run's base branch is {run.base_branch!r} (plan Q8)"
        )
    root = _primary_tree(repo)
    wt_root = Path(worktree_root) if worktree_root is not None else default_worktree_root(root)

    with repo_lock(root):
        base_sha = _base_tip(root, base_branch)
        chore_id = f"c{_next_chore_number(root, run_id, runs_root, wt_root)}"
        branch = chore_branch_name(run_id, chore_id)
        target_dir = claim_dir(wt_root, run_id, chore_id).resolve()
        _add_worktree(root, branch, target_dir, base_sha)

    try:
        ledger.append_event(
            run_id, "status",
            f"chore {chore_id} opened on {branch} from {base_branch} at {base_sha}: {purpose.strip()}",
            runs_root=runs_root,
        )
    except Exception:
        # Not recorded, so not opened: remove the empty chore rather than leave an unexplained
        # branch behind. Nothing is lost -- it has no commits yet.
        with contextlib.suppress(Exception):
            _remove_claim(root, branch, target_dir, force_branch_delete=True)
        raise
    return ChoreHandle(
        run_id=run_id, chore_id=chore_id, branch=branch, path=target_dir,
        base_branch=base_branch, base_sha=base_sha, purpose=purpose.strip(),
    )


def close_chore(
    run_id: str,
    chore_id: str,
    *,
    repo: str | Path,
    runs_root: str | Path | None = None,
    verify_command: str | None = None,
    allow_protected: bool = False,
) -> CloseResult:
    """Plan §4 C: lands a chore's committed work in the run's base branch through the same close
    queue and the same steps as `close()`, except that there is **no scope check** (the
    orchestrator has full authority, Q2) and **no task or worker status**: the intent and the
    outcome are events. Protected paths still wait for the user (Q10); `allow_protected=True` is
    the re-drive after the user approves. Calling it again is its retry."""
    repo = _require_repo(repo, "close_chore")
    with close_queue(repo).turn():
        result = _close_in_queue(
            _read_chore_context(run_id, chore_id, runs_root), repo=repo,
            verify_command=verify_command, allow_protected=allow_protected,
        )
    if result.outcome not in ("merged", "no_changes"):
        # merged/no_changes were recorded inside step 4; the rest are recorded here, best effort
        # (nothing changed, so a lost event hides nothing).
        summary = result.message.splitlines()[0] if result.message else ""
        files = f" ({', '.join(result.files)})" if result.files else ""
        with contextlib.suppress(Exception):
            ledger.append_event(
                run_id, "status", f"chore {chore_id} close: {result.outcome}{files}: {summary}",
                runs_root=runs_root,
            )
    return result


# ---------------------------------------------------------------------------
# Teardown (#038 O3 C3, plan §4 C): separate from the close, after the process has stopped
# ---------------------------------------------------------------------------

TEARDOWN_OUTCOMES = frozenset({"removed", "kept", "cleanup_pending"})


@dataclass
class TeardownResult:
    """What `teardown` did.
      - `removed`: the worktree and the claim branch are gone (or were already);
      - `kept`: nothing was removed, because the gate could not confirm that the branch's work is
        on the base branch; `message` says why;
      - `cleanup_pending`: the work *is* on the base branch (`close_outcome` says how) but the
        removal failed. Reported separately from the close's own outcome, so a merge is never
        read as a failure. Tear down again once whatever held the files is gone.
    `close_outcome` is `merged` or `no_changes` when the gate confirmed one; `merge_sha` is the
    merge commit `is_merged` found. `files` lists the uncommitted work that kept a worktree (S4)."""

    outcome: str
    message: str = ""
    close_outcome: str | None = None
    merge_sha: str | None = None
    tip_sha: str | None = None
    files: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.outcome not in TEARDOWN_OUTCOMES:
            raise ValueError(f"unknown teardown outcome {self.outcome!r}")


def _worker_teardown_gate(root: Path, run_id: str, worker_id: str, tip_now: str, runs_root):
    """`(close_outcome, merge_sha)` when the worker's recorded close is confirmed, else the
    reason to keep the claim. The recorded tip is the tasks' `close_intent.tip_sha`: merged when
    `is_merged` finds it as a merge's second parent on the recorded base; no_changes when the
    tasks say so and the tip is already in the base. Either way the branch must still be at the
    recorded tip, or commits made after it would be lost."""
    try:
        worker = ledger.get_worker(run_id, worker_id, runs_root=runs_root)
        tasks = [ledger.get_task(run_id, t, runs_root=runs_root) for t in worker.task_ids]
    except ledger.LedgerError as exc:
        return f"the ledger has no record to confirm it against: {exc}"
    if not tasks or any(t.close_intent is None for t in tasks):
        return "no close intent is recorded for the worker's tasks; it was never closed"
    intents = {(t.close_intent.tip_sha, t.close_intent.base_ref) for t in tasks}
    if len(intents) != 1:
        return "the worker's tasks record different close intents"
    ((tip, base_ref),) = intents
    if tip_now != tip:
        return f"the branch moved from the recorded tip {tip[:12]} to {tip_now[:12]}; its newer commits aren't merged"
    try:
        merge_sha = is_merged(root, base_ref, tip)
        if merge_sha:
            return "merged", merge_sha
        recorded_no_changes = all(t.status == TaskStatus.COMPLETE and t.outcome == "no_changes" for t in tasks)
        if recorded_no_changes and _is_ancestor(root, tip, f"refs/heads/{base_ref}"):
            return "no_changes", None
    except WorktreeError as exc:  # #038 O4b fix step F (S4): git couldn't tell, so the gate refuses
        return f"whether the recorded tip {tip[:12]} is in {base_ref} couldn't be checked: {exc}"
    return f"the recorded tip {tip[:12]} is not merged into {base_ref}"


def _chore_teardown_gate(root: Path, run_id: str, tip_now: str, runs_root):
    """A chore's state lives in git, so its gate reads git: the branch tip is a merge's second
    parent on the run's base branch (merged), or is already contained in it (no_changes: nothing
    on the branch would be lost)."""
    try:
        base_ref = ledger.get_run(run_id, runs_root=runs_root).base_branch
    except ledger.LedgerError as exc:
        return f"the ledger has no record to confirm it against: {exc}"
    if not base_ref:
        return "the run has no recorded base branch (plan Q8)"
    try:
        merge_sha = is_merged(root, base_ref, tip_now)
        if merge_sha:
            return "merged", merge_sha
        if _is_ancestor(root, tip_now, f"refs/heads/{base_ref}"):
            return "no_changes", None
    except WorktreeError as exc:  # #038 O4b fix step F (S4): git couldn't tell, so the gate refuses
        return f"whether the chore's tip {tip_now[:12]} is in {base_ref} couldn't be checked: {exc}"
    return f"the chore's tip {tip_now[:12]} is not merged into {base_ref}"


def teardown(
    run_id: str,
    claim_id: str,
    *,
    repo: str | Path,
    runs_root: str | Path | None = None,
    worktree_root: str | Path | None = None,
) -> TeardownResult:
    """Plan §4 C: removes a worker's (`claim_id` is its worker id) or a chore's (`c<n>`) worktree
    and deletes its claim branch, **only** when the gate confirms the work is on the base branch:
    `is_merged` finds the recorded tip as a merge's second parent, or the close's outcome was
    `no_changes`. Otherwise it keeps both and says why (`kept`). It runs only after the worker's
    process has stopped (the scheduler's job, O4a), is separate from the close, and changes no
    status: the result and an event are all it produces.

    Two more reasons to keep (#038 O3 fix step F):
      - B1: it only ever removes the claim's own directory, `claim_dir(...)`:
        `<worktree_root>/<run_id>/<worker_id>` for a worker, `<worktree_root>/<run_id>/chores/<chore_id>`
        for a chore (`_claim_dir_problem`; without `worktree_root`, a linked worktree whose path
        ends in `<run_id>/<worker_id>` or `<run_id>/chores/<chore_id>`). A branch checked out
        anywhere else -- the primary tree included -- is `kept` with the reason.
      - S4: uncommitted work in the worktree (`content_dirt`, untracked included) is `kept` with
        the files; a dirt check that fails keeps too.

    A removal that fails after the gate passed returns `cleanup_pending` ("merged, cleanup
    pending") rather than raising, so the merge is reported separately from the cleanup. The
    branch is deleted by compare-and-set against the tip the gate checked (`update-ref -d`), and
    only after the directory is gone, so a failure never leaves a worktree without its branch.
    §6 invariant 3: every command runs with the primary tree as cwd."""
    root = _primary_tree(repo)
    chore = _is_chore_id(claim_id)
    branch = chore_branch_name(run_id, claim_id) if chore else branch_name(run_id, claim_id)
    label = f"chore {claim_id}" if chore else f"worker {claim_id}"

    def report(result: TeardownResult) -> TeardownResult:
        with contextlib.suppress(Exception):
            ledger.append_event(
                run_id, "error" if result.outcome == "cleanup_pending" else "status",
                f"teardown of {label}: {result.outcome}: {result.message}",
                worker_id=None if chore else claim_id, runs_root=runs_root,
            )
        return result

    try:
        path, problem = _claim_dir_problem(root, branch, run_id, claim_id, worktree_root)
    except WorktreeError as exc:  # fails closed: nothing removed when git can't say where it is
        return report(TeardownResult("kept", message=f"{branch} kept: could not list its worktrees: {exc}"))
    if not branch_exists(branch, cwd=root):
        if path is None:
            return report(TeardownResult("removed", message=f"{branch} and its worktree are already gone"))
        return report(TeardownResult(
            "kept", message=f"the worktree {path} is registered but {branch} is gone; nothing to confirm it against"
        ))
    tip_now = _rev(root, f"refs/heads/{branch}")
    if problem:
        return report(TeardownResult("kept", message=f"{branch} kept: {problem}", tip_sha=tip_now))
    gate = (
        _chore_teardown_gate(root, run_id, tip_now, runs_root) if chore
        else _worker_teardown_gate(root, run_id, claim_id, tip_now, runs_root)
    )
    if isinstance(gate, str):
        return report(TeardownResult("kept", message=f"{branch} kept: {gate}", tip_sha=tip_now))
    close_outcome, merge_sha = gate
    said = close_outcome.replace("_", " ")

    if path is not None and path.is_dir():
        try:
            dirt = content_dirt(path)
        except WorktreeError as exc:
            return report(TeardownResult(
                "kept", tip_sha=tip_now,
                message=f"{branch} kept: could not check {path} for uncommitted work: {exc}",
            ))
        if dirt:
            return report(TeardownResult(
                "kept", tip_sha=tip_now, files=_dirt_files(dirt),
                message=f"{branch} kept: {path} has uncommitted work; commit it (and close again) or remove it",
            ))

    try:
        if path is not None and path.is_dir():
            _remove_worktree_dir(root, path)
        _git("worktree", "prune", cwd=root, check=False)
        _git("update-ref", "-d", f"refs/heads/{branch}", tip_now, cwd=root)
    except Exception as exc:  # noqa: BLE001 -- any failure here is "cleanup pending", reported
        return report(TeardownResult(
            "cleanup_pending", close_outcome=close_outcome, merge_sha=merge_sha, tip_sha=tip_now,
            message=(
                f"{said}, cleanup pending: could not remove {path or branch}: {exc}. Close whatever "
                "holds a file open there, then tear down again."
            ),
        ))
    return report(TeardownResult(
        "removed", close_outcome=close_outcome, merge_sha=merge_sha, tip_sha=tip_now,
        message=f"{said}: removed {branch} and its worktree",
    ))
