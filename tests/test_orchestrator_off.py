"""
Tests for #169 P1 S1: the orchestrator switch defaults off and fails closed across
config, settings, startup, capsule/HUD Alt + F1 hand-off, [ELEVATE], and saved runs.
"""

from __future__ import annotations

import os
import sys
import threading
import types
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication

import src.main as main_module
import src.prompt_bar as prompt_bar_module
from src.cli_session import EnginePool, TurnContext
from src.config import HISTORY_CONFIG, ORCHESTRATION_CONFIG, OrchestrationConfig
from src.hud import HudWindow
from src.orchestration import ledger
from src.orchestration.models import RunStatus
from src.orchestration.orchestrator import HANDOFF_OFF, describe_hand_off
from src.prompt_bar import PromptBarWindow
from src.settings_editor import DEFAULTS, LIVE_TARGETS, PAGES, SettingsEditor
from src.settings_store import setting
from src.transcript import TranscriptRecorder


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


# ---- Decision 1: Switch default and env words --------------------------------------------------

def test_switch_defaults_off(monkeypatch):
    monkeypatch.delenv("SHADOW_CURSOR_ORCHESTRATOR_ENABLED", raising=False)
    assert OrchestrationConfig().enabled is False
    assert ORCHESTRATION_CONFIG.enabled is False


@pytest.mark.parametrize("raw, expected", [
    ("", False),
    ("   ", False),
    ("0", False),
    ("false", False),
    ("FALSE", False),
    ("no", False),
    ("off", False),
    ("maybe", False),
    ("enabled", False),
    ("2", False),
    ("1", True),
    ("true", True),
    ("TRUE", True),
    ("True", True),
    ("yes", True),
    ("YES", True),
    ("on", True),
    ("ON", True),
    ("  on  ", True),
])
def test_switch_only_accepts_on_words(monkeypatch, raw, expected):
    monkeypatch.setenv("SHADOW_CURSOR_ORCHESTRATOR_ENABLED", raw)
    assert OrchestrationConfig().enabled is expected


# ---- Decision 2: Settings registry, defaults, live targets, page -------------------------------

def test_settings_registry_and_editor_include_orchestrator_switch(tmp_path):
    s = setting("SHADOW_CURSOR_ORCHESTRATOR_ENABLED")
    assert s is not None
    assert (s.kind, s.group, s.applies, s.label) == ("flag", "agents", "restart", "Orchestrator")
    assert DEFAULTS["SHADOW_CURSOR_ORCHESTRATOR_ENABLED"] is False
    assert LIVE_TARGETS()["SHADOW_CURSOR_ORCHESTRATOR_ENABLED"] == (ORCHESTRATION_CONFIG, "enabled")

    agents_sections = dict(dict(PAGES)["Agents"])
    assert agents_sections["Orchestrator"][0] == "SHADOW_CURSOR_ORCHESTRATOR_ENABLED"

    editor = SettingsEditor(str(tmp_path / "settings.json"), locked=(), environ={})
    agents_rows = dict(editor.rows("Agents"))
    first_row = agents_rows["Orchestrator"][0]
    assert first_row.name == "SHADOW_CURSOR_ORCHESTRATOR_ENABLED"
    assert first_row.label == "Orchestrator"
    assert first_row.value is False
    assert first_row.applies == "restart"


# ---- Decision 4: Startup functions fail closed when off ----------------------------------------

def test_build_run_host_calls_no_factory_when_off():
    def fail(*args, **kwargs):
        raise AssertionError("factory must not be called while the orchestrator is off")

    off_cfg = replace(ORCHESTRATION_CONFIG, enabled=False)
    assert main_module.build_run_host(
        False,
        scheduler_factory=fail,
        tools_factory=fail,
        host_factory=fail,
        config=off_cfg,
    ) is None


def test_cursor_and_watcher_return_none_when_off(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("must not touch ledger or RunWatcher while the orchestrator is off")

    monkeypatch.setattr(main_module, "live_runs", types.SimpleNamespace(notification_cursor=fail))
    monkeypatch.setattr(main_module, "RunWatcher", fail)
    off_cfg = replace(ORCHESTRATION_CONFIG, enabled=False)
    assert main_module.take_notification_cursor(False, config=off_cfg) is None
    assert main_module.build_run_watcher(False, 42, config=off_cfg) is None


def test_report_unfinished_runs_while_off_counts_only_non_legacy_unfinished(capsys):
    runs = [
        types.SimpleNamespace(legacy=False, status=RunStatus.ACTIVE),
        types.SimpleNamespace(legacy=False, status=RunStatus.DONE),
        types.SimpleNamespace(legacy=False, status=RunStatus.FAILED),
        types.SimpleNamespace(legacy=False, status=RunStatus.CANCELLED),
        types.SimpleNamespace(legacy=True, status=RunStatus.ACTIVE),
        types.SimpleNamespace(legacy=False, status=RunStatus.ACTIVE),
    ]
    t = main_module.report_unfinished_runs_while_off(None, list_runs=lambda: runs)
    t.join(timeout=5.0)
    assert not t.is_alive()
    out = capsys.readouterr().out
    assert out.strip() == (
        "[Shadow Cursor] 2 unfinished run(s) are kept; nothing changes them while the orchestrator is off."
    )


def test_report_unfinished_runs_while_off_logs_read_failure(capsys):
    def boom():
        raise OSError("locked")

    t = main_module.report_unfinished_runs_while_off(None, list_runs=boom)
    t.join(timeout=5.0)
    out = capsys.readouterr().out
    assert "Could not count unfinished runs" in out
    assert "locked" in out


@pytest.mark.medium
def test_saved_unfinished_run_is_byte_identical_after_startup_off(tmp_path, capsys):
    """Decision 11: opening the ledger and running the off-mode startup helpers leaves a saved
    unfinished run byte-identical."""
    runs_root = tmp_path / "runs"
    run = ledger.open_run("keep this work", repo=str(tmp_path), base_branch="main", runs_root=runs_root)
    ledger.close_connections(runs_root)

    db_path = ledger.db_path(runs_root)
    before = db_path.read_bytes()

    off_cfg = replace(ORCHESTRATION_CONFIG, enabled=False)
    assert main_module.build_run_host(False, config=off_cfg) is None
    assert main_module.take_notification_cursor(False, config=off_cfg) is None
    assert main_module.build_run_watcher(False, None, config=off_cfg) is None

    def _list():
        return ledger.list_runs(runs_root=runs_root)

    t = main_module.report_unfinished_runs_while_off(None, list_runs=_list)
    t.join(timeout=5.0)
    ledger.close_connections(runs_root)

    assert db_path.read_bytes() == before
    out = capsys.readouterr().out
    assert f"1 unfinished run(s) are kept" in out
    assert run.run_id


# ---- Decisions 3 & 5: Capsule & HUD Alt + F1 and [ELEVATE] when off ----------------------------

class _ExplodingHost:
    def hand_off(self, *args, **kwargs):
        raise AssertionError("hand_off must never be called while the orchestrator is off")


def _make_bar(tmp_path, monkeypatch, *, host=None, orchestrator_enabled=None, allow_model_elevation=None):
    history = replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
    )
    pool = EnginePool()
    sent = []
    captures = []
    shown = []
    monkeypatch.setattr(pool, "send_prompt", sent.append)

    def fake_capture(*args, **kwargs):
        captures.append((args, kwargs))
        raise AssertionError("screen capture must not run for Alt + F1 while off")

    monkeypatch.setattr(prompt_bar_module, "capture_cursor_monitor_to_file", fake_capture)
    bar = PromptBarWindow(
        pool,
        recorder=TranscriptRecorder(history),
        run_host=host,
        orchestrator_enabled=orchestrator_enabled,
        allow_model_elevation=allow_model_elevation,
    )
    real_show = bar.response_card.show_response
    monkeypatch.setattr(
        bar.response_card,
        "show_response",
        lambda engine, text, **kw: (shown.append((engine, text)), real_show(engine, text, **kw)),
    )
    return bar, pool, sent, captures, shown


def _close_widget(widget, pool=None):
    for t in threading.enumerate():
        if t.name == "ShadowCursorHandOff":
            t.join(timeout=2.0)
    if hasattr(widget, "response_card"):
        widget.response_card.dismiss()
        widget.response_card.close()
        widget.response_card.deleteLater()
    widget.close()
    widget.deleteLater()
    if pool is not None:
        pool.shutdown()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    QApplication.instance().processEvents()


def test_describe_hand_off_off():
    assert describe_hand_off({"off": True}) == HANDOFF_OFF


@pytest.mark.medium
def test_capsule_alt_f1_off_discards_host_captures_nothing_keeps_text(app, tmp_path, monkeypatch):
    bar, pool, sent, captures, shown = _make_bar(
        tmp_path,
        monkeypatch,
        host=_ExplodingHost(),
        orchestrator_enabled=False,
        allow_model_elevation=True,
    )
    try:
        assert bar.run_host is None
        assert bar.allow_model_elevation is False

        bar.input_box.setText("refactor the engine")
        bar.input_box.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F1, Qt.KeyboardModifier.AltModifier))
        assert sent == []
        assert captures == []
        assert shown[-1] == ("orchestrator", HANDOFF_OFF)
        assert bar.remembered_text == "refactor the engine"
    finally:
        _close_widget(bar, pool)


@pytest.mark.medium
def test_pointing_rules_require_orchestrator_enabled_for_elevate(monkeypatch):
    """Decision 5: [ELEVATE] is not offered in pointing rules while the orchestrator is off,
    even when allow_model_elevation is True. Loads a fresh copy under a temporary module name
    so src.pointing's classes keep their identity."""
    import importlib.util
    from src import pointing as real_pointing

    def _load_fresh(enabled: bool, allow_elevation: bool):
        monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", enabled)
        monkeypatch.setattr(ORCHESTRATION_CONFIG, "allow_model_elevation", allow_elevation)
        mod_name = "pointing_fresh_r1_check"
        spec = importlib.util.spec_from_file_location(mod_name, real_pointing.__file__)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, mod_name, module)
        spec.loader.exec_module(module)
        return module

    orig_screen_capture = real_pointing.ScreenCapture
    off_mod = _load_fresh(False, True)
    for rules in (
        off_mod.AGY_POINTING_RULES,
        off_mod.HERMES_POINTING_RULES,
        off_mod.CLAUDE_POINTING_RULES,
        off_mod.PI_POINTING_RULES,
    ):
        assert "[ELEVATE]" not in rules

    on_mod = _load_fresh(True, True)
    for rules in (
        on_mod.AGY_POINTING_RULES,
        on_mod.HERMES_POINTING_RULES,
        on_mod.CLAUDE_POINTING_RULES,
        on_mod.PI_POINTING_RULES,
    ):
        assert "[ELEVATE]" in rules

    assert real_pointing.ScreenCapture is orig_screen_capture


@pytest.mark.medium
def test_capsule_elevate_not_parsed_when_off(app, tmp_path, monkeypatch):
    bar, pool, sent, captures, shown = _make_bar(
        tmp_path,
        monkeypatch,
        host=_ExplodingHost(),
        orchestrator_enabled=False,
        allow_model_elevation=True,
    )
    try:
        ctx = TurnContext(prompt="rename everything", capture=None)
        bar._on_engine_done("claude", "This needs edits. [ELEVATE]", ctx)
        assert sent == []
        assert shown[-1] == ("claude", "This needs edits. [ELEVATE]")
    finally:
        _close_widget(bar, pool)


@pytest.mark.medium
def test_hud_alt_f1_off_shows_handoff_off_and_keeps_text(app, tmp_path, monkeypatch):
    bar, pool, sent, captures, shown = _make_bar(
        tmp_path,
        monkeypatch,
        host=_ExplodingHost(),
        orchestrator_enabled=False,
    )
    hud = HudWindow(pool, bar.thread, prompt_bar=bar, state_path=str(tmp_path / "hud.json"))
    try:
        hud.input_box.setText("do a multi-file fix")
        result = hud.hand_off_prompt()
        assert result is False
        assert sent == []
        assert captures == []
        assert shown[-1] == ("orchestrator", HANDOFF_OFF)
        assert hud.input_box.text() == "do a multi-file fix"
    finally:
        _close_widget(hud)
        _close_widget(bar, pool)


@pytest.mark.medium
def test_main_off_prints_one_line_and_skips_orchestrator_wiring(monkeypatch, capsys):
    """When the orchestrator is off (default), main() prints ORCHESTRATOR_OFF_LINE, skips
    target_state.migrate_from_ledger, builds no run_host/cursor/watcher, and runs the
    read-only unfinished-runs check instead of start_run_host."""
    rec = []

    class Signal:
        def __init__(self):
            self.slots = []

        def connect(self, slot):
            self.slots.append(slot)

    class App:
        def __init__(self, argv):
            self.aboutToQuit = Signal()

        def exec(self):
            for fn in self.aboutToQuit.slots:
                fn()
            return 0

    class Overlay:
        def __init__(self, cq):
            self.command_queue = cq
            self.stack = object()
            self.pill = types.SimpleNamespace(
                on_live_summary=lambda *a: None,
                on_notification=lambda *a: None,
                set_dashboard_visible=lambda *a: None,
            )

        def show(self):
            pass

        def clear_all(self):
            pass

    class Pool:
        def start(self):
            pass

        def shutdown(self):
            pass

        def recycle_when_idle(self, key):
            return True

    class Store:
        def start(self):
            pass

        def stop(self):
            pass

    class FakeConversations:
        def __init__(self, **kwargs):
            pass

        def timeline(self):
            return types.SimpleNamespace()

    class PromptBar:
        def __init__(self, *args, **kwargs):
            self.turn_recorded = Signal()
            self.run_host = kwargs.get("run_host")

        def set_hud(self, hud):
            pass

        def set_middleman_turns(self, turns):
            pass

        def set_cancel_hotkey(self, hk):
            pass

        def show_middleman_card(self, text):
            pass

        def toggle_bar(self):
            pass

    class FakeHud:
        def __init__(self, *args, **kwargs):
            self.elevation_approved = Signal()
            self.elevation_declined = Signal()
            self.artifact_open_requested = Signal()
            self.artifact_save_as_requested = Signal()

    class Hotkey:
        def __init__(self):
            self.hotkey_triggered = Signal()

        def start(self):
            pass

        def stop(self):
            pass

    class CancelHotkey:
        def start(self):
            pass

        def stop(self):
            pass

    class Dashboard:
        def __init__(self, **kwargs):
            self.visibility_changed = Signal()
            self.inspector_widget = types.SimpleNamespace(
                work_log_view=types.SimpleNamespace(add_prompt_turn=lambda r: None)
            )
            self.run_host = kwargs.get("run_host")
            self.run_watcher = kwargs.get("run_watcher")

        def toggle_dashboard(self):
            pass

        def close(self):
            pass

    class FakeTargetState:
        def __init__(self, **kwargs):
            pass

        def migrate_from_ledger(self, fn):
            rec.append("migrate_from_ledger")
            return []

        def is_trusted(self, path):
            return False

        def verify_command_for(self, path):
            return None

        def set_run_control(self, *a):
            rec.append("set_run_control")

        def snapshot(self):
            return {}

        def add_listener(self, fn):
            pass

    def fail_called(name):
        def _inner(*a, **kw):
            raise AssertionError(f"{name} must not be called while off")
        return _inner

    monkeypatch.setattr(main_module.ORCHESTRATION_CONFIG, "enabled", False)
    monkeypatch.setattr(main_module.MIDDLEMAN_CONFIG, "enabled", False)
    monkeypatch.setattr(main_module.sys, "argv", ["main.py"])
    monkeypatch.setattr(main_module, "TargetState", FakeTargetState)
    monkeypatch.setattr(main_module, "enable_dpi_awareness", lambda: None)
    monkeypatch.setattr(main_module, "install_app_identity", lambda: None)
    monkeypatch.setattr(main_module, "configure_logging", lambda: None)
    monkeypatch.setattr(main_module, "write_app_icon", lambda: None)
    monkeypatch.setattr(main_module, "run_bridge_server", lambda *a, **kw: None)
    monkeypatch.setattr(main_module, "_open_ledger_database", lambda cs=None: cs.start() if cs else None)
    monkeypatch.setattr(main_module, "QApplication", App)
    monkeypatch.setattr(main_module, "OverlayWindow", Overlay)
    monkeypatch.setattr(main_module, "EnginePool", Pool)
    monkeypatch.setattr(main_module, "ConversationStore", Store)
    monkeypatch.setattr(main_module, "Conversations", FakeConversations)
    monkeypatch.setattr(main_module, "PromptBarWindow", PromptBar)
    monkeypatch.setattr(main_module, "HudWindow", FakeHud)
    monkeypatch.setattr(main_module, "GlobalHotkeyListener", Hotkey)
    monkeypatch.setattr(main_module, "GlobalCancelHotkey", CancelHotkey)
    monkeypatch.setattr(main_module, "DashboardCanvas", Dashboard)
    monkeypatch.setattr(main_module, "install_quit_on_interrupt", lambda app: None)
    monkeypatch.setattr(main_module, "install_tray", lambda *a, **kw: None)
    monkeypatch.setattr(main_module, "start_run_host", fail_called("start_run_host"))
    monkeypatch.setattr(main_module, "RunWatcher", fail_called("RunWatcher"))
    monkeypatch.setattr(main_module, "TrayToasts", fail_called("TrayToasts"))
    monkeypatch.setattr(
        main_module,
        "live_runs",
        types.SimpleNamespace(notification_cursor=fail_called("notification_cursor")),
    )
    monkeypatch.setattr(
        main_module,
        "report_unfinished_runs_while_off",
        lambda lt: rec.append("report_unfinished_runs_while_off"),
    )
    keyboard = types.ModuleType("keyboard")
    keyboard.add_hotkey = lambda *a, **kw: None
    keyboard.unhook_all_hotkeys = lambda: None
    monkeypatch.setitem(sys.modules, "keyboard", keyboard)

    with pytest.raises(SystemExit) as exc:
        main_module.main()
    assert exc.value.code == 0

    assert rec == ["report_unfinished_runs_while_off"]
    out = capsys.readouterr().out
    assert main_module.ORCHESTRATOR_OFF_LINE in out
    assert "Alt + F1 hands the prompt to the orchestrator" not in out
    assert "Orchestration: engine" not in out


# ---- S2: Decisions 6, 7, 8 (middle-man tool, instructions, login text) ------------------------

@pytest.mark.parametrize("engine", ["claude", "agy", "pi"])
def test_propose_elevation_needs_orchestrator_and_drops_from_catalogue(monkeypatch, engine):
    from src.middleman.tools import TOOL_SPECS, get_spec, mcp_tool_list, tool_names, tools_for

    flagged = [s.name for s in TOOL_SPECS if s.needs_orchestrator]
    assert flagged == ["propose_elevation"]
    spec = get_spec("propose_elevation")
    assert spec is not None

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", False)
    assert spec.serves(engine) is False
    assert "propose_elevation" not in tool_names(engine)
    assert "propose_elevation" not in [s.name for s in tools_for(engine)]
    assert "propose_elevation" not in [e["name"] for e in mcp_tool_list(engine)]

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", True)
    assert spec.serves(engine) is True
    assert "propose_elevation" in tool_names(engine)
    assert "propose_elevation" in [s.name for s in tools_for(engine)]
    assert "propose_elevation" in [e["name"] for e in mcp_tool_list(engine)]


@pytest.mark.parametrize("engine", ["claude", "agy", "pi"])
def test_middleman_service_refuses_propose_elevation_when_off(monkeypatch, tmp_path, engine):
    from src.middleman.access import ReadAccess
    from src.middleman.service import Forbidden, MiddlemanToolService

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", False)
    called = []

    def fail_elevate(args):
        called.append(args)
        raise AssertionError("elevate callback must never run while the orchestrator is off")

    access = ReadAccess(roots=(str(tmp_path),), denied=())
    service = MiddlemanToolService()
    try:
        token = service.open_session(engine, access, elevate=fail_elevate)
        assert token is not None
        assert "propose_elevation" not in [s.name for s in service.tools_for(token)]
        with pytest.raises(Forbidden):
            service.call(token, "propose_elevation", {"goal": "edit files"})
        assert called == []
    finally:
        service.shutdown()


def test_middleman_host_do_propose_elevation_refuses_when_off():
    from src.middleman.host import MiddlemanHost

    target_calls = []
    events = []

    class Listener:
        def __getattr__(self, name):
            def _record(*args, **kwargs):
                events.append((name, args, kwargs))
            return _record

    def fail_target():
        target_calls.append(True)
        raise AssertionError("elevation_target must not be called while the orchestrator is off")

    off_cfg = replace(ORCHESTRATION_CONFIG, enabled=False)
    host = MiddlemanHost(
        Listener(),
        orchestration_config=off_cfg,
        elevation_target=fail_target,
    )
    ctx = types.SimpleNamespace(exchange_id="ex-1")
    with host._lock:
        host._generation = 1
        host._session = object()
        host._running = ctx
    result = host._do_propose_elevation(1, {"goal": "refactor everything"})
    assert "refused" in result
    assert "turned off" in result["refused"]
    assert target_calls == []
    assert host._elevation_proposed_in_turn is False


def test_middleman_instructions_off_and_on_per_engine(monkeypatch):
    from src.middleman.engine_adapters import AgyMiddlemanAdapter
    from src.middleman.instructions import (
        MIDDLEMAN_ELEVATION_PARAGRAPH,
        MIDDLEMAN_INSTRUCTIONS_V0,
        middleman_instructions,
        pi_system_prompt,
    )

    expected_off_intro = (
        "You are the middle-man inside Shadow Cursor, a desktop assistant. "
        "A fast pointing agent answers quick questions about the user's screen; "
        "you are the patient explainer for questions that need more than a sentence."
    )

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", False)
    for eng in ("claude", "agy", "pi"):
        text_off = middleman_instructions(eng)
        assert text_off.split("\n\n", 1)[0] == expected_off_intro
        assert MIDDLEMAN_ELEVATION_PARAGRAPH.strip() not in text_off
        assert "propose_elevation" not in text_off
        assert "orchestrator" not in text_off.lower()

    pi_off = pi_system_prompt(["C:/repo"])
    assert pi_off.split("\n\n", 1)[0] == expected_off_intro
    assert "propose_elevation" not in pi_off
    assert "orchestrator" not in pi_off.lower()

    agy_session = types.SimpleNamespace(
        _instructions_sent=False,
        access=types.SimpleNamespace(roots=("C:/repo",)),
        has_tools=False,
    )
    agy_turn = types.SimpleNamespace(context=types.SimpleNamespace(prompt="explain", capture=None))
    agy_off_payload = AgyMiddlemanAdapter().build_payload(agy_session, agy_turn)["message"]["content"]
    assert agy_off_payload.split("\n\n", 1)[0] == expected_off_intro
    assert "orchestrator" not in agy_off_payload.lower()

    monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", True)
    for eng in ("claude", "agy", "pi"):
        text_on = middleman_instructions(eng)
        assert text_on.startswith(MIDDLEMAN_INSTRUCTIONS_V0.strip())
        assert MIDDLEMAN_ELEVATION_PARAGRAPH.strip() in text_on

    pi_on = pi_system_prompt(["C:/repo"])
    assert pi_on.startswith(MIDDLEMAN_INSTRUCTIONS_V0.strip())
    assert MIDDLEMAN_ELEVATION_PARAGRAPH.strip() in pi_on

    agy_session_on = types.SimpleNamespace(
        _instructions_sent=False,
        access=types.SimpleNamespace(roots=("C:/repo",)),
        has_tools=False,
    )
    agy_on_payload = AgyMiddlemanAdapter().build_payload(agy_session_on, agy_turn)["message"]["content"]
    assert agy_on_payload.startswith(MIDDLEMAN_INSTRUCTIONS_V0.strip())


def test_engine_profiles_agents_login_text_names_middleman(tmp_path, monkeypatch, capsys):
    from src import engine_profiles
    from src.config import ENGINE_CONFIG

    assert "middle-man" in engine_profiles.AGENTS_NOT_LOGGED_IN_NOTICE
    assert engine_profiles.AGENTS_LOGIN_COMMAND in engine_profiles.AGENTS_NOT_LOGGED_IN_NOTICE

    calls = []
    monkeypatch.setattr(engine_profiles.subprocess, "call", lambda cmd, **kw: calls.append(cmd) or 0)
    cfg = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "profiles"), claude_workspace_dir=str(tmp_path / "ws"))
    rc = engine_profiles.login_claude(cfg, profile="agents")
    assert rc == 0
    assert calls == [[cfg.claude_bin]]
    out = capsys.readouterr().out
    assert "middle-man" in out


# ---- S3: Decisions 9 & 10 (Full Shadow and Settings pages when off) ----------------------------

@pytest.mark.medium
def test_dashboard_off_widgets_tabs_topbar_and_no_run_attach(app, tmp_path):
    from src.dashboard import DashboardCanvas

    runs_root = tmp_path / "runs"

    class ExplodingHost:
        def start_run(self, *a, **kw):
            raise AssertionError("run_host.start_run must never be called while off")

    class ExplodingWatcher:
        def __getattr__(self, name):
            raise AssertionError(f"run_watcher.{name} must never be touched while off")

    dash = DashboardCanvas(
        demo=False,
        runs_root=runs_root,
        run_host=ExplodingHost(),
        run_watcher=ExplodingWatcher(),
        orchestrator_enabled=False,
    )
    try:
        assert dash.run_host is None
        assert dash.run_watcher is None

        # Top bar parts
        assert dash.topbar.task_label.isHidden()
        assert dash.topbar.task_label.text() == ""
        assert dash.topbar.step_badge.isHidden()
        assert dash.topbar.stats_label.isHidden()
        assert dash.topbar.run_controls.isHidden()
        assert dash.topbar.widget_tray.idle_toggle_btn.isHidden()

        # Shelf widgets
        pill_ids = [p.target_widget.widget_id for p in dash.topbar.widget_tray.pills]
        assert pill_ids == ["inspector", "artifacts", "settings"]
        assert "chat" not in pill_ids
        assert "status" not in pill_ids

        # Visible widgets & placement
        assert not dash.inspector_widget.isHidden()
        assert not dash.artifacts_widget.isHidden()
        assert dash.chat_widget.isHidden()
        assert dash.status_widget.isHidden()
        assert dash.settings_widget.isHidden()
        assert dash.artifacts_widget.x() == dash.chat_widget.x()

        # Inspector: Work log tab only, stays selected, no skeleton, no ticker text
        insp = dash.inspector_widget
        assert insp.tab_buttons[2].isHidden() is False
        assert insp.tab_buttons[0].isHidden() is True
        assert insp.tab_buttons[1].isHidden() is True
        assert insp.tab_buttons[3].isHidden() is True
        assert insp.stack.currentIndex() == 2
        assert insp.status_ticker.isHidden() is True
        assert insp.status_ticker.label.text() == ""
        insp.set_active_tab(0)
        assert insp.stack.currentIndex() == 2
        insp.set_empty_state(True)
        assert insp.stack.currentIndex() == 2

        # launch_run touches no ledger; _attach_run attaches nothing
        dash.launch_run("refactor everything")
        assert ledger.list_runs(runs_root=runs_root) == []
        dash._attach_run("run-0001")
        assert dash.orchestration_state.run_id is None
    finally:
        dash.close()
        dash.deleteLater()
        ledger.close_connections(runs_root)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        app.processEvents()


@pytest.mark.medium
def test_settings_agents_off_shows_only_switch_in_orchestrator_and_no_workers(app, tmp_path):
    from src.settings_editor import PAGES, SettingsEditor
    from src.settings_store import setting as get_setting
    from src.settings_widget import SettingsWidget

    editor = SettingsEditor(str(tmp_path / "settings.json"), locked=(), environ={})
    sw = SettingsWidget(settings_editor=editor, orchestrator_enabled=False)
    try:
        names = set(sw.agents_page.rows_by_name.keys())
        assert "SHADOW_CURSOR_ORCHESTRATOR_ENABLED" in names
        assert not any(
            n.startswith("SHADOW_CURSOR_ORCHESTRATOR_") and n != "SHADOW_CURSOR_ORCHESTRATOR_ENABLED"
            for n in names
        )
        assert not any(n.startswith("SHADOW_CURSOR_WORKER_") for n in names)
        headers = [h.text() for h in sw.agents_page.section_headers]
        assert "Orchestrator" in headers
        assert "Workers" not in headers

        # Registry and PAGES keep them untouched
        assert get_setting("SHADOW_CURSOR_ORCHESTRATOR_ENGINE") is not None
        agents_sections = dict(dict(PAGES)["Agents"])
        assert "Workers" in agents_sections
        assert "SHADOW_CURSOR_ORCHESTRATOR_ENGINE" in agents_sections["Orchestrator"]
    finally:
        sw.close()
        sw.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        app.processEvents()


@pytest.mark.medium
def test_settings_target_trust_off_hides_trust_and_review_and_browse_switches_directly(app, tmp_path):
    from src.settings_widget import TargetTrustPage

    switched: list[tuple[str, bool]] = []
    repo_a = str(tmp_path / "repo-a")
    repo_b = str(tmp_path / "repo-b")
    repo_c = str(tmp_path / "repo-c")
    os.makedirs(repo_a, exist_ok=True)
    os.makedirs(repo_b, exist_ok=True)
    os.makedirs(repo_c, exist_ok=True)

    state_data = {"locked": False}

    class FakeTargetState:
        def add_listener(self, fn):
            pass

        def snapshot(self):
            return {
                "path": repo_a,
                "exists": True,
                "trusted": False,
                "locked": state_data["locked"],
                "source": "settings",
                "recent": [repo_b],
                "trusted_entries": [{"path": repo_b, "trusted_at": "2026-01-01", "verify": None}],
            }

        def switch(self, path, force=False):
            switched.append((path, force))
            return {"switched": path}

        def trust(self, *a, **kw):
            raise AssertionError("trust must not be called while off")

        def revoke(self, *a, **kw):
            raise AssertionError("revoke must not be called while off")

    page = TargetTrustPage(
        target_state=FakeTargetState(),
        browse=lambda: repo_c,
        orchestrator_enabled=False,
    )
    try:
        # Unlocked
        page.refresh()
        assert page.trust_btn.isHidden()
        assert page.target_state_lbl.isHidden()
        assert not page.browse_btn.isHidden()
        assert page.locked_lbl.isHidden()
        assert len(page.row_widgets) >= 1
        for row_w in page.row_widgets:
            assert row_w.state_lbl.isHidden()
            assert row_w.trust_btn is None
            assert row_w.review_btn is None
            assert row_w.revoke_btn is None
            if row_w.switch_btn is not None:
                assert row_w.switch_btn.isEnabled()

        # show_review does nothing while off
        page.show_review(repo_b)
        assert page.view_stack.currentIndex() == 0

        # Browse switches straight away with no trust review
        page._on_browse_clicked()
        deadline = threading.Event()
        for _ in range(50):
            app.processEvents()
            if switched:
                break
            deadline.wait(0.02)
        assert switched == [(repo_c, False)]
        assert page.view_stack.currentIndex() == 0

        # Locked
        state_data["locked"] = True
        page.refresh()
        assert not page.locked_lbl.isHidden()
        assert page.browse_btn.isHidden()
        for row_w in page.row_widgets:
            if row_w.switch_btn is not None:
                assert not row_w.switch_btn.isEnabled()
    finally:
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        app.processEvents()


# ---- S3 / R1 coverage additions: profile grants & --demo while off -----------------------------

@pytest.mark.parametrize("engine", ["claude", "agy", "pi"])
def test_profile_grants_drop_propose_elevation_when_off(monkeypatch, tmp_path, engine):
    import json
    from src.config import ENGINE_CONFIG
    from src.engine_profiles import (
        prepare_middleman_agy_profile,
        prepare_middleman_claude_profile,
        prepare_middleman_pi_profile,
    )
    from src.middleman.access import ReadAccess
    from src.middleman.tools import tool_names

    repo = tmp_path / "repo"
    repo.mkdir()
    access = ReadAccess(roots=(str(repo),), denied=())
    cfg = replace(ENGINE_CONFIG, profiles_dir=str(tmp_path / "profiles"), workspace_dir=str(tmp_path / "ws"))
    os.makedirs(cfg.workspace_dir, exist_ok=True)

    for enabled in (False, True):
        monkeypatch.setattr(ORCHESTRATION_CONFIG, "enabled", enabled)
        names = tool_names(engine)
        assert ("propose_elevation" in names) is enabled

        if engine == "claude":
            prepare_middleman_claude_profile(
                cfg, access, instance="r1test",
                agent_token="tok", bridge_url="http://127.0.0.1:1", tools=names,
            )
            settings_path = tmp_path / "profiles" / "middleman" / "claude" / "r1test" / "settings.json"
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            allows = data["permissions"]["allow"]
            assert any("propose_elevation" in rule for rule in allows) is enabled
        elif engine == "agy":
            prepare_middleman_agy_profile(
                cfg, access, instance="r1test",
                agent_token="tok", bridge_url="http://127.0.0.1:1", tools=names,
            )
            settings_path = (
                tmp_path / "profiles" / "middleman" / "agy" / "r1test"
                / ".gemini" / "antigravity-cli" / "settings.json"
            )
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            allows = data["permissions"]["allow"]
            assert any("propose_elevation" in rule for rule in allows) is enabled
        else:
            prepare_middleman_pi_profile(
                cfg, access, instance="r1test",
                agent_token="tok", bridge_url="http://127.0.0.1:1", tools=names,
            )
            mcp_path = tmp_path / "profiles" / "middleman" / "pi" / "r1test" / "mcp.json"
            data = json.loads(mcp_path.read_text(encoding="utf-8"))
            env = data["mcpServers"]["shadow-cursor"]["env"]
            assert env["SC_AGENT_ENGINE"] == "pi"
            assert ("propose_elevation" in names) is enabled


@pytest.mark.medium
def test_dashboard_demo_unchanged_when_orchestrator_off(app, tmp_path):
    from src.dashboard import DashboardCanvas

    dash = DashboardCanvas(demo=True, runs_root=tmp_path / "runs", orchestrator_enabled=False)
    try:
        assert dash.topbar.task_label.text() == "Diagnose the failed renderer build"
        assert not dash.topbar.step_badge.isHidden()
        assert not dash.topbar.widget_tray.idle_toggle_btn.isHidden()
        assert not dash.chat_widget.isHidden()
        pill_ids = [p.target_widget.widget_id for p in dash.topbar.widget_tray.pills]
        assert "chat" in pill_ids and "status" in pill_ids
        assert dash.inspector_widget.tab_buttons[0].isHidden() is False
    finally:
        dash.close()
        dash.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        app.processEvents()


