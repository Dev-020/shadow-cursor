"""
Unit tests for src/settings_store.py (#056, #067 P1 S1).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _restore_shadow_cursor_environ():
    """Restore SHADOW_CURSOR_* env vars after each test so mutations never leak (#102)."""
    before = {k: v for k, v in os.environ.items() if k.upper().startswith("SHADOW_CURSOR_")}
    yield
    for k in [k for k in os.environ if k.upper().startswith("SHADOW_CURSOR_")]:
        if k not in before:
            del os.environ[k]
    for k, v in before.items():
        os.environ[k] = v

from src import launch_args, settings_store
from src.settings_store import (
    FILE_VERSION,
    MAX_RECENT,
    LoadedSettings,
    Setting,
    SETTINGS,
    TrustedEntry,
    _KEEP,
    apply_settings_file,
    apply_to_environ,
    check_value,
    launch_names,
    load,
    remember_startup,
    save,
    setting,
    settings_path,
    startup_state,
    to_json_value,
    update_file,
)

EXPECTED_SETTINGS: list[tuple[str, str, str, str, tuple[str, ...], float | None, float | None]] = [
    ("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "choice", "agents", "restart", ("claude", "agy"), None, None),
    ("SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_EFFORT", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_WORKER_CLAUDE_MODEL", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_WORKER_CLAUDE_EFFORT", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_WORKER_AGY_MODEL", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_ENGINE", "choice", "middleman", "restart", ("claude", "agy", "pi"), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_CLAUDE_MODEL", "text", "middleman", "next_session", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_CLAUDE_EFFORT", "text", "middleman", "next_session", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL", "text", "middleman", "next_session", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_PI_MODEL", "text", "middleman", "next_session", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_PI_THINKING", "text", "middleman", "next_session", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_ENABLED", "flag", "middleman", "restart", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER", "flag", "middleman", "now", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA", "flag", "middleman", "now", (), None, None),
    ("SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC", "seconds", "middleman", "now", (), 60.0, 86400.0),
    ("SHADOW_CURSOR_HERMES_MODEL", "text", "agents", "restart", (), None, None),
    ("SHADOW_CURSOR_HERMES_REASONING", "text", "agents", "restart", (), None, None),
    ("SHADOW_CURSOR_PI_MODEL", "text", "agents", "restart", (), None, None),
    ("SHADOW_CURSOR_PI_EFFORT", "text", "agents", "restart", (), None, None),
    ("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_FRONTLINE_AGY_MODEL", "text", "agents", "next_session", (), None, None),
    ("SHADOW_CURSOR_RESPONSE_HOLD_SEC", "seconds", "ui", "now", (), 1.0, 600.0),
    ("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", "seconds", "ui", "now", (), 1.0, 120.0),
    ("SHADOW_CURSOR_HUD_FADE_AFTER_SEC", "seconds", "ui", "now", (), 0.5, 60.0),
    ("SHADOW_CURSOR_HUD_WAKE_HOVER_SEC", "seconds", "ui", "now", (), 0.1, 5.0),
    ("SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC", "seconds", "ui", "now", (), 1.0, 120.0),
    ("SHADOW_CURSOR_HUD_BAR_OPACITY", "fraction", "ui", "now", (), 0.3, 1.0),
    ("SHADOW_CURSOR_HUD_PANEL_OPACITY", "fraction", "ui", "now", (), 0.3, 1.0),
    ("SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC", "seconds", "ui", "now", (), 1.0, 600.0),
]


def test_registry_matches_decision_4_table_exactly():
    """SETTINGS contains exactly the 32 settings from Decision 4 with correct metadata."""
    assert len(SETTINGS) == 32
    actual_names = [s.name for s in SETTINGS]
    expected_names = [item[0] for item in EXPECTED_SETTINGS]
    assert actual_names == expected_names

    for item in EXPECTED_SETTINGS:
        name, kind, group, applies, choices, low, high = item
        s = setting(name)
        assert s is not None, f"Setting {name} missing from registry"
        assert s.name == name
        assert s.kind == kind
        assert s.group == group
        assert s.applies == applies
        assert s.choices == choices
        assert s.low == low
        assert s.high == high
        assert isinstance(s.label, str) and len(s.label) > 0


def test_registry_names_appear_in_config_source():
    """Every setting name in SETTINGS appears in src/config.py source."""
    config_py_path = os.path.join(os.path.dirname(__file__), "..", "src", "config.py")
    with open(config_py_path, "r", encoding="utf-8") as f:
        config_source = f.read()

    for s in SETTINGS:
        assert s.name in config_source, f"{s.name} not found in src/config.py"


def test_forbidden_patterns_not_in_settings():
    """Registry must never contain forbidden settings or patterns."""
    forbidden_exact = {"SHADOW_CURSOR_TARGET_REPO", "SHADOW_CURSOR_SKIP_DOTENV"}
    forbidden_suffixes = (
        "_READ_ROOTS",
        "_BIN",
        "_API_KEY",
        "_ENDPOINT",
        "_DIR",
        "_WORKSPACE",
        "_COMMAND",
    )

    for s in SETTINGS:
        assert s.name not in forbidden_exact, f"Forbidden setting {s.name} found in SETTINGS"
        for suffix in forbidden_suffixes:
            assert not s.name.endswith(suffix), f"Forbidden suffix {suffix} in {s.name}"


def test_setting_lookup():
    assert setting("SHADOW_CURSOR_ORCHESTRATOR_ENGINE") is not None
    assert setting("UNKNOWN_SETTING_NAME") is None


def test_settings_path():
    env = {"LOCALAPPDATA": "C:\\custom\\appdata"}
    assert settings_path(env) == os.path.join("C:\\custom\\appdata", "ShadowCursor", "settings.json")

    env_empty = {}
    path = settings_path(env_empty)
    assert path.endswith(os.path.join("ShadowCursor", "settings.json"))


def test_check_value_text():
    s = setting("SHADOW_CURSOR_WORKER_AGY_MODEL")
    assert s is not None

    # Good text
    val, prob = check_value(s, "gemini-3.8-flash-medium")
    assert prob is None
    assert val == "gemini-3.8-flash-medium"

    # Stripped whitespace
    val, prob = check_value(s, "  gemini-flash  ")
    assert prob is None
    assert val == "gemini-flash"

    # Wrong JSON type
    for bad in (123, True, False, ["list"], {"dict": 1}):
        val, prob = check_value(s, bad)
        assert val is None
        assert prob is not None
        assert s.name in prob

    # Empty and whitespace-only
    for bad in ("", "   ", "\t  "):
        val, prob = check_value(s, bad)
        assert val is None
        assert prob is not None
        assert s.name in prob

    # Too long (> 200 characters)
    val, prob = check_value(s, "a" * 201)
    assert val is None
    assert prob is not None
    assert s.name in prob

    # Exactly 200 characters
    val, prob = check_value(s, "a" * 200)
    assert prob is None
    assert val == "a" * 200

    # Control characters below U+0020
    for ctrl in ("\x00", "\x08", "\n", "\r", "\t", "\x1f"):
        val, prob = check_value(s, f"foo{ctrl}bar")
        assert val is None
        assert prob is not None
        assert s.name in prob

    # Control character U+007F (DEL)
    val, prob = check_value(s, "foo\x7fbar")
    assert val is None
    assert prob is not None
    assert s.name in prob


def test_check_value_choice():
    s = setting("SHADOW_CURSOR_ORCHESTRATOR_ENGINE")
    assert s is not None

    # Good choice (case-insensitive)
    for good, expected in (("claude", "claude"), ("AGY", "agy"), ("  Agy  ", "agy")):
        val, prob = check_value(s, good)
        assert prob is None
        assert val == expected

    # Bad choice
    val, prob = check_value(s, "openai")
    assert val is None
    assert prob is not None
    assert s.name in prob

    # Wrong type
    val, prob = check_value(s, 123)
    assert val is None
    assert prob is not None
    assert s.name in prob


def test_check_value_flag():
    s = setting("SHADOW_CURSOR_MIDDLEMAN_ENABLED")
    assert s is not None

    # Good boolean values only
    val, prob = check_value(s, True)
    assert prob is None
    assert val == "1"

    val, prob = check_value(s, False)
    assert prob is None
    assert val == "0"

    # Strings and numbers are refused
    for bad in ("true", "false", "1", "0", 1, 0, None):
        val, prob = check_value(s, bad)
        assert val is None
        assert prob is not None
        assert s.name in prob


def test_check_value_seconds():
    s = setting("SHADOW_CURSOR_RESPONSE_HOLD_SEC")
    assert s is not None

    # Good seconds
    val, prob = check_value(s, 15.0)
    assert prob is None
    assert val == "15.0"

    val, prob = check_value(s, 1)
    assert prob is None
    assert val == "1.0"

    # Boundaries
    val, prob = check_value(s, 1.0)
    assert prob is None
    assert val == "1.0"

    val, prob = check_value(s, 600.0)
    assert prob is None
    assert val == "600.0"

    # Out of range
    val, prob = check_value(s, 0.9)
    assert val is None
    assert prob is not None
    assert s.name in prob

    val, prob = check_value(s, 600.1)
    assert val is None
    assert prob is not None
    assert s.name in prob

    # Non-finite numbers
    for bad_num in (float("inf"), float("-inf"), float("nan")):
        val, prob = check_value(s, bad_num)
        assert val is None
        assert prob is not None
        assert s.name in prob

    # Wrong type: boolean True/False must not be accepted as numbers
    val, prob = check_value(s, True)
    assert val is None
    assert prob is not None
    assert s.name in prob

    val, prob = check_value(s, False)
    assert val is None
    assert prob is not None
    assert s.name in prob

    val, prob = check_value(s, "15.0")
    assert val is None
    assert prob is not None
    assert s.name in prob


def test_to_json_value():
    s_flag = setting("SHADOW_CURSOR_MIDDLEMAN_ENABLED")
    assert to_json_value(s_flag, "1") is True
    assert to_json_value(s_flag, "true") is True
    assert to_json_value(s_flag, "yes") is True
    assert to_json_value(s_flag, "on") is True
    assert to_json_value(s_flag, "0") is False
    assert to_json_value(s_flag, "false") is False
    assert to_json_value(s_flag, "no") is False
    assert to_json_value(s_flag, "off") is False
    assert to_json_value(s_flag, True) is True
    assert to_json_value(s_flag, False) is False

    s_sec = setting("SHADOW_CURSOR_RESPONSE_HOLD_SEC")
    assert to_json_value(s_sec, "15.0") == 15.0
    assert to_json_value(s_sec, "15") == 15.0
    assert to_json_value(s_sec, 20) == 20.0

    s_choice = setting("SHADOW_CURSOR_ORCHESTRATOR_ENGINE")
    assert to_json_value(s_choice, "AGY") == "agy"

    s_text = setting("SHADOW_CURSOR_WORKER_AGY_MODEL")
    assert to_json_value(s_text, "  model-name  ") == "model-name"


@pytest.mark.medium
def test_load_missing_file_returns_empty_and_no_problems(tmp_path):
    path = str(tmp_path / "settings.json")
    loaded = load(path)
    assert loaded == LoadedSettings(
        values={},
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
        problems=(),
    )


@pytest.mark.medium
def test_load_malformed_json_reports_problem(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text("{malformed", encoding="utf-8")
    loaded = load(str(f))
    assert loaded.values == {}
    assert len(loaded.problems) == 1
    assert "malformed JSON" in loaded.problems[0]


@pytest.mark.medium
def test_load_top_level_not_object_reports_problem(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text("[1, 2, 3]", encoding="utf-8")
    loaded = load(str(f))
    assert loaded.values == {}
    assert len(loaded.problems) == 1
    assert "must be a JSON object" in loaded.problems[0]


@pytest.mark.medium
def test_load_version_other_than_1_reports_newer_build_problem(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"version": 2, "settings": {}}), encoding="utf-8")
    loaded = load(str(f))
    assert loaded.values == {}
    assert len(loaded.problems) == 1
    assert "newer build and was ignored" in loaded.problems[0]


@pytest.mark.medium
def test_load_version_true_boolean_reports_ignored(tmp_path):
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"version": True, "settings": {}}), encoding="utf-8")
    loaded = load(str(f))
    assert loaded.values == {}
    assert len(loaded.problems) == 1
    assert "newer build and was ignored" in loaded.problems[0]


@pytest.mark.medium
def test_load_unknown_setting_reports_problem(tmp_path):
    f = tmp_path / "settings.json"
    data = {
        "version": 1,
        "settings": {
            "SHADOW_CURSOR_UNKNOWN_VAR": "val",
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
        },
    }
    f.write_text(json.dumps(data), encoding="utf-8")
    loaded = load(str(f))
    assert loaded.values == {"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy"}
    assert len(loaded.problems) == 1
    assert "SHADOW_CURSOR_UNKNOWN_VAR" in loaded.problems[0]


@pytest.mark.medium
def test_load_trusted_entries_validation(tmp_path):
    f = tmp_path / "settings.json"
    data = {
        "version": 1,
        "trusted": [
            # valid with verify command
            {"path": "C:\\repo1", "trusted_at": "2026-10-30T09:00:00Z", "verify": "python -m pytest"},
            # valid with null verify
            {"path": "C:\\repo2", "trusted_at": "2026-10-30T09:00:00Z", "verify": None},
            # missing verify key
            {"path": "C:\\repo3", "trusted_at": "2026-10-30T09:00:00Z"},
            # empty path
            {"path": "", "trusted_at": "2026-10-30T09:00:00Z", "verify": None},
            # wrong type path
            {"path": 123, "trusted_at": "2026-10-30T09:00:00Z", "verify": None},
            # empty verify string
            {"path": "C:\\repo4", "trusted_at": "2026-10-30T09:00:00Z", "verify": "  "},
        ],
    }
    f.write_text(json.dumps(data), encoding="utf-8")
    loaded = load(str(f))
    assert len(loaded.trusted) == 2
    assert loaded.trusted[0] == TrustedEntry(path="C:\\repo1", trusted_at="2026-10-30T09:00:00Z", verify="python -m pytest")
    assert loaded.trusted[1] == TrustedEntry(path="C:\\repo2", trusted_at="2026-10-30T09:00:00Z", verify=None)
    assert len(loaded.problems) == 4


@pytest.mark.medium
def test_load_rejects_non_absolute_paths_in_trusted_and_target_current(tmp_path):
    invalid_paths = [".", "C:", "C:sub", r"\sub", "sub"]
    valid_paths = [r"C:\repo", r"\\server\share\repo"]

    # 1. Trusted entries: invalid paths skipped with problem reported; valid kept
    f_trusted = tmp_path / "settings_trusted.json"
    trusted_list = [
        {"path": p, "trusted_at": "2026-10-30T09:00:00Z", "verify": None}
        for p in (invalid_paths + valid_paths)
    ]
    data_trusted = {"version": 1, "trusted": trusted_list}
    f_trusted.write_text(json.dumps(data_trusted), encoding="utf-8")

    loaded_trusted = load(str(f_trusted))
    assert len(loaded_trusted.trusted) == 2
    assert loaded_trusted.trusted[0].path == r"C:\repo"
    assert loaded_trusted.trusted[1].path == r"\\server\share\repo"

    for p in invalid_paths:
        expected_msg = f"trusted entry path in {str(f_trusted)} must be an absolute path, got {p!r}"
        assert expected_msg in loaded_trusted.problems

    # 2. target.current: invalid paths skipped, target_current=None, problem reported
    for p in invalid_paths:
        f_target = tmp_path / f"settings_target_{abs(hash(p))}.json"
        data_target = {"version": 1, "target": {"current": p}}
        f_target.write_text(json.dumps(data_target), encoding="utf-8")
        loaded_target = load(str(f_target))
        assert loaded_target.target_current is None
        expected_msg = f"target.current in {str(f_target)} must be an absolute path, got {p!r}"
        assert expected_msg in loaded_target.problems

    # target.current: valid paths kept
    for p in valid_paths:
        f_target_valid = tmp_path / f"settings_target_valid_{abs(hash(p))}.json"
        data_target_valid = {"version": 1, "target": {"current": p}}
        f_target_valid.write_text(json.dumps(data_target_valid), encoding="utf-8")
        loaded_target_valid = load(str(f_target_valid))
        assert loaded_target_valid.target_current == p
        assert not any("target.current" in prob for prob in loaded_target_valid.problems)


@pytest.mark.medium
def test_load_target_recent_limits_to_10_and_reports_problem(tmp_path):
    f = tmp_path / "settings.json"
    recent = [f"C:\\repo_{i}" for i in range(11)]
    data = {
        "version": 1,
        "target": {
            "current": "C:\\repo_0",
            "recent": recent,
        },
    }
    f.write_text(json.dumps(data), encoding="utf-8")
    loaded = load(str(f))
    assert loaded.target_current == "C:\\repo_0"
    assert len(loaded.target_recent) == MAX_RECENT
    assert loaded.target_recent == tuple(recent[:10])
    assert len(loaded.problems) == 1
    assert "at most 10 kept" in loaded.problems[0]


@pytest.mark.medium
def test_save_and_load_round_trip(tmp_path):
    path = str(tmp_path / "settings.json")
    trusted_entries = [
        TrustedEntry(path="C:\\repo", trusted_at="2026-10-30T09:00:00Z", verify="python -m pytest"),
    ]
    save(
        path,
        values={
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
            "SHADOW_CURSOR_MIDDLEMAN_ENABLED": False,
            "SHADOW_CURSOR_RESPONSE_HOLD_SEC": 20.0,
        },
        target_current="C:\\repo",
        target_recent=["C:\\repo1", "C:\\repo2"],
        trusted=trusted_entries,
        extra={"custom_extension": {"key": "val"}},
    )

    loaded = load(path)
    assert loaded.problems == ()
    assert loaded.values == {
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
        "SHADOW_CURSOR_MIDDLEMAN_ENABLED": "0",
        "SHADOW_CURSOR_RESPONSE_HOLD_SEC": "20.0",
    }
    assert loaded.target_current == "C:\\repo"
    assert loaded.target_recent == ("C:\\repo1", "C:\\repo2")
    assert loaded.trusted == tuple(trusted_entries)
    assert loaded.extra == {"custom_extension": {"key": "val"}}


@pytest.mark.medium
def test_save_drops_unknown_setting_names(tmp_path):
    path = str(tmp_path / "settings.json")
    save(
        path,
        values={
            "SHADOW_CURSOR_FORBIDDEN_OR_UNKNOWN": "x",
            "SHADOW_CURSOR_MIDDLEMAN_ENABLED": True,
        },
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
    )
    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    assert "SHADOW_CURSOR_FORBIDDEN_OR_UNKNOWN" not in doc["settings"]
    assert doc["settings"]["SHADOW_CURSOR_MIDDLEMAN_ENABLED"] is True


@pytest.mark.medium
def test_save_leaves_no_tmp_file(tmp_path):
    path = str(tmp_path / "settings.json")
    save(path, values={}, target_current=None, target_recent=(), trusted=(), extra={})
    assert os.path.exists(path)
    assert not os.path.exists(path + ".tmp")


@pytest.mark.medium
def test_save_failed_write_leaves_old_file_intact_and_cleans_tmp(tmp_path):
    path = str(tmp_path / "settings.json")
    save(
        path,
        values={"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "claude"},
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
    )

    with open(path, "r", encoding="utf-8") as f:
        original_content = f.read()

    def fake_replace(src, dst):
        raise OSError("simulated disk failure")

    with patch("os.replace", side_effect=fake_replace):
        with pytest.raises(OSError, match="simulated disk failure"):
            save(
                path,
                values={"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy"},
                target_current=None,
                target_recent=(),
                trusted=(),
                extra={},
            )

    # Old file remains intact
    with open(path, "r", encoding="utf-8") as f:
        assert f.read() == original_content

    # No .tmp file left behind
    assert not os.path.exists(path + ".tmp")


def test_apply_to_environ():
    environ = {
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "claude",
        "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL": "",  # explicitly set to empty string
    }
    loaded = LoadedSettings(
        values={
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
            "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL": "claude-sonnet-5-5",
            "SHADOW_CURSOR_MIDDLEMAN_ENABLED": "1",
        },
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
        problems=(),
    )

    locked = apply_to_environ(loaded, environ)

    # Locked set contains existing variables (including empty string)
    assert locked == frozenset({
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE",
        "SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL",
    })
    # Existing variables were untouched
    assert environ["SHADOW_CURSOR_ORCHESTRATOR_ENGINE"] == "claude"
    assert environ["SHADOW_CURSOR_ORCHESTRATOR_CLAUDE_MODEL"] == ""
    # Missing variable was applied
    assert environ["SHADOW_CURSOR_MIDDLEMAN_ENABLED"] == "1"


def test_remember_startup_and_startup_state():
    loaded = LoadedSettings(
        values={"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy"},
        target_current="C:\\repo",
        target_recent=(),
        trusted=(),
        extra={},
        problems=(),
    )
    locked = frozenset({"SHADOW_CURSOR_ORCHESTRATOR_ENGINE"})

    remember_startup(loaded, locked)
    st = startup_state()
    assert st is not None
    assert st[0] == loaded
    assert st[1] == locked


# --- Precedence D1 tests (1 test per level) ---

SETTING_NAME = "SHADOW_CURSOR_WORKER_AGY_MODEL"
DEFAULT_VAL = "gemini-3.8-flash-medium"


@pytest.mark.medium
def test_precedence_level_5_default_wins(monkeypatch, tmp_path):
    """Level 5: When no flag, env, settings file or .env is provided, the default wins."""
    monkeypatch.delenv(SETTING_NAME, raising=False)
    monkeypatch.setenv("SHADOW_CURSOR_SKIP_DOTENV", "1")

    # Evaluate as config does
    from src.config import _env_text
    val = _env_text(SETTING_NAME) or DEFAULT_VAL
    assert val == DEFAULT_VAL


@pytest.mark.medium
def test_precedence_level_4_dotenv_wins_over_default(monkeypatch, tmp_path):
    """Level 4: .env sets the variable over the hardcoded default."""
    from dotenv import load_dotenv
    from src.config import _env_text

    monkeypatch.delenv(SETTING_NAME, raising=False)
    monkeypatch.delenv("SHADOW_CURSOR_SKIP_DOTENV", raising=False)

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(f"{SETTING_NAME}=model-from-dotenv\n", encoding="utf-8")

    load_dotenv(dotenv_path=str(dotenv_file))

    val = _env_text(SETTING_NAME) or DEFAULT_VAL
    assert val == "model-from-dotenv"


@pytest.mark.medium
def test_precedence_level_3_settings_file_wins_over_dotenv_and_default(monkeypatch, tmp_path):
    """Level 3: settings.json applied to environ wins over .env and default."""
    from dotenv import load_dotenv
    from src.config import _env_text

    monkeypatch.delenv(SETTING_NAME, raising=False)
    monkeypatch.delenv("SHADOW_CURSOR_SKIP_DOTENV", raising=False)

    settings_file = str(tmp_path / "settings.json")
    save(
        settings_file,
        values={SETTING_NAME: "model-from-settings"},
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
    )

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(f"{SETTING_NAME}=model-from-dotenv\n", encoding="utf-8")

    # App startup sequence:
    loaded = load(settings_file)
    apply_to_environ(loaded, os.environ)
    # Then .env is loaded (load_dotenv never overrides already set vars)
    load_dotenv(dotenv_path=str(dotenv_file))

    val = _env_text(SETTING_NAME) or DEFAULT_VAL
    assert val == "model-from-settings"


@pytest.mark.medium
def test_precedence_level_2_environ_wins_over_settings_file_and_dotenv(monkeypatch, tmp_path):
    """Level 2: Process environment wins over settings.json, .env and default."""
    from dotenv import load_dotenv
    from src.config import _env_text

    monkeypatch.setenv(SETTING_NAME, "model-from-env")
    monkeypatch.delenv("SHADOW_CURSOR_SKIP_DOTENV", raising=False)

    settings_file = str(tmp_path / "settings.json")
    save(
        settings_file,
        values={SETTING_NAME: "model-from-settings"},
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
    )

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(f"{SETTING_NAME}=model-from-dotenv\n", encoding="utf-8")

    # App startup sequence:
    loaded = load(settings_file)
    locked = apply_to_environ(loaded, os.environ)
    assert SETTING_NAME in locked
    load_dotenv(dotenv_path=str(dotenv_file))

    val = _env_text(SETTING_NAME) or DEFAULT_VAL
    assert val == "model-from-env"


@pytest.mark.medium
def test_precedence_level_1_launch_flag_wins_over_all(monkeypatch, tmp_path):
    """Level 1: Launch flag (--set) wins over process environment, settings.json, .env and default."""
    from dotenv import load_dotenv
    from src.config import _env_text

    monkeypatch.setenv(SETTING_NAME, "model-from-env")
    monkeypatch.delenv("SHADOW_CURSOR_SKIP_DOTENV", raising=False)

    settings_file = str(tmp_path / "settings.json")
    save(
        settings_file,
        values={SETTING_NAME: "model-from-settings"},
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
    )

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(f"{SETTING_NAME}=model-from-dotenv\n", encoding="utf-8")

    # App startup sequence:
    # 1. Launch args apply overrides first
    launch_args.apply_launch_overrides(["--set", f"{SETTING_NAME}=model-from-flag"], os.environ)
    # 2. Settings file loaded and applied (flag has locked it)
    loaded = load(settings_file)
    locked = apply_to_environ(loaded, os.environ)
    assert SETTING_NAME in locked
    # 3. .env loaded (never overrides existing)
    load_dotenv(dotenv_path=str(dotenv_file))

    val = _env_text(SETTING_NAME) or DEFAULT_VAL
    assert val == "model-from-flag"


# --- S2: apply_settings_file and main.py startup tests ---

@pytest.mark.medium
def test_apply_settings_file_prints_problems_one_per_line_and_never_raises(tmp_path):
    """Problems are printed one per line in '[Shadow Cursor] settings.json: <problem>' style and never raise."""
    settings_dir = tmp_path / "ShadowCursor"
    settings_dir.mkdir(parents=True)
    settings_file = settings_dir / "settings.json"

    # Settings file with 2 problems and 1 valid setting
    data = {
        "version": 1,
        "settings": {
            "SHADOW_CURSOR_UNKNOWN_ONE": "x",
            "SHADOW_CURSOR_RESPONSE_HOLD_SEC": 9999.0,  # out of range
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",  # valid
        },
    }
    settings_file.write_text(json.dumps(data), encoding="utf-8")

    environ = {"LOCALAPPDATA": str(tmp_path)}
    output: list[str] = []

    # Must never raise
    apply_settings_file(environ, out=output.append)

    # Valid setting applied
    assert environ["SHADOW_CURSOR_ORCHESTRATOR_ENGINE"] == "agy"

    # Problems printed one per line
    problem_lines = [line for line in output if "settings.json:" in line]
    assert len(problem_lines) == 2
    for line in problem_lines:
        assert line.startswith("[Shadow Cursor] settings.json:")

    # Summary line printed for the 1 valid setting read
    summary_lines = [line for line in output if "Settings:" in line]
    assert len(summary_lines) == 1
    assert summary_lines[0] == "[Shadow Cursor] Settings: 1 from settings.json"


@pytest.mark.medium
def test_apply_settings_file_summary_names_locked_names(tmp_path):
    """When some settings are locked by environment/flag, summary line names them."""
    settings_dir = tmp_path / "ShadowCursor"
    settings_dir.mkdir(parents=True)
    settings_file = settings_dir / "settings.json"

    data = {
        "version": 1,
        "settings": {
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
            "SHADOW_CURSOR_MIDDLEMAN_ENABLED": False,
        },
    }
    settings_file.write_text(json.dumps(data), encoding="utf-8")

    environ = {
        "LOCALAPPDATA": str(tmp_path),
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "claude",  # already in environ
    }
    output: list[str] = []

    apply_settings_file(environ, out=output.append)

    assert environ["SHADOW_CURSOR_ORCHESTRATOR_ENGINE"] == "claude"
    assert environ["SHADOW_CURSOR_MIDDLEMAN_ENABLED"] == "0"

    summary_lines = [line for line in output if "Settings:" in line]
    assert len(summary_lines) == 1
    expected = (
        "[Shadow Cursor] Settings: 2 from settings.json; "
        "1 set by a flag or the environment instead: SHADOW_CURSOR_ORCHESTRATOR_ENGINE"
    )
    assert summary_lines[0] == expected


@pytest.mark.medium
def test_apply_settings_file_no_summary_when_no_values_read(tmp_path):
    """When no valid settings values were read, no summary line is printed."""
    settings_dir = tmp_path / "ShadowCursor"
    settings_dir.mkdir(parents=True)
    settings_file = settings_dir / "settings.json"

    # File with only target/trusted and no settings
    data = {"version": 1}
    settings_file.write_text(json.dumps(data), encoding="utf-8")

    environ = {"LOCALAPPDATA": str(tmp_path)}
    output: list[str] = []

    apply_settings_file(environ, out=output.append)

    assert not any("Settings:" in line for line in output)


@pytest.mark.medium
def test_apply_settings_file_with_set_override(tmp_path):
    """A --set of a name also in the file leaves the flag's value and reports it locked."""
    settings_dir = tmp_path / "ShadowCursor"
    settings_dir.mkdir(parents=True)
    settings_file = settings_dir / "settings.json"

    data = {
        "version": 1,
        "settings": {
            "SHADOW_CURSOR_WORKER_AGY_MODEL": "file-model",
            "SHADOW_CURSOR_MIDDLEMAN_ENABLED": True,
        },
    }
    settings_file.write_text(json.dumps(data), encoding="utf-8")

    environ = {"LOCALAPPDATA": str(tmp_path)}
    launch_args.apply_launch_overrides(
        ["--set", "SHADOW_CURSOR_WORKER_AGY_MODEL=flag-model"], environ
    )

    output: list[str] = []
    apply_settings_file(environ, out=output.append)

    assert environ["SHADOW_CURSOR_WORKER_AGY_MODEL"] == "flag-model"
    assert environ["SHADOW_CURSOR_MIDDLEMAN_ENABLED"] == "1"

    summary_lines = [line for line in output if "Settings:" in line]
    assert len(summary_lines) == 1
    assert "flag-model" not in summary_lines[0]
    assert "1 set by a flag or the environment instead: SHADOW_CURSOR_WORKER_AGY_MODEL" in summary_lines[0]


@pytest.mark.medium
def test_launch_names_records_environ_before_settings_file(tmp_path, monkeypatch):
    """F1: launch_names() captures setting names present in environ at launch, before settings.json is applied."""
    # Before apply_settings_file runs (or in default/unrun state), launch_names() returns frozenset()
    monkeypatch.setattr(settings_store, "_launch_names", frozenset())
    assert launch_names() == frozenset()

    settings_dir = tmp_path / "ShadowCursor"
    settings_dir.mkdir(parents=True)
    settings_file = settings_dir / "settings.json"

    # Name only in file: SHADOW_CURSOR_HUD_BAR_OPACITY
    # Name in both file and environ: SHADOW_CURSOR_ORCHESTRATOR_ENGINE
    # Name only in environ (with blank value): SHADOW_CURSOR_WORKER_CLAUDE_MODEL
    # Name only in environ (with value): SHADOW_CURSOR_MIDDLEMAN_ENABLED
    data = {
        "version": 1,
        "settings": {
            "SHADOW_CURSOR_HUD_BAR_OPACITY": 0.85,
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
        },
    }
    settings_file.write_text(json.dumps(data), encoding="utf-8")

    environ = {
        "LOCALAPPDATA": str(tmp_path),
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "claude",
        "SHADOW_CURSOR_WORKER_CLAUDE_MODEL": "",
        "SHADOW_CURSOR_MIDDLEMAN_ENABLED": "1",
    }

    apply_settings_file(environ, out=lambda _: None)

    names = launch_names()
    # A name only in environ is in launch_names()
    assert "SHADOW_CURSOR_MIDDLEMAN_ENABLED" in names
    # A blank "" in environ counts
    assert "SHADOW_CURSOR_WORKER_CLAUDE_MODEL" in names
    # A name in both the file and environ is in launch_names()
    assert "SHADOW_CURSOR_ORCHESTRATOR_ENGINE" in names
    # A name only in the file isn't
    assert "SHADOW_CURSOR_HUD_BAR_OPACITY" not in names
    # Non-setting names in environ do not count
    assert "LOCALAPPDATA" not in names


@pytest.mark.medium
def test_main_py_loads_settings_at_startup_subprocess(tmp_path):
    """Running main.py in a subprocess with --help loads settings.json and prints summary before exit."""
    settings_dir = tmp_path / "ShadowCursor"
    settings_dir.mkdir(parents=True)
    settings_file = settings_dir / "settings.json"

    data = {
        "version": 1,
        "settings": {
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
        },
    }
    settings_file.write_text(json.dumps(data), encoding="utf-8")

    main_py = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "main.py"))
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path))

    result = subprocess.run(
        [sys.executable, main_py, "--help", "--set", "SHADOW_CURSOR_ORCHESTRATOR_ENGINE=claude"],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert "[Shadow Cursor] Settings: 1 from settings.json; 1 set by a flag or the environment instead: SHADOW_CURSOR_ORCHESTRATOR_ENGINE" in result.stdout
    assert "usage: main.py" in result.stdout



def test_settings_path_empty_localappdata():
    """Fix F3: settings_path with LOCALAPPDATA='' uses '' matching Decision 2."""
    env = {"LOCALAPPDATA": ""}
    expected = os.path.join("", "ShadowCursor", "settings.json")
    assert settings_path(env) == expected


@pytest.mark.medium
def test_save_validates_setting_values_and_drops_invalid(tmp_path):
    """Fix F4: save validates setting values against check_value and drops invalid ones."""
    path = str(tmp_path / "settings.json")
    save(
        path,
        values={
            "SHADOW_CURSOR_RESPONSE_HOLD_SEC": 9999.0,  # invalid: > 600
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "invalid_engine",  # invalid choice
            "SHADOW_CURSOR_WORKER_AGY_MODEL": "   ",  # invalid: empty after strip
            "SHADOW_CURSOR_MIDDLEMAN_ENABLED": True,  # valid
        },
        target_current=None,
        target_recent=(),
        trusted=(),
        extra={},
    )
    loaded = load(path)
    assert loaded.problems == ()
    assert loaded.values == {"SHADOW_CURSOR_MIDDLEMAN_ENABLED": "1"}



# ---------------------------------------------------------------------------
# Tests for update_file (#056, #067 P2 S1)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_update_file_creates_missing_file_with_defaults(tmp_path):
    """update_file creates a missing file with version 1 and default empty sections."""
    path = str(tmp_path / "settings.json")
    assert not os.path.exists(path)

    problem = update_file(path, target_current="C:\\repo1")
    assert problem is None
    assert os.path.exists(path)

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["version"] == 1
    assert doc["settings"] == {}
    assert doc["target"] == {"current": "C:\\repo1", "recent": []}
    assert doc["trusted"] == []


@pytest.mark.medium
def test_update_file_replaces_only_target_current_and_preserves_others(tmp_path):
    """update_file replaces only target.current when specified, preserving settings and trusted."""
    path = str(tmp_path / "settings.json")
    initial_doc = {
        "version": 1,
        "settings": {"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy"},
        "target": {"current": "C:\\old", "recent": ["C:\\old"]},
        "trusted": [{"path": "C:\\trusted", "trusted_at": "2026-10-30T00:00:00Z", "verify": None}],
        "custom": 123,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(initial_doc, f, indent=2)

    problem = update_file(path, target_current="C:\\new")
    assert problem is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["version"] == 1
    assert doc["settings"] == {"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy"}
    assert doc["target"]["current"] == "C:\\new"
    assert doc["target"]["recent"] == ["C:\\old"]
    assert doc["trusted"] == [{"path": "C:\\trusted", "trusted_at": "2026-10-30T00:00:00Z", "verify": None}]
    assert doc["custom"] == 123


@pytest.mark.medium
def test_update_file_replaces_only_target_recent_capped(tmp_path):
    """update_file caps target.recent at MAX_RECENT and preserves target.current."""
    path = str(tmp_path / "settings.json")
    initial_doc = {
        "version": 1,
        "settings": {},
        "target": {"current": "C:\\current", "recent": []},
        "trusted": [],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(initial_doc, f)

    recent_15 = [f"C:\\repo{i}" for i in range(15)]
    problem = update_file(path, target_recent=recent_15)
    assert problem is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["target"]["current"] == "C:\\current"
    assert len(doc["target"]["recent"]) == MAX_RECENT
    assert doc["target"]["recent"] == recent_15[:MAX_RECENT]


@pytest.mark.medium
def test_update_file_replaces_only_trusted(tmp_path):
    """update_file serializes TrustedEntry objects and dicts, leaving other sections untouched."""
    path = str(tmp_path / "settings.json")
    initial_doc = {
        "version": 1,
        "settings": {"SHADOW_CURSOR_MIDDLEMAN_ENABLED": True},
        "target": {"current": "C:\\target", "recent": []},
        "trusted": [],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(initial_doc, f)

    entries = [
        TrustedEntry(path="C:\\repoA", trusted_at="2026-10-30T10:00:00Z", verify="pytest"),
        {"path": "C:\\repoB", "trusted_at": "2026-10-30T11:00:00Z", "verify": None},
    ]
    problem = update_file(path, trusted=entries)
    assert problem is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["target"]["current"] == "C:\\target"
    assert doc["settings"] == {"SHADOW_CURSOR_MIDDLEMAN_ENABLED": True}
    assert len(doc["trusted"]) == 2
    assert doc["trusted"][0] == {"path": "C:\\repoA", "trusted_at": "2026-10-30T10:00:00Z", "verify": "pytest"}
    assert doc["trusted"][1] == {"path": "C:\\repoB", "trusted_at": "2026-10-30T11:00:00Z", "verify": None}


@pytest.mark.medium
def test_update_file_preserves_bad_and_unknown_settings_byte_for_byte(tmp_path):
    """update_file never rewrites the settings section, preserving bad and unknown keys for the user to see."""
    path = str(tmp_path / "settings.json")
    raw_content = """{
  "version": 1,
  "settings": {
    "UNKNOWN_KEY": "some_value",
    "SHADOW_CURSOR_RESPONSE_HOLD_SEC": 99999,
    "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "bad_engine"
  },
  "target": {
    "current": null,
    "recent": []
  },
  "trusted": []
}
"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(raw_content)

    problem = update_file(path, target_current="C:\\new_repo")
    assert problem is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["target"]["current"] == "C:\\new_repo"
    assert doc["settings"] == {
        "UNKNOWN_KEY": "some_value",
        "SHADOW_CURSOR_RESPONSE_HOLD_SEC": 99999,
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "bad_engine",
    }


@pytest.mark.medium
def test_update_file_refuses_malformed_json_without_modifying(tmp_path):
    """update_file returns a problem string on malformed JSON and leaves the file untouched."""
    path = str(tmp_path / "settings.json")
    bad_content = "{ malformed json: true "
    with open(path, "w", encoding="utf-8") as f:
        f.write(bad_content)

    problem = update_file(path, target_current="C:\\repo")
    assert problem is not None
    assert "malformed JSON" in problem

    with open(path, "r", encoding="utf-8") as f:
        assert f.read() == bad_content


@pytest.mark.medium
def test_update_file_refuses_version_2_without_modifying(tmp_path):
    """update_file refuses files with version != 1 and leaves the file untouched."""
    path = str(tmp_path / "settings.json")
    v2_content = json.dumps({"version": 2, "settings": {}, "target": {}, "trusted": []})
    with open(path, "w", encoding="utf-8") as f:
        f.write(v2_content)

    problem = update_file(path, target_current="C:\\repo")
    assert problem is not None
    assert "version 2 (expected 1)" in problem

    with open(path, "r", encoding="utf-8") as f:
        assert f.read() == v2_content


@pytest.mark.medium
def test_update_file_refuses_top_level_non_object(tmp_path):
    """update_file refuses files whose top-level is not a JSON object."""
    path = str(tmp_path / "settings.json")
    array_content = json.dumps([1, 2, 3])
    with open(path, "w", encoding="utf-8") as f:
        f.write(array_content)

    problem = update_file(path, target_current="C:\\repo")
    assert problem is not None
    assert "top-level must be a JSON object" in problem

    with open(path, "r", encoding="utf-8") as f:
        assert f.read() == array_content


@pytest.mark.medium
def test_update_file_extra_updates_merged_safely(tmp_path):
    """extra_updates is merged into top level and never overwrites version, settings, target, or trusted."""
    path = str(tmp_path / "settings.json")
    initial_doc = {
        "version": 1,
        "settings": {"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "claude"},
        "target": {"current": "C:\\old", "recent": []},
        "trusted": [],
        "migrations": {"other_mig": "done"},
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(initial_doc, f)

    problem = update_file(
        path,
        extra_updates={
            "migrations": {"trust_from_ledger": "2026-10-30T12:00:00Z"},
            "custom_metadata": "kept",
            "version": 99,
            "settings": {"OVERWRITE": "bad"},
        },
    )
    assert problem is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["version"] == 1
    assert doc["settings"] == {"SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "claude"}
    assert doc["custom_metadata"] == "kept"
    assert doc["migrations"] == {
        "other_mig": "done",
        "trust_from_ledger": "2026-10-30T12:00:00Z",
    }


@pytest.mark.medium
def test_update_file_atomic_write_leaves_no_tmp_on_success(tmp_path):
    """update_file uses atomic write and cleans up temporary file."""
    path = str(tmp_path / "settings.json")
    problem = update_file(path, target_current="C:\\repo")
    assert problem is None
    assert not os.path.exists(path + ".tmp")


def test_check_value_fraction():
    s = setting("SHADOW_CURSOR_HUD_BAR_OPACITY")
    assert s is not None and s.kind == "fraction"

    # Good values (including boundaries 0.3 and 1.0)
    for good in (0.3, 0.5, 0.95, 1.0):
        val, prob = check_value(s, good)
        assert prob is None
        assert val == repr(float(good))

    # Boundary integer 1
    val, prob = check_value(s, 1)
    assert prob is None
    assert val == "1.0"

    # Refused out of range: 0.29 and 1.01
    for bad in (0.29, 1.01, 0.0, 1.5, -0.5):
        val, prob = check_value(s, bad)
        assert val is None
        assert prob is not None
        assert s.name in prob

    # Refused types: bool True/False, string "0.5"
    for bad_type in (True, False, "0.5"):
        val, prob = check_value(s, bad_type)
        assert val is None
        assert prob is not None
        assert s.name in prob

    # Refused non-finite: nan, inf, -inf
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        val, prob = check_value(s, non_finite)
        assert val is None
        assert prob is not None
        assert s.name in prob


@pytest.mark.medium
def test_new_settings_load_and_refuse_out_of_range(tmp_path):
    """Verify each of the 11 new names loads from a file and is refused when invalid."""
    new_names = [
        ("SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC", 1800.0, 50.0),
        ("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL", "claude-sonnet-5-5", ""),
        ("SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT", "medium", "bad\x00effort"),
        ("SHADOW_CURSOR_FRONTLINE_AGY_MODEL", "gemini-3.8-flash-medium", "   "),
        ("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 4.0, 0.5),
        ("SHADOW_CURSOR_HUD_FADE_AFTER_SEC", 2.0, 0.2),
        ("SHADOW_CURSOR_HUD_WAKE_HOVER_SEC", 0.5, 0.05),
        ("SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC", 6.0, 150.0),
        ("SHADOW_CURSOR_HUD_BAR_OPACITY", 0.95, 0.2),
        ("SHADOW_CURSOR_HUD_PANEL_OPACITY", 0.92, 1.05),
        ("SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC", 10.0, 0.0),
    ]

    for name, valid_val, invalid_val in new_names:
        s = setting(name)
        assert s is not None, f"Setting {name} missing"

        # Valid value via check_value
        val_text, prob = check_value(s, valid_val)
        assert prob is None, f"{name}: unexpected problem {prob}"
        assert val_text is not None

        # Invalid value via check_value
        bad_text, bad_prob = check_value(s, invalid_val)
        assert bad_text is None
        assert bad_prob is not None
        assert name in bad_prob

    # Test loading from a file with all 11 valid values
    good_doc = {
        "version": 1,
        "settings": {name: valid for name, valid, _ in new_names},
    }
    path_good = str(tmp_path / "settings_good.json")
    with open(path_good, "w", encoding="utf-8") as f:
        json.dump(good_doc, f)

    loaded = load(path_good)
    assert not loaded.problems
    for name, _, _ in new_names:
        assert name in loaded.values

    # Test loading from a file with invalid values produces problems
    bad_doc = {
        "version": 1,
        "settings": {name: invalid for name, _, invalid in new_names},
    }
    path_bad = str(tmp_path / "settings_bad.json")
    with open(path_bad, "w", encoding="utf-8") as f:
        json.dump(bad_doc, f)

    loaded_bad = load(path_bad)
    assert len(loaded_bad.problems) == len(new_names)


@pytest.mark.medium
def test_update_file_with_settings_updates_sets_clears_and_ignores_unknown(tmp_path):
    path = str(tmp_path / "settings.json")
    save(path, values={"SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC": 300.0, "SHADOW_CURSOR_HUD_BAR_OPACITY": 0.8})

    prob = update_file(
        path,
        settings_updates={
            "SHADOW_CURSOR_HUD_BAR_OPACITY": 0.9,
            "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL": "claude-sonnet-5-5",
            "SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC": None,
            "SHADOW_CURSOR_UNKNOWN_SETTING": "ignore_me",
        },
    )
    assert prob is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert "SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC" not in doc["settings"]
    assert doc["settings"]["SHADOW_CURSOR_HUD_BAR_OPACITY"] == 0.9
    assert doc["settings"]["SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL"] == "claude-sonnet-5-5"
    assert "SHADOW_CURSOR_UNKNOWN_SETTING" not in doc["settings"]


@pytest.mark.medium
def test_update_file_with_settings_updates_bad_value_aborts_without_writing(tmp_path):
    path = str(tmp_path / "settings.json")
    initial_content = json.dumps({
        "version": 1,
        "settings": {"SHADOW_CURSOR_HUD_BAR_OPACITY": 0.9},
        "target": {"current": "C:\\repo", "recent": []},
        "trusted": [],
    }, indent=2) + "\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(initial_content)

    prob = update_file(
        path,
        settings_updates={
            "SHADOW_CURSOR_HUD_FADE_AFTER_SEC": 5.0,
            "SHADOW_CURSOR_HUD_BAR_OPACITY": 1.5,
        },
    )
    assert prob is not None
    assert "SHADOW_CURSOR_HUD_BAR_OPACITY" in prob

    with open(path, "r", encoding="utf-8") as f:
        content_after = f.read()
    assert content_after == initial_content

    missing_path = str(tmp_path / "missing" / "settings.json")
    prob2 = update_file(
        missing_path,
        settings_updates={
            "SHADOW_CURSOR_HUD_BAR_OPACITY": 0.1,
        },
    )
    assert prob2 is not None
    assert not os.path.exists(missing_path)


@pytest.mark.medium
def test_update_file_with_settings_updates_preserves_target_trusted_and_unknown(tmp_path):
    path = str(tmp_path / "settings.json")
    initial_doc = {
        "version": 1,
        "settings": {"SHADOW_CURSOR_HUD_BAR_OPACITY": 0.8},
        "target": {"current": "C:\\target\\path", "recent": ["C:\\r1", "C:\\r2"]},
        "trusted": [{"path": "C:\\trust", "trusted_at": "2026-11-01T00:00:00Z", "verify": None}],
        "custom_plugin_data": {"active": True, "count": 42},
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(initial_doc, f, indent=2)

    prob = update_file(
        path,
        settings_updates={"SHADOW_CURSOR_HUD_PANEL_OPACITY": 0.85},
    )
    assert prob is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["version"] == 1
    assert doc["target"] == initial_doc["target"]
    assert doc["trusted"] == initial_doc["trusted"]
    assert doc["custom_plugin_data"] == {"active": True, "count": 42}
    assert doc["settings"]["SHADOW_CURSOR_HUD_BAR_OPACITY"] == 0.8
    assert doc["settings"]["SHADOW_CURSOR_HUD_PANEL_OPACITY"] == 0.85


@pytest.mark.medium
def test_update_file_without_settings_updates_leaves_settings_unchanged(tmp_path):
    path = str(tmp_path / "settings.json")
    initial_doc = {
        "version": 1,
        "settings": {
            "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": "agy",
            "NON_REGISTRY_SETTING": "preserved_as_is",
        },
        "target": {"current": "C:\\old", "recent": []},
        "trusted": [],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(initial_doc, f, indent=2)

    prob = update_file(path, target_current="C:\\new")
    assert prob is None

    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)

    assert doc["target"]["current"] == "C:\\new"
    assert doc["settings"] == initial_doc["settings"]
