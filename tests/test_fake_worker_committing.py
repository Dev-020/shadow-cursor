"""
Smoke test for tests/fake_worker_committing.py (#038 O1 step 4): each of its three variants
really does what its name says, against a throwaway git repo in tmp_path -- never this
repository's own primary tree (the project's parallel-session rules). O3's merge tests are the actual
consumer; this file only proves the stand-in itself is honest before anything else builds on it.
Run: python -m pytest tests/test_fake_worker_committing.py
"""

import json
import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.medium

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

FAKE_WORKER_COMMITTING = os.path.join(os.path.dirname(__file__), "fake_worker_committing.py")


def _run(args, cwd, check=True):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


@pytest.fixture
def fake_repo(tmp_path):
    """A throwaway git repo with one commit on `main`, isolated under tmp_path -- same shape as
    test_orchestration_worktree.py's fixture."""
    root = tmp_path / "repo"
    root.mkdir()
    _run(["init"], root)
    _run(["symbolic-ref", "HEAD", "refs/heads/main"], root)
    _run(["config", "user.email", "test@example.com"], root)
    _run(["config", "user.name", "Test"], root)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _run(["add", "README.md"], root)
    _run(["commit", "-m", "initial"], root)
    return root


def _stream_json_input(brief: str) -> str:
    """One stdin line in the same shape WorkerSession sends (see fake_worker.py)."""
    return json.dumps({"message": {"content": [{"type": "text", "text": brief}]}}) + "\n"


def _run_fake_worker(repo, brief: str):
    proc = subprocess.run(
        [sys.executable, FAKE_WORKER_COMMITTING],
        cwd=str(repo),
        input=_stream_json_input(brief),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"fake_worker_committing.py exited {proc.returncode}: {proc.stderr}"
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    return events


def _result_event(events):
    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 1
    return results[0]


def test_commit_changes_variant_writes_a_file_and_commits_it(fake_repo):
    before = _run(["rev-parse", "HEAD"], fake_repo)

    events = _run_fake_worker(fake_repo, "Task: COMMIT_CHANGES please")

    result = _result_event(events)
    assert result["is_error"] is False
    assert "committed" in result["result"]

    after = _run(["rev-parse", "HEAD"], fake_repo)
    assert after != before, "COMMIT_CHANGES must advance HEAD"
    assert _run(["status", "--porcelain"], fake_repo) == "", "COMMIT_CHANGES must leave a clean tree"
    log_subject = _run(["log", "-1", "--format=%s"], fake_repo)
    assert "COMMIT_CHANGES" in log_subject


def test_edit_no_commit_variant_writes_a_file_but_leaves_it_uncommitted(fake_repo):
    before = _run(["rev-parse", "HEAD"], fake_repo)

    events = _run_fake_worker(fake_repo, "Task: EDIT_NO_COMMIT please")

    result = _result_event(events)
    assert result["is_error"] is False
    assert "uncommitted" in result["result"]

    after = _run(["rev-parse", "HEAD"], fake_repo)
    assert after == before, "EDIT_NO_COMMIT must not advance HEAD"
    status = _run(["status", "--porcelain"], fake_repo)
    assert status != "", "EDIT_NO_COMMIT must leave a dirty tree"
    assert (fake_repo / "fake_worker_committing_output.txt").is_file()


def test_no_changes_variant_leaves_the_tree_byte_identical_to_head(fake_repo):
    before = _run(["rev-parse", "HEAD"], fake_repo)

    events = _run_fake_worker(fake_repo, "Task: NO_CHANGES please")

    result = _result_event(events)
    assert result["is_error"] is False

    after = _run(["rev-parse", "HEAD"], fake_repo)
    assert after == before
    assert _run(["status", "--porcelain"], fake_repo) == ""
    assert not (fake_repo / "fake_worker_committing_output.txt").exists()


def test_a_brief_without_a_recognised_marker_fails_loudly_not_silently(fake_repo):
    """No silent default variant (see the module docstring): an unrecognised brief crashes the
    process with a nonzero exit rather than emitting a stream-json result as if it had run one of
    the three variants -- a merge test that forgets a marker must fail obviously, not quietly
    exercise the wrong branch of code."""
    proc = subprocess.run(
        [sys.executable, FAKE_WORKER_COMMITTING],
        cwd=str(fake_repo),
        input=_stream_json_input("Task: do the thing, no marker here"),
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "must contain exactly one of" in proc.stderr
