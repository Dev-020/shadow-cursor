"""
Shared helpers and fixtures for the orchestration close test files.
"""

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import fake_worker_committing
from ledger_test_helpers import start_worker_for_tests
from src.config import ORCHESTRATION_CONFIG
from src.orchestration import ledger, policy, worktree
from src.orchestration.models import TaskStatus, TransitionSource, WorkerState

PASS = "exit 0"
IN_PROGRESS, CLOSING, COMPLETE = TaskStatus.IN_PROGRESS, TaskStatus.CLOSING, TaskStatus.COMPLETE
WORKING = WorkerState.WORKING


def _run(args, cwd, check=True):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _commit(tree, rel, text="x\n", message=None):
    path = Path(tree) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _run(["add", rel], tree)
    _run(["commit", "-m", message or f"edit {rel}"], tree)
    return _run(["rev-parse", "HEAD"], tree)


def _variant(monkeypatch, tree, variant):
    """One of fake_worker_committing's variants, run in the worktree as its cwd."""
    with monkeypatch.context() as m:
        m.chdir(tree)
        fake_worker_committing.run_variant(variant)


@pytest.fixture(autouse=True)
def hooks_off(tmp_path, monkeypatch):
    path = tmp_path / "hooks-off"
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(path))
    return path


@pytest.fixture(scope="session")
def repo_template(tmp_path_factory):
    """Built once per session; every test gets its own copy (`repo`), which is much cheaper than
    `git init` plus a commit per test."""
    root = tmp_path_factory.mktemp("close-template") / "repo"
    root.mkdir()
    _run(["init"], root)
    _run(["symbolic-ref", "HEAD", "refs/heads/main"], root)
    _run(["config", "user.email", "test@example.com"], root)
    _run(["config", "user.name", "Test"], root)
    _run(["config", "core.autocrlf", "false"], root)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('app')\n", encoding="utf-8")
    _run(["add", "."], root)
    _run(["commit", "-m", "initial"], root)
    return root


@pytest.fixture
def repo(tmp_path, repo_template):
    root = tmp_path / "repo"
    shutil.copytree(repo_template, root)
    return root


class Env:
    def __init__(self, tmp_path, repo, *, base_branch="main"):
        self.repo = repo
        self.runs_root = tmp_path / "runs"
        self.wt_root = tmp_path / "worktrees"
        self.run_id = ledger.open_run("close tests", base_branch=base_branch, runs_root=self.runs_root).run_id
        self._n = 0

    def start(self, touches=("**",), n_tasks=1):
        self._n += 1
        worker_id = f"w-{self.run_id}-{self._n}"
        tasks = [
            ledger.open_task(self.run_id, f"task {i}", touches=list(touches), runs_root=self.runs_root)
            for i in range(n_tasks)
        ]
        path = worktree.provision(
            self.run_id, worker_id, repo=self.repo, base_branch="main", worktree_root=self.wt_root
        )
        task_ids = [t.id for t in tasks]
        start_worker_for_tests(self.run_id, worker_id, task_ids, runs_root=self.runs_root)
        return SimpleNamespace(id=worker_id, path=path, task_ids=task_ids, branch=f"claim/{self.run_id}/{worker_id}")

    def close(self, w, **kw):
        kw.setdefault("verify_command", PASS)
        return worktree.close(self.run_id, w.id, repo=self.repo, runs_root=self.runs_root, **kw)

    def teardown(self, claim_id, **kw):
        return worktree.teardown(self.run_id, claim_id, repo=self.repo, runs_root=self.runs_root, **kw)

    def open_chore(self, purpose="update the docs"):
        return worktree.open_chore(
            self.run_id, repo=self.repo, base_branch="main", purpose=purpose,
            worktree_root=self.wt_root, runs_root=self.runs_root,
        )

    def close_chore(self, chore, **kw):
        kw.setdefault("verify_command", PASS)
        chore_id = getattr(chore, "chore_id", chore)
        return worktree.close_chore(self.run_id, chore_id, repo=self.repo, runs_root=self.runs_root, **kw)

    def retry(self, w, **kw):
        kw.setdefault("verify_command", PASS)
        return worktree.retry_close(self.run_id, w.id, repo=self.repo, runs_root=self.runs_root, **kw)

    def tasks(self, w):
        return [ledger.get_task(self.run_id, t, runs_root=self.runs_root) for t in w.task_ids]

    def worker(self, w):
        return ledger.get_worker(self.run_id, w.id, runs_root=self.runs_root)

    def events(self):
        return [e.text for e in ledger.list_events(self.run_id, runs_root=self.runs_root)]

    def assert_untouched(self, w):
        """Every outcome but merged/no_changes leaves the statuses alone (plan §4 C)."""
        assert [t.status for t in self.tasks(w)] == [IN_PROGRESS] * len(w.task_ids)
        assert self.worker(w).state == WORKING


@pytest.fixture
def env(tmp_path, repo):
    return Env(tmp_path, repo)


def _head(tree):
    return _run(["rev-parse", "HEAD"], tree)


def _gone(env, w):
    return (
        not w.path.exists()
        and not worktree.branch_exists(w.branch, cwd=env.repo)
        and all(e["branch"] != w.branch for e in worktree.worktree_list(env.repo))
    )


def _wait_for(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        time.sleep(0.02)



