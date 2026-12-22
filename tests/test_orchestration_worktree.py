"""
Git worktree isolation: provision, adopt, claims, and dirt (#038 Phase 3).
Run: python -m pytest tests/test_orchestration_worktree.py
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ORCHESTRATION_CONFIG, OrchestrationConfig
from src.orchestration import worktree
from worktree_test_helpers import (  # noqa: F401
    CLAIM1,
    RUN,
    W1,
    W_CONTESTED,
    W_UNCLAIMED,
    _commit_file,
    _run,
    fake_repo,
    fake_repo_template,
    hooks_off,
    wt_root,
)

pytestmark = pytest.mark.medium

# ---------------------------------------------------------------------------
# provision / adopt (§4.1, §4.6, §1 "the branch is the claim")
# ---------------------------------------------------------------------------


def test_provision_creates_worktree_and_branch(fake_repo, wt_root):
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)

    assert path.is_dir()
    assert (path / "README.md").is_file()
    assert worktree.branch_exists(CLAIM1, cwd=fake_repo)
    entries = worktree.worktree_list(fake_repo)
    assert any(e["branch"] == CLAIM1 for e in entries)


def test_provision_refuses_to_reclaim_an_existing_task(fake_repo, wt_root):
    worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    with pytest.raises(worktree.WorktreeError):
        worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)


# The plan asks for 100 iterations; each costs ~0.75 s on Windows (the winner's `worktree add`
# plus seven losers' checks, serialized by the repo lock), so 100 took 88 s. Lowered to 18 to stay
# within the brief's ~15 s budget (O3 C3).
PROVISION_RACE_ITERATIONS = 18
PROVISION_RACE_CONTENDERS = 8


def test_provision_is_atomic_under_concurrent_claimers(fake_repo, wt_root):
    """Plan §6.1 O3: concurrent claims are deterministic. Each iteration releases every contender
    at once (a barrier) on one fresh claim; exactly one wins, every loser gets a WorktreeError
    (never another exception), and the winner's worktree is the one on disk."""
    barrier = threading.Barrier(PROVISION_RACE_CONTENDERS)

    def try_provision(worker_id):
        barrier.wait(10)
        try:
            return worktree.provision(RUN, worker_id, repo=fake_repo, base_branch="main", worktree_root=wt_root)
        except worktree.WorktreeError:
            return None

    with ThreadPoolExecutor(max_workers=PROVISION_RACE_CONTENDERS) as pool:
        for i in range(PROVISION_RACE_ITERATIONS):
            worker_id = f"{W_CONTESTED}{i}"
            results = list(pool.map(try_provision, [worker_id] * PROVISION_RACE_CONTENDERS))
            winners = [r for r in results if r is not None]
            assert len(winners) == 1, f"iteration {i}: {len(winners)} winners"
            assert winners[0] == (wt_root / RUN / worker_id).resolve() and winners[0].is_dir()
            assert worktree.worktree_path_for(RUN, worker_id, repo=fake_repo) == winners[0]
    assert len([b for b in _run(["branch", "--list", f"claim/{RUN}/*"], fake_repo).splitlines()]) == PROVISION_RACE_ITERATIONS


def test_adopt_locates_existing_worktree(fake_repo, wt_root):
    provisioned = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    adopted = worktree.adopt(RUN, W1, repo=fake_repo)
    assert adopted == provisioned


def test_adopt_raises_for_an_unclaimed_task(fake_repo):
    with pytest.raises(worktree.WorktreeError):
        worktree.adopt(RUN, W_UNCLAIMED, repo=fake_repo)


def test_default_worktree_root_is_outside_the_repo(fake_repo):
    """§3: outside the primary tree. Since 2026-09-20 that means under %LOCALAPPDATA%\\ShadowCursor
    alongside runs/ and engines/, not <project-parent>/worktrees -- see default_worktree_root."""
    root = worktree.default_worktree_root(fake_repo)
    assert fake_repo.resolve() not in root.parents and root != fake_repo.resolve()
    assert root.parts[-3:-1] == ("ShadowCursor", "worktrees")
    assert root.name == fake_repo.resolve().name


def test_default_worktree_root_is_scoped_per_repository(tmp_path):
    """Two repositories must not collide on the same task id: provision() names a worktree by
    task_id alone, so the repo name has to be part of the root."""
    import subprocess

    roots = []
    for name in ("repo-alpha", "repo-beta"):
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), capture_output=True)
        roots.append(worktree.default_worktree_root(repo))
    assert roots[0] != roots[1]


# ---------------------------------------------------------------------------
# claim age (§6 invariant 5) and the merge lock
# ---------------------------------------------------------------------------


def test_claim_age_days_reads_the_reflog_not_the_parent_commit(fake_repo, wt_root):
    worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)
    age = worktree.claim_age_days(RUN, W1, repo=fake_repo)
    assert age is not None
    assert 0 <= age < (1.0 / 24 / 60)  # created moments ago -- well under a minute old


def test_claim_age_days_is_none_for_an_unclaimed_task(fake_repo):
    assert worktree.claim_age_days(RUN, W_UNCLAIMED, repo=fake_repo) is None


def test_content_dirt_fails_closed_on_a_git_error(tmp_path):
    """[#053] item 1: a git command failure (here, `git diff HEAD` with no HEAD yet) must not
    read as a clean tree -- content_dirt() used to return "" indistinguishably from "no dirt"."""
    repo = tmp_path / "no-commits-yet"
    repo.mkdir()
    _run(["init"], repo)
    with pytest.raises(worktree.WorktreeError):
        worktree.content_dirt(repo)


def test_abandon_refuses_when_the_dirt_check_itself_fails(fake_repo, wt_root, monkeypatch):
    """[#053] item 1: abandon() must not discard a worktree just because content_dirt() raised."""
    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)

    def boom(*args, **kwargs):
        raise worktree.WorktreeError("simulated git failure")

    monkeypatch.setattr(worktree, "content_dirt", boom)

    with pytest.raises(worktree.WorktreeError):
        worktree.abandon(RUN, W1, repo=fake_repo)

    assert path.is_dir()
    assert worktree.branch_exists(CLAIM1, cwd=fake_repo)


def test_merge_lock_refuses_a_second_holder(fake_repo):
    lock_path = worktree.git_dir(fake_repo) / "merge.lock"
    with worktree.MergeLock(lock_path):
        with pytest.raises(worktree.WorktreeError):
            with worktree.MergeLock(lock_path, wait_sec=0):
                pass
    assert not lock_path.exists()  # released on exit


# ---------------------------------------------------------------------------
# #038 O3 C1: base branch (Q8) and run-namespaced, per-worker claims
# ---------------------------------------------------------------------------


def test_current_branch_returns_the_checked_out_branch(fake_repo):
    assert worktree.current_branch(fake_repo) == "main"
    _run(["checkout", "-b", "develop"], fake_repo)
    assert worktree.current_branch(fake_repo) == "develop"


def test_current_branch_raises_on_a_detached_head(fake_repo):
    _run(["checkout", "--detach"], fake_repo)
    with pytest.raises(worktree.WorktreeError):
        worktree.current_branch(fake_repo)


def test_provision_branches_from_the_base_branch_tip_not_head(fake_repo, wt_root):
    main_tip = _run(["rev-parse", "main"], fake_repo)
    _run(["checkout", "-b", "feature"], fake_repo)
    _commit_file(fake_repo, "FEATURE.txt")  # HEAD is now ahead of main

    path = worktree.provision(RUN, W1, repo=fake_repo, base_branch="main", worktree_root=wt_root)

    assert _run(["rev-parse", CLAIM1], fake_repo) == main_tip
    assert not (path / "FEATURE.txt").exists()
    assert path == (wt_root / RUN / W1).resolve()


def test_provision_refuses_a_missing_base_branch_and_leaves_no_claim(fake_repo, wt_root):
    with pytest.raises(worktree.WorktreeError):
        worktree.provision(RUN, W1, repo=fake_repo, base_branch="no-such-branch", worktree_root=wt_root)
    assert not worktree.branch_exists(CLAIM1, cwd=fake_repo)
    assert not (wt_root / RUN / W1).exists()


def test_claims_are_namespaced_by_run_and_keyed_by_worker(fake_repo, wt_root):
    a = worktree.provision("run-0001", "w-1", repo=fake_repo, base_branch="main", worktree_root=wt_root)
    b = worktree.provision("run-0002", "w-1", repo=fake_repo, base_branch="main", worktree_root=wt_root)
    assert a != b
    assert worktree.branch_exists("claim/run-0001/w-1", cwd=fake_repo)
    assert worktree.branch_exists("claim/run-0002/w-1", cwd=fake_repo)
    assert worktree.adopt("run-0002", "w-1", repo=fake_repo) == b
    assert worktree.worktree_path_for("run-0001", "w-1", repo=fake_repo) == a


def test_worktree_paths_by_branch_agrees_with_worktree_path_for(fake_repo, wt_root):
    """Review nit N6: one `git worktree list` gives every claim's path, as worktree_path_for does
    one at a time."""
    a = worktree.provision("run-0001", "w-1", repo=fake_repo, base_branch="main", worktree_root=wt_root)
    b = worktree.provision("run-0002", "w-1", repo=fake_repo, base_branch="main", worktree_root=wt_root)
    paths = worktree.worktree_paths_by_branch(fake_repo)
    assert paths["claim/run-0001/w-1"] == worktree.worktree_path_for("run-0001", "w-1", repo=fake_repo) == a
    assert paths["claim/run-0002/w-1"] == b
    assert "claim/run-0003/w-1" not in paths


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "a\\b", "x.lock", "-x", "a..b", "a b"])
def test_claim_ids_that_are_not_plain_tokens_are_refused(bad):
    with pytest.raises(worktree.WorktreeError):
        worktree.branch_name(bad, "w-1")
    with pytest.raises(worktree.WorktreeError):
        worktree.branch_name("run-0001", bad)


