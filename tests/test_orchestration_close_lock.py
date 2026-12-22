"""
The close operation: merge lock, single-file queue, and teardown (#038 O3 C2/C3).
Run: python -m pytest tests/test_orchestration_close_lock.py
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path


sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from close_test_helpers import (  # noqa: F401
    COMPLETE,
    IN_PROGRESS,
    CLOSING,
    PASS,
    WORKING,
    Env,
    _commit,
    _gone,
    _head,
    _run,
    _variant,
    _wait_for,
    env,
    hooks_off,
    repo,
    repo_template,
)
from ledger_test_helpers import start_worker_for_tests
from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, policy, worktree
from src.orchestration.models import TaskStatus, TransitionSource, WorkerState
import pytest

pytestmark = pytest.mark.medium

# ---------------------------------------------------------------------------
# Locks and races
# ---------------------------------------------------------------------------


def test_a_close_that_loses_its_compare_and_set_to_a_cancel_is_refused(env, repo, monkeypatch):
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    before = _head(repo)

    class CancelWinsLock(worktree.MergeLock):
        def acquire(self):
            ledger.transaction(
                env.run_id,
                [
                    {"kind": "task", "ids": w.task_ids, "expect": IN_PROGRESS, "to": TaskStatus.CANCELLED},
                    {"kind": "worker", "ids": [w.id], "expect": WORKING, "to": WorkerState.STOPPED},
                ],
                source=TransitionSource.USER, runs_root=env.runs_root,
            )
            return super().acquire()

    monkeypatch.setattr(worktree, "MergeLock", CancelWinsLock)

    result = env.close(w)

    assert result.outcome == "refused"
    assert _head(repo) == before
    assert worktree.is_merged(repo, "main", result.tip_sha) is None
    assert env.tasks(w)[0].status == TaskStatus.CANCELLED
    assert env.worker(w).state == WorkerState.STOPPED
    assert not (worktree.git_dir(repo) / "merge.lock").exists()


def test_a_busy_merge_lock_returns_awaiting_lock(env, repo, monkeypatch):
    import json

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "merge_lock_wait_sec", 0.2)
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    lock = worktree.git_dir(repo) / "merge.lock"
    # A live owner in another process. (This process's own identity with a nonce nobody here
    # holds is reclaimable since #038 O3 fix step F N2, so it can't stand in any more.)
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    pid, start = owner.pid, worktree._process_identity(owner.pid)[1]
    lock.write_text(json.dumps({"pid": pid, "start_time": start, "nonce": "someone-else"}), encoding="utf-8")
    before = _head(repo)

    try:
        result = env.close(w)
    finally:
        owner.kill()
        owner.wait(10)

    assert result.outcome == "awaiting_lock", result.message
    assert _head(repo) == before
    env.assert_untouched(w)

    lock.unlink()
    assert env.retry(w).outcome == "merged"


def test_a_stale_merge_lock_is_reclaimed_and_logged(env, repo, monkeypatch):
    """Also checks, by call order, that the primary tree's dirt check runs inside merge.lock,
    never before it, or the check would reopen the race the lock exists to close (§4.5 steps 3
    and 4; ported from merge_to_main's test, O3 C3)."""
    import json

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    (worktree.git_dir(repo) / "merge.lock").write_text(
        json.dumps({"pid": dead.pid, "start_time": 1, "nonce": "stale"}), encoding="utf-8"
    )
    primary = os.path.normcase(str(repo.resolve()))
    order = []
    real_dirt, real_acquire = worktree.content_dirt, worktree.MergeLock.acquire

    def spy_dirt(cwd, *args, **kwargs):
        order.append("primary_dirt" if os.path.normcase(str(Path(cwd).resolve())) == primary else "worktree_dirt")
        return real_dirt(cwd, *args, **kwargs)

    def spy_acquire(self):
        order.append("lock_acquired")
        return real_acquire(self)

    monkeypatch.setattr(worktree, "content_dirt", spy_dirt)
    monkeypatch.setattr(worktree.MergeLock, "acquire", spy_acquire)

    result = env.close(w)

    assert result.outcome == "merged", result.message
    assert any("merge.lock reclaimed" in e and str(dead.pid) in e for e in env.events())
    assert order.count("primary_dirt") == 1
    assert order.index("lock_acquired") < order.index("primary_dirt")
    assert all(step == "worktree_dirt" for step in order[: order.index("lock_acquired")])


GATE = """\
import pathlib, sys, time
name, log, release = sys.argv[1], pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
with log.open("a", encoding="utf-8") as f:
    f.write(f"start {name}\\n")
if name.endswith("-1"):
    deadline = time.time() + 30
    while not release.exists() and time.time() < deadline:
        time.sleep(0.02)
with log.open("a", encoding="utf-8") as f:
    f.write(f"end {name}\\n")
"""


def test_concurrent_closes_on_one_repo_run_one_at_a_time_in_arrival_order(env, repo, tmp_path):
    gate, log, release = tmp_path / "gate.py", tmp_path / "gate.log", tmp_path / "release"
    gate.write_text(GATE, encoding="utf-8")
    workers = [env.start() for _ in range(3)]
    for i, w in enumerate(workers):
        _commit(w.path, f"src/part{i}.py", f"part {i}\n")
    results = {}

    def run(w):
        results[w.id] = env.close(w, verify_command=f'"{sys.executable}" "{gate}" {w.id} "{log}" "{release}"')

    queue = worktree.close_queue(repo)
    threads = [threading.Thread(target=run, args=(w,)) for w in workers]
    threads[0].start()
    _wait_for(lambda: log.exists() and f"start {workers[0].id}" in log.read_text(encoding="utf-8"))
    threads[1].start()
    _wait_for(lambda: queue.issued == 2)
    threads[2].start()
    _wait_for(lambda: queue.issued == 3)
    release.write_text("go", encoding="utf-8")
    for t in threads:
        t.join(60)

    assert [results[w.id].outcome for w in workers] == ["merged"] * 3, {k: v.message for k, v in results.items()}
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines == [f"{edge} {w.id}" for w in workers for edge in ("start", "end")]
    merged_order = _run(["log", "--first-parent", "--merges", "--format=%H", "main"], repo).splitlines()[::-1]
    assert merged_order == [results[w.id].merge_sha for w in workers]


def test_no_hooks_run_during_a_close(env, repo, tmp_path):
    hooks = tmp_path / "repo-hooks"
    hooks.mkdir()
    markers = [tmp_path / "marker-post-merge", tmp_path / "marker-pre-merge-commit"]
    for name, marker in zip(("post-merge", "pre-merge-commit"), markers):
        script = hooks / name
        script.write_text(f'#!/bin/sh\necho ran >> "{marker.as_posix()}"\n', encoding="utf-8", newline="\n")
        script.chmod(0o755)
    _run(["config", "core.hooksPath", hooks.as_posix()], repo)
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    _commit(repo, "MAIN.md", "moves main so the sync makes a real merge commit\n")

    result = env.close(w)

    assert result.outcome == "merged", result.message
    assert _run(["rev-list", "--count", "--merges", w.branch], repo) == "1"  # the sync merged
    assert not any(m.exists() for m in markers)


# ---------------------------------------------------------------------------
# Teardown (O3 C3): separate from the close, gated on is_merged / no_changes
# ---------------------------------------------------------------------------


def test_teardown_keeps_a_claim_that_was_never_closed(env, repo):
    """Committed but never merged: the only copy of that commit is the branch, so teardown keeps
    the branch and the worktree and says why (was: teardown refused an unmerged branch)."""
    w = env.start()
    tip = _commit(w.path, "src/unmerged.py", "never merged\n")

    result = env.teardown(w.id)

    assert result.outcome == "kept"
    assert "never closed" in result.message
    assert w.path.is_dir() and _run(["rev-parse", w.branch], repo) == tip
    assert any(e.startswith(f"teardown of worker {w.id}: kept") for e in env.events())


def test_teardown_keeps_a_claim_whose_branch_moved_past_the_merged_tip(env, repo):
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    assert env.close(w).outcome == "merged"
    late = _commit(w.path, "src/late.py", "committed after the merge\n")

    result = env.teardown(w.id)

    assert result.outcome == "kept"
    assert "moved" in result.message
    assert w.path.is_dir() and _run(["rev-parse", w.branch], repo) == late


def test_teardown_never_removes_the_primary_tree_holding_the_claim_branch(env, repo):
    """B1 (#038 O3 fix step F): the worker's folder is gone and pruned, and the user checks the
    merged claim branch out in the primary tree to look at it. The gate passes (merged, tip
    unchanged), but the tree holding the branch is not the claim's own directory: `kept`, and
    the primary repository is untouched."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    assert env.close(w).outcome == "merged"
    _run(["worktree", "remove", "--force", str(w.path)], repo)
    _run(["checkout", "-q", w.branch], repo)

    result = env.teardown(w.id)

    assert result.outcome == "kept"
    assert "primary tree" in result.message
    assert (repo / ".git").is_dir() and (repo / "README.md").is_file()
    assert worktree.branch_exists(w.branch, cwd=repo)
    assert any(e.startswith(f"teardown of worker {w.id}: kept") for e in env.events())


def test_a_claim_branch_checked_out_in_the_primary_tree_waits_for_the_user(env, repo):
    """Fix step F follow-up: the worker's folder is gone and the user checked its claim branch out
    in the primary tree. A close must not sync or verify there: `awaiting_user`, the primary tree's
    HEAD untouched, and the statuses unchanged."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    _commit(repo, "docs/base.md", "the base moved on\n")  # so a sync would make a merge commit
    _run(["worktree", "remove", "--force", str(w.path)], repo)
    _run(["checkout", "-q", w.branch], repo)
    head_before = _head(repo)
    marker = repo / "VERIFY_RAN"

    result = env.close(w, verify_command=f"\"{sys.executable}\" -c \"open('VERIFY_RAN', 'w')\"")

    assert result.outcome == "awaiting_user" and "checked out in the primary tree" in result.message
    assert _head(repo) == head_before  # no sync merge in the user's checkout
    assert not marker.exists()  # and verify never ran there
    assert worktree.is_merged(repo, "main", head_before) is None


def test_teardown_never_removes_a_primary_tree_holding_a_chore_branch(env, repo):
    """B1, the same rule for a chore."""
    chore = env.open_chore()
    _run(["worktree", "remove", "--force", str(chore.path)], repo)
    _run(["checkout", "-q", chore.branch], repo)

    result = env.teardown(chore.chore_id)

    assert result.outcome == "kept" and "primary tree" in result.message
    assert (repo / ".git").is_dir() and (repo / "README.md").is_file()


def test_teardown_removes_only_the_claims_own_directory(env, repo, tmp_path):
    """B1: with `worktree_root` given, the checkout must be exactly
    `<worktree_root>/<run_id>/<claim_id>`; without it, a linked worktree whose path ends in
    `<run_id>/<claim_id>`. A claim moved anywhere else is `kept`."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    assert env.close(w).outcome == "merged"

    wrong_root = env.teardown(w.id, worktree_root=tmp_path / "another-root")
    assert wrong_root.outcome == "kept" and "not in the claim's own directory" in wrong_root.message
    assert w.path.is_dir()

    moved = tmp_path / "moved-by-hand"
    _run(["worktree", "move", str(w.path), str(moved)], repo)
    elsewhere = env.teardown(w.id)
    assert elsewhere.outcome == "kept" and "moved-by-hand" in elsewhere.message
    assert moved.is_dir() and worktree.branch_exists(w.branch, cwd=repo)

    _run(["worktree", "move", str(moved), str(w.path)], repo)
    torn = env.teardown(w.id, worktree_root=env.wt_root)
    assert torn.outcome == "removed", torn.message
    assert _gone(env, w)


def test_teardown_keeps_a_chore_with_uncommitted_work(env, repo):
    """S4 (#038 O3 fix step F): a chore with no commits yet passes the gate as no_changes, but
    its worktree holds the orchestrator's unsaved edits: `kept`, with the files."""
    chore = env.open_chore("edit docs")
    (chore.path / "docs.md").write_text("orchestrator's unsaved work\n", encoding="utf-8")

    result = env.teardown(chore.chore_id)

    assert result.outcome == "kept"
    assert result.files == ["docs.md"]
    assert "uncommitted" in result.message
    assert (chore.path / "docs.md").is_file() and worktree.branch_exists(chore.branch, cwd=repo)


def test_teardown_keeps_a_merged_worker_with_uncommitted_work(env, repo):
    """S4: files left in the worktree after the merge (tracked or not) are never deleted."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    assert env.close(w).outcome == "merged"
    (w.path / "notes_after_merge.md").write_text("never committed\n", encoding="utf-8")
    (w.path / "src" / "app.py").write_text("tracked edit after the merge\n", encoding="utf-8")

    result = env.teardown(w.id)

    assert result.outcome == "kept"
    assert sorted(result.files) == ["notes_after_merge.md", "src/app.py"]
    assert w.path.is_dir() and (w.path / "notes_after_merge.md").is_file()

    (w.path / "notes_after_merge.md").unlink()
    _run(["checkout", "--", "src/app.py"], w.path)
    assert env.teardown(w.id).outcome == "removed"
    assert _gone(env, w)


def test_teardown_keeps_the_worktree_when_the_dirt_check_fails(env, repo, monkeypatch):
    """S4, failing closed: a dirt check that errors keeps the worktree."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    assert env.close(w).outcome == "merged"

    def boom(*a, **kw):
        raise worktree.WorktreeError("simulated git failure")

    monkeypatch.setattr(worktree, "content_dirt", boom)
    result = env.teardown(w.id)
    assert result.outcome == "kept" and "could not check" in result.message
    assert w.path.is_dir()


def test_teardown_keeps_the_claim_when_its_worktrees_cannot_be_listed(env, repo, monkeypatch):
    """B1, failing closed: if git can't say where the branch is checked out, nothing is removed
    (an empty listing would otherwise read as "checked out nowhere")."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    assert env.close(w).outcome == "merged"
    real = worktree.worktree_list

    def failing(cwd=None, *, check=False):
        if check:
            raise worktree.WorktreeError("simulated: git worktree list failed")
        return real(cwd, check=check)

    monkeypatch.setattr(worktree, "worktree_list", failing)
    result = env.teardown(w.id)
    assert result.outcome == "kept" and "could not list" in result.message
    assert w.path.is_dir() and worktree.branch_exists(w.branch, cwd=repo)


def test_a_removal_that_fails_after_a_merge_is_merged_cleanup_pending(env, repo, monkeypatch):
    """Reported separately from the merge, and never a lost claim: the branch stays while the
    directory can't be removed (was: teardown raised and kept the branch)."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    closed = env.close(w)
    assert closed.outcome == "merged"

    def fail(_path):
        raise OSError("simulated: a file handle is still open (an editor, a scan, invariant 4)")

    real_rmtree = worktree._force_rmtree
    monkeypatch.setattr(worktree, "_force_rmtree", fail)
    result = env.teardown(w.id)

    assert result.outcome == "cleanup_pending"
    assert result.message.startswith("merged, cleanup pending")
    assert result.close_outcome == "merged" and result.merge_sha == closed.merge_sha
    assert w.path.is_dir() and worktree.branch_exists(w.branch, cwd=repo)
    assert worktree.is_merged(repo, "main", closed.tip_sha) == closed.merge_sha
    assert any(e.startswith(f"teardown of worker {w.id}: cleanup_pending") for e in env.events())

    monkeypatch.setattr(worktree, "_force_rmtree", real_rmtree)
    assert env.teardown(w.id).outcome == "removed"
    assert _gone(env, w)


