"""
Unit tests for src/orchestration/target.py (#056, #067 P2 S1).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

from src.config import OrchestrationConfig, ORCHESTRATION_CONFIG
from src.orchestration.target import (
    FolderRow,
    SOURCE_WORDS,
    TargetState,
    TrustReport,
    add_ignore_lines,
    check_for_trust,
    folder_rows,
    path_key,
)
from src.settings_store import MAX_RECENT, TrustedEntry, load

pytestmark = pytest.mark.medium


_DEFAULT_GITIGNORE = ("__pycache__/", ".pytest_cache/")
_TARGET_REPO_TEMPLATE: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def _target_repo_template(tmp_path_factory):
    global _TARGET_REPO_TEMPLATE
    root = tmp_path_factory.mktemp("target-template") / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
    (root / ".gitignore").write_text("\n".join(_DEFAULT_GITIGNORE) + "\n", encoding="utf-8")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(root), check=True, capture_output=True)
    _TARGET_REPO_TEMPLATE = root
    return root


def make_git_repo(
    root: Path,
    *,
    commit: bool = True,
    gitignore_lines: tuple[str, ...] | list[str] = _DEFAULT_GITIGNORE,
    files: dict[str, str] | None = None,
) -> Path:
    """Create an isolated throwaway git repository under root."""
    if (
        commit
        and tuple(gitignore_lines) == _DEFAULT_GITIGNORE
        and _TARGET_REPO_TEMPLATE is not None
    ):
        shutil.copytree(_TARGET_REPO_TEMPLATE, root, dirs_exist_ok=True)
        if files:
            for rel_path, content in files.items():
                fpath = root / rel_path
                fpath.parent.mkdir(parents=True, exist_ok=True)
                fpath.write_text(content, encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-q", "-m", "files"], cwd=str(root), check=True, capture_output=True)
        return root

    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
    if gitignore_lines:
        (root / ".gitignore").write_text("\n".join(gitignore_lines) + "\n", encoding="utf-8")
    if files:
        for rel_path, content in files.items():
            fpath = root / rel_path
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text(content, encoding="utf-8")
    if commit:
        if not (root / "README.md").exists():
            (root / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(root), check=True, capture_output=True)
    return root


# ---------------------------------------------------------------------------
# check_for_trust tests
# ---------------------------------------------------------------------------


def test_check_for_trust_non_existent_folder(tmp_path):
    """Folder doesn't exist -> refusal naming path."""
    non_existent = str(tmp_path / "does_not_exist")
    report = check_for_trust(non_existent)
    assert not report.ok
    assert len(report.refusals) == 1
    assert report.refusals[0] == f"{non_existent} doesn't exist or isn't a folder"
    assert report.path == non_existent


def test_check_for_trust_not_a_git_repo(tmp_path):
    """Existing directory that isn't a git repo -> refusal."""
    plain_dir = tmp_path / "plain_dir"
    plain_dir.mkdir()
    report = check_for_trust(str(plain_dir))
    assert not report.ok
    assert len(report.refusals) == 1
    assert report.refusals[0] == f"{plain_dir} isn't a git repository"
    assert path_key(report.path) == path_key(str(plain_dir))


def test_check_for_trust_subfolder_of_repo(tmp_path):
    """Subfolder of a repository -> refusal pointing to repository top level."""
    repo = make_git_repo(tmp_path / "repo")
    sub = repo / "src" / "deep"
    sub.mkdir(parents=True, exist_ok=True)

    report = check_for_trust(str(sub))
    assert not report.ok
    assert len(report.refusals) == 1
    expected_top = os.path.realpath(str(repo))
    assert report.refusals[0] == f"{sub} is inside the repository {expected_top}; trust {expected_top} instead"
    assert path_key(report.path) == path_key(expected_top)


def test_check_for_trust_repo_with_no_commits(tmp_path):
    """Repository without commits -> refusal."""
    repo = make_git_repo(tmp_path / "empty_repo", commit=False, gitignore_lines=())
    report = check_for_trust(str(repo))
    assert not report.ok
    assert len(report.refusals) == 1
    assert report.refusals[0] == "the repository has no commits yet; make the first commit"


def test_check_for_trust_valid_repo_with_both_ignores(tmp_path):
    """Valid repository with commit and both ignore lines -> ok=True, no offers."""
    repo = make_git_repo(tmp_path / "good_repo", gitignore_lines=("__pycache__/", ".pytest_cache/"))
    report = check_for_trust(str(repo))
    assert report.ok
    assert report.refusals == ()
    assert report.gitignore_missing == ()
    assert report.instructions == ()
    assert report.suggested_verify is None


def test_check_for_trust_missing_gitignore_lines_offered(tmp_path):
    """Missing .gitignore lines are reported in gitignore_missing, but ok is still True."""
    repo = make_git_repo(tmp_path / "no_ignore", gitignore_lines=())
    report = check_for_trust(str(repo))
    assert report.ok
    assert report.refusals == ()
    assert "__pycache__/" in report.gitignore_missing
    assert ".pytest_cache/" in report.gitignore_missing

    # Only one missing
    repo2 = make_git_repo(tmp_path / "partial_ignore", gitignore_lines=("__pycache__/",))
    report2 = check_for_trust(str(repo2))
    assert report2.ok
    assert report2.gitignore_missing == (".pytest_cache/",)


def test_check_for_trust_finds_instructions_files(tmp_path):
    """Finds AGENTS.md and CLAUDE.md if present at repository root."""
    repo = make_git_repo(
        tmp_path / "with_instructions",
        files={
            "AGENTS.md": "Agent instructions",
            "CLAUDE.md": "Claude instructions",
            "sub/AGENTS.md": "Should be ignored (not at root)",
        },
    )
    report = check_for_trust(str(repo))
    assert report.ok
    expected_agents = os.path.realpath(str(repo / "AGENTS.md"))
    expected_claude = os.path.realpath(str(repo / "CLAUDE.md"))
    assert report.instructions == (expected_agents, expected_claude)


def test_check_for_trust_suggested_verify(tmp_path):
    """suggested_verify is ORCHESTRATION_CONFIG.verify_command if test files are tracked, else None."""
    # With test_*.py
    repo1 = make_git_repo(
        tmp_path / "repo_tests1",
        files={"tests/test_unit.py": "def test_ok(): pass"},
    )
    report1 = check_for_trust(str(repo1))
    assert report1.ok
    assert report1.suggested_verify == ORCHESTRATION_CONFIG.verify_command

    # With *_test.py
    repo2 = make_git_repo(
        tmp_path / "repo_tests2",
        files={"pkg/module_test.py": "def test_ok(): pass"},
    )
    report2 = check_for_trust(str(repo2))
    assert report2.ok
    assert report2.suggested_verify == ORCHESTRATION_CONFIG.verify_command

    # Untracked test file does NOT trigger suggested_verify (git ls-files only)
    repo3 = make_git_repo(tmp_path / "repo_untracked_tests")
    (repo3 / "test_untracked.py").write_text("def test_ok(): pass", encoding="utf-8")
    report3 = check_for_trust(str(repo3))
    assert report3.ok
    assert report3.suggested_verify is None


# ---------------------------------------------------------------------------
# TargetState tests
# ---------------------------------------------------------------------------


def test_target_state_source_resolution(tmp_path):
    """TargetState resolves source and config.target_repo correctly across all 4 priorities."""
    settings_file = str(tmp_path / "settings.json")
    repo_launch = make_git_repo(tmp_path / "repo_launch")
    repo_settings = make_git_repo(tmp_path / "repo_settings")
    repo_cwd = make_git_repo(tmp_path / "repo_cwd")

    # 1. launch_target wins
    cfg1 = OrchestrationConfig()
    ts1 = TargetState(
        settings_file=settings_file,
        config=cfg1,
        cwd_repo=lambda: str(repo_cwd),
        launch_target=str(repo_launch),
    )
    assert ts1.source == "launch"
    assert path_key(ts1.path) == path_key(str(repo_launch))
    assert path_key(cfg1.target_repo) == path_key(str(repo_launch))
    assert ts1.snapshot()["locked"] is True

    # 2. settings file wins if no launch_target
    with open(settings_file, "w", encoding="utf-8") as f:
        json.dump(
            {"version": 1, "settings": {}, "target": {"current": str(repo_settings), "recent": []}, "trusted": []},
            f,
        )
    cfg2 = OrchestrationConfig()
    ts2 = TargetState(
        settings_file=settings_file,
        config=cfg2,
        cwd_repo=lambda: str(repo_cwd),
        launch_target=None,
    )
    assert ts2.source == "settings"
    assert path_key(ts2.path) == path_key(str(repo_settings))
    assert path_key(cfg2.target_repo) == path_key(str(repo_settings))
    assert ts2.snapshot()["locked"] is False

    # 3. working directory wins if settings file target doesn't exist
    os.remove(settings_file)
    cfg3 = OrchestrationConfig()
    ts3 = TargetState(
        settings_file=settings_file,
        config=cfg3,
        cwd_repo=lambda: str(repo_cwd),
        launch_target=None,
    )
    assert ts3.source == "working_directory"
    assert path_key(ts3.path) == path_key(str(repo_cwd))
    assert path_key(cfg3.target_repo) == path_key(str(repo_cwd))
    assert ts3.snapshot()["locked"] is False

    # 4. none if nothing provided
    cfg4 = OrchestrationConfig()
    ts4 = TargetState(
        settings_file=settings_file,
        config=cfg4,
        cwd_repo=lambda: None,
        launch_target=None,
    )
    assert ts4.source == "none"
    assert ts4.path is None
    assert cfg4.target_repo is None
    assert ts4.snapshot()["locked"] is False


def test_target_state_trust_and_is_trusted_by_key(tmp_path):
    """trust adds entry; is_trusted matches by key (case insensitive, slashes)."""
    settings_file = str(tmp_path / "settings.json")
    repo = make_git_repo(tmp_path / "my_repo")
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg)

    assert not ts.is_trusted(str(repo))

    res = ts.trust(str(repo), verify="python -m pytest")
    assert res == {"trusted": os.path.realpath(str(repo))}
    assert ts.is_trusted(str(repo))

    # Match by key: upper case, trailing slash, forward slash
    variant_slash = str(repo).replace("\\", "/") + "/"
    assert ts.is_trusted(variant_slash)
    assert ts.is_trusted(str(repo).upper())
    assert ts.is_trusted(str(repo).lower())

    entry = ts.trusted_entry(variant_slash)
    assert entry is not None
    assert entry.verify == "python -m pytest"
    assert entry.trusted_at.endswith("Z")

    # Snapshot includes trusted entry
    snap = ts.snapshot()
    assert len(snap["trusted_entries"]) == 1
    assert path_key(snap["trusted_entries"][0]["path"]) == path_key(str(repo))
    assert snap["trusted_entries"][0]["verify"] == "python -m pytest"


def test_target_state_trust_refused_for_invalid_folder(tmp_path):
    """trust of a failing folder returns refusal and does not trust."""
    settings_file = str(tmp_path / "settings.json")
    plain = tmp_path / "plain"
    plain.mkdir()
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg)

    res = ts.trust(str(plain))
    assert "refused" in res
    assert not ts.is_trusted(str(plain))


def test_trusted_relative_path_dot_trusts_nothing_when_in_real_repo(tmp_path, monkeypatch):
    """A settings file holding 'path': '.' in trusted trusts nothing when working directory is a repo."""
    repo = make_git_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    settings_file = str(tmp_path / "settings.json")
    with open(settings_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "version": 1,
                "settings": {},
                "target": {},
                "trusted": [
                    {"path": ".", "trusted_at": "2026-10-30T09:00:00Z", "verify": None}
                ],
            },
            f,
        )
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg, cwd_repo=lambda: str(repo))
    assert ts.path == os.path.realpath(str(repo))
    assert ts.source == "working_directory"
    assert not ts.is_trusted(str(repo))
    assert not ts.is_trusted(".")
    snap = ts.snapshot()
    assert snap["trusted"] is False
    assert snap["trusted_entries"] == []

    loaded = load(settings_file)
    assert len(loaded.trusted) == 0
    assert f"trusted entry path in {settings_file} must be an absolute path, got '.'" in loaded.problems


def test_target_state_revoke(tmp_path, monkeypatch):
    """revoke removes trust; handles live runs, force, stop failures, and write failure."""
    settings_file = str(tmp_path / "settings.json")
    repo = make_git_repo(tmp_path / "repo")
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg)

    # Not trusted
    assert ts.revoke(str(repo)) == {"refused": f"{repo} isn't trusted"}

    ts.trust(str(repo))
    assert ts.is_trusted(str(repo))

    # Active runs block revoke
    stopped_runs = []
    ts.set_run_control(
        active_runs_in=lambda p: ["run-123", "run-456"] if path_key(p) == path_key(str(repo)) else [],
        stop_run=lambda rid: stopped_runs.append(rid) or {"stopped": rid},
    )

    res_blocked = ts.revoke(str(repo), force=False)
    assert "refused" in res_blocked
    assert res_blocked.get("active_runs") == ["run-123", "run-456"]
    assert "run(s) run-123, run-456 active in" in res_blocked["refused"]
    assert ts.is_trusted(str(repo))
    assert stopped_runs == []

    # Failed write stops nothing
    monkeypatch.setattr("src.orchestration.target.update_file", lambda *a, **kw: "failed to write settings")
    res_write_failed = ts.revoke(str(repo), force=True)
    assert res_write_failed == {"refused": "failed to write settings"}
    assert ts.is_trusted(str(repo))
    assert stopped_runs == []
    monkeypatch.undo()

    # Forced revoke: state is already changed when stop_run is called, and is_trusted works from another thread
    state_in_stop: list[bool] = []
    thread_trusted: list[bool] = []

    def fake_stop(rid: str):
        stopped_runs.append(rid)
        state_in_stop.append(ts.is_trusted(str(repo)))
        # Call is_trusted from another thread to ensure no lock deadlock
        import threading
        t = threading.Thread(target=lambda: thread_trusted.append(ts.is_trusted(str(repo))))
        t.start()
        t.join(timeout=2.0)
        return {"stopped": rid}

    ts.set_run_control(
        active_runs_in=lambda p: ["run-123", "run-456"] if path_key(p) == path_key(str(repo)) else [],
        stop_run=fake_stop,
    )

    res_forced = ts.revoke(str(repo), force=True)
    assert res_forced == {"revoked": os.path.realpath(str(repo))}
    assert not ts.is_trusted(str(repo))
    assert stopped_runs == ["run-123", "run-456"]
    assert state_in_stop == [False, False]
    assert thread_trusted == [False, False]

    # Refused stop and raising stop land in stop_failed
    ts.trust(str(repo))
    assert ts.is_trusted(str(repo))

    def failing_stop(rid: str):
        if rid == "run-1":
            return {"refused": "run is busy"}
        raise RuntimeError("boom")

    ts.set_run_control(
        active_runs_in=lambda p: ["run-1", "run-2"] if path_key(p) == path_key(str(repo)) else [],
        stop_run=failing_stop,
    )
    res_stop_failed = ts.revoke(str(repo), force=True)
    assert res_stop_failed.get("revoked") == os.path.realpath(str(repo))
    assert res_stop_failed.get("stop_failed") == {
        "run-1": "run is busy",
        "run-2": "boom",
    }
    assert not ts.is_trusted(str(repo))


def test_target_state_switch_refused_when_locked(tmp_path):
    """switch is refused when source == 'launch'."""
    settings_file = str(tmp_path / "settings.json")
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg, launch_target=str(repo1))

    res = ts.switch(str(repo2))
    assert "refused" in res
    assert "target was set at launch" in res["refused"]
    assert path_key(ts.path) == path_key(str(repo1))


def test_target_state_switch_accepts_any_folder_and_refuses_invalid_or_roots(tmp_path):
    """switch accepts any folder (plain folder, subfolder, repo) and refuses non-existent or drive root."""
    settings_file = str(tmp_path / "settings.json")
    repo = make_git_repo(tmp_path / "repo")
    sub = repo / "sub"
    sub.mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()

    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg)

    # Plain folder succeeds
    res_plain = ts.switch(str(plain))
    assert res_plain == {"switched": os.path.realpath(str(plain))}
    assert path_key(ts.path) == path_key(str(plain))

    # Subfolder succeeds
    res_sub = ts.switch(str(sub))
    assert res_sub == {"switched": os.path.realpath(str(sub))}
    assert path_key(ts.path) == path_key(str(sub))

    # Repo succeeds
    res_repo = ts.switch(str(repo))
    assert res_repo == {"switched": os.path.realpath(str(repo))}
    assert path_key(ts.path) == path_key(str(repo))

    # Non-existent folder refused
    nonexistent = tmp_path / "does_not_exist"
    res_nonexistent = ts.switch(str(nonexistent))
    assert "refused" in res_nonexistent
    assert "doesn't exist or isn't a folder" in res_nonexistent["refused"]

    # Drive root refused via check_root
    drive_root = os.path.splitdrive(str(tmp_path))[0] + "\\"
    res_root = ts.switch(drive_root)
    assert "refused" in res_root
    assert "it is a drive root" in res_root["refused"]


def test_target_state_switch_same_target_no_op(tmp_path):
    """Switching to current target changes nothing and calls no listeners."""
    settings_file = str(tmp_path / "settings.json")
    repo = make_git_repo(tmp_path / "repo")
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg, cwd_repo=lambda: str(repo))

    calls = []
    ts.add_listener(lambda old, new: calls.append((old, new)))

    res = ts.switch(str(repo))
    assert res == {"switched": os.path.realpath(str(repo))}
    assert calls == []


def test_target_state_switch_live_run_and_force(tmp_path, monkeypatch):
    """switch handles live run in current target, blocking unless forced, reporting stop failures and write failures."""
    settings_file = str(tmp_path / "settings.json")
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg, cwd_repo=lambda: str(repo1))

    stopped_runs = []
    ts.set_run_control(
        active_runs_in=lambda p: ["live-run-1", "live-run-2"] if path_key(p) == path_key(str(repo1)) else [],
        stop_run=lambda rid: stopped_runs.append(rid) or {"stopped": rid},
    )

    # Blocked switch
    res = ts.switch(str(repo2), force=False)
    assert "refused" in res
    assert res.get("active_runs") == ["live-run-1", "live-run-2"]
    assert "run(s) live-run-1, live-run-2 active in" in res["refused"]
    assert path_key(ts.path) == path_key(str(repo1))
    assert stopped_runs == []

    # Failed write stops nothing
    monkeypatch.setattr("src.orchestration.target.update_file", lambda *a, **kw: "failed to write settings")
    res_write_failed = ts.switch(str(repo2), force=True)
    assert res_write_failed == {"refused": "failed to write settings"}
    assert path_key(ts.path) == path_key(str(repo1))
    assert stopped_runs == []
    monkeypatch.undo()

    # Forced switch: state is already changed when stop_run is called; listeners run after stops
    events: list[str] = []

    def instrumented_stop(rid: str):
        stopped_runs.append(rid)
        # target is already switched
        if path_key(ts.path) == path_key(str(repo2)):
            events.append(f"stop:{rid}:switched")
        import threading
        t = threading.Thread(target=lambda: events.append(f"thread:{ts.is_trusted(str(repo1))}"))
        t.start()
        t.join(timeout=2.0)
        return {"stopped": rid}

    ts.set_run_control(
        active_runs_in=lambda p: ["live-run-1", "live-run-2"] if path_key(p) == path_key(str(repo1)) else [],
        stop_run=instrumented_stop,
    )
    ts.add_listener(lambda old, new: events.append(f"listener:{old}->{new}"))

    res_forced = ts.switch(str(repo2), force=True)
    assert res_forced == {"switched": os.path.realpath(str(repo2))}
    assert path_key(ts.path) == path_key(str(repo2))
    assert path_key(cfg.target_repo) == path_key(str(repo2))
    assert stopped_runs == ["live-run-1", "live-run-2"]
    # Check stops occurred before listener
    assert events[0] == "stop:live-run-1:switched"
    assert events[1] == "thread:False"
    assert events[2] == "stop:live-run-2:switched"
    assert events[3] == "thread:False"
    assert events[4].startswith("listener:")

    # Refused stop and raising stop land in stop_failed
    repo3 = make_git_repo(tmp_path / "repo3")
    def failing_stop(rid: str):
        if rid == "live-1":
            return {"refused": "cannot stop"}
        raise RuntimeError("crashed")

    ts.set_run_control(
        active_runs_in=lambda p: ["live-1", "live-2"] if path_key(p) == path_key(str(repo2)) else [],
        stop_run=failing_stop,
    )
    res_failing = ts.switch(str(repo3), force=True)
    assert res_failing.get("switched") == os.path.realpath(str(repo3))
    assert res_failing.get("stop_failed") == {
        "live-1": "cannot stop",
        "live-2": "crashed",
    }


def test_target_state_switch_listeners_and_recent_capping(tmp_path):
    """switch invokes listeners outside lock, updates recent order, deduplicates, and caps at MAX_RECENT."""
    settings_file = str(tmp_path / "settings.json")
    repo_init = make_git_repo(tmp_path / "repo_init")
    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg, cwd_repo=lambda: str(repo_init))

    calls = []
    ts.add_listener(lambda old, new: calls.append((old, new)))

    repos = [make_git_repo(tmp_path / f"repo_{i}") for i in range(12)]
    for r in repos:
        res = ts.switch(str(r))
        assert res == {"switched": os.path.realpath(str(r))}

    # Listeners called for every switch
    assert len(calls) == 12
    assert calls[-1] == (os.path.realpath(str(repos[-2])), os.path.realpath(str(repos[-1])))

    # Recent list capped at MAX_RECENT (10)
    assert len(ts.recent) == MAX_RECENT
    assert path_key(ts.recent[0]) == path_key(str(repos[-1]))

    # Switching to an earlier repo moves it to front without duplicates
    target_earlier = str(repos[5])
    ts.switch(target_earlier)
    assert len(ts.recent) == MAX_RECENT
    assert path_key(ts.recent[0]) == path_key(target_earlier)
    # Check no duplicates
    keys = [path_key(r) for r in ts.recent]
    assert len(keys) == len(set(keys))


def test_target_state_persistence_across_instances(tmp_path):
    """Everything (trusted, target, recent) survives creating a new TargetState on the same file (#056 AC #6)."""
    settings_file = str(tmp_path / "settings.json")
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")

    cfg1 = OrchestrationConfig()
    ts1 = TargetState(settings_file=settings_file, config=cfg1, cwd_repo=lambda: str(repo1))
    ts1.trust(str(repo1), verify="pytest -q")
    ts1.trust(str(repo2), verify=None)
    ts1.switch(str(repo2))

    # New instance loading the same file
    cfg2 = OrchestrationConfig()
    ts2 = TargetState(settings_file=settings_file, config=cfg2, cwd_repo=lambda: None)

    assert ts2.source == "settings"
    assert path_key(ts2.path) == path_key(str(repo2))
    assert path_key(cfg2.target_repo) == path_key(str(repo2))
    assert ts2.is_trusted(str(repo1))
    assert ts2.is_trusted(str(repo2))
    assert ts2.trusted_entry(str(repo1)).verify == "pytest -q"
    assert ts2.trusted_entry(str(repo2)).verify is None
    assert path_key(ts2.recent[0]) == path_key(str(repo2))


def test_target_state_migrate_from_ledger(tmp_path):
    """migrate_from_ledger trusts passing repos once, skips invalid, writes marker, and stops second call."""
    settings_file = str(tmp_path / "settings.json")
    repo_pass1 = make_git_repo(tmp_path / "repo_pass1")
    repo_pass2 = make_git_repo(tmp_path / "repo_pass2")
    repo_fail = tmp_path / "not_a_repo"
    repo_fail.mkdir()

    cfg = OrchestrationConfig(verify_command="python -m pytest -q")
    ts = TargetState(settings_file=settings_file, config=cfg)

    repos_to_migrate = [str(repo_pass1), str(repo_fail), str(repo_pass2)]
    trusted = ts.migrate_from_ledger(repos_to_migrate)

    assert len(trusted) == 2
    assert path_key(trusted[0]) == path_key(str(repo_pass1))
    assert path_key(trusted[1]) == path_key(str(repo_pass2))

    assert ts.is_trusted(str(repo_pass1))
    assert ts.is_trusted(str(repo_pass2))
    assert not ts.is_trusted(str(repo_fail))
    assert ts.trusted_entry(str(repo_pass1)).verify == "python -m pytest -q"

    # Verify marker in file
    loaded = load(settings_file)
    assert "migrations" in loaded.extra
    assert "trust_from_ledger" in loaded.extra["migrations"]

    # Second call returns empty list immediately
    repo_pass3 = make_git_repo(tmp_path / "repo_pass3")
    trusted_second = ts.migrate_from_ledger([str(repo_pass3)])
    assert trusted_second == []
    assert not ts.is_trusted(str(repo_pass3))

def test_migrate_from_ledger_with_callable_only_invoked_when_marker_missing(tmp_path):
    """migrate_from_ledger with callable only invokes it if trust_from_ledger marker is missing."""
    settings_file = str(tmp_path / "settings.json")
    repo = make_git_repo(tmp_path / "my_repo")
    cfg = OrchestrationConfig()

    calls = []

    def get_repos():
        calls.append("called")
        return [str(repo)]

    # 1. Without marker: callable is called once and trusts the repo
    ts = TargetState(settings_file=settings_file, config=cfg)
    trusted = ts.migrate_from_ledger(get_repos)
    assert len(calls) == 1
    assert len(trusted) == 1
    assert path_key(trusted[0]) == path_key(str(repo))
    assert ts.is_trusted(str(repo))

    # Verify marker is now written to settings.json
    loaded = load(settings_file)
    assert "migrations" in loaded.extra
    assert "trust_from_ledger" in loaded.extra["migrations"]

    # 2. With marker present: callable is NEVER called on subsequent TargetState instance or second call
    def forbidden_callable():
        raise AssertionError("callable must not be called when marker is present")

    ts2 = TargetState(settings_file=settings_file, config=cfg)
    trusted_second = ts2.migrate_from_ledger(forbidden_callable)
    assert trusted_second == []


def test_no_agent_access_to_trust_or_target_tools():
    """Decision 9: no agent tool or bridge endpoint exposes target switching, trust, or revoke."""
    import queue
    from src.orchestration import tool_specs
    from src.orchestration import mcp_tools
    from src import bridge

    forbidden = ("trust", "revoke", "switch_target", "add_ignore")

    for spec in tool_specs.TOOL_SPECS:
        for term in forbidden:
            assert term not in spec.name.lower(), f"Tool {spec.name} contains {term}"
    for tool_name in tool_specs.ORCHESTRATOR_TOOLS + tool_specs.WORKER_TOOLS:
        for term in forbidden:
            assert term not in tool_name.lower(), f"Tool {tool_name} contains {term}"

    for name in dir(mcp_tools):
        if name.startswith("_") and callable(getattr(mcp_tools, name)):
            for term in forbidden:
                assert term not in name.lower(), f"Handler {name} contains {term}"

    app = bridge.create_bridge_app(queue.Queue(), tools=object(), middleman_tools=object())
    for route in app.routes:
        path = getattr(route, "path", "")
        for term in ("trust", "target"):
            assert term not in path.lower(), f"Bridge route {path} contains {term}"


def test_add_ignore_lines(tmp_path):
    """add_ignore_lines creates exclude file, appends lines, is idempotent, handles worktrees and missing newlines."""
    repo = make_git_repo(tmp_path / "repo", gitignore_lines=())
    # Before adding ignore lines, check_for_trust reports both missing
    rep_before = check_for_trust(str(repo))
    assert "__pycache__/" in rep_before.gitignore_missing
    assert ".pytest_cache/" in rep_before.gitignore_missing

    # Adding ignore lines creates file and appends
    res = add_ignore_lines(str(repo), ["__pycache__/", ".pytest_cache/"])
    assert res is None

    exclude_file = repo / ".git" / "info" / "exclude"
    assert exclude_file.exists()
    content = exclude_file.read_text(encoding="utf-8")
    assert "__pycache__/" in content
    assert ".pytest_cache/" in content

    # Second call is idempotent (no duplicates added)
    res2 = add_ignore_lines(str(repo), ["__pycache__/", ".pytest_cache/"])
    assert res2 is None
    assert exclude_file.read_text(encoding="utf-8") == content

    # File with no final newline: appends newline first
    exclude_file.write_text("extra_pattern", encoding="utf-8")
    res3 = add_ignore_lines(str(repo), ["another_pattern/"])
    assert res3 is None
    new_content = exclude_file.read_text(encoding="utf-8")
    assert new_content == "extra_pattern\nanother_pattern/\n"

    # In a linked worktree
    wt_dir = tmp_path / "worktree"
    subprocess.run(["git", "worktree", "add", "-b", "wt-branch", str(wt_dir)], cwd=str(repo), check=True, capture_output=True)
    res_wt = add_ignore_lines(str(wt_dir), ["wt_pattern/"])
    assert res_wt is None
    assert "wt_pattern/\n" in exclude_file.read_text(encoding="utf-8")

    # check_for_trust reports nothing missing and git status is clean
    res_clean = add_ignore_lines(str(repo), ["__pycache__/", ".pytest_cache/"])
    assert res_clean is None
    rep_after = check_for_trust(str(repo))
    assert rep_after.gitignore_missing == ()
    status_proc = subprocess.run(["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True, check=True)
    assert status_proc.stdout.strip() == ""

    # Outside a git repo returns error text
    plain_dir = tmp_path / "plain_dir"
    plain_dir.mkdir()
    res_plain = add_ignore_lines(str(plain_dir), ["some_pattern"])
    assert isinstance(res_plain, str)
    assert "git repository" in res_plain

    # Non-UTF-8 bytes and line endings preserved (F4)
    before = b"# caf\xe9\r\nfoo/"
    exclude_file.write_bytes(before)
    assert add_ignore_lines(str(repo), ["__pycache__/"]) is None
    after = exclude_file.read_bytes()
    assert after == before + b"\n__pycache__/\n"
    assert add_ignore_lines(str(repo), ["foo/", "__pycache__/"]) is None
    assert exclude_file.read_bytes() == after


def test_folder_rows():
    """folder_rows returns current target first, then recent, then other trusted, deduplicating by path_key."""
    snap = {
        "path": "C:/Repo1",
        "source": "settings",
        "trusted": True,
        "recent": ["C:/repo2", "c:/repo1", "C:/Repo3"],
        "trusted_entries": [
            {"path": "c:/repo1"},
            {"path": "C:/Repo4"},
        ],
    }
    rows = folder_rows(snap)
    assert len(rows) == 4
    # Current first
    assert rows[0] == FolderRow(path="C:/Repo1", trusted=True, current=True)
    # Recent (deduped against current by path_key)
    assert rows[1] == FolderRow(path="C:/repo2", trusted=False, current=False)
    assert rows[2] == FolderRow(path="C:/Repo3", trusted=False, current=False)
    # Other trusted not in recent
    assert rows[3] == FolderRow(path="C:/Repo4", trusted=True, current=False)

    # No current target
    snap_no_curr = {
        "path": None,
        "source": "none",
        "trusted": False,
        "recent": ["C:/repo2"],
        "trusted_entries": [{"path": "C:/repo4"}],
    }
    rows_no_curr = folder_rows(snap_no_curr)
    assert len(rows_no_curr) == 2
    assert rows_no_curr[0] == FolderRow(path="C:/repo2", trusted=False, current=False)
    assert rows_no_curr[1] == FolderRow(path="C:/repo4", trusted=True, current=False)


def test_target_state_snapshot_exists(tmp_path):
    """F7: TargetState.snapshot includes boolean 'exists' reflecting whether target folder is a directory."""
    d = tmp_path / "target_folder"
    d.mkdir()
    settings_file = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=settings_file, config=OrchestrationConfig(), launch_target=str(d))
    assert ts.snapshot()["exists"] is True

    # Folder deleted
    d.rmdir()
    assert ts.snapshot()["exists"] is False

    # No target
    ts_none = TargetState(settings_file=settings_file, config=OrchestrationConfig())
    assert ts_none.snapshot()["exists"] is False


def test_verify_command_for(tmp_path):
    """verify_command_for returns configured verify, '' for verify=None, None for untrusted or empty path, case/separator-normalized."""
    settings_file = str(tmp_path / "settings.json")
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")
    repo3 = make_git_repo(tmp_path / "repo3")

    cfg = OrchestrationConfig()
    ts = TargetState(settings_file=settings_file, config=cfg)
    ts.trust(str(repo1), verify="pytest -q")
    ts.trust(str(repo2), verify=None)

    # with a command
    assert ts.verify_command_for(str(repo1)) == "pytest -q"
    # with verify=None -> ""
    assert ts.verify_command_for(str(repo2)) == ""
    # untrusted -> None
    assert ts.verify_command_for(str(repo3)) is None
    # None and "" paths -> None
    assert ts.verify_command_for(None) is None
    assert ts.verify_command_for("") is None
    assert ts.verify_command_for("   ") is None
    # the same folder in another case or with a trailing separator -> the same answer
    assert ts.verify_command_for(str(repo1).upper()) == "pytest -q"
    assert ts.verify_command_for(str(repo1) + os.sep) == "pytest -q"
    assert ts.verify_command_for(str(repo2).upper()) == ""
    assert ts.verify_command_for(str(repo2) + os.sep) == ""


def test_verify_command_for_after_migrate_from_ledger(tmp_path):
    """After migrate_from_ledger, a migrated folder's answer is config.verify_command (decision 5)."""
    settings_file = str(tmp_path / "settings.json")
    repo = make_git_repo(tmp_path / "repo")
    cfg = OrchestrationConfig(verify_command="python -m pytest -q")
    ts = TargetState(settings_file=settings_file, config=cfg)

    trusted = ts.migrate_from_ledger([str(repo)])
    assert len(trusted) == 1
    assert ts.verify_command_for(str(repo)) == "python -m pytest -q"
