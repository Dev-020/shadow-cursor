"""
Tests for SettingsWidget and TargetTrustPage (#056, #067 P3 S2).
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication

from src.config import OrchestrationConfig
from src.orchestration.target import TargetState, TrustReport, path_key
from src.settings_widget import SettingsWidget, TargetTrustPage


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def make_git_repo(
    root: Path,
    *,
    commit: bool = True,
    gitignore_lines: tuple[str, ...] | list[str] = ("__pycache__/", ".pytest_cache/"),
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
    if gitignore_lines:
        (root / ".gitignore").write_text("\n".join(gitignore_lines) + "\n", encoding="utf-8")
    if commit:
        (root / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial commit"], cwd=str(root), check=True, capture_output=True)
    return root


def test_settings_widget_demo_shows_one_line(app):
    """When target_state is None (demo mode), SettingsWidget shows the single unavailable notice."""
    w = SettingsWidget(target_state=None)
    try:
        page = w.target_trust_page
        assert hasattr(page, "unavailable_lbl")
        assert page.unavailable_lbl.text() == "Target & trust isn't available in this mode."
        assert not hasattr(page, "target_card")
    finally:
        w.close()


def test_target_row_states(app, tmp_path):
    """Verifies target row states: trusted, read-only, none, locked with appropriate words."""
    cfg = OrchestrationConfig()
    repo1 = make_git_repo(tmp_path / "repo1")

    # 1. Trusted
    sf1 = str(tmp_path / "settings_trusted.json")
    ts1 = TargetState(settings_file=sf1, config=cfg, cwd_repo=lambda: str(repo1))
    ts1.trust(str(repo1))
    w1 = SettingsWidget(target_state=ts1, runner=lambda fn: fn())
    try:
        p1 = w1.target_trust_page
        assert path_key(p1.target_path_lbl.text()) == path_key(str(repo1))
        assert p1.target_state_lbl.text() == "Trusted"
        assert p1.target_source_lbl.text() == "the working directory's repository"
        assert p1.trust_btn.isHidden()
        assert p1.locked_lbl.isHidden()
    finally:
        w1.close()

    # 2. Read-only
    sf2 = str(tmp_path / "settings_readonly.json")
    ts2 = TargetState(settings_file=sf2, config=cfg, cwd_repo=lambda: str(repo1))
    w2 = SettingsWidget(target_state=ts2, runner=lambda fn: fn())
    try:
        p2 = w2.target_trust_page
        assert p2.target_state_lbl.text() == "Read-only: hand-offs are refused until you trust it"
        assert not p2.trust_btn.isHidden()
        assert p2.trust_btn.text() == "Trust this folder…"
    finally:
        w2.close()

    # 3. None
    sf3 = str(tmp_path / "settings_none.json")
    ts3 = TargetState(settings_file=sf3, config=cfg)
    w3 = SettingsWidget(target_state=ts3, runner=lambda fn: fn())
    try:
        p3 = w3.target_trust_page
        assert p3.target_path_lbl.text() == "No target"
        assert p3.target_state_lbl.isHidden()
        assert p3.target_source_lbl.text() == "no target"
        assert p3.trust_btn.isHidden()
    finally:
        w3.close()

    # 4. Locked
    sf4 = str(tmp_path / "settings_locked.json")
    ts4 = TargetState(settings_file=sf4, config=cfg, launch_target=str(repo1))
    w4 = SettingsWidget(target_state=ts4, runner=lambda fn: fn())
    try:
        p4 = w4.target_trust_page
        assert not p4.locked_lbl.isHidden()
        assert "Set at launch, so it can't be switched here" in p4.locked_lbl.text()
        assert p4.target_source_lbl.text() == "set at launch"
    finally:
        w4.close()


def test_rows_and_buttons(app, tmp_path):
    """Rows for current, recent, and trusted folders, and the action buttons on each."""
    cfg = OrchestrationConfig()
    repo_curr = make_git_repo(tmp_path / "repo_curr")
    repo_recent = make_git_repo(tmp_path / "repo_recent")
    repo_trusted = make_git_repo(tmp_path / "repo_trusted")

    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg, cwd_repo=lambda: str(repo_curr))
    ts.trust(str(repo_curr))
    ts.trust(str(repo_trusted))
    ts.switch(str(repo_recent))
    ts.switch(str(repo_curr))

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        assert len(p.row_widgets) == 3

        # Row 0: current (repo_curr) - trusted
        r0 = p.row_widgets[0]
        assert path_key(r0.path) == path_key(str(repo_curr))
        assert r0.switch_btn is None  # no switch on current
        assert r0.review_btn is not None
        assert r0.revoke_btn is not None

        # Row 1: recent (repo_recent) - untrusted
        r1 = p.row_widgets[1]
        assert path_key(r1.path) == path_key(str(repo_recent))
        assert r1.switch_btn is not None
        assert r1.trust_btn is not None
        assert r1.revoke_btn is None

        # Row 2: trusted not in recent (repo_trusted) - trusted
        r2 = p.row_widgets[2]
        assert path_key(r2.path) == path_key(str(repo_trusted))
        assert r2.switch_btn is not None
        assert r2.review_btn is not None
        assert r2.revoke_btn is not None
    finally:
        w.close()


def test_switch_no_runs_and_with_active_runs_and_cancel(app, tmp_path):
    """Switch with no runs switches immediately; switch with active runs prompts confirm bar, cancel does nothing, confirm switches."""
    cfg = OrchestrationConfig()
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")

    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg, cwd_repo=lambda: str(repo1))
    ts.recent = [str(repo1), str(repo2)]

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        row_repo2 = next(r for r in p.row_widgets if path_key(r.path) == path_key(str(repo2)))

        # 1. Switch with no runs
        row_repo2.switch_btn.click()
        assert path_key(ts.path) == path_key(str(repo2))
        assert "Switched to" in p.status_lbl.text()
        assert p.confirm_bar.isHidden()

        # 2. Switch with active runs in repo2 -> prompts confirm bar
        stopped: list[str] = []
        ts.set_run_control(
            active_runs_in=lambda p_path: ["run-alpha", "run-beta"] if path_key(p_path) == path_key(str(repo2)) else [],
            stop_run=lambda rid: stopped.append(rid) or {"stopped": rid},
        )
        row_repo1 = next(r for r in p.row_widgets if path_key(r.path) == path_key(str(repo1)))
        row_repo1.switch_btn.click()

        assert not p.confirm_bar.isHidden()
        assert "This stops run-alpha, run-beta and everything they're doing." in p.confirm_msg_lbl.text()
        assert p.confirm_btn.text() == "Stop and switch"
        assert path_key(ts.path) == path_key(str(repo2))
        assert stopped == []

        # 3. Cancel changes nothing
        p.cancel_btn.click()
        assert p.confirm_bar.isHidden()
        assert path_key(ts.path) == path_key(str(repo2))
        assert stopped == []

        # 4. Click switch again and confirm -> stops runs and switches
        row_repo1.switch_btn.click()
        assert not p.confirm_bar.isHidden()
        p.confirm_btn.click()

        assert p.confirm_bar.isHidden()
        assert path_key(ts.path) == path_key(str(repo1))
        assert stopped == ["run-alpha", "run-beta"]
        assert "Switched to" in p.status_lbl.text()
    finally:
        w.close()


def test_revoke_no_runs_and_with_active_runs_and_stop_failed(app, tmp_path):
    """Revoke without runs revokes immediately; revoke with active runs confirms; stop_failed is shown."""
    cfg = OrchestrationConfig()
    repo1 = make_git_repo(tmp_path / "repo1")

    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg)
    ts.trust(str(repo1))

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        row = next(r for r in p.row_widgets if path_key(r.path) == path_key(str(repo1)))

        # 1. Revoke with no runs
        row.revoke_btn.click()
        assert not ts.is_trusted(str(repo1))
        assert "Trust removed from" in p.status_lbl.text()

        # 2. Trust again and revoke with active runs + stop_failed
        ts.trust(str(repo1))
        p.refresh()
        row = next(r for r in p.row_widgets if path_key(r.path) == path_key(str(repo1)))

        ts.set_run_control(
            active_runs_in=lambda p_path: ["run-1", "run-2"] if path_key(p_path) == path_key(str(repo1)) else [],
            stop_run=lambda rid: {"refused": "busy"} if rid == "run-1" else {"stopped": rid},
        )
        row.revoke_btn.click()
        assert not p.confirm_bar.isHidden()
        assert p.confirm_btn.text() == "Stop and revoke"

        p.confirm_btn.click()
        assert not ts.is_trusted(str(repo1))
        assert "Trust removed from" in p.status_lbl.text()
        assert "run-1 wasn't stopped: busy" in p.status_lbl.text()
    finally:
        w.close()


def test_every_switch_disabled_when_locked(app, tmp_path):
    """When locked, every Switch button is disabled, but Trust and Revoke are not."""
    cfg = OrchestrationConfig()
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")

    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg, launch_target=str(repo1))
    ts.trust(str(repo1))
    ts.trust(str(repo2))
    ts.recent.append(str(repo2))

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        row2 = next(r for r in p.row_widgets if path_key(r.path) == path_key(str(repo2)))
        assert row2.switch_btn.isEnabled() is False
        assert row2.review_btn.isEnabled() is True
        assert row2.revoke_btn.isEnabled() is True
    finally:
        w.close()


def test_browse_behavior(app, tmp_path):
    """Browse switches when unlocked, opens review when locked, and does nothing on empty."""
    cfg = OrchestrationConfig()
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")

    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg, cwd_repo=lambda: str(repo1))

    chosen_browse = str(repo2)
    w = SettingsWidget(target_state=ts, runner=lambda fn: fn(), browse=lambda: chosen_browse)
    try:
        p = w.target_trust_page
        # 1. Normal browse switches
        p.browse_btn.click()
        assert path_key(ts.path) == path_key(str(repo2))

        # 2. Empty browse does nothing
        chosen_browse = ""
        p.browse_btn.click()
        assert path_key(ts.path) == path_key(str(repo2))
    finally:
        w.close()

    # 3. Locked browse opens review view
    sf_locked = str(tmp_path / "settings_locked.json")
    ts_locked = TargetState(settings_file=sf_locked, config=cfg, launch_target=str(repo1))
    w_locked = SettingsWidget(target_state=ts_locked, runner=lambda fn: fn(), browse=lambda: str(repo2))
    try:
        p_locked = w_locked.target_trust_page
        p_locked.browse_btn.click()
        assert p_locked.view_stack.currentIndex() == 1
        assert p_locked.review_path_lbl.text() == str(repo2)

        # Back button returns to list view
        p_locked.back_btn.click()
        assert p_locked.view_stack.currentIndex() == 0
    finally:
        w_locked.close()


def test_runner_holds_call_disables_action_buttons(app, tmp_path):
    """With a runner that holds the call, action buttons are disabled until it finishes, and result arrives by signal."""
    cfg = OrchestrationConfig()
    repo1 = make_git_repo(tmp_path / "repo1")
    repo2 = make_git_repo(tmp_path / "repo2")

    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg, cwd_repo=lambda: str(repo1))
    ts.recent.append(str(repo2))

    held_tasks: list[Any] = []

    def holding_runner(fn):
        held_tasks.append(fn)

    w = SettingsWidget(target_state=ts, runner=holding_runner)
    try:
        p = w.target_trust_page
        row2 = next(r for r in p.row_widgets if path_key(r.path) == path_key(str(repo2)))

        assert p.browse_btn.isEnabled() is True
        assert row2.switch_btn.isEnabled() is True

        # Click switch -> task is held
        row2.switch_btn.click()
        assert len(held_tasks) == 1

        # Action buttons are now disabled while task is in flight
        assert p.browse_btn.isEnabled() is False
        assert row2.switch_btn.isEnabled() is False

        # Run the held task
        held_tasks.pop(0)()

        # Result arrives, buttons re-enabled
        assert p.browse_btn.isEnabled() is True
        assert path_key(ts.path) == path_key(str(repo2))
        assert "Switched to" in p.status_lbl.text()
    finally:
        w.close()


def test_review_refused_folder(app, tmp_path):
    """A refused folder (not a repository, subfolder naming parent, no commits) shows reason and confirm is disabled."""
    cfg = OrchestrationConfig()
    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg)
    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page

        # 1. Plain directory (not a git repo)
        plain = tmp_path / "plain_dir"
        plain.mkdir()
        p.show_review(str(plain))
        assert not p.review_refused_container.isHidden()
        assert p.review_passed_container.isHidden()
        assert "isn't a git repository" in p.refusal_lbl.text()
        assert p.review_confirm_btn.isEnabled() is False

        # 2. Subfolder naming parent repo
        repo = make_git_repo(tmp_path / "repo")
        sub = repo / "subfolder"
        sub.mkdir()
        p.show_review(str(sub))
        assert not p.review_refused_container.isHidden()
        assert "is inside the repository" in p.refusal_lbl.text()
        assert p.review_confirm_btn.isEnabled() is False

        # 3. No commits
        empty_repo = make_git_repo(tmp_path / "empty_repo", commit=False)
        p.show_review(str(empty_repo))
        assert not p.review_refused_container.isHidden()
        assert "no commits yet" in p.refusal_lbl.text()
        assert p.review_confirm_btn.isEnabled() is False
    finally:
        w.close()


def test_review_gitignore_missing_and_trust(app, tmp_path, monkeypatch):
    """Missing gitignore ticked adds exclude lines and trusts; unticked leaves untouched; failure prevents trust."""
    cfg = OrchestrationConfig()
    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg)
    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page

        # 1. Missing and ticked
        repo1 = make_git_repo(tmp_path / "repo1", gitignore_lines=())
        p.show_review(str(repo1))
        assert not p.ignore_container.isHidden()
        assert p.ignore_check.isChecked() is True
        assert p.review_confirm_btn.isEnabled() is True
        assert p.review_confirm_btn.text() == "Trust this folder"

        p.review_confirm_btn.click()
        assert ts.is_trusted(str(repo1))
        exclude1 = repo1 / ".git" / "info" / "exclude"
        assert exclude1.exists()
        content1 = exclude1.read_text(encoding="utf-8")
        assert "__pycache__/" in content1
        assert ".pytest_cache/" in content1
        assert p.view_stack.currentIndex() == 0  # returned to list view
        assert f"{os.path.realpath(str(repo1))} is trusted." in p.status_lbl.text()

        # 2. Unticked leaves exclude file untouched, still trusted
        repo2 = make_git_repo(tmp_path / "repo2", gitignore_lines=())
        exclude2 = repo2 / ".git" / "info" / "exclude"
        content_before2 = exclude2.read_text(encoding="utf-8") if exclude2.exists() else ""
        p.show_review(str(repo2))
        assert not p.ignore_container.isHidden()
        p.ignore_check.setChecked(False)
        p.review_confirm_btn.click()
        assert ts.is_trusted(str(repo2))
        content_after2 = exclude2.read_text(encoding="utf-8") if exclude2.exists() else ""
        assert content_after2 == content_before2
        assert "__pycache__/" not in content_after2
        assert p.view_stack.currentIndex() == 0

        # 3. add_ignore_lines fails: nothing is trusted, problem shows
        repo3 = make_git_repo(tmp_path / "repo3", gitignore_lines=())
        monkeypatch.setattr("src.settings_widget.add_ignore_lines", lambda path, lines: "exclude write error")
        p.show_review(str(repo3))
        p.review_confirm_btn.click()
        assert not ts.is_trusted(str(repo3))
        assert p.view_stack.currentIndex() == 0
        assert "exclude write error" in p.status_lbl.text()
    finally:
        w.close()


def test_review_instructions(app, tmp_path):
    """Instructions files listed; Open calls open_file; non-.md has Open disabled with tooltip."""
    cfg = OrchestrationConfig()
    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg)

    opened: list[str] = []
    repo = make_git_repo(tmp_path / "repo_inst", commit=False)
    (repo / "AGENTS.md").write_text("# Agents instructions\n", encoding="utf-8")
    (repo / "CLAUDE.md").write_text("# Claude instructions\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn(), open_file=lambda p: opened.append(p))
    try:
        p = w.target_trust_page
        p.show_review(str(repo))
        assert len(p.instruction_row_widgets) == 2

        # Both files listed and enabled
        row_agents = next(r for r in p.instruction_row_widgets if "AGENTS.md" in r.path)
        assert row_agents.open_btn.isEnabled() is True
        row_agents.open_btn.click()
        assert len(opened) == 1
        assert "AGENTS.md" in opened[0]

        # Non-.md file resolved path disables Open with tooltip
        fake_bin = str(repo / "not_markdown.exe")
        fake_report = TrustReport(path=str(repo), instructions=(fake_bin,))
        p._on_action_done("check_for_trust", str(repo), fake_report)
        assert len(p.instruction_row_widgets) == 1
        non_md_row = p.instruction_row_widgets[0]
        assert non_md_row.open_btn.isEnabled() is False
        assert "Not a Markdown file:" in non_md_row.open_btn.toolTip()
    finally:
        w.close()


def test_review_verify_prefill_and_persistence(app, tmp_path):
    """Verify prefilled from suggested, from existing on review, blank stored as None and persists."""
    cfg = OrchestrationConfig()
    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg)

    # Repo with test file -> suggested_verify present
    repo = make_git_repo(tmp_path / "repo_tests", commit=False)
    (repo / "test_something.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "tests"], cwd=str(repo), check=True, capture_output=True)

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        p.show_review(str(repo))

        # 1. Prefilled from suggested_verify
        assert p.current_report.suggested_verify is not None
        assert p.verify_edit.text() == p.current_report.suggested_verify

        # 2. Custom verify command saved
        p.verify_edit.setText("pytest -k unit")
        p.review_confirm_btn.click()
        assert ts.is_trusted(str(repo))
        assert ts.trusted_entry(str(repo)).verify == "pytest -k unit"

        # 3. Review prefilled from existing entry and shows 'Save'
        p.show_review(str(repo))
        assert p.verify_edit.text() == "pytest -k unit"
        assert p.review_confirm_btn.text() == "Save"

        # 4. Blank stored as None and survives new TargetState
        p.verify_edit.setText("   ")
        p.review_confirm_btn.click()
        assert ts.is_trusted(str(repo))
        assert ts.trusted_entry(str(repo)).verify is None

        ts_fresh = TargetState(settings_file=sf, config=cfg)
        assert ts_fresh.trusted_entry(str(repo)).verify is None
    finally:
        w.close()


def test_review_back_changes_nothing(app, tmp_path):
    """Back button in review view returns to list view without trusting or modifying excludes."""
    cfg = OrchestrationConfig()
    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg)
    repo = make_git_repo(tmp_path / "repo_back", gitignore_lines=())

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        p.show_review(str(repo))
        assert p.view_stack.currentIndex() == 1

        exclude_file = repo / ".git" / "info" / "exclude"
        content_before = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
        p.back_btn.click()
        assert p.view_stack.currentIndex() == 0
        assert not ts.is_trusted(str(repo))
        content_after = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
        assert content_after == content_before
        assert "__pycache__/" not in content_after
    finally:
        w.close()


def test_review_trusted_none_verify_stays_blank(app, tmp_path):
    """F3: Existing trusted repo with verify=None does not fall back to suggested_verify."""
    cfg = OrchestrationConfig()
    sf = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=sf, config=cfg)

    repo = make_git_repo(tmp_path / "repo_tests_none", commit=False)
    (repo / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "tests"], cwd=str(repo), check=True, capture_output=True)

    r = str(repo)
    ts.trust(r, verify=None)
    assert ts.trusted_entry(r).verify is None

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        p.show_review(r)
        assert p.verify_edit.text() == ""
        p.review_confirm_btn.click()
        assert ts.trusted_entry(r).verify is None
    finally:
        w.close()


def test_trust_btn_hidden_when_target_deleted(app, tmp_path):
    """F7: 'Trust this folder…' button is hidden when the target directory no longer exists."""
    target_dir = tmp_path / "vanished_repo"
    target_dir.mkdir()
    settings_file = str(tmp_path / "settings.json")
    ts = TargetState(settings_file=settings_file, config=OrchestrationConfig(), launch_target=str(target_dir))

    w = SettingsWidget(target_state=ts, runner=lambda fn: fn())
    try:
        p = w.target_trust_page
        assert not p.trust_btn.isHidden()

        # Delete directory and refresh
        target_dir.rmdir()
        p.refresh()
        assert p.trust_btn.isHidden()
    finally:
        w.close()


def test_settings_widget_draws_all_views(app, tmp_path):
    """F8: Drawing test calling grab() on all views (list, confirm bar, stop_failed, passed/refused review)."""
    repo_a = make_git_repo(tmp_path / "repo_a")
    repo_b = make_git_repo(tmp_path / "repo_b", gitignore_lines=())
    plain_dir = tmp_path / "not_a_repo"
    plain_dir.mkdir()

    cfg = OrchestrationConfig()
    sf = str(tmp_path / "settings.json")
    state = TargetState(settings_file=sf, config=cfg)
    state.switch(str(repo_b))
    state.switch(str(repo_a))
    state.trust(str(repo_a))

    stop_results = [{"refused": "stop_failed: process failed to terminate"}]

    def stop_fn(run_id):
        if stop_results:
            return stop_results.pop(0)
        return {"stopped": run_id}

    state.set_run_control(lambda q: ["run-1"] if q == str(repo_a) else [], stop_fn)

    w = SettingsWidget(target_state=state, runner=lambda fn: fn())
    try:
        w.resize(560, 760)
        page = w.target_trust_page

        # 1. List view grab
        w.grab()
        assert w.content_slot.isAncestorOf(page)
        assert page.width() > 400 and page.height() > 400

        # 2. Confirm bar showing
        page._on_switch_clicked(str(repo_b))
        assert not page.confirm_bar.isHidden()
        w.grab()

        # 3. After a stop_failed result
        page.confirm_bar_btn.click()
        app.processEvents()
        w.grab()

        # 4. Refused review view (directory is not a git repo)
        page.show_review(str(plain_dir))
        app.processEvents()
        assert page.view_stack.currentIndex() == 1
        assert not page.review_refused_container.isHidden()
        w.grab()

        # 5. Passed review view (repo_b is a git repo)
        page.show_review(str(repo_b))
        app.processEvents()
        assert page.view_stack.currentIndex() == 1
        assert not page.review_passed_container.isHidden()
        w.grab()
    finally:
        w.close()

# --------------------------------------------------------------------------------------------------
# Step S3: SettingsPage (Agents and Display) and SettingsWidget wiring (Decisions 9 & 10)
# --------------------------------------------------------------------------------------------------

from types import SimpleNamespace
from unittest.mock import MagicMock
from PyQt6.QtCore import QPoint
from PyQt6.QtGui import QShowEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
)
from src.settings_editor import PAGES, SettingsEditor

pytestmark = pytest.mark.medium


def make_fake_editor(tmp_path, locked=(), settings_data=None):
    import json
    settings_file = str(tmp_path / "settings.json")
    if settings_data is not None:
        with open(settings_file, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "settings": settings_data}, f)

    fake_engine = SimpleNamespace(
        claude_model="claude-sonnet-5-5",
        claude_effort="medium",
        agy_model="gemini-3.8-flash-medium",
        hermes_model="hermes-3-llama-3.1-8b",
        hermes_effort="off",
        pi_model="pi-model",
        pi_effort="off",
    )
    fake_mm = SimpleNamespace(
        enabled=True,
        engine="claude",
        claude_model="claude-sonnet-5-5",
        claude_effort="medium",
        agy_model="gemini-3.8-flash-medium",
        pi_model="pi-model",
        pi_thinking="off",
        frontline_auto_deeper=True,
        look_requires_toggle=True,
        idle_stop_sec=1800.0,
    )
    fake_orch = SimpleNamespace(
        orchestrator_engine="claude",
        orchestrator_claude_model="claude-sonnet-5-5",
        orchestrator_claude_effort="medium",
        orchestrator_agy_model="gemini-3.8-flash-medium",
        worker_claude_model="claude-sonnet-5-5",
        worker_claude_effort="medium",
        worker_agy_model="gemini-3.8-flash-medium",
    )
    fake_hud = SimpleNamespace(
        roll_up_after_sec=4.0,
        fade_after_sec=2.0,
        wake_hover_sec=0.5,
        answer_hold_sec=6.0,
        bar_alpha=0.95,
        panel_alpha=0.92,
    )
    fake_visual = SimpleNamespace(
        response_card_hold_sec=6.0,
        response_card_error_hold_sec=10.0,
    )

    targets = {
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL": (fake_engine, "claude_model"),
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT": (fake_engine, "claude_effort"),
        "SHADOW_CURSOR_FRONTLINE_AGY_MODEL": (fake_engine, "agy_model"),
        "SHADOW_CURSOR_HERMES_MODEL": (fake_engine, "hermes_model"),
        "SHADOW_CURSOR_HERMES_REASONING": (fake_engine, "hermes_effort"),
        "SHADOW_CURSOR_PI_MODEL": (fake_engine, "pi_model"),
        "SHADOW_CURSOR_PI_EFFORT": (fake_engine, "pi_effort"),
        "SHADOW_CURSOR_MIDDLEMAN_ENABLED": (fake_mm, "enabled"),
        "SHADOW_CURSOR_MIDDLEMAN_ENGINE": (fake_mm, "engine"),
        "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL": (fake_mm, "claude_model"),
        "SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT": (fake_mm, "claude_effort"),
        "SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL": (fake_mm, "agy_model"),
        "SHADOW_CURSOR_MIDDLEMAN_PI_MODEL": (fake_mm, "pi_model"),
        "SHADOW_CURSOR_MIDDLEMAN_PI_THINKING": (fake_mm, "pi_thinking"),
        "SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER": (fake_mm, "frontline_auto_deeper"),
        "SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA": (fake_mm, "look_requires_toggle"),
        "SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC": (fake_mm, "idle_stop_sec"),
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": (fake_orch, "orchestrator_engine"),
        "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL": (fake_orch, "orchestrator_claude_model"),
        "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_EFFORT": (fake_orch, "orchestrator_claude_effort"),
        "SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL": (fake_orch, "orchestrator_agy_model"),
        "SHADOW_CURSOR_WORKER_CLAUDE_MODEL": (fake_orch, "worker_claude_model"),
        "SHADOW_CURSOR_WORKER_CLAUDE_EFFORT": (fake_orch, "worker_claude_effort"),
        "SHADOW_CURSOR_WORKER_AGY_MODEL": (fake_orch, "worker_agy_model"),
        "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec"),
        "SHADOW_CURSOR_HUD_FADE_AFTER_SEC": (fake_hud, "fade_after_sec"),
        "SHADOW_CURSOR_HUD_WAKE_HOVER_SEC": (fake_hud, "wake_hover_sec"),
        "SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC": (fake_hud, "answer_hold_sec"),
        "SHADOW_CURSOR_HUD_BAR_OPACITY": (fake_hud, "bar_alpha"),
        "SHADOW_CURSOR_HUD_PANEL_OPACITY": (fake_hud, "panel_alpha"),
        "SHADOW_CURSOR_RESPONSE_HOLD_SEC": (fake_visual, "response_card_hold_sec"),
        "SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC": (fake_visual, "response_card_error_hold_sec"),
    }
    environ = {}
    editor = SettingsEditor(path=settings_file, locked=locked, environ=environ, targets=targets)
    return editor, SimpleNamespace(
        engine=fake_engine, mm=fake_mm, orch=fake_orch, hud=fake_hud, visual=fake_visual, environ=environ
    )


def test_settings_pages_sections_and_rows_order(app, tmp_path):
    """Each page (Agents, Display) shows one row per setting, in PAGES order, under its section header."""
    editor, _ = make_fake_editor(tmp_path)
    w = SettingsWidget(settings_editor=editor)
    try:
        # 1. Agents page
        agents_page = w.agents_page
        expected_agents_sections = PAGES[0][1]
        assert len(agents_page.section_headers) == len(expected_agents_sections)
        for idx, (sec_title, names) in enumerate(expected_agents_sections):
            assert agents_page.section_headers[idx].text() == sec_title

        expected_agents_names = [name for _, names in expected_agents_sections for name in names]
        actual_agents_names = [row_w.setting_name for row_w in agents_page.row_widgets]
        assert actual_agents_names == expected_agents_names

        # Check each row's components
        for row_w in agents_page.row_widgets:
            assert hasattr(row_w, "label_lbl")
            assert hasattr(row_w, "editor_widget")
            assert hasattr(row_w, "clear_btn")
            assert hasattr(row_w, "meta_lbl")
            assert row_w.setting_name in agents_page.rows_by_name

        # 2. Display page
        display_page = w.display_page
        expected_display_sections = PAGES[1][1]
        assert len(display_page.section_headers) == len(expected_display_sections)
        for idx, (sec_title, names) in enumerate(expected_display_sections):
            assert display_page.section_headers[idx].text() == sec_title

        expected_display_names = [name for _, names in expected_display_sections for name in names]
        actual_display_names = [row_w.setting_name for row_w in display_page.row_widgets]
        assert actual_display_names == expected_display_names
    finally:
        w.close()


def test_settings_page_editor_interactions_call_set_once(app, tmp_path):
    """Text edit + Enter/focus-out, combo change, checkbox toggle, and spin box editingFinished call set once."""
    editor, fake_targets = make_fake_editor(tmp_path)
    w = SettingsWidget(settings_editor=editor)
    try:
        # Wrap editor.set with a spy
        real_set = editor.set
        set_calls = []

        def spy_set(name, val):
            set_calls.append((name, val))
            return real_set(name, val)

        editor.set = spy_set

        # 1. Text edit + returnPressed / editingFinished
        agents_page = w.agents_page
        text_row = agents_page.rows_by_name["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"]
        text_edit = text_row.editor_widget
        assert isinstance(text_edit, QLineEdit)
        text_edit.setText("claude-sonnet-custom")
        text_edit.editingFinished.emit()

        assert len(set_calls) == 1
        assert set_calls[-1] == ("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL", "claude-sonnet-custom")
        assert "Frontline Claude model: saved" in agents_page.status_lbl.text()
        assert fake_targets.engine.claude_model == "claude-sonnet-custom"

        # Focus-out / second editingFinished without changes does not call set again
        text_edit.editingFinished.emit()
        text_edit.returnPressed.emit()
        assert len(set_calls) == 1

        # 2. Choice change (applies='restart' -> saved to file, status announces restart)
        combo_row = agents_page.rows_by_name["SHADOW_CURSOR_MIDDLEMAN_ENGINE"]
        combo = combo_row.editor_widget
        assert isinstance(combo, QComboBox)
        combo.setCurrentText("agy")
        assert len(set_calls) == 2
        assert set_calls[-1] == ("SHADOW_CURSOR_MIDDLEMAN_ENGINE", "agy")
        assert "Middle-man engine: saved. It applies after you restart Shadow Cursor." == agents_page.status_lbl.text()

        # 3. Flag toggle (applies='now' -> updates live target and announces now)
        flag_row = agents_page.rows_by_name["SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER"]
        check = flag_row.editor_widget
        assert isinstance(check, QCheckBox)
        check.setChecked(False)
        assert len(set_calls) == 3
        assert set_calls[-1] == ("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER", False)
        assert "Middle-man auto deeper: saved. It applies now." == agents_page.status_lbl.text()
        assert fake_targets.mm.frontline_auto_deeper is False

        # 4. Seconds spin box editingFinished
        display_page = w.display_page
        sec_row = display_page.rows_by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"]
        sec_spin = sec_row.editor_widget
        assert isinstance(sec_spin, QDoubleSpinBox)
        sec_spin.setValue(12.5)
        sec_spin.editingFinished.emit()
        assert len(set_calls) == 4
        assert set_calls[-1] == ("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 12.5)
        assert "HUD rolls up after (seconds): saved" in display_page.status_lbl.text()
        assert fake_targets.hud.roll_up_after_sec == 12.5

        # Focus out on spin without changes does not call set again
        sec_spin.editingFinished.emit()
        assert len(set_calls) == 4

        # 5. Fraction spin box editingFinished
        frac_row = display_page.rows_by_name["SHADOW_CURSOR_HUD_BAR_OPACITY"]
        frac_spin = frac_row.editor_widget
        assert isinstance(frac_spin, QDoubleSpinBox)
        frac_spin.setValue(0.75)
        frac_spin.editingFinished.emit()
        assert len(set_calls) == 5
        assert set_calls[-1] == ("SHADOW_CURSOR_HUD_BAR_OPACITY", 0.75)
        assert "HUD bar opacity: saved" in display_page.status_lbl.text()
        assert fake_targets.hud.bar_alpha == 0.75
    finally:
        w.close()


def test_settings_page_locked_row_is_disabled(app, tmp_path):
    """A locked row's editor is disabled and has the launch tooltip."""
    editor, _ = make_fake_editor(tmp_path, locked=["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"])
    w = SettingsWidget(settings_editor=editor)
    try:
        row_w = w.agents_page.rows_by_name["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"]
        assert not row_w.editor_widget.isEnabled()
        assert row_w.editor_widget.toolTip() == "Set at launch by a flag or the environment, so it can't be changed here."
        assert not row_w.clear_btn.isVisible()
        assert " · set at launch" in row_w.meta_lbl.text()

        # Non-locked row is enabled
        unlocked_w = w.agents_page.rows_by_name["SHADOW_CURSOR_FRONTLINE_AGY_MODEL"]
        assert unlocked_w.editor_widget.isEnabled()
        assert unlocked_w.editor_widget.toolTip() == ""
    finally:
        w.close()


def test_settings_page_refused_value_restores_editor_and_shows_error(app, tmp_path):
    """A refused value restores the editor to live value and shows refusal message on status line."""
    editor, _ = make_fake_editor(tmp_path)
    w = SettingsWidget(settings_editor=editor)
    try:
        page = w.agents_page
        row_w = page.rows_by_name["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"]
        edit = row_w.editor_widget
        old_val = edit.text()
        assert old_val == "claude-sonnet-5-5"

        # Type blank text (refused by check_value)
        edit.setText("   ")
        edit.editingFinished.emit()

        assert "between 1 and 200 characters" in page.status_lbl.text().lower()
        # Restored to old live value
        assert edit.text() == old_val
    finally:
        w.close()


def test_settings_page_clear_button(app, tmp_path):
    """Clear button shows only for settings.json row; clicking it calls editor.clear and updates status."""
    editor, _ = make_fake_editor(
        tmp_path,
        settings_data={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": 15.0},
    )
    w = SettingsWidget(settings_editor=editor)
    try:
        page = w.display_page
        row_w = page.rows_by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"]
        # In settings.json -> Clear button visible (not hidden)
        assert not row_w.clear_btn.isHidden()
        assert " · from settings.json" in row_w.meta_lbl.text()

        # Another row not in settings.json -> Clear button hidden
        default_row = page.rows_by_name["SHADOW_CURSOR_HUD_FADE_AFTER_SEC"]
        assert default_row.clear_btn.isHidden()
        assert " · default" in default_row.meta_lbl.text()

        # Click Clear
        row_w.clear_btn.click()

        assert page.status_lbl.text() == "HUD rolls up after (seconds): back to 4.0 s (the default). It applies now."
        assert row_w.editor_widget.value() == 4.0
        assert row_w.clear_btn.isHidden()
        assert " · default" in row_w.meta_lbl.text()
    finally:
        w.close()


def test_settings_page_no_editor_demo_mode(app):
    """With no editor (settings_editor=None), each page shows only its unavailable sentence."""
    w = SettingsWidget(settings_editor=None)
    try:
        # Agents page
        assert hasattr(w.agents_page, "unavailable_lbl")
        assert w.agents_page.unavailable_lbl.text() == "Agents isn't available in this mode."
        assert not hasattr(w.agents_page, "scroll_area")
        assert not hasattr(w.agents_page, "status_lbl")

        # Display page
        assert hasattr(w.display_page, "unavailable_lbl")
        assert w.display_page.unavailable_lbl.text() == "Display isn't available in this mode."
        assert not hasattr(w.display_page, "scroll_area")
        assert not hasattr(w.display_page, "status_lbl")

        # Refresh is safe no-op
        w.agents_page.refresh()
        w.display_page.refresh()
    finally:
        w.close()


def test_settings_page_show_event_refreshes_live_values(app, tmp_path):
    """On showEvent, the widget refreshes the shown page's values from editor.rows."""
    editor, targets = make_fake_editor(tmp_path)
    w = SettingsWidget(settings_editor=editor)
    try:
        display_page = w.display_page
        row_w = display_page.rows_by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"]
        assert row_w.editor_widget.value() == 4.0

        # Change target object directly (e.g. from outside while widget was hidden)
        targets.hud.roll_up_after_sec = 24.0

        # Trigger showEvent
        w.showEvent(QShowEvent())

        assert row_w.editor_widget.value() == 24.0
    finally:
        w.close()


def test_settings_drawing_offscreen_420x600(app, tmp_path):
    """Decision 9/S3: The widget at 420x600 offscreen with grab().

    Checks scroll content non-zero height, every editor visible and within width,
    and no label has its own box.
    """
    repo = make_git_repo(tmp_path / "repo")
    editor, _ = make_fake_editor(tmp_path, locked=["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"])
    ts = TargetState(settings_file=str(tmp_path / "settings.json"), config=OrchestrationConfig(), cwd_repo=lambda: str(repo))
    w = SettingsWidget(target_state=ts, settings_editor=editor)
    try:
        w.resize(420, 600)
        w.show()
        app.processEvents()

        # 1. Target & trust page (tab 0)
        w.page_stack.setCurrentIndex(0)
        app.processEvents()
        w.grab()
        assert w.target_trust_page.scroll_area.widget().height() > 0

        # Check labels have NoFrame and no border
        for lbl in w.target_trust_page.findChildren(QLabel):
            assert lbl.frameShape() == QFrame.Shape.NoFrame
            sheet = lbl.styleSheet().lower()
            assert "border:" not in sheet or "border: none" in sheet or "border: 0" in sheet

        # 2. Agents page (tab 1)
        w.page_stack.setCurrentIndex(1)
        w.agents_page.refresh()
        app.processEvents()
        w.grab()
        assert w.agents_page.scroll_area.widget().height() > 0

        for row_w in w.agents_page.row_widgets:
            ed = row_w.editor_widget
            assert ed.isVisible()
            pt = ed.mapTo(w, QPoint(0, 0))
            assert 0 <= pt.x(), f"{row_w.setting_name} editor_x {pt.x()} < 0"
            assert pt.x() + ed.width() <= w.width(), (
                f"{row_w.setting_name} editor right edge {pt.x() + ed.width()} > {w.width()}"
            )

        for lbl in w.agents_page.findChildren(QLabel):
            assert lbl.frameShape() == QFrame.Shape.NoFrame
            sheet = lbl.styleSheet().lower()
            assert "border:" not in sheet or "border: none" in sheet or "border: 0" in sheet

        # 3. Display page (tab 2)
        w.page_stack.setCurrentIndex(2)
        w.display_page.refresh()
        app.processEvents()
        w.grab()
        assert w.display_page.scroll_area.widget().height() > 0

        for row_w in w.display_page.row_widgets:
            ed = row_w.editor_widget
            assert ed.isVisible()
            pt = ed.mapTo(w, QPoint(0, 0))
            assert 0 <= pt.x(), f"{row_w.setting_name} editor_x {pt.x()} < 0"
            assert pt.x() + ed.width() <= w.width(), (
                f"{row_w.setting_name} editor right edge {pt.x() + ed.width()} > {w.width()}"
            )

        for lbl in w.display_page.findChildren(QLabel):
            assert lbl.frameShape() == QFrame.Shape.NoFrame
            sheet = lbl.styleSheet().lower()
            assert "border:" not in sheet or "border: none" in sheet or "border: 0" in sheet
    finally:
        w.close()


def test_settings_page_checkbox_indicator_draws_off_and_on(app, tmp_path):
    """F2: QCheckBox indicators in SettingsPage draw in both off and on states with custom styles.

    The indicator area differs from the page background in both states, off and on differ
    from each other (including white tick pixels on #9184d9 when checked), and the indicator
    still draws without error when check.svg is missing.
    """
    import src.settings_widget
    editor, _ = make_fake_editor(tmp_path)
    ts = TargetState(settings_file=editor.path, config=OrchestrationConfig())
    w = SettingsWidget(target_state=ts, settings_editor=editor)
    try:
        w.resize(420, 600)
        w.show()
        app.processEvents()

        w.page_stack.setCurrentIndex(1)  # Agents page
        w.agents_page.refresh()
        app.processEvents()

        flag_row = next(r for r in w.agents_page.row_widgets if r.setting_name == "SHADOW_CURSOR_MIDDLEMAN_ENABLED")
        cb = flag_row.editor_widget
        assert isinstance(cb, QCheckBox)

        # 1. Off state
        cb.blockSignals(True)
        cb.setChecked(False)
        app.processEvents()
        img_off = cb.grab().toImage()
        assert img_off.width() > 0 and img_off.height() > 0

        px_off = [
            img_off.pixelColor(x, y)
            for x in range(img_off.width())
            for y in range(img_off.height())
            if img_off.pixelColor(x, y).alpha() > 0
        ]
        assert len(px_off) > 0, "Off indicator should have visible pixels (border/fill)"

        row_img_off = flag_row.grab().toImage()
        bg_color = row_img_off.pixelColor(0, 0)
        cb_pos = cb.mapTo(flag_row, QPoint(0, 0))
        indicator_colors_off = [
            row_img_off.pixelColor(cb_pos.x() + x, cb_pos.y() + y)
            for x in range(14)
            for y in range(14)
        ]
        assert any(c != bg_color for c in indicator_colors_off), "Off indicator should differ from row background"

        # 2. On state
        cb.setChecked(True)
        app.processEvents()
        img_on = cb.grab().toImage()
        cb.blockSignals(False)

        px_on_names = [
            img_on.pixelColor(x, y).name()
            for x in range(img_on.width())
            for y in range(img_on.height())
            if img_on.pixelColor(x, y).alpha() > 0
        ]
        assert "#9184d9" in px_on_names, "Checked indicator should have #9184d9 background"
        assert "#ffffff" in px_on_names, "Checked indicator should render white tick SVG"

        diff_count = sum(
            img_off.pixelColor(x, y) != img_on.pixelColor(x, y)
            for x in range(img_off.width())
            for y in range(img_off.height())
        )
        assert diff_count > 0, "Off and on indicator images should differ"

        row_img_on = flag_row.grab().toImage()
        indicator_colors_on = [
            row_img_on.pixelColor(cb_pos.x() + x, cb_pos.y() + y)
            for x in range(14)
            for y in range(14)
        ]
        assert any(c != bg_color for c in indicator_colors_on), "On indicator should differ from row background"

        # 3. Missing check.svg: indicator still draws without error
        svg_file = Path(src.settings_widget.__file__).resolve().parent / "ui_assets" / "check.svg"
        bak_file = svg_file.with_suffix(".svg.bak")
        svg_file.rename(bak_file)
        try:
            w.agents_page.refresh()
            app.processEvents()
            flag_row2 = next(r for r in w.agents_page.row_widgets if r.setting_name == "SHADOW_CURSOR_MIDDLEMAN_ENABLED")
            cb2 = flag_row2.editor_widget
            cb2.setChecked(True)
            app.processEvents()
            img_missing = cb2.grab().toImage()
            px_missing = [
                img_missing.pixelColor(x, y).name()
                for x in range(img_missing.width())
                for y in range(img_missing.height())
                if img_missing.pixelColor(x, y).alpha() > 0
            ]
            assert "#9184d9" in px_missing
        finally:
            if bak_file.exists():
                bak_file.rename(svg_file)
    finally:
        w.close()


def test_unfocused_spin_and_combo_ignore_wheel_event(app, tmp_path):
    """F3: Unfocused QDoubleSpinBox and QComboBox ignore QWheelEvent and leave values unchanged."""
    from PyQt6.QtCore import QCoreApplication, QPointF, Qt
    from PyQt6.QtGui import QWheelEvent

    editor, _ = make_fake_editor(tmp_path)
    ts = TargetState(settings_file=editor.path, config=OrchestrationConfig())
    w = SettingsWidget(target_state=ts, settings_editor=editor)
    try:
        w.resize(420, 600)
        w.show()
        app.processEvents()

        # Agents page has combo boxes (e.g. orchestrator engine)
        w.page_stack.setCurrentIndex(1)
        w.agents_page.refresh()
        app.processEvents()

        # 1. Test QComboBox
        combo_row = next(r for r in w.agents_page.row_widgets if r.setting_name == "SHADOW_CURSOR_ORCHESTRATOR_ENGINE")
        combo = combo_row.editor_widget
        assert isinstance(combo, QComboBox)
        assert combo.focusPolicy() == Qt.FocusPolicy.StrongFocus
        combo.clearFocus()
        assert not combo.hasFocus()

        initial_combo_text = combo.currentText()
        wheel_ev1 = QWheelEvent(
            QPointF(10, 10),
            QPointF(10, 10),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate,
            False,
        )
        wheel_ev1.accept()
        QCoreApplication.sendEvent(combo, wheel_ev1)
        assert not wheel_ev1.isAccepted(), "Wheel event on unfocused QComboBox should be ignored"
        assert combo.currentText() == initial_combo_text, "Unfocused QComboBox value must remain unchanged"

        # 2. Test QDoubleSpinBox on Display page (e.g. SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC)
        w.page_stack.setCurrentIndex(2)  # Display page
        w.display_page.refresh()
        app.processEvents()

        spin_row = next(r for r in w.display_page.row_widgets if r.setting_name == "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
        spin = spin_row.editor_widget
        assert isinstance(spin, QDoubleSpinBox)
        assert spin.focusPolicy() == Qt.FocusPolicy.StrongFocus
        spin.clearFocus()
        assert not spin.hasFocus()

        initial_spin_val = spin.value()
        wheel_ev2 = QWheelEvent(
            QPointF(10, 10),
            QPointF(10, 10),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate,
            False,
        )
        wheel_ev2.accept()
        QCoreApplication.sendEvent(spin, wheel_ev2)
        assert not wheel_ev2.isAccepted(), "Wheel event on unfocused QDoubleSpinBox should be ignored"
        assert spin.value() == initial_spin_val, "Unfocused QDoubleSpinBox value must remain unchanged"
    finally:
        w.close()


def test_spin_box_debounces_save_and_editing_finished_saves_immediately(app, tmp_path, monkeypatch):
    """F3: Spin box saves 500 ms after value stops changing, restarts on each change, and editingFinished saves immediately."""
    editor, _ = make_fake_editor(tmp_path)
    ts = TargetState(settings_file=editor.path, config=OrchestrationConfig())
    w = SettingsWidget(target_state=ts, settings_editor=editor)
    try:
        w.resize(420, 600)
        w.show()
        app.processEvents()

        w.page_stack.setCurrentIndex(2)  # Display page
        w.display_page.refresh()
        app.processEvents()

        spin_row = next(r for r in w.display_page.row_widgets if r.setting_name == "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
        spin = spin_row.editor_widget
        assert isinstance(spin, QDoubleSpinBox)
        timer = spin_row.spin_timer
        assert timer.isSingleShot()
        assert timer.interval() == 500

        # Track calls to editor.set
        set_calls = []
        original_set = editor.set
        def record_set(name, val):
            set_calls.append((name, val))
            return original_set(name, val)
        monkeypatch.setattr(editor, "set", record_set)

        # 1. Changing spin value does NOT save immediately; timer is started
        spin.setValue(8.5)
        app.processEvents()
        assert len(set_calls) == 0, "Spin box must not save immediately on valueChanged"
        assert timer.isActive(), "500ms timer should be running"

        # 2. Another change before timer fires restarts the timer
        spin.setValue(9.0)
        app.processEvents()
        assert len(set_calls) == 0, "Spin box must not save yet after second change"
        assert timer.isActive(), "Timer should still be running (restarted)"

        # 3. Once timer fires, saves once with the final value
        timer.timeout.emit()
        app.processEvents()
        assert len(set_calls) == 1, "Timer timeout should save once"
        assert set_calls[0] == ("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 9.0)
        assert not timer.isActive()

        # 4. Now test editingFinished: saves immediately, stops timer, and timer doesn't save again
        set_calls.clear()
        spin.setValue(12.0)
        assert timer.isActive()
        spin.editingFinished.emit()
        app.processEvents()
        assert len(set_calls) == 1, "editingFinished should save immediately"
        assert set_calls[0] == ("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 12.0)
        assert not timer.isActive(), "editingFinished must stop the timer"

        # If timeout slot were called after editingFinished, value matches live so does nothing
        w.display_page._on_spin_timer_timeout("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", spin)
        assert len(set_calls) == 1, "Timer must not save a second time after editingFinished"
    finally:
        w.close()


def test_settings_controls_have_focus_and_disabled_styles_and_render(app, tmp_path):
    """#136 step C: every control kind has hover/pressed/focus/disabled token styles and visibly differs when disabled or focused."""
    from src.theme import (
        COLOR_FOCUS_RING,
        COLOR_STATUS_ALERT_TINT_STRONG,
        COMPONENT_INPUT_BORDER_FOCUS,
        COMPONENT_SCROLLBAR_HANDLE,
        COMPONENT_SCROLLBAR_HANDLE_HOVER,
    )

    repo = make_git_repo(tmp_path / "repo_states", gitignore_lines=())
    editor, _ = make_fake_editor(
        tmp_path,
        locked=["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"],
        settings_data={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": 12.0},
    )
    ts = TargetState(settings_file=editor.path, config=OrchestrationConfig(), cwd_repo=lambda: str(repo))
    w = SettingsWidget(target_state=ts, settings_editor=editor, runner=lambda fn: fn())
    try:
        w.resize(460, 640)
        w.show()
        app.processEvents()

        # Page buttons
        for btn in w.page_buttons:
            ss = btn.styleSheet()
            for pseudo in (":hover", ":pressed", ":focus", ":disabled"):
                assert pseudo in ss, f"page button missing {pseudo}"
            assert COLOR_FOCUS_RING in ss

        # Target & trust buttons, confirm bar, review controls, scroll bar
        tt = w.target_trust_page
        for btn in (tt.trust_btn, tt.browse_btn, tt.cancel_btn, tt.confirm_bar_btn, tt.back_btn, tt.review_confirm_btn):
            ss = btn.styleSheet()
            for pseudo in (":hover", ":pressed", ":focus", ":disabled"):
                assert pseudo in ss, f"{btn.text()} missing {pseudo}"
            assert COLOR_FOCUS_RING in ss
        assert COLOR_STATUS_ALERT_TINT_STRONG in tt.confirm_bar_btn.styleSheet()

        for sb_owner in (tt.scroll_area, w.agents_page.scroll_area, w.display_page.scroll_area):
            ss = sb_owner.styleSheet()
            assert COMPONENT_SCROLLBAR_HANDLE in ss
            assert COMPONENT_SCROLLBAR_HANDLE_HOVER in ss
            assert "handle:vertical:pressed" in ss

        # Review verify edit and ignore check
        assert COMPONENT_INPUT_BORDER_FOCUS in tt.verify_edit.styleSheet()
        assert ":disabled" in tt.verify_edit.styleSheet()
        for pseudo in (":hover", ":pressed", ":focus", ":disabled"):
            assert pseudo in tt.ignore_check.styleSheet()

        # SettingsPage controls: text, choice, flag, seconds/fraction, clear button
        w.page_stack.setCurrentIndex(1)
        w.agents_page.refresh()
        app.processEvents()

        text_ed = w.agents_page.rows_by_name["SHADOW_CURSOR_FRONTLINE_AGY_MODEL"].editor_widget
        combo = w.agents_page.rows_by_name["SHADOW_CURSOR_ORCHESTRATOR_ENGINE"].editor_widget
        check = w.agents_page.rows_by_name["SHADOW_CURSOR_MIDDLEMAN_ENABLED"].editor_widget

        w.page_stack.setCurrentIndex(2)
        w.display_page.refresh()
        app.processEvents()
        spin = w.display_page.rows_by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"].editor_widget
        clear_btn = w.display_page.rows_by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"].clear_btn

        for ctrl in (text_ed, combo, check, spin, clear_btn):
            ss = ctrl.styleSheet()
            for pseudo in (":hover", ":focus", ":disabled"):
                assert pseudo in ss, f"{type(ctrl).__name__} missing {pseudo}"

        # Visual check: disabled checked checkbox looks visibly different (dimmer) than enabled checked checkbox
        w.page_stack.setCurrentIndex(1)
        app.processEvents()
        check.setChecked(True)
        check.setEnabled(True)
        app.processEvents()
        img_enabled = check.grab().toImage()

        check.setEnabled(False)
        app.processEvents()
        img_disabled = check.grab().toImage()

        diff_px = sum(
            img_enabled.pixelColor(x, y) != img_disabled.pixelColor(x, y)
            for x in range(img_enabled.width())
            for y in range(img_enabled.height())
        )
        assert diff_px > 0, "Disabled checked checkbox must render visibly dimmer than enabled"

        # Locked row stays disabled with its launch tooltip
        locked_row = w.agents_page.rows_by_name["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"]
        assert not locked_row.editor_widget.isEnabled()
        assert "Set at launch" in locked_row.editor_widget.toolTip()
    finally:
        w.close()
