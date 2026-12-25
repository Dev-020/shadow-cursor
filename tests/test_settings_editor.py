"""
Tests for SettingsEditor (Step S2, Decisions 5, 7, 8).
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import settings_store
from src.config import (
    ENGINE_CONFIG,
    HUD_CONFIG,
    MIDDLEMAN_CONFIG,
    ORCHESTRATION_CONFIG,
    VISUAL_CONFIG,
)
from src.orchestration.models import RunRecord, TaskRecord
from src.orchestration.ports import WorkerEvents
from src.orchestration.worker import WorkerSession
from src.settings_editor import (
    LIVE_TARGETS,
    PAGES,
    Change,
    Row,
    SettingsEditor,
)
from test_orchestration_worker import make_spec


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


def test_pages_covers_every_registry_name_exactly_once():
    """PAGES covers every registry name in SETTINGS exactly once."""
    all_names: list[str] = []
    for _page_title, sections in PAGES:
        for _section_title, names in sections:
            all_names.extend(names)

    assert len(all_names) == len(set(all_names)), "PAGES contains duplicate setting names"
    registry_names = {s.name for s in settings_store.SETTINGS}
    assert set(all_names) == registry_names


def test_live_targets_covers_pages_and_types():
    """LIVE_TARGETS() maps each name in PAGES to a real field of real config objects with the right type."""
    targets = LIVE_TARGETS()
    all_names = [name for _, sections in PAGES for _, names in sections for name in names]
    assert set(targets.keys()) == set(all_names)

    for name in all_names:
        assert name in targets, f"{name} missing from LIVE_TARGETS"
        obj, field_name = targets[name]
        assert hasattr(obj, field_name), f"{obj} does not have field {field_name!r} for {name}"
        s = settings_store.setting(name)
        assert s is not None
        val = getattr(obj, field_name)
        if s.kind == "flag":
            assert isinstance(val, bool), f"{name} field {field_name} must be bool, got {type(val)}"
        elif s.kind in ("seconds", "fraction"):
            assert isinstance(val, (int, float)), f"{name} field {field_name} must be float, got {type(val)}"
        elif s.kind in ("text", "choice"):
            assert isinstance(val, str), f"{name} field {field_name} must be str, got {type(val)}"


@pytest.mark.medium
def test_set_now_and_next_session_updates_file_target_and_environ(tmp_path):
    """set on a 'now' name and on a 'next_session' name updates file, target, and environ."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=4.0)
    fake_orch = SimpleNamespace(worker_claude_model="claude-sonnet-5-5")
    environ: dict[str, str] = {}
    targets = {
        "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec"),
        "SHADOW_CURSOR_WORKER_CLAUDE_MODEL": (fake_orch, "worker_claude_model"),
    }

    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets=targets,
    )

    # 1. 'now' setting
    ch1 = editor.set("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 12.5)
    assert ch1 == Change(True, "HUD rolls up after (seconds): saved. It applies now.")
    assert fake_hud.roll_up_after_sec == 12.5
    assert environ["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"] == "12.5"

    loaded = settings_store.load(settings_file)
    assert loaded.values["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"] == "12.5"

    # 2. 'next_session' setting
    ch2 = editor.set("SHADOW_CURSOR_WORKER_CLAUDE_MODEL", "claude-3-opus-custom")
    assert ch2 == Change(
        True, "Worker Claude model: saved. It applies from that agent's next session."
    )
    assert fake_orch.worker_claude_model == "claude-3-opus-custom"
    assert environ["SHADOW_CURSOR_WORKER_CLAUDE_MODEL"] == "claude-3-opus-custom"

    loaded2 = settings_store.load(settings_file)
    assert loaded2.values["SHADOW_CURSOR_WORKER_CLAUDE_MODEL"] == "claude-3-opus-custom"


@pytest.mark.medium
def test_set_restart_updates_file_but_leaves_target_and_environ(tmp_path):
    """set on a 'restart' name updates file, but leaves target object and environ untouched."""
    settings_file = str(tmp_path / "settings.json")
    fake_orch = SimpleNamespace(orchestrator_engine="claude")
    environ: dict[str, str] = {}
    targets = {
        "SHADOW_CURSOR_ORCHESTRATOR_ENGINE": (fake_orch, "orchestrator_engine"),
    }

    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets=targets,
    )

    ch = editor.set("SHADOW_CURSOR_ORCHESTRATOR_ENGINE", "agy")
    assert ch == Change(
        True, "Orchestrator engine: saved. It applies after you restart Shadow Cursor."
    )

    # Target and environ are unchanged
    assert fake_orch.orchestrator_engine == "claude"
    assert "SHADOW_CURSOR_ORCHESTRATOR_ENGINE" not in environ

    # File holds it
    loaded = settings_store.load(settings_file)
    assert loaded.values["SHADOW_CURSOR_ORCHESTRATOR_ENGINE"] == "agy"


@pytest.mark.medium
def test_locked_name_refused_and_nothing_written(tmp_path):
    """A locked name is refused and writes nothing to the file."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=4.0)
    environ: dict[str, str] = {}
    targets = {
        "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec"),
    }

    editor = SettingsEditor(
        path=settings_file,
        locked=["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"],
        environ=environ,
        targets=targets,
    )

    ch = editor.set("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 10.0)
    assert ch == Change(
        False, "HUD rolls up after (seconds) is set at launch, so it can't be changed here."
    )
    assert not os.path.exists(settings_file)
    assert fake_hud.roll_up_after_sec == 4.0
    assert "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC" not in environ


@pytest.mark.medium
def test_bad_value_refused_with_check_value_problem(tmp_path):
    """A bad value is refused with check_value's problem and writes nothing."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=4.0)
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        targets={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec")},
    )

    ch = editor.set("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 9999.0)  # max is 120.0
    assert ch.ok is False
    assert "must be between 1.0 and 120.0" in ch.message
    assert not os.path.exists(settings_file)
    assert fake_hud.roll_up_after_sec == 4.0


@pytest.mark.medium
def test_unknown_setting_refused(tmp_path):
    """An unknown setting name returns Change(False, ...)."""
    editor = SettingsEditor(path=str(tmp_path / "settings.json"), locked=[])
    ch = editor.set("SHADOW_CURSOR_NOT_EXIST", "val")
    assert ch == Change(False, "Unknown setting 'SHADOW_CURSOR_NOT_EXIST'")
    ch_clear = editor.clear("SHADOW_CURSOR_NOT_EXIST")
    assert ch_clear == Change(False, "Unknown setting 'SHADOW_CURSOR_NOT_EXIST'")


@pytest.mark.medium
def test_write_failure_leaves_target_and_environ_unchanged(tmp_path, monkeypatch):
    """A write failure leaves target field and environ unchanged and returns Change(False, prob)."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=4.0)
    environ: dict[str, str] = {}
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec")},
    )

    monkeypatch.setattr(
        settings_store,
        "update_file",
        lambda *args, **kwargs: "permission denied writing settings",
    )

    ch = editor.set("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 15.0)
    assert ch == Change(False, "permission denied writing settings")
    assert fake_hud.roll_up_after_sec == 4.0
    assert "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC" not in environ


@pytest.mark.medium
def test_clear_removes_from_file_and_leaves_target_and_environ(tmp_path):
    """clear removes name from settings.json, restores default value and removes from environ (F4)."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=4.0)
    environ: dict[str, str] = {}
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec")},
    )

    editor.set("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 8.0)
    assert fake_hud.roll_up_after_sec == 8.0
    assert environ["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"] == "8.0"

    ch = editor.clear("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
    assert ch == Change(
        True,
        "HUD rolls up after (seconds): back to 4.0 s (the default). It applies now.",
    )
    # File no longer has it
    loaded = settings_store.load(settings_file)
    assert "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC" not in loaded.values
    # Live value restored to default 4.0 and removed from environ
    assert fake_hud.roll_up_after_sec == 4.0
    assert "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC" not in environ

    # Locked clear is refused
    editor.locked.add("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
    ch_locked = editor.clear("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
    assert ch_locked == Change(
        False, "HUD rolls up after (seconds) is set at launch, so it can't be changed here."
    )


@pytest.mark.medium
def test_rows_source_reporting(tmp_path):
    """rows gives source 'launch', 'settings.json', or 'default'."""
    settings_file = str(tmp_path / "settings.json")
    settings_store.update_file(
        settings_file,
        settings_updates={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": 10.0},
    )

    fake_hud = SimpleNamespace(
        roll_up_after_sec=10.0,
        fade_after_sec=2.0,
        wake_hover_sec=0.5,
        answer_hold_sec=6.0,
        bar_alpha=0.95,
        panel_alpha=0.92,
    )
    fake_vis = SimpleNamespace(
        response_card_hold_sec=15.0,
        response_card_error_hold_sec=10.0,
    )
    targets = {
        "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec"),
        "SHADOW_CURSOR_HUD_FADE_AFTER_SEC": (fake_hud, "fade_after_sec"),
        "SHADOW_CURSOR_HUD_WAKE_HOVER_SEC": (fake_hud, "wake_hover_sec"),
        "SHADOW_CURSOR_HUD_ANSWER_HOLD_SEC": (fake_hud, "answer_hold_sec"),
        "SHADOW_CURSOR_HUD_BAR_OPACITY": (fake_hud, "bar_alpha"),
        "SHADOW_CURSOR_HUD_PANEL_OPACITY": (fake_hud, "panel_alpha"),
        "SHADOW_CURSOR_RESPONSE_HOLD_SEC": (fake_vis, "response_card_hold_sec"),
        "SHADOW_CURSOR_RESPONSE_ERROR_HOLD_SEC": (fake_vis, "response_card_error_hold_sec"),
    }

    editor = SettingsEditor(
        path=settings_file,
        locked=["SHADOW_CURSOR_HUD_FADE_AFTER_SEC"],
        targets=targets,
    )

    display_rows = editor.rows("Display")
    assert len(display_rows) == 2
    hud_sec_title, hud_rows = display_rows[0]
    assert hud_sec_title == "HUD"

    by_name = {r.name: r for r in hud_rows}
    # In file, not locked -> 'settings.json'
    assert by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"].source == "settings.json"
    assert by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"].locked is False
    assert by_name["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"].value == 10.0

    # Locked -> 'launch'
    assert by_name["SHADOW_CURSOR_HUD_FADE_AFTER_SEC"].source == "launch"
    assert by_name["SHADOW_CURSOR_HUD_FADE_AFTER_SEC"].locked is True

    # Neither -> 'default'
    assert by_name["SHADOW_CURSOR_HUD_WAKE_HOVER_SEC"].source == "default"
    assert by_name["SHADOW_CURSOR_HUD_WAKE_HOVER_SEC"].locked is False

    # Unknown page returns []
    assert editor.rows("UnknownPage") == []


@pytest.mark.medium
def test_frontline_names_call_recycle(tmp_path):
    """Frontline names call recycle('claude') or recycle('agy'); other names do not."""
    recycled: list[str] = []

    def fake_recycle(engine: str) -> bool:
        recycled.append(engine)
        return True

    fake_engine = SimpleNamespace(
        claude_model="claude-sonnet-5-5",
        claude_effort="medium",
        agy_model="gemini-3.8-flash-medium",
    )
    fake_orch = SimpleNamespace(worker_claude_model="claude-sonnet-5-5")
    targets = {
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL": (fake_engine, "claude_model"),
        "SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT": (fake_engine, "claude_effort"),
        "SHADOW_CURSOR_FRONTLINE_AGY_MODEL": (fake_engine, "agy_model"),
        "SHADOW_CURSOR_WORKER_CLAUDE_MODEL": (fake_orch, "worker_claude_model"),
    }

    editor = SettingsEditor(
        path=str(tmp_path / "settings.json"),
        locked=[],
        targets=targets,
        recycle=fake_recycle,
    )

    editor.set("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL", "claude-sonnet-new")
    assert recycled == ["claude"]

    editor.set("SHADOW_CURSOR_FRONTLINE_CLAUDE_EFFORT", "high")
    assert recycled == ["claude", "claude"]

    editor.set("SHADOW_CURSOR_FRONTLINE_AGY_MODEL", "gemini-flash-new")
    assert recycled == ["claude", "claude", "agy"]

    # Non-frontline setting does not call recycle
    editor.set("SHADOW_CURSOR_WORKER_CLAUDE_MODEL", "worker-model")
    assert recycled == ["claude", "claude", "agy"]


@pytest.mark.medium
def test_decision_7_worker_model_and_command_line(tmp_path, monkeypatch):
    """Decision 7: worker made after a set of SHADOW_CURSOR_WORKER_CLAUDE_MODEL reads the new model

    through its model property, and a command line made before keeps its own command line.
    """
    settings_file = str(tmp_path / "settings.json")
    monkeypatch.setattr(ORCHESTRATION_CONFIG, "worker_claude_model", "claude-sonnet-5-5")

    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        targets={"SHADOW_CURSOR_WORKER_CLAUDE_MODEL": (ORCHESTRATION_CONFIG, "worker_claude_model")},
    )

    run = RunRecord(run_id="run-0001", goal="g")
    task = TaskRecord(id="TASK-001", title="t")
    spec1 = make_spec(run, [task], engine="claude")

    session1 = WorkerSession(spec1, WorkerEvents(), config=ORCHESTRATION_CONFIG)
    cmd1 = session1._command()
    model_idx1 = cmd1.index("--model") + 1
    assert cmd1[model_idx1] == "claude-sonnet-5-5"

    # Set new model via editor
    editor.set("SHADOW_CURSOR_WORKER_CLAUDE_MODEL", "claude-opus-5-5")

    # Worker session 2 made after the change
    spec2 = make_spec(run, [task], engine="claude")
    session2 = WorkerSession(spec2, WorkerEvents(), config=ORCHESTRATION_CONFIG)
    assert session2.model == "claude-opus-5-5"

    cmd2 = session2._command()
    model_idx2 = cmd2.index("--model") + 1
    assert cmd2[model_idx2] == "claude-opus-5-5"

    # cmd1 made before kept its own command line!
    assert cmd1[model_idx1] == "claude-sonnet-5-5"


@pytest.mark.medium
def test_defaults_match_fresh_config_in_subprocess():
    """F4: DEFAULTS matches fresh config values in a clean subprocess without .env."""
    import subprocess
    import sys

    code = """
import os, sys
from src.settings_store import SETTINGS
from src.settings_editor import DEFAULTS, LIVE_TARGETS
targets = LIVE_TARGETS()
assert len(DEFAULTS) == len(SETTINGS) == 33
for s in SETTINGS:
    obj, field = targets[s.name]
    raw = getattr(obj, field)
    if s.kind == 'flag':
        val = bool(raw)
    elif s.kind in ('seconds', 'fraction'):
        val = float(raw)
    else:
        val = str(raw) if raw is not None else ''
    exp = DEFAULTS[s.name]
    assert val == exp, f'{s.name}: {val!r} != {exp!r}'
    assert type(val) is type(exp), f'{s.name}: {type(val)} is not {type(exp)}'
print('DEFAULTS OK')
"""
    worktree_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    clean_env = {
        "SHADOW_CURSOR_SKIP_DOTENV": "1",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "PATH": os.environ.get("PATH", ""),
        "LOCALAPPDATA": os.environ.get("LOCALAPPDATA", r"C:\Users\user\AppData\Local"),
        "PYTHONPATH": worktree_root,
    }
    for k in list(clean_env.keys()):
        if k.startswith("SHADOW_CURSOR_") and k != "SHADOW_CURSOR_SKIP_DOTENV":
            del clean_env[k]

    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=worktree_root,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"Subprocess failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert "DEFAULTS OK" in res.stdout


@pytest.mark.medium
def test_clear_with_dotenv_wins_over_default(tmp_path):
    """F4: A valid .env value wins over the default on Clear."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=4.0)
    environ: dict[str, str] = {}
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec")},
        dotenv=lambda: {"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": "6.5"},
    )
    editor.set("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 12.0)
    assert fake_hud.roll_up_after_sec == 12.0

    ch = editor.clear("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
    assert ch == Change(
        True,
        "HUD rolls up after (seconds): back to 6.5 s (from .env). It applies now.",
    )
    assert fake_hud.roll_up_after_sec == 6.5
    assert environ["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"] == "6.5"


@pytest.mark.medium
def test_clear_with_dotenv_flag_coercion(tmp_path):
    """F4: A .env flag 'yes' coerces to True and reports 'back to on (from .env)'."""
    settings_file = str(tmp_path / "settings.json")
    fake_mm = SimpleNamespace(frontline_auto_deeper=False)
    environ: dict[str, str] = {}
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets={"SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER": (fake_mm, "frontline_auto_deeper")},
        dotenv=lambda: {"SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER": "yes"},
    )
    editor.set("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER", False)
    assert fake_mm.frontline_auto_deeper is False

    ch = editor.clear("SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER")
    assert ch == Change(
        True,
        "Middle-man auto deeper: back to on (from .env). It applies now.",
    )
    assert fake_mm.frontline_auto_deeper is True
    assert environ["SHADOW_CURSOR_MIDDLEMAN_AUTO_DEEPER"] == "yes"


@pytest.mark.medium
def test_clear_with_invalid_dotenv_falls_back_to_default(tmp_path):
    """F4: An invalid .env value falls back to DEFAULTS[name] and removes name from environ."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=4.0)
    environ: dict[str, str] = {}
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec")},
        dotenv=lambda: {"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": "not-a-number"},
    )
    editor.set("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC", 8.0)
    assert fake_hud.roll_up_after_sec == 8.0

    ch = editor.clear("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
    assert ch == Change(
        True,
        "HUD rolls up after (seconds): back to 4.0 s (the default). It applies now.",
    )
    assert fake_hud.roll_up_after_sec == 4.0
    assert "SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC" not in environ


@pytest.mark.medium
def test_clear_frontline_model_calls_recycle(tmp_path):
    """F4: Clearing a frontline model calls recycle('claude') or recycle('agy')."""
    settings_file = str(tmp_path / "settings.json")
    recycled = []
    fake_engine = SimpleNamespace(claude_model="claude-sonnet-custom", agy_model="gemini-custom")
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        targets={
            "SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL": (fake_engine, "claude_model"),
            "SHADOW_CURSOR_FRONTLINE_AGY_MODEL": (fake_engine, "agy_model"),
        },
        recycle=recycled.append,
    )
    editor.set("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL", "claude-sonnet-custom")
    assert recycled == ["claude"]
    recycled.clear()

    ch = editor.clear("SHADOW_CURSOR_FRONTLINE_CLAUDE_MODEL")
    assert ch == Change(
        True,
        "Frontline Claude model: back to claude-sonnet-5-5 (the default). It applies from that agent's next session.",
    )
    assert fake_engine.claude_model == "claude-sonnet-5-5"
    assert recycled == ["claude"]
    recycled.clear()

    editor.set("SHADOW_CURSOR_FRONTLINE_AGY_MODEL", "gemini-custom")
    assert recycled == ["agy"]
    recycled.clear()

    ch_agy = editor.clear("SHADOW_CURSOR_FRONTLINE_AGY_MODEL")
    assert ch_agy == Change(
        True,
        "Frontline AGY model: back to gemini-helium-medium (the default). It applies from that agent's next session.",
    )
    assert fake_engine.agy_model == "gemini-helium-medium"
    assert recycled == ["agy"]


def test_agy_defaults_match_between_config_and_settings_editor_and_avoid_removed_models(monkeypatch):
    from src.config import EngineConfig, MiddlemanConfig, OrchestrationConfig
    from src.settings_editor import DEFAULTS

    for key in (
        "SHADOW_CURSOR_FRONTLINE_AGY_MODEL",
        "SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL",
        "SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL",
        "SHADOW_CURSOR_WORKER_AGY_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)

    engine_cfg = EngineConfig()
    mm_cfg = MiddlemanConfig()
    orch_cfg = OrchestrationConfig()

    pairs = {
        "SHADOW_CURSOR_FRONTLINE_AGY_MODEL": engine_cfg.agy_model,
        "SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL": mm_cfg.agy_model,
        "SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL": orch_cfg.orchestrator_agy_model,
        "SHADOW_CURSOR_WORKER_AGY_MODEL": orch_cfg.worker_agy_model,
    }
    for key, cfg_val in pairs.items():
        assert DEFAULTS[key] == cfg_val, f"Mismatch for {key}: {DEFAULTS[key]!r} != {cfg_val!r}"
        assert not cfg_val.startswith("gemini-3.8-"), f"{key} uses removed model {cfg_val!r}"
        assert not cfg_val.startswith("gemini-4-argon-"), f"{key} uses removed model {cfg_val!r}"
        assert not DEFAULTS[key].startswith("gemini-3.8-")
        assert not DEFAULTS[key].startswith("gemini-4-argon-")

    assert pairs["SHADOW_CURSOR_FRONTLINE_AGY_MODEL"] == "gemini-helium-medium"
    assert pairs["SHADOW_CURSOR_MIDDLEMAN_AGY_MODEL"] == "gemini-helium-medium"
    assert pairs["SHADOW_CURSOR_WORKER_AGY_MODEL"] == "gemini-helium-medium"
    assert pairs["SHADOW_CURSOR_ORCHESTRATOR_AGY_MODEL"] == "gemini-4-neon-high"


@pytest.mark.medium
def test_clear_restart_setting_leaves_live_and_environ_untouched(tmp_path):
    """F4: Clearing a restart setting removes from file, leaves live and environ alone, and states restart sentence."""
    settings_file = str(tmp_path / "settings.json")
    fake_mm = SimpleNamespace(enabled=True)
    environ: dict[str, str] = {"SHADOW_CURSOR_MIDDLEMAN_ENABLED": "1"}
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets={"SHADOW_CURSOR_MIDDLEMAN_ENABLED": (fake_mm, "enabled")},
    )
    editor.set("SHADOW_CURSOR_MIDDLEMAN_ENABLED", False)

    ch = editor.clear("SHADOW_CURSOR_MIDDLEMAN_ENABLED")
    assert ch == Change(
        True,
        "Middle-man enabled: back to on (the default). It applies after you restart Shadow Cursor.",
    )
    assert fake_mm.enabled is True
    assert environ["SHADOW_CURSOR_MIDDLEMAN_ENABLED"] == "1"
    loaded = settings_store.load(settings_file)
    assert "SHADOW_CURSOR_MIDDLEMAN_ENABLED" not in loaded.values


@pytest.mark.medium
def test_clear_failed_write_changes_nothing(tmp_path, monkeypatch):
    """F4: A failed update_file during clear returns problem and changes nothing live or in environ."""
    settings_file = str(tmp_path / "settings.json")
    fake_hud = SimpleNamespace(roll_up_after_sec=8.0)
    environ: dict[str, str] = {"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": "8.0"}
    editor = SettingsEditor(
        path=settings_file,
        locked=[],
        environ=environ,
        targets={"SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC": (fake_hud, "roll_up_after_sec")},
    )
    monkeypatch.setattr(settings_store, "update_file", lambda *args, **kwargs: "disk full error")

    ch = editor.clear("SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC")
    assert ch == Change(False, "disk full error")
    assert fake_hud.roll_up_after_sec == 8.0
    assert environ["SHADOW_CURSOR_HUD_ROLL_UP_AFTER_SEC"] == "8.0"
