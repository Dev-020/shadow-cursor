"""SHADOW_CURSOR_TARGET_REPO and SHADOW_CURSOR_ORCHESTRATOR_ENGINE: pointing the orchestration
engine at another repository, or another engine, without editing code (#038 live check)."""

import os
from types import SimpleNamespace

import pytest

from src.config import (
    EngineConfig,
    HudConfig,
    MiddlemanConfig,
    OrchestrationConfig,
    VisualConfig,
    _env_float,
)
from src.main import orchestration_target_text


def test_defaults_without_the_variables(monkeypatch):
    monkeypatch.delenv("SHADOW_CURSOR_TARGET_REPO", raising=False)
    monkeypatch.delenv("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", raising=False)
    config = OrchestrationConfig()
    assert config.target_repo is None
    assert config.orchestrator_engine == "claude"


def test_the_variables_override_the_defaults(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_TARGET_REPO", r"  C:\Projects\Automation\sc-live-test  ")
    monkeypatch.setenv("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "agy")
    config = OrchestrationConfig()
    assert config.target_repo == r"C:\Projects\Automation\sc-live-test"
    assert config.orchestrator_engine == "agy"


def test_blank_variables_keep_the_defaults(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_TARGET_REPO", "   ")
    monkeypatch.setenv("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "")
    config = OrchestrationConfig()
    assert config.target_repo is None
    assert config.orchestrator_engine == "claude"


def test_explicit_arguments_still_win(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_TARGET_REPO", r"C:\elsewhere")
    assert OrchestrationConfig(target_repo=r"C:\here").target_repo == r"C:\here"


def test_startup_line_names_engine_and_repo():
    line = orchestration_target_text(SimpleNamespace(orchestrator_engine="agy", target_repo="C:\t"))
    assert "engine agy" in line and "target repo C:\t" in line
    line = orchestration_target_text(SimpleNamespace(orchestrator_engine="claude", target_repo=None))
    assert "the repository of the working directory" in line


def test_the_engine_variable_is_lower_cased(monkeypatch):
    """Live-check review (N7)."""
    monkeypatch.setenv("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "  AGY ")
    assert OrchestrationConfig().orchestrator_engine == "agy"
    monkeypatch.setenv("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "Claude")
    assert OrchestrationConfig().orchestrator_engine == "claude"


def test_startup_line_says_an_unknown_engine_plainly(monkeypatch):
    """Live-check review (N7): hand-offs to an unknown engine are refused; the startup line says so."""
    monkeypatch.setenv("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "Gemini")
    line = orchestration_target_text(OrchestrationConfig(target_repo="C:/repo"))
    assert "unknown engine 'gemini'" in line and "hand-offs will be refused" in line
    assert "claude" in line and "agy" in line and "C:/repo" in line
    for engine in ("claude", "agy"):
        line = orchestration_target_text(SimpleNamespace(orchestrator_engine=engine, target_repo=None))
        assert "unknown" not in line and f"engine {engine}," in line


def test_orchestrations_models_default_and_override(monkeypatch):
    """Live check (issue 17): orchestration's own models, per engine and role."""
    names = ("ORCHESTRATOR_CLAUDE_MODEL", "ORCHESTRATOR_CLAUDE_EFFORT", "WORKER_CLAUDE_MODEL",
             "WORKER_CLAUDE_EFFORT", "ORCHESTRATOR_AGY_MODEL", "WORKER_AGY_MODEL")
    for name in names:
        monkeypatch.delenv(f"SHADOW_CURSOR_{name}", raising=False)
    config = OrchestrationConfig()
    assert (config.orchestrator_claude_model, config.orchestrator_claude_effort) == ("claude-opus-5-5", "medium")
    assert (config.worker_claude_model, config.worker_claude_effort) == ("claude-sonnet-5-5", "medium")
    assert (config.orchestrator_agy_model, config.worker_agy_model) == ("gemini-4-argon-high", "gemini-3.8-flash-medium")
    for name in names:
        monkeypatch.setenv(f"SHADOW_CURSOR_{name}", f"x-{name.lower()}")
    config = OrchestrationConfig()
    assert config.orchestrator_claude_model == "x-orchestrator_claude_model"
    assert config.worker_agy_model == "x-worker_agy_model"


# ---- #063 MM9 (decision 3): MiddlemanConfig.frontline_auto_deeper ---------------------------------

def test_the_auto_deeper_setting_is_on_by_default(monkeypatch):
    """A frontline answer tagged [DEEPER] hands the question to the middle-man by itself."""
    monkeypatch.delenv("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER", raising=False)
    assert MiddlemanConfig().frontline_auto_deeper is True


@pytest.mark.parametrize("value,expected", [("0", False), ("false", False), ("OFF", False), ("no", False),
                                            ("1", True), ("true", True), ("", True), ("   ", True)])
def test_the_auto_deeper_variable_turns_it_off_the_way_enabled_is_read(monkeypatch, value, expected):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER", value)
    assert MiddlemanConfig().frontline_auto_deeper is expected


def test_auto_deeper_is_independent_of_the_middlemans_own_switch(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER", "0")
    config = MiddlemanConfig()
    assert config.enabled is True and config.frontline_auto_deeper is False
    monkeypatch.delenv("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER", raising=False)
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_ENABLED", "0")
    config = MiddlemanConfig()
    assert config.enabled is False and config.frontline_auto_deeper is True
    assert MiddlemanConfig(frontline_auto_deeper=False).frontline_auto_deeper is False


# ---- #063 MM5b (decision 4): MiddlemanConfig.look_requires_toggle ----------------------------------


def test_the_look_requires_toggle_setting_is_off_by_default(monkeypatch):
    """By default, look works in any running turn without requiring camera toggle."""
    monkeypatch.delenv("SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA", raising=False)
    assert MiddlemanConfig().look_requires_toggle is False


@pytest.mark.parametrize("value,expected", [
    ("0", False), ("false", False), ("OFF", False), ("no", False), ("", False), ("   ", False),
    ("1", True), ("true", True), ("ON", True), ("yes", True),
])
def test_the_look_requires_toggle_variable_overrides_default(monkeypatch, value, expected):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA", value)
    assert MiddlemanConfig().look_requires_toggle is expected


def test_look_requires_toggle_explicit_argument_wins(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA", "1")
    assert MiddlemanConfig(look_requires_toggle=False).look_requires_toggle is False
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_LOOK_REQUIRES_CAMERA", "0")
    assert MiddlemanConfig(look_requires_toggle=True).look_requires_toggle is True


# ---- #063 MM10: MiddlemanConfig elevation settings ----------------------------------


def test_elevation_config_defaults():
    config = MiddlemanConfig()
    assert config.elevation_context_chars == 20_000
    assert config.elevations_dir.endswith(os.path.join("middleman", "elevations"))


def test_elevation_config_explicit_arguments():
    config = MiddlemanConfig(elevation_context_chars=10_000, elevations_dir="C:/custom/elevations")
    assert config.elevation_context_chars == 10_000
    assert config.elevations_dir == "C:/custom/elevations"


# ---- #063 MM11: MiddlemanConfig artifact settings -----------------------------------


def test_artifact_config_defaults(monkeypatch):
    monkeypatch.delenv("SHADOW_CURSOR_MIDDLEMAN_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("SHADOW_CURSOR_QUICKLOOK_COMMAND", raising=False)
    config = MiddlemanConfig()
    assert config.artifacts_dir.endswith(os.path.join("ShadowCursor", "artifacts"))
    assert config.quicklook_command == "ql"
    assert config.artifact_title_max_chars == 120
    assert config.artifact_content_max_chars == 200_000
    assert config.artifact_max_versions == 50
    assert config.artifact_daily_cap == 200


def test_artifact_config_environment_overrides(monkeypatch):
    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_ARTIFACTS_DIR", "C:/custom/artifacts")
    monkeypatch.setenv("SHADOW_CURSOR_QUICKLOOK_COMMAND", "custom_ql.exe")
    config = MiddlemanConfig()
    assert config.artifacts_dir == "C:/custom/artifacts"
    assert config.quicklook_command == "custom_ql.exe"


def test_artifact_config_explicit_arguments():
    config = MiddlemanConfig(
        artifacts_dir="C:/explicit/artifacts",
        quicklook_command="my_ql",
        artifact_title_max_chars=80,
        artifact_content_max_chars=50_000,
        artifact_max_versions=10,
        artifact_daily_cap=50,
    )
    assert config.artifacts_dir == "C:/explicit/artifacts"
    assert config.quicklook_command == "my_ql"
    assert config.artifact_title_max_chars == 80
    assert config.artifact_content_max_chars == 50_000
    assert config.artifact_max_versions == 10
    assert config.artifact_daily_cap == 50

def test_startup_line_with_target_snapshot():
    cfg = SimpleNamespace(orchestrator_engine="claude", target_repo="C:/default")
    snap_trusted = {"path": "C:/repo", "source": "launch", "trusted": True, "error": None}
    line1 = orchestration_target_text(cfg, snapshot=snap_trusted)
    assert "engine claude" in line1 and "target repo C:/repo (set at launch), trusted." in line1

    snap_untrusted = {"path": "C:/repo", "source": "settings", "trusted": False, "error": None}
    line2 = orchestration_target_text(cfg, snapshot=snap_untrusted)
    assert "(from settings.json)" in line2 and "read-only: not trusted" in line2

    snap_err = {"path": None, "source": "settings", "trusted": False, "error": "Folder does not exist"}
    line3 = orchestration_target_text(cfg, snapshot=snap_err)
    assert "target repo error: Folder does not exist" in line3


# ---- #056/#067 P5 S1: Frontline models, Middleman idle stop, HUD timings, Response error hold ----


def test_env_float_helper(monkeypatch):
    monkeypatch.delenv("TEST_FLOAT_VAR", raising=False)
    assert _env_float("TEST_FLOAT_VAR", 42.0) == 42.0

    monkeypatch.setenv("TEST_FLOAT_VAR", " 3.1415 ")
    assert _env_float("TEST_FLOAT_VAR", 42.0) == 3.1415

    for bad in ("", "   ", "foo", "nan", "inf", "-inf"):
        monkeypatch.setenv("TEST_FLOAT_VAR", bad)
        assert _env_float("TEST_FLOAT_VAR", 42.0) == 42.0


def test_frontline_engine_models_default_and_overrides(monkeypatch):
    """Frontline Claude and AGY models read SHADOW_CURSOR_FRONTLINE_* env vars."""
    for var in (
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL",
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT",
        "SHADOW_CURSOR_FRONTLINE_AGY_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = EngineConfig()
    assert cfg.claude_model == "claude-sonnet-5-5"
    assert cfg.claude_effort == "medium"
    assert cfg.agy_model == "gemini-3.8-flash-medium"

    # Set custom values
    monkeypatch.setenv("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL", "custom-claude-3-opus")
    monkeypatch.setenv("SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT", "high")
    monkeypatch.setenv("SHADOW_CURSOR_FRONTLINE_AGY_MODEL", "custom-gemini-pro")

    cfg_custom = EngineConfig()
    assert cfg_custom.claude_model == "custom-claude-3-opus"
    assert cfg_custom.claude_effort == "high"
    assert cfg_custom.agy_model == "custom-gemini-pro"

    # Blank values keep defaults
    monkeypatch.setenv("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL", "   ")
    monkeypatch.setenv("SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT", "")
    monkeypatch.setenv("SHADOW_CURSOR_FRONTLINE_AGY_MODEL", "   ")

    cfg_blank = EngineConfig()
    assert cfg_blank.claude_model == "claude-sonnet-5-5"
    assert cfg_blank.claude_effort == "medium"
    assert cfg_blank.agy_model == "gemini-3.8-flash-medium"


def test_middleman_idle_stop_default_and_overrides(monkeypatch):
    """MiddlemanConfig.idle_stop_sec reads SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC."""
    monkeypatch.delenv("SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC", raising=False)
    assert MiddlemanConfig().idle_stop_sec == 1800.0

    monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC", "3600.0")
    assert MiddlemanConfig().idle_stop_sec == 3600.0

    # Blank, unparsable, or non-finite gives default
    for bad in ("", "   ", "not_a_float", "inf", "-inf", "nan"):
        monkeypatch.setenv("SHADOW_CURSOR_MIDDLEMAN_IDLE_STOP_SEC", bad)
        assert MiddlemanConfig().idle_stop_sec == 1800.0


def test_hud_config_fields_default_and_overrides(monkeypatch):
    """HudConfig fields read their SHADOW_CURSOR_HUD_* environment variables."""
    hud_vars = {
        "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": ("roll_up_after_sec", 4.0, 10.5),
        "SHADOW_CURSOR_HUD_FADE_AFTER_SEC": ("fade_after_sec", 2.0, 5.0),
        "SHADOW_CURSOR_HUD_WAKE_HOVER_SEC": ("wake_hover_sec", 0.5, 1.2),
        "SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC": ("answer_hold_sec", 6.0, 15.0),
        "SHADOW_CURSOR_HUD_BAR_OPACITY": ("bar_alpha", 0.95, 0.75),
        "SHADOW_CURSOR_HUD_PANEL_OPACITY": ("panel_alpha", 0.92, 0.80),
    }

    # Defaults when unset
    for var in hud_vars:
        monkeypatch.delenv(var, raising=False)

    cfg = HudConfig()
    for var, (attr, default_val, _) in hud_vars.items():
        assert getattr(cfg, attr) == default_val

    # Overrides when set
    for var, (attr, _, override_val) in hud_vars.items():
        monkeypatch.setenv(var, str(override_val))

    cfg_overridden = HudConfig()
    for var, (attr, _, override_val) in hud_vars.items():
        assert getattr(cfg_overridden, attr) == override_val

    # Blank, unparsable, non-finite give defaults
    for bad in ("", "   ", "invalid", "nan", "inf", "-inf"):
        for var in hud_vars:
            monkeypatch.setenv(var, bad)
        cfg_bad = HudConfig()
        for var, (attr, default_val, _) in hud_vars.items():
            assert getattr(cfg_bad, attr) == default_val


def test_visual_config_response_error_hold_default_and_overrides(monkeypatch):
    """VisualConfig.response_card_error_hold_sec reads SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC."""
    monkeypatch.delenv("SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC", raising=False)
    assert VisualConfig().response_card_error_hold_sec == 10.0

    monkeypatch.setenv("SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC", "25.0")
    assert VisualConfig().response_card_error_hold_sec == 25.0

    # Blank, unparsable, non-finite give defaults
    for bad in ("", "   ", "bad_float", "nan", "inf"):
        monkeypatch.setenv("SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC", bad)
        assert VisualConfig().response_card_error_hold_sec == 10.0
