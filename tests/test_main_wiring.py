"""
main.py's orchestration wiring (#038 O6, decision 17): the Scheduler, the ToolService and the
RunHost are built in that order; the bridge gets the tool service; RunHost.startup() runs on a
background thread after the ledger warm-up; the prompt bar and the dashboard get the host; on quit
RunHost.shutdown() runs before the frontline's engines stop. --demo builds none of it, and a
failure building any of it still starts the frontline.

#038 O7 (decision 23): the RunWatcher is built after the RunHost with the notification cursor
taken before RunHost.startup(), given to the dashboard, connected to the overlay's pill and the
tray toasts, started once the tray is installed, and stopped in the cleanup before the dashboard
closes. --demo builds none of it, and a failure building it still starts the app.

#063 MM3: the middle-man's turn controller is built (unless --demo, or it is turned off) with the
timeline thread, the conversation store, the overlay and the engine pool, and is what the HUD
receives; a build that raises leaves the HUD on the frontline; on quit it stops after the engine
processes and before the conversation store.

Every piece main() builds is faked: no display, no bridge, no real engine, ledger or hotkey.
Run: python -m pytest tests/test_main_wiring.py
"""

import os
import sys
import threading
import types
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

pytestmark = pytest.mark.usefixtures("orchestrator_on")

import src.main as main_module
from src.config import ENGINE_CONFIG, MIDDLEMAN_CONFIG, MiddlemanConfig


class Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)


class Recorder:
    def __init__(self):
        self.events = []
        self.lock = threading.Lock()
        self.startup_done = threading.Event()

    def add(self, name):
        with self.lock:
            self.events.append(name)


# ---- build_run_host ----------------------------------------------------------------------------

def _factories(rec, *, fail_at=None):
    made = {}

    class FakeScheduler:
        def __init__(self):
            rec.add("scheduler")
            self.verify_for = None
            if fail_at == "scheduler":
                raise RuntimeError("the scheduler can't start")
            made["scheduler"] = self

        def set_verify_for(self, fn):
            self.verify_for = fn

        def shutdown(self):
            rec.add("scheduler.shutdown")

    class FakeTools:
        def __init__(self, scheduler):
            rec.add("tools")
            assert scheduler is made["scheduler"]
            if fail_at == "tools":
                raise RuntimeError("the tool service can't start")
            made["tools"] = self

        def shutdown(self):
            rec.add("tools.shutdown")

    class FakeHost:
        def __init__(self, scheduler, tools, *, engine_config, is_trusted=None):
            rec.add("host")
            assert scheduler is made["scheduler"] and tools is made["tools"]
            assert engine_config is ENGINE_CONFIG
            if fail_at == "host":
                raise RuntimeError("the host can't start")
            self.scheduler, self.tools = scheduler, tools
            self.is_trusted = is_trusted
            self.elevation_target = lambda: {"repo": "C:/fake/repo", "live_run_id": None}
            self.live_run_id = lambda repo=None: None
            self.active_run_ids = lambda repo=None: []
            self.stop_run = lambda run_id, timeout_sec=None: None

        def startup(self):
            rec.add("host.startup")
            rec.startup_done.set()
            return {"started": [], "skipped": {}, "failed": {}}

        def shutdown(self):
            rec.add("host.shutdown")

    return {"scheduler_factory": FakeScheduler, "tools_factory": FakeTools, "host_factory": FakeHost}


def test_build_run_host_builds_the_scheduler_then_the_tools_then_the_host():
    rec = Recorder()
    host = main_module.build_run_host(False, **_factories(rec))
    assert host is not None
    assert rec.events == ["scheduler", "tools", "host"]


@pytest.mark.medium
def test_the_real_host_main_builds_starts_gated(tmp_path):
    """#038 O6 fix step F (S2): main.py's RunHost refuses hand-offs until its startup() has run
    resume(); it isn't built ready."""
    from src.orchestration.scheduler import Scheduler
    from src.orchestration import ledger
    from scheduler_test_helpers import FakePortFactory, FakeProcessOps, FakeWorktreeOps

    runs = tmp_path / "runs"
    host = main_module.build_run_host(False, scheduler_factory=lambda: Scheduler(
        runs_root=runs, ops=FakeWorktreeOps(tmp_path / "wt"), port_factory=FakePortFactory(),
        worktree_root=tmp_path / "wt", process_ops=FakeProcessOps()))
    try:
        assert host is not None and host.ready is False
        host.startup()
        assert host.ready is True
    finally:
        host.shutdown()
        ledger.close_connections(runs)


def test_demo_builds_none_of_it():
    rec = Recorder()
    assert main_module.build_run_host(True, **_factories(rec)) is None
    assert rec.events == []


@pytest.mark.parametrize("fail_at, stopped", [
    ("scheduler", []),
    ("tools", ["scheduler.shutdown"]),
    ("host", ["tools.shutdown", "scheduler.shutdown"]),
])
def test_a_failure_building_it_is_printed_and_what_was_built_is_stopped(capsys, fail_at, stopped):
    rec = Recorder()
    assert main_module.build_run_host(False, **_factories(rec, fail_at=fail_at)) is None
    built = rec.events[: rec.events.index(fail_at) + 1]
    assert rec.events == built + stopped
    assert "Orchestration unavailable" in capsys.readouterr().out


def test_cleanup_stops_the_watcher_before_the_host_and_the_dashboard():
    host = types.SimpleNamespace(shutdown=lambda: None)
    listener = types.SimpleNamespace(stop=lambda: None)
    pool = types.SimpleNamespace(shutdown=lambda: None)
    watcher = types.SimpleNamespace(stop=lambda: None)
    store = types.SimpleNamespace(stop=lambda: None)
    steps = main_module.cleanup_steps(listener, host, pool, lambda: None, lambda: None, watcher)
    assert [name for name, _ in steps] == ["hotkey listener", "run watcher", "orchestration", "engine processes",
                                           "dashboard hotkey", "dashboard canvas"]
    assert dict(steps)["run watcher"] is watcher.stop

    steps_with_store = main_module.cleanup_steps(
        listener, host, pool, lambda: None, lambda: None, watcher, conversation_store=store
    )
    assert [name for name, _ in steps_with_store] == [
        "hotkey listener",
        "run watcher",
        "orchestration",
        "engine processes",
        "conversation store",
        "dashboard hotkey",
        "dashboard canvas",
    ]
    assert dict(steps_with_store)["conversation store"] is store.stop


def test_connect_run_watcher_failing_stops_the_watcher_and_says_so(capsys):
    rec = Recorder()

    class Watcher:
        live_summary, notification_posted = Signal(), Signal()

        def start(self):
            raise RuntimeError("no timer")

        def stop(self):
            rec.add("watcher.stop")

    overlay = types.SimpleNamespace(pill=types.SimpleNamespace(
        on_live_summary=None, on_notification=None, set_dashboard_visible=None))
    dashboard = types.SimpleNamespace(visibility_changed=Signal())
    assert main_module.connect_run_watcher(Watcher(), overlay=overlay, dashboard=dashboard, toasts=None) is False
    assert rec.events == ["watcher.stop"]
    assert "Run watcher not connected: RuntimeError: no timer" in capsys.readouterr().out
    assert main_module.connect_run_watcher(None, overlay=overlay, dashboard=dashboard, toasts=None) is False


def test_cleanup_stops_the_host_before_the_engine_processes():
    host = types.SimpleNamespace(shutdown=lambda: None)
    listener = types.SimpleNamespace(stop=lambda: None)
    pool = types.SimpleNamespace(shutdown=lambda: None)
    names = [name for name, _ in main_module.cleanup_steps(listener, host, pool, lambda: None, lambda: None)]
    assert names == ["hotkey listener", "orchestration", "engine processes", "dashboard hotkey", "dashboard canvas"]
    names = [name for name, _ in main_module.cleanup_steps(listener, None, pool, lambda: None, lambda: None)]
    assert "orchestration" not in names


@pytest.mark.medium
def test_startup_waits_for_the_ledger_warm_up():
    rec = Recorder()
    release = threading.Event()

    def warm_up():
        release.wait(5)
        rec.add("ledger")

    ledger_thread = threading.Thread(target=warm_up, daemon=True)
    ledger_thread.start()
    host = types.SimpleNamespace(startup=lambda: rec.add("startup") or {"started": ["r1"], "skipped": {}, "failed": {}})
    thread = main_module.start_run_host(host, ledger_thread)
    assert thread is not threading.current_thread() and thread.daemon
    assert rec.events == []  # still waiting on the warm-up
    release.set()
    thread.join(5)
    assert rec.events == ["ledger", "startup"]
    assert main_module.start_run_host(None, ledger_thread) is None


# ---- main(), with every piece faked -----------------------------------------------------------

@pytest.fixture
def fake_app(monkeypatch):
    """Fakes everything main() builds; returns (run(argv, fail_at=None) -> state)."""

    def run(argv, fail_at=None, watcher_fails=None, tray=None, middleman=None, service=None):
        """`watcher_fails`: "cursor" or "build" makes that step raise. `tray`: what install_tray
        returns (None: no tray). `middleman`: None turns the middle-man off in the config (so the
        tests of the rest of main() see no controller); "on" turns it on with a fake controller;
        "fails" turns it on with a controller whose constructor raises. `service` (#063 MM5a): "fails"
        makes the middle-man's tool service's constructor raise (it is a fake that records itself)."""
        rec = Recorder()
        state = types.SimpleNamespace(rec=rec, bridge_kwargs=None, prompt_bar=None, dashboard=None,
                                      cleanup=None, factories_called=False, watcher=None, overlay=None,
                                      toasts=None, store=None, conversations=None, hud=None, pool=None,
                                      turns=None, turns_args=None, service=None, service_at_bridge=None)
        factories = _factories(rec, fail_at=fail_at)
        real_build = main_module.build_run_host

        def build(demo, **kwargs):
            host = real_build(demo, **factories, **kwargs)
            state.host = host
            return host

        def bridge(*args, **kwargs):
            state.bridge_kwargs = kwargs
            state.service_at_bridge = state.service  # what existed when the bridge thread started

        class FakeService:
            def __init__(self):
                if service == "fails":
                    raise RuntimeError("secret-detail token=abc123")
                rec.add("service built")
                state.service = self

            def shutdown(self):
                rec.add("service closed")

        class App:
            def __init__(self, argv):
                self.aboutToQuit = Signal()
                rec.add("qapp")

            def exec(self):
                state.cleanup = self.aboutToQuit.slots[0]
                return 0

        class Overlay:
            def __init__(self, command_queue):
                rec.add("overlay")
                self.command_queue = command_queue
                self.stack = object()
                self.pill = types.SimpleNamespace(
                    on_live_summary=lambda snap: None, on_notification=lambda n: None,
                    set_dashboard_visible=lambda visible: None)
                state.overlay = self

            def show(self):
                pass

            def clear_all(self):
                rec.add("overlay.clear_all")

        class Pool:
            def __init__(self):
                state.pool = self

            def start(self):
                pass

            def shutdown(self):
                rec.add("engine_pool.shutdown")

            def recycle_when_idle(self, key):
                return True

        class Store:
            def __init__(self):
                rec.add("store")
                state.store = self

            def start(self):
                rec.add("store.start")

            def stop(self):
                rec.add("store.stop")

        class FakeConversations:
            def __init__(self, *, runs_root=None):
                self.runs_root = runs_root
                self.threads = {}
                rec.add("conversations")
                state.conversations = self

            def thread(self, target):
                if target not in self.threads:
                    self.threads[target] = types.SimpleNamespace(target=target)
                return self.threads[target]

            def timeline(self):
                return self.thread("timeline")

        class PromptBar:
            def __init__(self, engine_pool, command_queue, *, recorder=None, stack, overlay,
                         run_host, conversations=None, hud=None, state_path=None):
                self.engine_pool = engine_pool
                self.recorder = recorder
                self.stack = stack
                self.overlay = overlay
                self.run_host = run_host
                self.conversations = conversations
                self.hud = hud
                self.state_path = state_path
                self.turn_recorded = Signal()
                state.prompt_bar = self

            def set_hud(self, hud):
                self.hud = hud

            def set_middleman_turns(self, turns):
                self.middleman_turns = turns

            def set_cancel_hotkey(self, hotkey):
                self.cancel_hotkey = hotkey
                rec.add("prompt_bar.set_cancel_hotkey")

            def show_middleman_card(self, text):
                pass

            def toggle_bar(self):
                pass

        class FakeTurns:
            def __init__(self, thread, store, overlay, engine_pool, *, host_factory, command_queue=None, show_card=None, run_host=None, artifacts=None):
                rec.add("turns")
                if middleman == "fails":
                    raise RuntimeError("no host")
                state.turns_args = types.SimpleNamespace(
                    thread=thread, store=store, overlay=overlay, engine_pool=engine_pool,
                    host_factory=host_factory, command_queue=command_queue, show_card=show_card, run_host=run_host,
                    artifacts=artifacts)
                self.engine, self.model = "claude", "claude-sonnet-5-5"
                self.approved_elevations = []
                self.declined_elevations = []
                state.turns = self

            def approve_elevation(self, ex_id, el_id):
                self.approved_elevations.append((ex_id, el_id))

            def decline_elevation(self, ex_id, el_id):
                self.declined_elevations.append((ex_id, el_id))

            def open_artifact(self, ex_id, art_id, ver):
                pass

            def save_artifact(self, ex_id, art_id, ver, path):
                pass

            def shutdown(self):
                rec.add("turns.shutdown")

        class FakeHud:
            def __init__(self, engine_pool, thread, *, prompt_bar, stack, overlay, state_path=None, turns=None):
                self.turns = turns
                self.engine_pool = engine_pool
                self.thread = thread
                self.prompt_bar = prompt_bar
                self.stack = stack
                self.overlay = overlay
                self.state_path = state_path
                self.elevation_approved = Signal()
                self.elevation_declined = Signal()
                self.artifact_open_requested = Signal()
                self.artifact_save_as_requested = Signal()
                rec.add("hud")
                state.hud = self

        class Hotkey:
            def __init__(self):
                self.hotkey_triggered = Signal()

            def start(self):
                pass

            def stop(self):
                rec.add("hotkey.stop")

        class Dashboard:
            def __init__(self, *, demo, run_host, run_watcher, conversation_store=None, artifacts=None, target_state=None, settings_editor=None):
                self.demo, self.run_host, self.run_watcher = demo, run_host, run_watcher
                self.conversation_store = conversation_store
                self.artifacts = artifacts  # #063 MM13: the Artifacts widget's store
                self.target_state = target_state
                self.settings_editor = settings_editor
                self.visibility_changed = Signal()
                rec.add("dashboard")
                self.inspector_widget = types.SimpleNamespace(
                    work_log_view=types.SimpleNamespace(add_prompt_turn=lambda record: None))
                state.dashboard = self

            def toggle_dashboard(self):
                pass

            def close(self):
                pass

        def notification_cursor():
            rec.add("cursor")
            if watcher_fails == "cursor":
                raise OSError("the ledger is locked")
            return 7

        class Watcher:
            def __init__(self, *, cursor):
                rec.add("watcher")
                if watcher_fails == "build":
                    raise RuntimeError("no timer")
                self.cursor = cursor
                self.live_summary, self.notification_posted = Signal(), Signal()
                state.watcher = self

            def start(self):
                rec.add("watcher.start")

            def stop(self):
                rec.add("watcher.stop")

        class Toasts:
            def __init__(self, handle):
                self.handle = handle
                state.toasts = self

            def on_notification(self, notification):
                pass

            def on_tick(self, snap=None):
                pass

        def install(app, **kwargs):
            rec.add("tray")
            state.tray_kwargs = kwargs
            return tray

        def open_ledger(conversation_store=None):
            rec.add("ledger")
            if conversation_store is not None:
                conversation_store.start()

        monkeypatch.setattr(main_module, "live_runs", types.SimpleNamespace(notification_cursor=notification_cursor))
        monkeypatch.setattr(main_module, "RunWatcher", Watcher)
        monkeypatch.setattr(main_module, "TrayToasts", Toasts)
        monkeypatch.setattr(main_module, "ConversationStore", Store)
        monkeypatch.setattr(main_module, "Conversations", FakeConversations)
        monkeypatch.setattr(main_module, "HudWindow", FakeHud)
        monkeypatch.setattr(main_module, "MiddlemanTurns", FakeTurns)
        monkeypatch.setattr(main_module, "MiddlemanToolService", FakeService)
        monkeypatch.setattr(main_module, "MIDDLEMAN_CONFIG", replace(MIDDLEMAN_CONFIG, enabled=middleman is not None))
        monkeypatch.setattr(main_module.ORCHESTRATION_CONFIG, "target_repo", None)
        monkeypatch.setattr(main_module.sys, "argv", ["main.py", *argv])
        monkeypatch.setattr(main_module, "build_run_host", build)
        monkeypatch.setattr(main_module, "enable_dpi_awareness", lambda: None)
        monkeypatch.setattr(main_module, "run_bridge_server", bridge)
        monkeypatch.setattr(main_module, "_open_ledger_database", open_ledger)
        monkeypatch.setattr(main_module, "QApplication", App)
        monkeypatch.setattr(main_module, "OverlayWindow", Overlay)
        monkeypatch.setattr(main_module, "EnginePool", Pool)
        monkeypatch.setattr(main_module, "PromptBarWindow", PromptBar)
        class CancelHotkey:
            def __init__(self):
                self.cancel_triggered = Signal()
                self.active = False
                state.cancel_hotkey = self

            def start(self):
                rec.add("cancel_hotkey.start")

            def set_active(self, active):
                self.active = bool(active)

            def stop(self):
                rec.add("cancel_hotkey.stop")

        monkeypatch.setattr(main_module, "GlobalHotkeyListener", Hotkey)
        monkeypatch.setattr(main_module, "GlobalCancelHotkey", CancelHotkey)
        monkeypatch.setattr(main_module, "DashboardCanvas", Dashboard)
        monkeypatch.setattr(main_module, "install_quit_on_interrupt", lambda app: None)
        monkeypatch.setattr(main_module, "install_tray", install)
        monkeypatch.setattr(main_module, "install_app_identity", lambda: rec.add("identity"))
        monkeypatch.setattr(main_module, "configure_logging", lambda: rec.add("configure_logging"))
        monkeypatch.setattr(main_module, "write_app_icon", lambda: rec.add("icon"))
        keyboard = types.ModuleType("keyboard")
        keyboard.add_hotkey = lambda *args, **kwargs: None
        keyboard.unhook_all_hotkeys = lambda: None
        monkeypatch.setitem(sys.modules, "keyboard", keyboard)

        with pytest.raises(SystemExit) as exit_info:
            main_module.main()
        assert exit_info.value.code == 0
        return state

    return run


@pytest.mark.medium
def test_main_wires_the_host_into_the_bridge_the_bar_and_the_dashboard(fake_app):
    state = fake_app([])
    assert "configure_logging" in state.rec.events
    assert state.rec.events.index("configure_logging") < state.rec.events.index("overlay")
    host = state.host
    assert host is not None
    assert set(state.bridge_kwargs) == {"tools", "middleman_tools"}
    assert state.bridge_kwargs["tools"] is host.tools
    assert state.bridge_kwargs["middleman_tools"] is None
    assert "bridge_token" not in state.bridge_kwargs  # #159 F9: created inside run_bridge_server after binding
    assert state.prompt_bar.run_host is host
    assert state.prompt_bar.recorder is not None and state.prompt_bar.recorder.store is state.store
    assert state.conversations is not None
    assert state.conversations.runs_root == main_module.ledger.default_runs_root()
    assert state.prompt_bar.conversations is state.conversations
    assert state.hud is not None
    assert state.hud.engine_pool is state.pool
    assert state.hud.thread is state.conversations.timeline()
    assert state.hud.prompt_bar is state.prompt_bar
    assert state.hud.stack is state.overlay.stack
    assert state.hud.overlay is state.overlay
    assert state.hud.state_path is None
    assert state.prompt_bar.hud is state.hud
    assert state.dashboard.run_host is host and state.dashboard.demo is False
    assert state.dashboard.conversation_store is state.store
    assert state.rec.startup_done.wait(5)
    assert state.rec.events.index("ledger") < state.rec.events.index("store.start") < state.rec.events.index("host.startup")

    state.cleanup()
    tail = [e for e in state.rec.events if e.endswith((".stop", ".shutdown"))]
    assert tail == ["hotkey.stop", "cancel_hotkey.stop", "watcher.stop", "host.shutdown", "engine_pool.shutdown", "store.stop"]


@pytest.mark.medium
def test_main_wires_and_starts_cancel_hotkey(fake_app):
    """L2: fake_app exercises prompt_bar.set_cancel_hotkey() and cancel_hotkey.start()."""
    state = fake_app([])
    assert state.prompt_bar.cancel_hotkey is state.cancel_hotkey
    assert state.rec.events.index("prompt_bar.set_cancel_hotkey") < state.rec.events.index("cancel_hotkey.start")
    state.cleanup()


@pytest.mark.medium
def test_main_wires_target_state_trust_and_run_control_to_run_host(fake_app):
    from src.orchestration.target import TargetState

    state = fake_app([])
    host = state.host
    target_state = state.dashboard.target_state

    assert host.is_trusted is not None
    assert isinstance(host.is_trusted.__self__, TargetState)
    assert host.is_trusted.__func__ is TargetState.is_trusted
    assert host.is_trusted.__self__ is target_state
    assert target_state._active_runs_in == host.active_run_ids
    assert target_state._stop_run == host.stop_run
    state.cleanup()


@pytest.mark.medium
def test_main_wires_settings_editor_to_dashboard(fake_app, monkeypatch):
    """main() builds SettingsEditor with settings_path, launch_names() locked names, and recycle_when_idle (Decision 10)."""
    import src.settings_store as ss
    from src.settings_editor import SettingsEditor

    monkeypatch.setattr(main_module, "launch_names", lambda: frozenset({"LOCKED_VAR"}))
    state = fake_app([])
    editor = state.dashboard.settings_editor
    assert isinstance(editor, SettingsEditor)
    assert editor.path == ss.settings_path(os.environ)
    assert "LOCKED_VAR" in editor.locked
    assert editor.recycle == state.pool.recycle_when_idle
    state.cleanup()


@pytest.mark.medium
def test_main_with_demo_passes_no_settings_editor(fake_app):
    """main(--demo) passes settings_editor=None to DashboardCanvas (Decision 10)."""
    state = fake_app(["--demo"])
    assert state.dashboard.settings_editor is None
    state.cleanup()


@pytest.mark.medium
def test_main_settings_editor_with_none_startup_state(fake_app, monkeypatch):
    """When launch_names() is empty, SettingsEditor locked is empty set."""
    import src.settings_store as ss
    from src.settings_editor import SettingsEditor

    monkeypatch.setattr(main_module, "launch_names", lambda: frozenset())
    state = fake_app([])
    editor = state.dashboard.settings_editor
    assert isinstance(editor, SettingsEditor)
    assert editor.locked == set()
    state.cleanup()


@pytest.mark.medium
def test_main_with_demo_builds_no_run_host_and_passes_no_trust(fake_app):
    state = fake_app(["--demo"])
    assert state.host is None
    state.cleanup()


@pytest.mark.medium
def test_main_passes_overlay_clear_all_to_tray(fake_app):
    state = fake_app([])
    assert state.tray_kwargs.get("on_clear_drawings") == state.overlay.clear_all
    state.cleanup()



@pytest.mark.medium
def test_main_with_demo_builds_none_of_it(fake_app):
    import tempfile
    from src.config import HUD_CONFIG

    state = fake_app(["--demo"])
    assert state.host is None
    assert not [e for e in state.rec.events if e in ("scheduler", "tools", "host")]
    assert set(state.bridge_kwargs) == {"tools", "middleman_tools"}
    assert state.bridge_kwargs["tools"] is None
    assert state.bridge_kwargs["middleman_tools"] is None
    assert "bridge_token" not in state.bridge_kwargs  # #159 F9: created inside run_bridge_server after binding
    assert state.prompt_bar.run_host is None
    assert state.prompt_bar.recorder is not None and state.prompt_bar.recorder.store is state.store
    assert state.conversations is not None and state.conversations.runs_root is None
    assert state.prompt_bar.conversations is state.conversations
    assert state.hud is not None
    assert state.hud.thread is state.conversations.timeline()
    assert state.hud.state_path is not None
    assert state.hud.state_path != HUD_CONFIG.state_path
    assert os.path.abspath(state.hud.state_path).startswith(os.path.abspath(tempfile.gettempdir()))
    assert state.prompt_bar.hud is state.hud
    assert state.dashboard.run_host is None and state.dashboard.demo is True
    assert state.dashboard.run_watcher is None and state.watcher is None  # O7: no watcher in --demo
    assert "cursor" not in state.rec.events and "watcher" not in state.rec.events
    state.cleanup()
    assert "host.shutdown" not in state.rec.events and "engine_pool.shutdown" in state.rec.events
    assert "store.stop" in state.rec.events
    assert "watcher.stop" not in state.rec.events


@pytest.mark.medium
def test_main_still_starts_the_frontline_when_the_host_fails_to_build(fake_app, capsys):
    state = fake_app([], fail_at="host")
    assert state.host is None
    assert "Orchestration unavailable" in capsys.readouterr().out
    assert set(state.bridge_kwargs) == {"tools", "middleman_tools"}
    assert state.bridge_kwargs["tools"] is None
    assert state.bridge_kwargs["middleman_tools"] is None
    assert "bridge_token" not in state.bridge_kwargs  # #159 F9: created inside run_bridge_server after binding
    assert state.prompt_bar is not None and state.prompt_bar.run_host is None
    assert state.dashboard is not None and state.dashboard.run_host is None
    assert "tools.shutdown" in state.rec.events and "scheduler.shutdown" in state.rec.events
    state.cleanup()
    assert "engine_pool.shutdown" in state.rec.events
    assert "store.stop" in state.rec.events


# ---- the RunWatcher (#038 O7, decision 23) ----------------------------------------------------


@pytest.mark.medium
def test_main_builds_the_watcher_after_the_host_with_the_cursor_taken_before_startup(fake_app):
    handle = types.SimpleNamespace(visible=True)
    state = fake_app([], tray=handle)
    events = state.rec.events
    assert state.rec.startup_done.wait(5)
    assert events.index("host") < events.index("cursor") < events.index("watcher")
    assert events.index("cursor") < events.index("host.startup")  # resume's own notices do toast
    assert state.watcher.cursor == 7
    assert state.dashboard.run_watcher is state.watcher  # in the constructor
    assert events.index("watcher") < events.index("dashboard")
    assert events.index("tray") < events.index("watcher.start")  # it polls once all follow it

    pill = state.overlay.pill
    assert state.watcher.live_summary.slots[:1] == [pill.on_live_summary]
    assert state.watcher.notification_posted.slots[:1] == [pill.on_notification]
    assert state.dashboard.visibility_changed.slots == [pill.set_dashboard_visible]
    assert state.toasts is not None and state.toasts.handle is handle
    assert state.toasts.on_notification in state.watcher.notification_posted.slots
    assert state.toasts.on_tick in state.watcher.live_summary.slots


@pytest.mark.medium
def test_main_without_a_tray_still_runs_the_watcher_and_the_pill(fake_app):
    state = fake_app([])
    assert state.toasts is None
    assert state.watcher.notification_posted.slots == [state.overlay.pill.on_notification]
    assert "watcher.start" in state.rec.events


@pytest.mark.medium
def test_a_cursor_that_cant_be_read_at_launch_still_builds_the_watcher(fake_app, capsys):
    """O7 review (N3): a failed cursor read no longer disables the watcher; it is built without
    a cursor and takes one on its first successful tick (tests/test_run_watcher.py)."""
    state = fake_app([], watcher_fails="cursor")
    said = capsys.readouterr().out
    assert "Notification cursor unavailable, the ledger couldn't be read: OSError: the ledger is locked" in said
    assert state.watcher is not None and state.watcher.cursor is None
    assert state.dashboard.run_watcher is state.watcher
    assert "watcher.start" in state.rec.events
    state.cleanup()
    assert "watcher.stop" in state.rec.events


@pytest.mark.medium
@pytest.mark.parametrize("fails, said", [
    ("build", "Run watcher unavailable, it couldn't be built: RuntimeError: no timer"),
])
def test_main_still_starts_when_the_watcher_cant_be_built(fake_app, capsys, fails, said):
    state = fake_app([], watcher_fails=fails)
    assert said in capsys.readouterr().out
    assert state.watcher is None and state.dashboard.run_watcher is None
    assert state.prompt_bar is not None and state.host is not None
    assert state.dashboard.visibility_changed.slots == []
    state.cleanup()
    assert "watcher.stop" not in state.rec.events and "host.shutdown" in state.rec.events


@pytest.mark.medium
@pytest.mark.parametrize("argv", [[], ["--demo"]])
def test_main_gives_the_app_its_own_identity_before_qt_and_the_tray(fake_app, argv):
    """#038 issue 21: the app id is set before the QApplication (so before any window, the tray
    icon and any toast), --demo included; the toast icon is written once Qt can draw it, before
    the tray icon exists."""
    events = fake_app(argv).rec.events
    assert events.count("identity") == 1 and events.count("icon") == 1
    assert events.index("identity") < events.index("qapp") < events.index("icon") < events.index("tray")



# ---- the middle-man's turn controller (#063 MM3) -------------------------------------------------


@pytest.mark.medium
def test_main_builds_the_middleman_turns_with_the_timeline_store_overlay_and_pool_and_gives_them_to_the_hud(
    fake_app, capsys
):
    state = fake_app([], middleman="on")
    args = state.turns_args
    assert state.turns is not None
    assert args.thread is state.conversations.timeline() and state.hud.thread is args.thread
    assert args.store is state.store and args.overlay is state.overlay and args.engine_pool is state.pool
    assert args.run_host is state.host
    assert args.host_factory.func is main_module.build_middleman_host  # with the tool service (#063 MM5a)
    assert args.host_factory.keywords == {
        "tools": state.service,
        "capture_fn": main_module.screen_capture.capture_cursor_monitor_to_file,
        "elevation_target": state.host.elevation_target,
        "artifacts": args.artifacts,
    }
    assert args.command_queue is state.overlay.command_queue
    assert args.show_card == state.prompt_bar.show_middleman_card
    assert state.hud.turns is state.turns
    assert state.hud.elevation_approved.slots == [state.turns.approve_elevation]
    assert state.hud.elevation_declined.slots == [state.turns.decline_elevation]
    assert state.hud.artifact_open_requested.slots == [state.turns.open_artifact]
    assert state.hud.artifact_save_as_requested.slots == [state.turns.save_artifact]
    assert state.rec.events.index("turns") < state.rec.events.index("hud")
    assert "HUD prompts go to the middle-man (claude, claude-sonnet-5-5)" in capsys.readouterr().out


@pytest.mark.medium
def test_main_with_demo_builds_no_middleman_turns(fake_app, capsys):
    state = fake_app(["--demo"], middleman="on")
    assert state.turns is None and "turns" not in state.rec.events
    assert state.hud.turns is None
    assert "middle-man" not in capsys.readouterr().out
    state.cleanup()
    assert "turns.shutdown" not in state.rec.events


@pytest.mark.medium
def test_main_with_the_middleman_turned_off_builds_none_and_says_nothing(fake_app, capsys):
    state = fake_app([])  # the fixture's default: MiddlemanConfig.enabled is False
    assert state.turns is None and "turns" not in state.rec.events and state.hud.turns is None
    assert "middle-man" not in capsys.readouterr().out
    state.cleanup()
    assert "turns.shutdown" not in state.rec.events


@pytest.mark.medium
def test_a_middleman_that_cant_be_built_leaves_the_hud_on_the_frontline_and_the_app_running(fake_app, capsys):
    state = fake_app([], middleman="fails")
    said = capsys.readouterr().out
    assert "Middle-man unavailable, it couldn't be built: RuntimeError: no host" in said
    assert "HUD prompts go to the middle-man" not in said
    assert state.turns is None and state.hud is not None and state.hud.turns is None
    assert state.prompt_bar is not None and state.dashboard is not None
    state.cleanup()
    assert "turns.shutdown" not in state.rec.events
    assert "engine_pool.shutdown" in state.rec.events and "store.stop" in state.rec.events


@pytest.mark.medium
def test_on_quit_the_middleman_stops_after_the_engines_and_before_the_store(fake_app):
    state = fake_app([], middleman="on")
    state.cleanup()
    tail = [e for e in state.rec.events if e.endswith((".stop", ".shutdown"))]
    assert tail == ["hotkey.stop", "cancel_hotkey.stop", "watcher.stop", "host.shutdown", "engine_pool.shutdown", "turns.shutdown",
                    "store.stop"]


def test_build_middleman_turns_passes_what_it_is_given_and_the_host_factory():
    calls = []

    def factory(thread, store, overlay, engine_pool, *, host_factory):
        calls.append((thread, store, overlay, engine_pool, host_factory))
        return "the controller"

    config = MiddlemanConfig(enabled=True)
    result = main_module.build_middleman_turns(False, "thread", "store", "overlay", "pool",
                                               turns_factory=factory, config=config)
    assert result == "the controller"
    assert calls == [("thread", "store", "overlay", "pool", main_module.build_middleman_host)]


def test_build_middleman_turns_builds_nothing_in_demo_or_when_turned_off():
    def factory(*args, **kwargs):
        raise AssertionError("no controller should be built")

    on, off = MiddlemanConfig(enabled=True), MiddlemanConfig(enabled=False)
    assert main_module.build_middleman_turns(True, "t", "s", "o", "p", turns_factory=factory, config=on) is None
    assert main_module.build_middleman_turns(False, "t", "s", "o", "p", turns_factory=factory, config=off) is None


def test_build_middleman_turns_prints_a_failure_and_returns_none(capsys):
    def factory(*args, **kwargs):
        raise OSError("no folder")

    assert main_module.build_middleman_turns(False, "t", "s", "o", "p", turns_factory=factory,
                                             config=MiddlemanConfig(enabled=True)) is None
    assert "Middle-man unavailable, it couldn't be built: OSError: no folder" in capsys.readouterr().out


def test_build_middleman_host_builds_a_host_for_the_listener_with_the_middlemans_config():
    from src.middleman.host import MiddlemanHost

    listener = object()
    host = main_module.build_middleman_host(listener)
    assert isinstance(host, MiddlemanHost)
    assert host._listener is listener and host._config is main_module.MIDDLEMAN_CONFIG
    assert host.state()["session"] is False  # building it starts no process


@pytest.mark.medium
def test_the_real_controller_is_built_with_the_real_host_factory_and_shuts_down():
    from PyQt6.QtWidgets import QApplication
    from src.conversation import Conversations

    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841 - the controller is a QObject
    conversations = Conversations()
    turns = main_module.build_middleman_turns(False, conversations.timeline(), None, None, None,
                                              config=MiddlemanConfig(enabled=True))
    try:
        assert turns is not None and turns.busy is False and turns.engine == MIDDLEMAN_CONFIG.engine
        assert turns._host._listener is not None and turns._host._config is MIDDLEMAN_CONFIG
    finally:
        turns.shutdown()
    assert not turns._worker.is_alive()


def test_cleanup_steps_put_the_middleman_after_the_hotkey_and_before_the_store():
    listener = types.SimpleNamespace(stop=lambda: None)
    host = types.SimpleNamespace(shutdown=lambda: None)
    pool = types.SimpleNamespace(shutdown=lambda: None)
    watcher = types.SimpleNamespace(stop=lambda: None)
    store = types.SimpleNamespace(stop=lambda: None)
    turns = types.SimpleNamespace(shutdown=lambda: None)

    steps = main_module.cleanup_steps(listener, host, pool, lambda: None, lambda: None, watcher,
                                      conversation_store=store, middleman_turns=turns)
    names = [name for name, _ in steps]
    assert names == ["hotkey listener", "run watcher", "orchestration", "engine processes", "middle-man",
                     "conversation store", "dashboard hotkey", "dashboard canvas"]
    assert dict(steps)["middle-man"] is turns.shutdown
    assert names.index("hotkey listener") < names.index("middle-man") < names.index("conversation store")

    # without a controller the steps are exactly what they were
    without = [name for name, _ in main_module.cleanup_steps(
        listener, host, pool, lambda: None, lambda: None, watcher, conversation_store=store)]
    assert without == [n for n in names if n != "middle-man"]
    assert "middle-man" not in [name for name, _ in main_module.cleanup_steps(
        listener, host, pool, lambda: None, lambda: None, middleman_turns=None)]


# ---- the middle-man's tool service (#063 MM5a, decision 22) --------------------------------------


@pytest.mark.medium
def test_main_builds_the_tool_service_before_the_bridge_and_gives_it_to_the_bridge_and_the_host(fake_app):
    state = fake_app([], middleman="on")
    assert state.service is not None
    assert state.service_at_bridge is state.service  # it existed when the bridge thread started
    assert state.bridge_kwargs["middleman_tools"] is state.service and state.bridge_kwargs["tools"] is state.host.tools
    assert state.turns_args.host_factory.func is main_module.build_middleman_host
    assert state.turns_args.host_factory.keywords == {
        "tools": state.service,
        "capture_fn": main_module.screen_capture.capture_cursor_monitor_to_file,
        "elevation_target": state.host.elevation_target,
        "artifacts": state.turns_args.artifacts,
    }
    assert state.rec.events.index("service built") < state.rec.events.index("turns")


@pytest.mark.medium
def test_main_with_demo_builds_no_tool_service_and_the_bridge_gets_none(fake_app):
    state = fake_app(["--demo"], middleman="on")
    assert state.service is None and "service built" not in state.rec.events
    assert state.bridge_kwargs["middleman_tools"] is None
    state.cleanup()
    assert "service closed" not in state.rec.events


@pytest.mark.medium
def test_main_with_the_middleman_turned_off_builds_no_tool_service_and_the_bridge_gets_none(fake_app, capsys):
    state = fake_app([])
    assert state.service is None and "service built" not in state.rec.events
    assert state.bridge_kwargs["middleman_tools"] is None
    assert "Middle-man tools" not in capsys.readouterr().out
    state.cleanup()
    assert "service closed" not in state.rec.events


@pytest.mark.medium
def test_a_tool_service_that_cant_be_built_leaves_the_app_running_without_the_tools(fake_app, capsys):
    state = fake_app([], middleman="on", service="fails")
    said = capsys.readouterr().out
    assert "[Shadow Cursor] Middle-man tools unavailable, they couldn't be built: RuntimeError" in said
    assert "secret-detail" not in said and "abc123" not in said  # the type only
    assert state.service is None and state.bridge_kwargs["middleman_tools"] is None
    assert (
        state.turns is not None
        and state.turns_args.host_factory.func is main_module.build_middleman_host
        and state.turns_args.host_factory.keywords == {
            "capture_fn": main_module.screen_capture.capture_cursor_monitor_to_file,
            "elevation_target": state.host.elevation_target,
            "artifacts": state.turns_args.artifacts,
        }
    )  # no tools, but capture_fn wired (#063 MM5b)
    assert state.hud is not None and state.hud.turns is state.turns and state.prompt_bar is not None
    state.cleanup()
    assert "service closed" not in state.rec.events and "turns.shutdown" in state.rec.events


@pytest.mark.medium
def test_on_quit_the_service_stops_right_after_the_controller(fake_app):
    state = fake_app([], middleman="on")
    state.cleanup()
    tail = [e for e in state.rec.events if e.endswith((".stop", ".shutdown", " closed"))]
    assert tail == ["hotkey.stop", "cancel_hotkey.stop", "watcher.stop", "host.shutdown", "engine_pool.shutdown", "turns.shutdown",
                    "service closed", "store.stop"]


@pytest.mark.medium
def test_on_quit_the_service_still_stops_when_the_controller_could_not_be_built(fake_app):
    state = fake_app([], middleman="fails")
    assert state.service is not None and state.turns is None
    state.cleanup()
    assert "service closed" in state.rec.events and "turns.shutdown" not in state.rec.events
    assert state.rec.events.index("engine_pool.shutdown") < state.rec.events.index("service closed") < state.rec.events.index("store.stop")


def test_build_middleman_tools_builds_nothing_in_demo_or_when_turned_off():
    def factory():
        raise AssertionError("no service should be built")

    on, off = MiddlemanConfig(enabled=True), MiddlemanConfig(enabled=False)
    assert main_module.build_middleman_tools(True, service_factory=factory, config=on) is None
    assert main_module.build_middleman_tools(False, service_factory=factory, config=off) is None


def test_build_middleman_tools_builds_the_real_service_and_it_shuts_down():
    from src.middleman.service import MiddlemanToolService

    service = main_module.build_middleman_tools(False, config=MiddlemanConfig(enabled=True))
    try:
        assert isinstance(service, MiddlemanToolService)
        assert service.open_session("agy", None) is not None  # a token for AGY: it has tools in this phase
    finally:
        service.shutdown()


def test_build_middleman_tools_prints_the_type_of_a_failure_and_returns_none(capsys):
    def factory():
        raise OSError("no thread for you, token=abc123")

    assert main_module.build_middleman_tools(False, service_factory=factory, config=MiddlemanConfig(enabled=True)) is None
    out = capsys.readouterr().out
    assert out.count("Middle-man tools unavailable, they couldn't be built: OSError") == 1
    assert "no thread" not in out and "abc123" not in out


def test_build_middleman_host_hands_the_service_to_the_host_and_builds_nothing_else():
    listener = object()
    service = object()
    host = main_module.build_middleman_host(listener, tools=service)
    assert host._tools is service and host._listener is listener and host._config is main_module.MIDDLEMAN_CONFIG
    assert host.state()["session"] is False  # still no process
    assert main_module.build_middleman_host(listener)._tools is None  # no service: the host as before


def test_build_middleman_turns_gives_the_host_factory_the_service():
    calls = []

    def factory(thread, store, overlay, engine_pool, *, host_factory):
        calls.append(host_factory)
        return "the controller"

    service = object()
    config = MiddlemanConfig(enabled=True)
    assert main_module.build_middleman_turns(False, "t", "s", "o", "p", turns_factory=factory, config=config,
                                             tools=service) == "the controller"
    [host_factory] = calls
    listener = object()
    host = host_factory(listener)  # what the controller does, on the Qt thread: it only builds the host
    assert host._tools is service and host._listener is listener


def test_build_middleman_turns_wires_command_queue_and_show_card():
    calls = []

    def factory(thread, store, overlay, engine_pool, *, host_factory, command_queue=None, show_card=None):
        calls.append((command_queue, show_card, host_factory))
        return "the controller"

    import queue
    config = MiddlemanConfig(enabled=True)
    q = queue.Queue()
    fn = lambda text: None
    result = main_module.build_middleman_turns(
        False, "thread", "store", "overlay", "pool",
        turns_factory=factory, config=config,
        command_queue=q, show_card=fn,
    )
    assert result == "the controller"
    assert len(calls) == 1
    assert calls[0][0] is q
    assert calls[0][1] is fn
    assert calls[0][2] is main_module.build_middleman_host


def test_build_middleman_turns_wires_capture_fn_into_host_factory():
    calls = []

    def factory(thread, store, overlay, engine_pool, *, host_factory, **kwargs):
        calls.append(host_factory)
        return "the controller"

    config = MiddlemanConfig(enabled=True)
    capture_fn = lambda out_dir: None
    service = object()
    result = main_module.build_middleman_turns(
        False, "thread", "store", "overlay", "pool",
        turns_factory=factory, config=config,
        tools=service, capture_fn=capture_fn,
    )
    assert result == "the controller"
    [host_factory] = calls
    assert host_factory.func is main_module.build_middleman_host
    assert host_factory.keywords == {"tools": service, "capture_fn": capture_fn}
    listener = object()
    host = host_factory(listener)
    assert host._capture_fn is capture_fn
    assert host._tools is service


def test_build_middleman_host_wires_capture_fn():
    listener = object()
    capture_fn = lambda out_dir: None
    host = main_module.build_middleman_host(listener, capture_fn=capture_fn)
    assert host._capture_fn is capture_fn


@pytest.mark.medium
def test_the_real_controller_with_a_service_builds_a_host_that_has_it():
    from PyQt6.QtWidgets import QApplication
    from src.conversation import Conversations
    from src.middleman.service import MiddlemanToolService

    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841 - the controller is a QObject
    service = MiddlemanToolService()
    turns = main_module.build_middleman_turns(False, Conversations().timeline(), None, None, None,
                                              config=MiddlemanConfig(enabled=True), tools=service)
    try:
        assert turns is not None and turns._host._tools is service
    finally:
        turns.shutdown()
        service.shutdown()


def test_cleanup_steps_put_the_service_right_after_the_middleman_and_alone_without_a_controller():
    listener = types.SimpleNamespace(stop=lambda: None)
    host = types.SimpleNamespace(shutdown=lambda: None)
    pool = types.SimpleNamespace(shutdown=lambda: None)
    store = types.SimpleNamespace(stop=lambda: None)
    turns = types.SimpleNamespace(shutdown=lambda: None)
    service = types.SimpleNamespace(shutdown=lambda: None)

    steps = main_module.cleanup_steps(listener, host, pool, lambda: None, lambda: None, None,
                                      conversation_store=store, middleman_turns=turns, middleman_tools=service)
    names = [name for name, _ in steps]
    assert names == ["hotkey listener", "orchestration", "engine processes", "middle-man", "middle-man tools",
                     "conversation store", "dashboard hotkey", "dashboard canvas"]
    assert dict(steps)["middle-man tools"] is service.shutdown

    alone = [name for name, _ in main_module.cleanup_steps(
        listener, host, pool, lambda: None, lambda: None, None, conversation_store=store, middleman_tools=service)]
    assert alone == ["hotkey listener", "orchestration", "engine processes", "middle-man tools",
                     "conversation store", "dashboard hotkey", "dashboard canvas"]
    without = [name for name, _ in main_module.cleanup_steps(
        listener, host, pool, lambda: None, lambda: None, None, conversation_store=store, middleman_turns=turns)]
    assert "middle-man tools" not in without


# ---- the prompt bar's controller (#063 MM9) ------------------------------------------------------------


@pytest.mark.medium
def test_main_gives_the_middleman_turns_to_the_prompt_bar_beside_the_hud(fake_app):
    state = fake_app([], middleman="on")
    assert state.turns is not None and state.prompt_bar.middleman_turns is state.turns
    assert state.prompt_bar.hud is state.hud and state.hud.turns is state.turns


@pytest.mark.medium
def test_main_gives_the_prompt_bar_no_controller_in_demo(fake_app):
    state = fake_app(["--demo"], middleman="on")
    assert state.prompt_bar.middleman_turns is None


@pytest.mark.medium
def test_main_gives_the_prompt_bar_no_controller_when_the_middleman_is_off(fake_app):
    state = fake_app([])  # the fixture's default: the middle-man is off
    assert state.prompt_bar.middleman_turns is None


@pytest.mark.medium
def test_main_gives_the_prompt_bar_no_controller_when_it_cant_be_built(fake_app):
    state = fake_app([], middleman="fails")
    assert state.prompt_bar.middleman_turns is None and state.prompt_bar is not None


# ---- elevation wiring (#063 MM10) ------------------------------------------------------------


@pytest.mark.medium
def test_main_with_orchestration_failure_passes_no_run_host_to_middleman(fake_app):
    state = fake_app([], middleman="on", fail_at="host")
    assert state.host is None
    args = state.turns_args
    assert state.turns is not None
    assert args.run_host is None
    assert "elevation_target" not in args.host_factory.keywords


def test_build_middleman_turns_wires_run_host_and_elevation_target():
    calls = []

    def factory(thread, store, overlay, engine_pool, *, host_factory, run_host=None):
        calls.append((thread, store, overlay, engine_pool, host_factory, run_host))
        return "controller"

    elev_fn = lambda: {"repo": "repo-alpha"}
    run_host = types.SimpleNamespace(elevation_target=elev_fn)
    config = MiddlemanConfig(enabled=True)
    result = main_module.build_middleman_turns(
        False, "thread", "store", "overlay", "pool",
        turns_factory=factory, config=config, run_host=run_host,
    )
    assert result == "controller"
    assert len(calls) == 1
    t, s, o, p, h_fac, r_h = calls[0]
    assert r_h is run_host
    assert h_fac.keywords["elevation_target"] is elev_fn


def test_build_middleman_host_wires_elevation_target():
    listener = object()
    elev_fn = lambda: {"repo": "C:/test"}
    host = main_module.build_middleman_host(listener, elevation_target=elev_fn)
    assert host._elevation_target is elev_fn


def test_build_middleman_artifacts_builds_nothing_in_demo_or_when_turned_off():
    def factory(*args, **kwargs):
        raise AssertionError("no store should be built")

    on, off = MiddlemanConfig(enabled=True), MiddlemanConfig(enabled=False)
    assert main_module.build_middleman_artifacts(True, store_factory=factory, config=on) is None
    assert main_module.build_middleman_artifacts(False, store_factory=factory, config=off) is None


@pytest.mark.medium
def test_build_middleman_artifacts_builds_real_store(tmp_path):
    from src.middleman.artifacts import ArtifactStore

    store = main_module.build_middleman_artifacts(False, runs_root=tmp_path, config=MiddlemanConfig(enabled=True))
    assert isinstance(store, ArtifactStore)


def test_build_middleman_artifacts_prints_failure_and_returns_none(capsys):
    def factory(*args, **kwargs):
        raise OSError("failed to open ledger")

    assert main_module.build_middleman_artifacts(False, store_factory=factory, config=MiddlemanConfig(enabled=True)) is None
    out = capsys.readouterr().out
    assert "[Shadow Cursor] Middle-man artifacts unavailable, they couldn't be built: OSError: failed to open ledger" in out


def test_build_middleman_host_wires_artifacts():
    listener = object()
    artifacts = object()
    host = main_module.build_middleman_host(listener, artifacts=artifacts)
    assert host._artifacts is artifacts


def test_build_middleman_turns_wires_artifacts():
    calls = []

    def factory(thread, store, overlay, engine_pool, *, host_factory, artifacts=None):
        calls.append((thread, store, overlay, engine_pool, host_factory, artifacts))
        return "controller"

    artifacts = object()
    config = MiddlemanConfig(enabled=True)
    result = main_module.build_middleman_turns(
        False, "thread", "store", "overlay", "pool",
        turns_factory=factory, config=config, artifacts=artifacts,
    )
    assert result == "controller"
    assert len(calls) == 1
    t, s, o, p, h_fac, arts = calls[0]
    assert arts is artifacts
    assert h_fac.keywords["artifacts"] is artifacts


@pytest.mark.medium
def test_main_gives_the_dashboard_the_same_artifact_store_as_the_hud_side_and_the_turns(fake_app, monkeypatch):
    """#063 MM13 decision 12: the Artifacts widget in Full Shadow lists the store the middle-man writes to."""
    store = object()
    monkeypatch.setattr(main_module, "build_middleman_artifacts", lambda demo, runs_root=None, **kw: store)
    state = fake_app([], middleman="on")
    assert state.dashboard.artifacts is store
    assert state.turns_args.artifacts is store
    assert state.turns_args.host_factory.keywords["artifacts"] is store


@pytest.mark.medium
def test_main_with_demo_gives_the_dashboard_no_artifact_store(fake_app):
    state = fake_app(["--demo"], middleman="on")
    assert state.dashboard.artifacts is None


@pytest.mark.medium
def test_main_with_the_middleman_off_gives_the_dashboard_no_artifact_store(fake_app):
    state = fake_app([])
    assert state.dashboard.artifacts is None


def test_configure_logging_format_and_once_only(monkeypatch):
    """#081 A3 S0 (decision 1): configure_logging configures 'src' logger once with [Shadow Cursor] format."""
    import io
    import logging

    src_logger = logging.getLogger("src")
    original_handlers = list(src_logger.handlers)
    original_level = src_logger.level
    original_propagate = src_logger.propagate

    try:
        src_logger.handlers.clear()

        main_module.configure_logging()
        assert len(src_logger.handlers) == 1
        handler = src_logger.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        assert src_logger.level == logging.WARNING
        assert src_logger.propagate is False
        assert handler.formatter is not None
        assert handler.formatter._fmt == "[Shadow Cursor] %(message)s"

        # Calling it twice adds no second handler
        main_module.configure_logging()
        assert len(src_logger.handlers) == 1

        # Check format on output without touching root logger
        stream = io.StringIO()
        monkeypatch.setattr(handler, "stream", stream)

        child_logger = logging.getLogger("src.overlay.drawing.model")
        child_logger.warning("drawing cap max_captions hit for owner outside: %s", "detail")
        output = stream.getvalue()
        assert output.strip() == "[Shadow Cursor] drawing cap max_captions hit for owner outside: detail"
    finally:
        src_logger.handlers = original_handlers
        src_logger.level = original_level
        src_logger.propagate = original_propagate



@pytest.mark.medium
def test_dev_script_hook(monkeypatch, tmp_path):
    """
    #081 A4b Decision 10: development hook runs run(api) on a daemon thread when
    SHADOW_CURSOR_DEV_SCRIPT is set; handles no env var, missing file, normal execution,
    and exceptions gracefully.
    """
    import logging
    import queue
    from src.overlay.drawing.commands import Owner

    class FakeFigures:
        def __init__(self):
            self.pngs = []
            self.images = []

        def register_png(self, data):
            self.pngs.append(data)
            return "fig-0123456789abcdef"

        def register_image(self, img):
            self.images.append(img)
            return "fig-fedcba9876543210"

    class FakeOverlay:
        def __init__(self):
            self.command_queue = queue.Queue()
            self.figures = FakeFigures()

    overlay = FakeOverlay()

    # 1. No environment variable -> returns None, nothing loaded
    monkeypatch.delenv("SHADOW_CURSOR_DEV_SCRIPT", raising=False)
    t = main_module.start_dev_script(overlay)
    assert t is None

    # 2. Missing file -> logs warning, returns None
    missing_file = str(tmp_path / "nonexistent_script.py")
    monkeypatch.setenv("SHADOW_CURSOR_DEV_SCRIPT", missing_file)
    warnings = []
    logger = logging.getLogger("src.main")
    monkeypatch.setattr(logger, "warning", lambda msg, *args: warnings.append(msg % args if args else msg))

    t = main_module.start_dev_script(overlay)
    assert t is None
    assert any("not found" in w and missing_file in w for w in warnings)

    # 3. Valid script whose run(api) registers a PNG, registers an image, puts a text note, and clears
    good_script = tmp_path / "good_dev_script.py"
    good_script.write_text(
        "def run(api):\n"
        "    f1 = api.register_png(b'test_png_bytes')\n"
        "    f2 = api.register_image('fake_qimage')\n"
        "    api.put({'action': 'text', 'x': 100, 'y': 200, 'text': 'dev note'})\n"
        "    api.clear()\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SHADOW_CURSOR_DEV_SCRIPT", str(good_script))
    t = main_module.start_dev_script(overlay)
    assert t is not None
    assert t.is_alive() or t.ident is not None
    assert t.daemon is True
    t.join(timeout=2.0)
    assert not t.is_alive()

    assert overlay.figures.pngs == [b"test_png_bytes"]
    assert overlay.figures.images == ["fake_qimage"]

    cmd1 = overlay.command_queue.get_nowait()
    assert cmd1["action"] == "text"
    assert cmd1["owner"] == Owner.OUTSIDE
    assert cmd1["text"] == "dev note"

    cmd2 = overlay.command_queue.get_nowait()
    assert cmd2["action"] == "clear"
    assert cmd2["owner"] == Owner.OUTSIDE

    # 4. Script that raises an exception -> logged with traceback, app continues
    bad_script = tmp_path / "bad_dev_script.py"
    bad_script.write_text(
        "def run(api):\n"
        "    raise ValueError('script simulation failure')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SHADOW_CURSOR_DEV_SCRIPT", str(bad_script))
    exceptions = []
    monkeypatch.setattr(logger, "exception", lambda msg, *args: exceptions.append(msg % args if args else msg))

    t = main_module.start_dev_script(overlay)
    assert t is not None
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert any("exception in dev script" in e and str(bad_script) in e for e in exceptions)


@pytest.mark.medium
def test_dev_script_hook_runs_only_a_py_file(monkeypatch, tmp_path):
    """#095 Wanted 5: a .pyw, a .pyc-named file and a directory named x.py don't run; GOOD.PY does."""
    import logging
    import queue

    class FakeOverlay:
        def __init__(self):
            self.command_queue = queue.Queue()
            self.figures = None

    marker = tmp_path / "ran.txt"
    body = f"def run(api):\n    open({str(marker)!r}, 'a').write('x')\n"
    warnings = []
    monkeypatch.setattr(logging.getLogger("src.main"), "warning",
                        lambda msg, *args: warnings.append(msg % args if args else msg))

    refused = []
    for name in ("evil.pyw", "evil.pyc"):
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        refused.append(path)
    directory = tmp_path / "x.py"
    directory.mkdir()
    refused.append(directory)

    for path in refused:
        monkeypatch.setenv("SHADOW_CURSOR_DEV_SCRIPT", str(path))
        before = len(warnings)
        assert main_module.start_dev_script(FakeOverlay()) is None
        assert len(warnings) == before + 1 and str(path) in warnings[-1]
    assert not marker.exists()

    upper = tmp_path / "GOOD.PY"
    upper.write_text(body, encoding="utf-8")
    monkeypatch.setenv("SHADOW_CURSOR_DEV_SCRIPT", str(upper))
    t = main_module.start_dev_script(FakeOverlay())
    assert t is not None
    t.join(timeout=2.0)
    assert marker.read_text() == "x"


def test_build_run_host_passes_verify_for():
    rec = Recorder()
    verify_fn = lambda repo: "pytest"
    facts = _factories(rec)
    host = main_module.build_run_host(False, verify_for=verify_fn, **facts)
    assert host is not None
    assert host.scheduler.verify_for is verify_fn

    # Leaves unset when verify_for is None
    rec2 = Recorder()
    facts2 = _factories(rec2)
    host2 = main_module.build_run_host(False, verify_for=None, **facts2)
    assert host2 is not None
    assert host2.scheduler.verify_for is None


@pytest.mark.medium
def test_main_logs_package_version_at_startup(fake_app, monkeypatch, capsys):
    import src
    monkeypatch.setattr(src, "__version__", "9.9.9")
    fake_app(["--demo"])
    out = capsys.readouterr().out
    assert "[Shadow Cursor] Version 9.9.9" in out
