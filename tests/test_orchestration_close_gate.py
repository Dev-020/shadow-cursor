"""
The close operation: verify gate and primary-tree readiness (#038 O3 C2).
Run: python -m pytest tests/test_orchestration_close_gate.py
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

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
    env,
    hooks_off,
    repo,
    repo_template,
)
from ledger_test_helpers import start_worker_for_tests
from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, policy, worktree
from src.orchestration.models import TaskStatus, TransitionSource, WorkerState

pytestmark = pytest.mark.medium

# ---------------------------------------------------------------------------
# Sync, verify and moves
# ---------------------------------------------------------------------------


def test_a_sync_conflict_is_aborted_and_leaves_no_merge_head(env, repo):
    w = env.start()
    _commit(repo, "README.md", "changed on main\n")
    tip = _commit(w.path, "README.md", "changed by the worker\n")

    result = env.close(w)

    assert result.outcome == "conflicts"
    assert result.files == ["README.md"]
    assert not worktree.merge_in_progress(w.path)
    assert worktree.content_dirt(w.path) == ""
    assert _run(["rev-parse", w.branch], repo) == tip
    env.assert_untouched(w)


def test_a_failing_verify_returns_the_tail_of_its_output(env, repo, tmp_path):
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    script = tmp_path / "noisy.py"
    script.write_text(
        "import sys\nprint('FIRST-LINE')\nprint('x' * 5000)\nprint('LAST-LINE')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    before = _head(repo)

    result = env.close(w, verify_command=f'"{sys.executable}" "{script}"')

    assert result.outcome == "verify_failed"
    assert "LAST-LINE" in result.message and "FIRST-LINE" not in result.message
    assert len(result.message) <= 2003
    assert _head(repo) == before
    env.assert_untouched(w)


def test_a_verify_that_times_out_fails_and_is_killed(env, repo, monkeypatch):
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "verify_timeout_sec", 1.0)
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")

    started = time.monotonic()
    result = env.close(w, verify_command=f'"{sys.executable}" -c "import time; time.sleep(60)"')

    assert result.outcome == "verify_failed"
    assert "timed out" in result.message
    assert time.monotonic() - started < 20
    env.assert_untouched(w)


@pytest.mark.parametrize("what", ["branch_during_verify", "branch_after_intent", "base"])
def test_a_branch_or_base_that_moved_after_verify_is_sent_back(env, repo, monkeypatch, what):
    """`branch_during_verify` is caught right after verify, before any intent is recorded (S1,
    #038 O3 fix step F: the worktree's HEAD is no longer the verified tip); a branch that moves
    after the intent, or a moved base, is caught in step 3."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    real_verify, real_intent = worktree.run_verify, worktree._record_intent

    def verify_then_move(path, command=None, **kw):
        ok = real_verify(path, command, **kw)
        if what == "branch_during_verify":
            _commit(w.path, "src/late.py", "committed while verify ran\n")
        elif what == "base":
            _commit(repo, "LATE.md", "landed on main after verify\n")
        return ok

    def intent_then_move(ctx, intent):
        refused = real_intent(ctx, intent)
        _commit(w.path, "src/late.py", "committed after the intent\n")
        return refused

    monkeypatch.setattr(worktree, "run_verify", verify_then_move)
    if what == "branch_after_intent":
        monkeypatch.setattr(worktree, "_record_intent", intent_then_move)
    before = _head(repo)

    result = env.close(w)

    assert result.outcome == "moved", result.message
    assert _head(repo) == (before if what != "base" else _run(["rev-parse", "main"], repo))
    assert worktree.is_merged(repo, "main", result.tip_sha) is None
    env.assert_untouched(w)
    kept = env.teardown(w.id)
    assert kept.outcome == "kept"
    assert w.path.is_dir() and worktree.branch_exists(w.branch, cwd=repo)
    if what == "branch_during_verify":
        # S1: nothing verified is what would be merged, so no intent was recorded at all.
        assert env.tasks(w)[0].close_intent is None
        assert "never closed" in kept.message
    else:
        # O3 C3: an intent was recorded but nothing merged, so teardown keeps the claim.
        assert env.tasks(w)[0].close_intent.tip_sha == result.tip_sha
        assert ("moved" if what == "branch_after_intent" else "not merged") in kept.message

    monkeypatch.setattr(worktree, "run_verify", real_verify)
    monkeypatch.setattr(worktree, "_record_intent", real_intent)
    assert env.retry(w).outcome == "merged"


def test_a_verify_that_changes_tracked_files_is_uncommitted_and_merges_nothing(env, repo):
    """S1 (#038 O3 fix step F): verify ran on the worktree's content, but the merge takes the
    recorded tip. A tracked file changed while verify ran (a still-live worker, or a verify that
    rewrites files) means what passed is not what would be merged: `uncommitted`, no intent."""
    w = env.start()
    _commit(w.path, "src/app.py", "raise SystemExit('broken')\n")  # the committed tip is broken
    target = w.path / "src" / "app.py"
    fixes_in_place = f'"{sys.executable}" -c "import pathlib; pathlib.Path(r\'{target}\').write_text(\'print(1)\\n\')"'
    before = _head(repo)

    result = env.close(w, verify_command=fixes_in_place)

    assert result.outcome == "uncommitted", result.message
    assert result.files == ["src/app.py"]
    assert "changed while verify ran" in result.message
    assert _head(repo) == before
    env.assert_untouched(w)
    assert env.tasks(w)[0].close_intent is None
    assert not any(e.startswith("close intent:") for e in env.events())


def test_a_merge_that_fails_in_step_4_goes_back_to_in_progress(env, repo, monkeypatch):
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    before = _head(repo)
    real = worktree._run_git
    primary = os.path.normcase(str(repo.resolve()))

    def failing_primary_merge(args, *, cwd=None, hooks_off=False):
        args = list(args)
        if args[:2] == ["merge", "--no-ff"] and os.path.normcase(str(Path(cwd).resolve())) == primary:
            # Start the merge for real (MERGE_HEAD exists), then report it failed.
            real(["merge", "--no-ff", "--no-commit", args[-1]], cwd=cwd, hooks_off=True)
            assert worktree.merge_in_progress(cwd)
            return subprocess.CompletedProcess(args, 1, "", "injected merge failure")
        return real(args, cwd=cwd, hooks_off=hooks_off)

    monkeypatch.setattr(worktree, "_run_git", failing_primary_merge)

    result = env.close(w)

    assert result.outcome == "merge_failed", result.message
    assert not worktree.merge_in_progress(repo)
    assert worktree.content_dirt(repo) == ""
    assert _head(repo) == before
    env.assert_untouched(w)
    events = env.events()
    assert f"worker {w.id}: working -> closing (tool)" in events
    assert f"worker {w.id}: closing -> working (tool)" in events
    assert w.path.is_dir() and worktree.branch_exists(w.branch, cwd=repo)
    assert not (worktree.git_dir(repo) / "merge.lock").exists()


def test_a_failure_recording_a_successful_merge_raises_and_leaves_closing(env, repo, monkeypatch):
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    real = ledger.transaction

    def fault_on_complete(run_id, ops, **kw):
        if any(op.get("to") == COMPLETE for op in ops):
            raise ledger.LedgerError("injected: the disk went away")
        return real(run_id, ops, **kw)

    monkeypatch.setattr(ledger, "transaction", fault_on_complete)

    with pytest.raises(worktree.CloseRecordFailed) as info:
        env.close(w)

    assert info.value.merge_sha == _head(repo)
    assert worktree.is_merged(repo, "main", info.value.tip_sha) == info.value.merge_sha
    task = env.tasks(w)[0]
    assert task.status == CLOSING
    assert task.close_intent.tip_sha == info.value.tip_sha
    assert env.worker(w).state == WorkerState.CLOSING
    assert any("recording the outcome failed" in e for e in env.events())
    assert not (worktree.git_dir(repo) / "merge.lock").exists()

    # O3 C3: the merge is real, so is_merged confirms the recorded tip and teardown may remove
    # the claim even though the records are still CLOSING.
    monkeypatch.setattr(ledger, "transaction", real)
    torn = env.teardown(w.id)
    assert torn.outcome == "removed", torn.message
    assert torn.merge_sha == info.value.merge_sha
    assert _gone(env, w)


def test_a_failed_head_read_after_a_successful_merge_is_never_merge_failed(env, repo, monkeypatch):
    """S2 (#038 O3 fix step F): `git merge` succeeded, then reading `HEAD` failed. The merge
    exists (is_merged finds it), so the statuses are never put back to IN_PROGRESS/WORKING --
    a later stop could otherwise cancel tasks whose work is merged. `CloseRecordFailed`, with
    the records left CLOSING and their intent in place."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    real_moa, real_rev = worktree.merge_or_abort, worktree._rev
    merged = {"done": False}

    def moa(cwd, rev, *, message, no_ff=False):
        real_moa(cwd, rev, message=message, no_ff=no_ff)
        merged["done"] = merged["done"] or no_ff

    def rev(root, ref):
        if ref == "HEAD" and merged["done"]:
            raise worktree.WorktreeError("injected: a transient failure reading HEAD")
        return real_rev(root, ref)

    monkeypatch.setattr(worktree, "merge_or_abort", moa)
    monkeypatch.setattr(worktree, "_rev", rev)

    with pytest.raises(worktree.CloseRecordFailed) as info:
        env.close(w)

    found = worktree.is_merged(repo, "main", info.value.tip_sha)
    assert found is not None and info.value.merge_sha == found == _head(repo)
    assert [t.status for t in env.tasks(w)] == [CLOSING]
    assert env.tasks(w)[0].close_intent.tip_sha == info.value.tip_sha
    assert env.worker(w).state == WorkerState.CLOSING
    assert f"worker {w.id}: closing -> working (tool)" not in env.events()
    assert not (worktree.git_dir(repo) / "merge.lock").exists()


def test_a_merge_reported_failed_that_landed_anyway_is_never_reverted(env, repo, monkeypatch):
    """S2: any failure after `git merge` returns is checked against is_merged before a status is
    put back. Here the merge commits, then the call reports a failure (as a timeout after the
    commit would): the merge exists, so `CloseRecordFailed`, records CLOSING."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    real_moa = worktree.merge_or_abort

    def merges_then_fails(cwd, rev, *, message, no_ff=False):
        real_moa(cwd, rev, message=message, no_ff=no_ff)
        if no_ff:
            raise worktree.WorktreeError("injected: git merge timed out after the commit")

    monkeypatch.setattr(worktree, "merge_or_abort", merges_then_fails)

    with pytest.raises(worktree.CloseRecordFailed) as info:
        env.close(w)

    assert info.value.merge_sha == worktree.is_merged(repo, "main", info.value.tip_sha) == _head(repo)
    assert [t.status for t in env.tasks(w)] == [CLOSING]
    assert env.worker(w).state == WorkerState.CLOSING


def test_a_chore_whose_head_read_fails_after_its_merge_is_never_merge_failed(env, repo, monkeypatch):
    """S2 on the chore path: the merge is never hidden behind `merge_failed`."""
    chore = env.open_chore()
    _commit(chore.path, "docs.md", "chore work\n")
    real_moa, real_rev = worktree.merge_or_abort, worktree._rev
    merged = {"done": False}

    def moa(cwd, rev, *, message, no_ff=False):
        real_moa(cwd, rev, message=message, no_ff=no_ff)
        merged["done"] = merged["done"] or no_ff

    def rev(root, ref):
        if ref == "HEAD" and merged["done"]:
            raise worktree.WorktreeError("injected: a transient failure reading HEAD")
        return real_rev(root, ref)

    monkeypatch.setattr(worktree, "merge_or_abort", moa)
    monkeypatch.setattr(worktree, "_rev", rev)

    with pytest.raises(worktree.CloseRecordFailed) as info:
        env.close_chore(chore)
    assert info.value.merge_sha == worktree.is_merged(repo, "main", info.value.tip_sha) == _head(repo)


def test_a_fault_putting_statuses_back_after_a_failed_merge_raises_close_record_failed(env, repo, monkeypatch):
    """N5 (#038 O3 fix step F): the merge failed (none exists) and the CLOSING -> IN_PROGRESS
    transaction then failed too: `CloseRecordFailed` with no merge SHA, records left CLOSING,
    and the exception says nothing was merged."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    before = _head(repo)
    real_moa, real_txn = worktree.merge_or_abort, ledger.transaction

    def failing_merge(cwd, rev, *, message, no_ff=False):
        if no_ff:
            raise worktree.MergeFailed("injected", conflicts=[], output="injected")
        return real_moa(cwd, rev, message=message, no_ff=no_ff)

    def fault_on_revert(run_id, ops, **kw):
        if any(op.get("expect") == CLOSING and op.get("to") == IN_PROGRESS for op in ops):
            raise ledger.LedgerError("injected: database is locked")
        return real_txn(run_id, ops, **kw)

    monkeypatch.setattr(worktree, "merge_or_abort", failing_merge)
    monkeypatch.setattr(ledger, "transaction", fault_on_revert)

    with pytest.raises(worktree.CloseRecordFailed) as info:
        env.close(w)

    assert info.value.merge_sha is None
    assert "nothing was merged" in str(info.value)
    assert _head(repo) == before
    assert [t.status for t in env.tasks(w)] == [CLOSING]
    assert env.worker(w).state == WorkerState.CLOSING
    assert not (worktree.git_dir(repo) / "merge.lock").exists()


