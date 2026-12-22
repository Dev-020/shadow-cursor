"""
The close operation: merge, state, scope, and policy (#038 O3 C2/C3).
Run: python -m pytest tests/test_orchestration_close.py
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
# Merge and state
# ---------------------------------------------------------------------------


def test_close_merges_the_recorded_tip_into_the_base_branch(env, repo, monkeypatch):
    w = env.start(n_tasks=2)
    _variant(monkeypatch, w.path, "COMMIT_CHANGES")

    result = env.close(w)

    assert result.outcome == "merged", result.message
    assert result.merge_sha == _head(repo)
    assert _run(["rev-parse", "HEAD^2"], repo) == result.tip_sha == _run(["rev-parse", w.branch], repo)
    assert _run(["rev-parse", "HEAD^1"], repo) == result.base_sha
    message = _run(["log", "-1", "--format=%B"], repo)
    assert env.run_id in message and w.id in message and all(t in message for t in w.task_ids)
    assert (repo / "fake_worker_committing_output.txt").is_file()
    assert worktree.content_dirt(repo) == ""

    for task in env.tasks(w):
        assert task.status == COMPLETE and task.outcome == "merged"
        assert task.close_intent.tip_sha == result.tip_sha
        assert task.close_intent.base_sha == result.base_sha
        assert task.close_intent.branch == w.branch and task.close_intent.base_ref == "main"
    assert env.worker(w).state == WorkerState.FINISHING
    events = env.events()
    assert any(e.startswith("close intent:") and result.tip_sha in e for e in events)
    assert any(result.merge_sha in e and "merged" in e for e in events)
    assert worktree.is_merged(repo, "main", result.tip_sha) == result.merge_sha
    assert not (worktree.git_dir(repo) / "merge.lock").exists()
    # The close never tears down (plan §4 C: teardown is separate, after the process stops).
    assert w.path.is_dir() and worktree.branch_exists(w.branch, cwd=repo)

    # O3 C3: teardown, once the process has stopped, removes the claim the merge confirmed.
    torn = env.teardown(w.id)
    assert torn.outcome == "removed", torn.message
    assert torn.close_outcome == "merged" and torn.merge_sha == result.merge_sha
    assert _gone(env, w)
    assert (repo / "fake_worker_committing_output.txt").is_file()  # the merge is untouched
    assert env.worker(w).state == WorkerState.FINISHING  # teardown changes no status
    assert any(e.startswith(f"teardown of worker {w.id}: removed") for e in env.events())
    assert env.teardown(w.id).outcome == "removed"  # again: already gone, still fine


def test_no_changes_completes_through_closing_without_a_merge_commit(env, repo, monkeypatch):
    w = env.start()
    _variant(monkeypatch, w.path, "NO_CHANGES")
    before = _head(repo)

    result = env.close(w)

    assert result.outcome == "no_changes", result.message
    assert result.merge_sha is None
    assert _head(repo) == before
    task = env.tasks(w)[0]
    assert task.status == COMPLETE and task.outcome == "no_changes"
    assert env.worker(w).state == WorkerState.FINISHING
    events = env.events()
    for text in (
        f"task {task.id}: in_progress -> closing (tool)",
        f"task {task.id}: closing -> complete (tool)",
        f"worker {w.id}: working -> closing (tool)",
        f"worker {w.id}: closing -> finishing (tool)",
    ):
        assert text in events

    torn = env.teardown(w.id)  # O3 C3
    assert torn.outcome == "removed", torn.message
    assert torn.close_outcome == "no_changes" and torn.merge_sha is None
    assert _gone(env, w)


def test_is_merged_counts_only_a_merge_whose_second_parent_is_the_tip(env, repo):
    w = env.start()
    tip = _commit(w.path, "src/feature.py")

    # A commit whose message fakes a merge of the tip is not a merge.
    _commit(repo, "NOTES.md", message=f"Merge {w.branch} ({tip}) into main")
    assert worktree.is_merged(repo, "main", tip) is None

    # A merge with the tip as its first parent (main fast-forwarded to it, then a side branch
    # merged in) does not count either; nor does the fast-forward itself.
    _run(["checkout", "-q", "-b", "side"], repo)
    _commit(repo, "SIDE.md")
    _run(["checkout", "-q", "main"], repo)
    _run(["reset", "-q", "--hard", tip], repo)
    assert worktree.is_merged(repo, "main", tip) is None
    _run(["merge", "--no-ff", "-q", "-m", "merge side", "side"], repo)
    assert _run(["rev-parse", "HEAD^1"], repo) == tip
    assert worktree.is_merged(repo, "main", tip) is None

    # A real merge whose second parent is the tip does.
    other = _commit(w.path, "src/more.py")
    _run(["merge", "--no-ff", "-q", "-m", "anything at all", other], repo)
    assert worktree.is_merged(repo, "main", other) == _head(repo)
    assert worktree.is_merged(repo, "main", "0" * 40) is None


# ---------------------------------------------------------------------------
# The primary tree
# ---------------------------------------------------------------------------


def test_a_dirty_primary_tree_waits_for_the_user_then_retry_close_completes(env, repo, monkeypatch):
    w = env.start()
    _variant(monkeypatch, w.path, "COMMIT_CHANGES")
    (repo / "README.md").write_text("edited by hand\n", encoding="utf-8")
    (repo / "scratch.txt").write_text("an unrelated untracked file is fine\n", encoding="utf-8")
    before = _head(repo)

    result = env.close(w)

    assert result.outcome == "awaiting_user", result.message
    assert result.files == ["README.md"]
    assert _head(repo) == before
    env.assert_untouched(w)
    assert not (worktree.git_dir(repo) / "merge.lock").exists()

    _run(["checkout", "--", "README.md"], repo)
    retried = env.retry(w)
    assert retried.outcome == "merged", retried.message
    assert env.tasks(w)[0].status == COMPLETE
    assert (repo / "scratch.txt").is_file()


def test_a_primary_tree_on_another_branch_waits_then_retry_close_completes(env, repo, monkeypatch):
    w = env.start()
    _variant(monkeypatch, w.path, "COMMIT_CHANGES")
    _run(["checkout", "-q", "-b", "elsewhere"], repo)

    result = env.close(w)

    assert result.outcome == "awaiting_user", result.message
    assert "elsewhere" in result.message
    env.assert_untouched(w)

    _run(["checkout", "-q", "main"], repo)
    retried = env.retry(w)
    assert retried.outcome == "merged", retried.message
    assert _run(["rev-parse", "main^2"], repo) == retried.tip_sha


def test_an_untracked_file_the_merge_would_overwrite_waits_for_the_user(env, repo):
    w = env.start()
    _commit(w.path, "src/new.py", "from the worker\n")
    (repo / "src" / "new.py").write_text("the user's own copy\n", encoding="utf-8")
    before = _head(repo)

    result = env.close(w)

    assert result.outcome == "awaiting_user", result.message
    assert result.files == ["src/new.py"]
    assert _head(repo) == before
    assert (repo / "src" / "new.py").read_text(encoding="utf-8") == "the user's own copy\n"
    env.assert_untouched(w)

    (repo / "src" / "new.py").unlink()
    assert env.retry(w).outcome == "merged"


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_uncommitted_work_is_refused_with_its_files(env, repo, monkeypatch):
    w = env.start()
    _variant(monkeypatch, w.path, "EDIT_NO_COMMIT")
    tip = _run(["rev-parse", w.branch], repo)

    result = env.close(w)

    assert result.outcome == "uncommitted"
    assert result.files == ["fake_worker_committing_output.txt"]
    assert _run(["rev-parse", w.branch], repo) == tip  # no sync ran
    env.assert_untouched(w)


def test_a_diff_outside_touches_is_out_of_scope(env, repo):
    w = env.start(touches=["src/**"])
    _commit(w.path, "src/app.py", "print('changed')\n")
    _commit(w.path, "README.md", "changed too\n")

    result = env.close(w)

    assert result.outcome == "out_of_scope"
    assert result.files == ["README.md"]
    env.assert_untouched(w)


def test_a_protected_path_waits_for_the_user_and_allow_protected_merges_it(env, repo):
    w = env.start()
    _commit(w.path, ".github/workflows/ci.yml", "on: push\n")
    _commit(w.path, "src/app.py", "print('changed')\n")
    before = _head(repo)

    result = env.close(w)

    assert result.outcome == "awaiting_user"
    assert result.files == [".github/workflows/ci.yml"]
    assert _head(repo) == before
    env.assert_untouched(w)

    approved = env.retry(w, allow_protected=True)
    assert approved.outcome == "merged", approved.message
    assert (repo / ".github" / "workflows" / "ci.yml").is_file()


PYPROJECT = """\
[project]
name = "demo"
version = "0.1.0"

[tool.pytest.ini_options]
addopts = "-q"
"""


@pytest.mark.parametrize(
    "new_text, outcome",
    [
        (PYPROJECT.replace('version = "0.1.0"', 'version = "0.2.0"'), "merged"),
        (PYPROJECT.replace('addopts = "-q"', 'addopts = "-q -p no:cacheprovider"'), "awaiting_user"),
    ],
    ids=["outside-tool-pytest", "tool-pytest"],
)
def test_a_pyproject_change_is_protected_only_in_its_pytest_section(env, repo, new_text, outcome):
    _commit(repo, "pyproject.toml", PYPROJECT)
    w = env.start()
    _commit(w.path, "pyproject.toml", new_text)

    result = env.close(w)

    assert result.outcome == outcome, result.message
    if outcome == "awaiting_user":
        assert result.files == ["pyproject.toml"]


def test_a_run_without_a_base_branch_is_refused_without_git(tmp_path, repo, monkeypatch):
    runs_root = tmp_path / "runs"
    run_id = ledger.open_run("no base", runs_root=runs_root).run_id
    task = ledger.open_task(run_id, "t", touches=["**"], runs_root=runs_root)
    worker_id = f"w-{run_id}-1"
    start_worker_for_tests(run_id, worker_id, [task.id], runs_root=runs_root)
    calls = []
    real = worktree._run_git
    monkeypatch.setattr(worktree, "_run_git", lambda args, **kw: calls.append(list(args)) or real(args, **kw))

    result = worktree.close(run_id, worker_id, repo=repo, runs_root=runs_root, verify_command=PASS)

    assert result.outcome == "refused"
    assert "base branch" in result.message
    assert [c for c in calls if c[0] != "rev-parse"] == []  # only the queue's repo-key lookup


def test_a_worker_that_is_not_working_is_refused(env, repo, monkeypatch):
    w = env.start()
    _variant(monkeypatch, w.path, "COMMIT_CHANGES")
    assert env.close(w).outcome == "merged"
    after = _head(repo)

    again = env.close(w)

    assert again.outcome == "refused"
    assert "finishing" in again.message
    assert _head(repo) == after


# ---------------------------------------------------------------------------
# Ported from merge_to_main's tests (O3 C3 deleted merge_to_main; the close replaced it)
# ---------------------------------------------------------------------------


def test_a_close_of_an_unclaimed_worker_is_refused(env, repo):
    task = ledger.open_task(env.run_id, "t", touches=["**"], runs_root=env.runs_root)
    worker_id = f"w-{env.run_id}-9"
    start_worker_for_tests(env.run_id, worker_id, [task.id], runs_root=env.runs_root)  # never provisioned
    before = _head(repo)

    result = worktree.close(env.run_id, worker_id, repo=repo, runs_root=env.runs_root, verify_command=PASS)

    assert result.outcome == "refused"
    assert "does not exist" in result.message
    assert _head(repo) == before
    assert ledger.get_worker(env.run_id, worker_id, runs_root=env.runs_root).state == WORKING


def test_a_primary_tree_dirt_check_that_fails_merges_nothing(env, repo, monkeypatch):
    """[#053] item 1: a failing dirt check is not a clean tree. The close raises, merges nothing,
    changes no status, keeps the claim and still releases merge.lock."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('changed')\n")
    primary = os.path.normcase(str(repo.resolve()))
    real_dirt = worktree.content_dirt
    before = _head(repo)

    def dirt_fails_on_the_primary_tree(cwd, *args, **kwargs):
        if os.path.normcase(str(Path(cwd).resolve())) == primary:
            raise worktree.WorktreeError("simulated: index.lock held by a concurrent git process")
        return real_dirt(cwd, *args, **kwargs)

    monkeypatch.setattr(worktree, "content_dirt", dirt_fails_on_the_primary_tree)

    with pytest.raises(worktree.WorktreeError):
        env.close(w)

    assert _head(repo) == before
    env.assert_untouched(w)
    assert w.path.is_dir() and worktree.branch_exists(w.branch, cwd=repo)
    assert not (worktree.git_dir(repo) / "merge.lock").exists()


# ---------------------------------------------------------------------------
# policy: the scope matcher (Q4) and the protected floor (Q10)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, touches, covered",
    [
        ("src/a.py", ["src/**"], True),
        ("src/x/y/a.py", ["src/**"], True),
        ("src/a.py", ["src/*"], True),
        ("src/x/a.py", ["src/*"], False),
        ("src/x/a.py", ["src/*.py"], False),
        ("src/a.py", ["src/?.py"], True),
        ("src/ab.py", ["src/?.py"], False),
        ("a/b", ["a/**/b"], True),
        ("a/x/y/b", ["a/**/b"], True),
        ("conftest.py", ["**/conftest.py"], True),
        ("deep/down/conftest.py", ["**/conftest.py"], True),
        ("src", ["src"], True),
        ("src/x/a.py", ["src"], True),
        ("srcx/a.py", ["src"], False),
        ("SRC/App.PY", ["src/app.py"], True),
        ("src\\app.py", ["./src/"], True),
        ("src/a1.py", ["src/a[0-9].py"], True),
        ("src/ab.py", ["src/a[0-9].py"], False),
        ("src/ab.py", ["src/a[!0-9].py"], True),
        ("src/a].py", ["src/a[]].py"], True),
        ("src/a[.py", ["src/a[.py"], True),
        ("anything.py", [], False),
        ("anything.py", [""], False),
        ("README.md", ["**"], True),
        # N4 (#038 O3 fix step F): a trailing `/**` also matches the bare directory path.
        ("src", ["src/**"], True),
        ("srcx", ["src/**"], False),
        ("docs/a", ["docs/*/**"], True),
        ("docs/a/b.md", ["docs/*/**"], True),
        ("docs", ["docs/*/**"], False),
    ],
)
def test_touches_cover(path, touches, covered):
    assert policy.touches_cover(path, touches) is covered


SETUP_CFG = "[metadata]\nname = demo\n\n[tool:pytest]\naddopts = -q\n"
TOX_INI = "[tox]\nenvlist = py312\n\n[pytest]\naddopts = -q\n"

PROTECTED_CASES = [
    (".claude/settings.json", "{}\n", True),
    (".claude/commands/go.md", "go\n", True),
    ("CLAUDE.md", "rules\n", True),
    ("Agents.md", "rules\n", True),
    ("GEMINI.md", "rules\n", True),
    (".mcp.json", "{}\n", True),
    (".shadowcursorignore", "patterns\n", True),
    ("nested/.shadowcursorignore", "patterns\n", True),
    (".github/workflows/ci.yml", "on: push\n", True),
    ("pytest.ini", "[pytest]\n", True),
    # S3 (#038 O3 fix step F): pytest's own config files, read before pyproject/setup.cfg/tox.ini.
    ("pytest.toml", '[pytest]\naddopts = ["-k", "nothing_matches"]\n', True),
    (".pytest.toml", '[pytest]\naddopts = ["-k", "nothing_matches"]\n', True),
    (".pytest.ini", "[pytest]\naddopts = -k nothing_matches\n", True),
    ("sub/pytest.toml", "[pytest]\n", False),  # root-level only, like pytest.ini
    # N4: the bare directory path (a symlink or gitlink committed there) is protected too.
    (".claude", "a file where the directory would be\n", True),
    (".github", "a file where the directory would be\n", True),
    (".claudette/x.md", "not .claude\n", False),
    ("conftest.py", "\n", True),
    ("tests/unit/conftest.py", "\n", True),
    ("docs/CLAUDE.md", "nested\n", True),
    ("src/deep/AGENTS.md", "nested\n", True),
    ("docs/gemini.md", "nested\n", True),
    ("docs/NOT_CLAUDE.md", "not an instruction file\n", False),
    ("sub/pyproject.toml", PYPROJECT, False),  # root-only, even with a [tool.pytest] table
    ("src/app.py", "print('changed')\n", False),
    ("pyproject.toml", PYPROJECT.replace('addopts = "-q"', 'addopts = "-x"'), True),
    ("pyproject.toml", PYPROJECT.replace('version = "0.1.0"', 'version = "9"'), False),
    ("pyproject.toml", "this is [not toml\n", True),
    ("pyproject.toml", None, True),  # deleted, taking its pytest section with it
    ("setup.cfg", SETUP_CFG.replace("addopts = -q", "addopts = -x"), True),
    ("setup.cfg", SETUP_CFG.replace("name = demo", "name = other"), False),
    ("setup.cfg", SETUP_CFG + "\n[metadata]\nname = twice\n", True),  # unparseable (strict)
    ("tox.ini", TOX_INI.replace("addopts = -q", "addopts = -x"), True),
    ("tox.ini", TOX_INI.replace("py312", "py313"), False),
]


def _fast_import_data(text: str) -> bytes:
    raw = text.encode("utf-8")
    return b"data %d\n" % len(raw) + raw + b"\n"


@pytest.fixture(scope="module")
def protected_repo(tmp_path_factory):
    """One base commit carrying the three pytest-section files, and one tip commit per case,
    each a child of the base. Built by a single `git fast-import` (one git process instead of a
    checkout and a commit per case); the check only reads commits, never a working tree."""
    root = tmp_path_factory.mktemp("protected") / "repo"
    root.mkdir()
    _run(["init", "-q"], root)
    who = b"committer Test <test@example.com> 1700000000 +0000\n"
    base_files = (("pyproject.toml", PYPROJECT), ("setup.cfg", SETUP_CFG), ("tox.ini", TOX_INI), ("src/app.py", "x\n"))
    stream = b"commit refs/heads/main\nmark :1\n" + who + _fast_import_data("base")
    for rel, text in base_files:
        stream += f"M 100644 inline {rel}\n".encode() + _fast_import_data(text)
    for i, (rel, text, _) in enumerate(PROTECTED_CASES):
        stream += f"commit refs/heads/case-{i}\nmark :{i + 2}\n".encode() + who + _fast_import_data(f"case {rel}")
        stream += b"from :1\n"
        if text is None:
            stream += f"D {rel}\n".encode()
        else:
            stream += f"M 100644 inline {rel}\n".encode() + _fast_import_data(text)
    marks = root.parent / "marks"
    proc = subprocess.run(
        ["git", "fast-import", "--quiet", f"--export-marks={marks}"], cwd=str(root), input=stream,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr
    shas = dict(line.split() for line in marks.read_text(encoding="utf-8").splitlines())
    return root, shas[":1"], [shas[f":{i + 2}"] for i in range(len(PROTECTED_CASES))]


@pytest.mark.parametrize("index", range(len(PROTECTED_CASES)), ids=[f"{c[0]}-{i}" for i, c in enumerate(PROTECTED_CASES)])
def test_protected_close_files(protected_repo, index):
    root, base, tips = protected_repo
    rel, _, protected = PROTECTED_CASES[index]
    assert policy.protected_close_files(root, base, tips[index], [rel]) == ([rel] if protected else [])


def test_protected_close_files_fails_closed_when_a_side_cannot_be_read(protected_repo):
    root, base, tips = protected_repo
    harmless = PROTECTED_CASES.index(("pyproject.toml", PYPROJECT.replace('version = "0.1.0"', 'version = "9"'), False))
    assert policy.protected_close_files(root, "f" * 40, tips[harmless], ["pyproject.toml"]) == ["pyproject.toml"]


def test_run_verify_empty_or_whitespace_starts_no_process(monkeypatch, tmp_path):
    """run_verify with '' and '   ' returns (True, NO_VERIFY_OUTPUT) without starting a process."""
    def fail_popen(*args, **kwargs):
        raise AssertionError("subprocess.Popen must not be called for empty verify command")

    monkeypatch.setattr(worktree.subprocess, "Popen", fail_popen)

    passed1, out1 = worktree.run_verify(tmp_path, "")
    assert passed1 is True
    assert out1 == worktree.NO_VERIFY_OUTPUT

    passed2, out2 = worktree.run_verify(tmp_path, "   ")
    assert passed2 is True
    assert out2 == worktree.NO_VERIFY_OUTPUT

    assert worktree.verify(tmp_path, "") is True
    assert worktree.verify(tmp_path, "   ") is True


def test_close_with_empty_verify_command_merges(env, repo):
    """env.close(w, verify_command='') merges."""
    w = env.start()
    _commit(w.path, "src/app.py", "print('hello empty verify')\n")
    result = env.close(w, verify_command="")
    assert result.outcome == "merged"
    assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "print('hello empty verify')\n"
