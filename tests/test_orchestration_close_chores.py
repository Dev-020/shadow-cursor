"""
The close operation: chores (#038 O3 C3).
Run: python -m pytest tests/test_orchestration_close_chores.py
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

pytestmark = pytest.mark.medium

# ---------------------------------------------------------------------------
# Chores (O3 C3): the orchestrator's own writes, through the same close
# ---------------------------------------------------------------------------


def test_open_chore_allocates_the_next_number_and_records_its_purpose(env, repo):
    base = _head(repo)

    first = env.open_chore("regenerate the changelog")
    second = env.open_chore("bump the version")

    assert (first.chore_id, second.chore_id) == ("c1", "c2")
    assert first.branch == f"chore/{env.run_id}/c1"
    # Live check (issue 15): chores live in <run>/chores/, apart from the workers' worktrees
    assert first.path == (env.wt_root / env.run_id / "chores" / "c1").resolve() and first.path.is_dir()
    assert _run(["rev-parse", first.branch], repo) == first.base_sha == base
    events = env.events()
    assert any("chore c1 opened" in e and "regenerate the changelog" in e for e in events)
    assert any("chore c2 opened" in e and "bump the version" in e for e in events)


def test_concurrent_open_chores_get_distinct_numbers(env, repo):
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(4)

    def opener(i):
        barrier.wait(10)
        return env.open_chore(f"chore {i}").chore_id

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(opener, range(4)))

    assert sorted(ids) == ["c1", "c2", "c3", "c4"]


def test_chore_ids_are_never_reused_after_teardown(env, repo):
    """S5 (#038 O3 fix step F): teardown deletes the chore's branch, so the next id comes from
    the run's recorded `chore c<n> opened` events as well as the branches."""
    first = env.open_chore("first chore")
    _commit(first.path, "a.md", "a\n")
    assert env.close_chore(first).outcome == "merged"
    assert env.teardown(first.chore_id).outcome == "removed"
    assert not worktree.branch_exists(first.branch, cwd=repo)

    second = env.open_chore("second chore")

    assert (first.chore_id, second.chore_id) == ("c1", "c2")
    opened = [e.split()[1] for e in env.events() if e.startswith("chore ") and " opened on " in e]
    assert opened == ["c1", "c2"]


def test_a_stray_chore_folder_is_skipped_and_left_untouched(env, repo):
    """#038 live-check review (S1): the orchestrator may write `chores/c1/...` before chore c1 is
    opened (its standing grant on the chores folder). open_chore must skip that id, say so in an
    event, open c2, and never delete the folder -- it may hold the orchestrator's drafts."""
    stray = env.wt_root / env.run_id / "chores" / "c1"
    stray.mkdir(parents=True)
    (stray / "notes.md").write_text("the orchestrator's draft\n", encoding="utf-8")

    first = env.open_chore("docs")
    second = env.open_chore("more docs")

    assert (first.chore_id, second.chore_id) == ("c2", "c3")
    assert first.path == (env.wt_root / env.run_id / "chores" / "c2").resolve() and first.path.is_dir()
    assert sorted(p.name for p in stray.iterdir()) == ["notes.md"]
    assert (stray / "notes.md").read_text(encoding="utf-8") == "the orchestrator's draft\n"
    assert not worktree.branch_exists(f"chore/{env.run_id}/c1", cwd=repo)
    skipped = [e for e in env.events() if e.startswith("chore id c1 skipped")]
    assert skipped and str(stray) in skipped[0] and "left untouched" in skipped[0]


def test_open_chore_refuses_a_base_branch_that_is_not_the_runs(env, repo):
    _run(["branch", "other"], repo)
    with pytest.raises(worktree.WorktreeError):
        worktree.open_chore(
            env.run_id, repo=repo, base_branch="other", purpose="p",
            worktree_root=env.wt_root, runs_root=env.runs_root,
        )
    assert _run(["for-each-ref", "refs/heads/chore/"], repo) == ""


def test_close_chore_merges_with_no_scope_check_and_no_statuses(env, repo):
    chore = env.open_chore()
    _commit(chore.path, "README.md", "rewritten by the orchestrator\n")
    _commit(chore.path, "docs/guide.md", "anything at all\n")

    result = env.close_chore(chore)

    assert result.outcome == "merged", result.message
    assert _run(["rev-parse", "HEAD^2"], repo) == result.tip_sha
    assert worktree.is_merged(repo, "main", result.tip_sha) == result.merge_sha
    assert (repo / "docs" / "guide.md").is_file()
    message = _run(["log", "-1", "--format=%B"], repo)
    assert env.run_id in message and "chore c1" in message
    assert ledger.list_tasks(env.run_id, runs_root=env.runs_root) == []
    assert ledger.list_workers(env.run_id, runs_root=env.runs_root) == []
    events = env.events()
    assert any(e.startswith("chore c1 close intent:") and result.tip_sha in e for e in events)
    assert any(e.startswith("chore c1 close: merged") and result.merge_sha in e for e in events)
    assert not (worktree.git_dir(repo) / "merge.lock").exists()

    torn = env.teardown(chore.chore_id)
    assert torn.outcome == "removed" and torn.merge_sha == result.merge_sha
    assert not chore.path.exists() and not worktree.branch_exists(chore.branch, cwd=repo)


def test_close_chore_with_nothing_new_is_no_changes(env, repo):
    chore = env.open_chore()
    before = _head(repo)

    result = env.close_chore(chore)

    assert result.outcome == "no_changes", result.message
    assert _head(repo) == before
    assert any(e.startswith("chore c1 close: ") and "no merge" in e for e in env.events())
    assert env.teardown(chore.chore_id).outcome == "removed"


def test_close_chore_waits_for_the_user_on_a_protected_path(env, repo):
    chore = env.open_chore()
    _commit(chore.path, "docs/AGENTS.md", "nested agent instructions\n")
    before = _head(repo)

    result = env.close_chore(chore)

    assert result.outcome == "awaiting_user"
    assert result.files == ["docs/AGENTS.md"]
    assert _head(repo) == before
    assert any(e.startswith("chore c1 close: awaiting_user (docs/AGENTS.md)") for e in env.events())
    assert env.teardown(chore.chore_id).outcome == "kept"  # not merged: keep the work

    approved = env.close_chore(chore, allow_protected=True)
    assert approved.outcome == "merged", approved.message


def test_close_chore_refuses_an_unknown_or_malformed_chore(env, repo, monkeypatch):
    calls = []
    real = worktree._run_git
    monkeypatch.setattr(worktree, "_run_git", lambda args, **kw: calls.append(list(args)) or real(args, **kw))

    malformed = env.close_chore("w-1")
    assert malformed.outcome == "refused" and "invalid chore id" in malformed.message
    assert [c for c in calls if c[0] != "rev-parse"] == []  # refused before any git but the queue key

    unknown = env.close_chore("c9")
    assert unknown.outcome == "refused" and "does not exist" in unknown.message


def test_chores_and_worker_closes_share_one_close_queue(env, repo):
    chore = env.open_chore()
    _commit(chore.path, "docs/guide.md", "guide\n")
    queue = worktree.close_queue(repo)
    done = threading.Event()
    results = {}

    def run():
        results["chore"] = env.close_chore(chore)
        done.set()

    with queue.turn():  # a worker's close holding the repo's queue
        t = threading.Thread(target=run)
        t.start()
        _wait_for(lambda: queue.issued == 2)
        assert not done.wait(0.3)  # waits its turn
    t.join(60)
    assert results["chore"].outcome == "merged", results["chore"].message


