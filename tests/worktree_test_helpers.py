"""
Shared helpers and fixtures for the orchestration worktree test files.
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

RUN = "run-0001"
W1 = "w-run-0001-1"
W_CONTESTED = "w-run-0001-7"
W_UNCLAIMED = "w-run-0001-999"
CLAIM1 = f"claim/{RUN}/{W1}"


def _run(args, cwd, check=True):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


@pytest.fixture(scope="session")
def fake_repo_template(tmp_path_factory):
    """Built once per session: a git repo with one commit on `main`. Tests get a copy."""
    root = tmp_path_factory.mktemp("worktree-template") / "repo"
    root.mkdir()
    _run(["init"], root)
    _run(["symbolic-ref", "HEAD", "refs/heads/main"], root)  # pin the branch name regardless of git config
    _run(["config", "user.email", "test@example.com"], root)
    _run(["config", "user.name", "Test"], root)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _run(["add", "README.md"], root)
    _run(["commit", "-m", "initial"], root)
    return root


@pytest.fixture
def fake_repo(tmp_path, fake_repo_template):
    """A throwaway git repo with one commit on `main`, isolated under tmp_path: a copy of the
    session's template, which is cheaper than `git init` plus a commit for every test."""
    root = tmp_path / "repo"
    shutil.copytree(fake_repo_template, root)
    return root


@pytest.fixture
def wt_root(tmp_path):
    return tmp_path / "worktrees"




@pytest.fixture(autouse=True)
def hooks_off(tmp_path, monkeypatch):
    """Points the app-owned hooks-off directory at tmp_path instead of %LOCALAPPDATA%, for every
    test in this file (merge_or_abort runs its merges with hooks off)."""
    path = tmp_path / "hooks-off"
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "git_hooks_off_dir", str(path))
    return path


def _commit_file(path, name, text="x\n"):
    (path / name).write_text(text, encoding="utf-8")
    _run(["add", name], path)
    _run(["commit", "-m", f"add {name}"], path)



