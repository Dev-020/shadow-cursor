"""Regression tests (#133): chore and worker worktree entrypoints never leak into cwd or target_repo."""

from __future__ import annotations

import dataclasses
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, worktree
from src.orchestration.scheduler import WorktreeOps
from test_orchestration_orchestrator import (
    Env,
    test_a_chore_opened_then_closed_merged_is_torn_down_and_the_roots_follow as _run_chore_test,
)

pytestmark = pytest.mark.medium

GIT = shutil.which("git")
needs_git = pytest.mark.skipif(GIT is None, reason="git isn't installed")
PASS = "exit 0"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        [GIT, *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()


_ISOLATION_REPO_TEMPLATE: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def _isolation_repo_template(tmp_path_factory):
    global _ISOLATION_REPO_TEMPLATE
    if GIT is None:
        return None
    root = tmp_path_factory.mktemp("chore-isolation-template") / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    for key, value in (
        ("user.name", "t"),
        ("user.email", "t@example.com"),
        ("commit.gpgsign", "false"),
        ("core.autocrlf", "false"),
    ):
        _git(root, "config", key, value)
    (root / "README").write_text("r\n", encoding="utf-8")
    _git(root, "add", "README")
    _git(root, "commit", "-q", "-m", "init")
    _ISOLATION_REPO_TEMPLATE = root
    return root


def _init_repo(path: Path) -> None:
    if _ISOLATION_REPO_TEMPLATE is not None:
        shutil.copytree(_ISOLATION_REPO_TEMPLATE, path, dirs_exist_ok=True)
        return
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    for key, value in (
        ("user.name", "t"),
        ("user.email", "t@example.com"),
        ("commit.gpgsign", "false"),
        ("core.autocrlf", "false"),
    ):
        _git(path, "config", key, value)
    (path / "README").write_text("r\n", encoding="utf-8")
    _git(path, "add", "README")
    _git(path, "commit", "-q", "-m", "init")


def _snapshot(repo: Path) -> tuple[list[str], list[str], str]:
    worktrees = _git(repo, "worktree", "list", "--porcelain").splitlines()
    branches = sorted(_git(repo, "branch", "--list", "--format=%(refname:short)").splitlines())
    head = _git(repo, "rev-parse", "HEAD")
    return worktrees, branches, head


@needs_git
def test_open_close_and_teardown_chore_never_touches_cwd_or_target_repo_decoy(tmp_path, monkeypatch):
    decoy = tmp_path / "decoy"
    target = tmp_path / "target"
    runs_root = tmp_path / "runs"
    wt_root = tmp_path / "wt"
    _init_repo(decoy)
    _init_repo(target)
    decoy_before = _snapshot(decoy)

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(tmp_path / "hooks-off"))
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "target_repo", str(decoy))
    monkeypatch.chdir(decoy)

    try:
        run = ledger.open_run("g", "claude", base_branch="main", repo=str(target), runs_root=runs_root)
        handle = worktree.open_chore(
            run.run_id,
            repo=target,
            base_branch="main",
            purpose="isolated chore",
            worktree_root=wt_root,
            runs_root=runs_root,
        )
        assert _snapshot(decoy) == decoy_before

        (handle.path / "README").write_text("r2\n", encoding="utf-8")
        _git(handle.path, "commit", "-q", "-am", "chore change")

        close_res = worktree.close_chore(
            run.run_id,
            handle.chore_id,
            repo=target,
            runs_root=runs_root,
            verify_command=PASS,
        )
        assert close_res.outcome == "merged"
        td_res = worktree.teardown(
            run.run_id,
            handle.chore_id,
            repo=target,
            runs_root=runs_root,
            worktree_root=wt_root,
        )
        assert td_res.outcome == "removed"
        assert _snapshot(decoy) == decoy_before
        assert (target / "README").read_text(encoding="utf-8") == "r2\n"
    finally:
        ledger.close_connections(runs_root)


@needs_git
def test_run_host_chore_lifecycle_with_explicit_repo_never_touches_decoy(tmp_path, monkeypatch):
    decoy = tmp_path / "decoy"
    target = tmp_path / "target"
    _init_repo(decoy)
    _init_repo(target)
    decoy_before = _snapshot(decoy)

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(tmp_path / "hooks-off"))
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "target_repo", str(decoy))
    monkeypatch.chdir(decoy)

    cfg = dataclasses.replace(ORCHESTRATION_CONFIG, verify_command=PASS, target_repo=None)
    e = Env(tmp_path / "env", config=cfg, ops=WorktreeOps(), list_chores=worktree.list_chores, repo=target)
    try:
        run_id = e.host.start_run("g", repo=target)["run_id"]
        e.port().started()
        e.port().turn_ended()

        opened = e.sched.open_chore(run_id, "fix the readme")
        assert _snapshot(decoy) == decoy_before

        chore = Path(opened["path"])
        (chore / "README").write_text("r2\n", encoding="utf-8")
        _git(chore, "commit", "-q", "-am", "chore change")
        assert e.sched.close_chore(run_id, opened["chore_id"]) == {"closing": opened["chore_id"]}
        assert e.sched.drain(30)
        assert (target / "README").read_text(encoding="utf-8") == "r2\n"
        assert _snapshot(decoy) == decoy_before
    finally:
        e.close()

    sub = tmp_path / "sub"
    sub.mkdir()
    _run_chore_test(sub, monkeypatch)
    assert _snapshot(decoy) == decoy_before


def test_chore_and_worker_entrypoints_reject_empty_or_none_repo(tmp_path):
    runs_root = tmp_path / "runs"
    for bad_repo in (None, "", "   "):
        with pytest.raises(worktree.WorktreeError):
            worktree.open_chore(
                "run-0001",
                repo=bad_repo,  # type: ignore[arg-type]
                base_branch="main",
                purpose="p",
                runs_root=runs_root,
            )
        with pytest.raises(worktree.WorktreeError):
            worktree.close_chore("run-0001", "c1", repo=bad_repo, runs_root=runs_root)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.teardown("run-0001", "c1", repo=bad_repo, runs_root=runs_root)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.list_chores("run-0001", repo=bad_repo)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.provision("run-0001", "w1", repo=bad_repo, base_branch="main")  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.close("run-0001", "w1", repo=bad_repo, runs_root=runs_root)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.retry_close("run-0001", "w1", repo=bad_repo, runs_root=runs_root)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.adopt("run-0001", "w1", repo=bad_repo)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.abandon("run-0001", "w1", repo=bad_repo)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.worktree_path_for("run-0001", "w1", repo=bad_repo)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.worktree_paths_by_branch(bad_repo)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.claim_branches(bad_repo)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.claim_age_days("run-0001", "w1", repo=bad_repo)  # type: ignore[arg-type]
        with pytest.raises(worktree.WorktreeError):
            worktree.default_worktree_root(bad_repo)  # type: ignore[arg-type]
