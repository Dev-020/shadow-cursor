"""
Tests for global Shift+Esc cancel hotkey (#162 part b).

Never registers a real Win32 hotkey: injects register_fn / unregister_fn (or a fake hotkey object)
so the owner's keyboard is never touched.
"""

import ctypes
import os
import sys
import threading
import time
import types
from dataclasses import replace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
import win32con
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication

from src import main as main_module
from src.cli_session import BaseCliSession, EnginePool, EngineSignals, TurnContext
from src.config import ENGINE_CONFIG
from src.hotkey import CANCEL_HOTKEY_ID, MOD_NOREPEAT, GlobalCancelHotkey
from src.prompt_bar import PromptBarWindow
from src.zorder import WindowStack


def _wait_until(predicate, timeout=3.0, desc="condition"):
    deadline = time.time() + timeout
    while not predicate():
        assert time.time() < deadline, f"timed out waiting for {desc}"
        time.sleep(0.01)


def _ensure_qapp():
    return QApplication.instance() or QApplication(sys.argv)


class _FakeCancelHotkey:
    """In-memory stand-in for GlobalCancelHotkey for PromptBarWindow wiring tests."""

    def __init__(self):
        self.active = False
        self.calls = []
        self.handlers = []
        self.cancel_triggered = self._Signal(self.handlers)

    class _Signal:
        def __init__(self, handlers):
            self._handlers = handlers

        def connect(self, fn):
            self._handlers.append(fn)

        def disconnect(self, fn):
            if fn in self._handlers:
                self._handlers.remove(fn)

        def emit(self):
            for fn in list(self._handlers):
                fn()

    def set_active(self, active: bool):
        self.active = bool(active)
        self.calls.append(self.active)


class _FakeMiddlemanTurns(QObject):
    state_changed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.busy = False
        self.cancel_calls = 0

    def set_busy(self, busy: bool):
        self.busy = bool(busy)
        self.state_changed.emit()

    def cancel(self):
        self.cancel_calls += 1
        return self.busy


class _FakeEngine:
    def __init__(self, name):
        self.name = name
        self.busy = False
        self.cancel_calls = 0
        self.model = f"{name}-model"
        self.effort = None

    def is_busy(self):
        return self.busy

    def cancel_all(self):
        self.cancel_calls += 1
        self.busy = False

    def start(self):
        pass

    def suspend(self):
        return False

    def stop(self):
        pass


def _make_prompt_bar(tmp_path):
    app = _ensure_qapp()
    config = replace(ENGINE_CONFIG, workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"))
    pool = EnginePool(config)
    pool.engines = {name: _FakeEngine(name) for name in ("claude", "agy", "hermes", "pi")}
    pool.active_engine_key = "claude"

    # Minimal stub queue/run_host so we can verify orchestrator is never touched
    class _SpyRunHost:
        def __init__(self):
            self.calls = []

        def __getattr__(self, name):
            def _fn(*a, **k):
                self.calls.append(name)
            return _fn

    run_host = _SpyRunHost()
    bar = PromptBarWindow(
        pool,
        command_queue=None,
        recorder=None,
        stack=WindowStack(lambda *a, **k: None),
        overlay=None,
        run_host=run_host,
        state_path=str(tmp_path / "state.json"),
    )
    hk = _FakeCancelHotkey()
    turns = _FakeMiddlemanTurns()
    bar.set_cancel_hotkey(hk)
    bar.set_middleman_turns(turns)
    return app, bar, pool, hk, turns, run_host


# ---- GlobalCancelHotkey thread & Win32 contract tests --------------------------------


@pytest.mark.medium
def test_cancel_hotkey_never_registers_while_idle():
    regs, unregs, logs = [], [], []
    hk = GlobalCancelHotkey(
        register_fn=lambda hid, mods, vk: (regs.append((hid, mods, vk)) or True),
        unregister_fn=lambda hid: unregs.append(hid),
        log_fn=logs.append,
    )
    hk.start()
    try:
        _wait_until(lambda: hk._queue_ready, desc="message loop ready")
        time.sleep(0.1)
        assert regs == []
        assert unregs == []
        assert logs == []
        assert not hk.is_registered()
    finally:
        hk.stop()
    assert regs == []
    assert unregs == []


@pytest.mark.medium
def test_cancel_hotkey_registers_and_releases_on_same_worker_thread_without_duplicates():
    events = []
    main_tid = threading.get_ident()

    def fake_register(hid, mods, vk):
        events.append(("reg", threading.get_ident(), hid, mods, vk))
        return True

    def fake_unregister(hid):
        events.append(("unreg", threading.get_ident(), hid))

    hk = GlobalCancelHotkey(
        register_fn=fake_register,
        unregister_fn=fake_unregister,
        log_fn=lambda msg: events.append(("log", msg)),
    )
    hk.start()
    try:
        _wait_until(lambda: hk._queue_ready, desc="message loop ready")
        hk.set_active(True)
        _wait_until(hk.is_registered, desc="hotkey registered")
        # Repeated active=True must not register twice.
        hk.set_active(True)
        hk.set_active(True)
        time.sleep(0.05)
        assert len([e for e in events if e[0] == "reg"]) == 1

        hk.set_active(False)
        _wait_until(lambda: not hk.is_registered(), desc="hotkey unregistered")
    finally:
        hk.stop()

    regs = [e for e in events if e[0] == "reg"]
    unregs = [e for e in events if e[0] == "unreg"]
    assert len(regs) == 1 and len(unregs) == 1
    assert regs[0][1] == unregs[0][1]  # Same worker thread!
    assert regs[0][1] != main_tid
    assert regs[0][2:] == (CANCEL_HOTKEY_ID, win32con.MOD_SHIFT | MOD_NOREPEAT, win32con.VK_ESCAPE)
    assert unregs[0][2] == CANCEL_HOTKEY_ID


@pytest.mark.medium
def test_cancel_hotkey_unregisters_on_shutdown_if_still_active():
    regs, unregs = [], []
    hk = GlobalCancelHotkey(
        register_fn=lambda hid, mods, vk: (regs.append(hid) or True),
        unregister_fn=lambda hid: unregs.append(hid),
        log_fn=lambda msg: None,
    )
    hk.start()
    _wait_until(lambda: hk._queue_ready, desc="message loop ready")
    hk.set_active(True)
    _wait_until(hk.is_registered, desc="hotkey registered")
    hk.stop()
    assert regs == [CANCEL_HOTKEY_ID]
    assert unregs == [CANCEL_HOTKEY_ID]
    assert not hk.is_registered()


@pytest.mark.medium
def test_cancel_hotkey_registration_failure_logs_once_and_retries_next_prompt():
    attempts = []
    logs = []
    should_succeed = [False]

    def fake_register(hid, mods, vk):
        attempts.append((hid, mods, vk))
        return should_succeed[0]

    unregs = []
    hk = GlobalCancelHotkey(
        register_fn=fake_register,
        unregister_fn=lambda hid: unregs.append(hid),
        log_fn=logs.append,
    )
    hk.start()
    try:
        _wait_until(lambda: hk._queue_ready, desc="message loop ready")
        # Prompt 1: fails, logs once, does not retry while still busy.
        hk.set_active(True)
        _wait_until(lambda: len(attempts) == 1, desc="first registration attempt")
        hk.set_active(True)
        time.sleep(0.05)
        assert len(attempts) == 1
        assert len(logs) == 1
        assert not hk.is_registered()

        # Prompt 1 ends, Prompt 2 starts: retries registration!
        hk.set_active(False)
        time.sleep(0.05)
        should_succeed[0] = True
        hk.set_active(True)
        _wait_until(hk.is_registered, desc="retry succeeded on next prompt")
        assert len(attempts) == 2
        assert len(logs) == 1
    finally:
        hk.stop()
    assert unregs == [CANCEL_HOTKEY_ID]


@pytest.mark.medium
def test_cancel_hotkey_wm_hotkey_emits_signal_only_when_registered():
    _ensure_qapp()
    fired = []
    hk = GlobalCancelHotkey(
        register_fn=lambda hid, mods, vk: True,
        unregister_fn=lambda hid: None,
        log_fn=lambda msg: None,
    )
    hk.cancel_triggered.connect(lambda: fired.append(threading.get_ident()), Qt.ConnectionType.DirectConnection)
    hk.start()
    try:
        _wait_until(lambda: hk._queue_ready, desc="message loop ready")
        # Stray WM_HOTKEY while idle/unregistered is ignored.
        ctypes.windll.user32.PostThreadMessageW(hk.thread_id, 0x0312, CANCEL_HOTKEY_ID, 0)
        time.sleep(0.05)
        assert fired == []

        hk.set_active(True)
        _wait_until(hk.is_registered, desc="hotkey registered")
        ctypes.windll.user32.PostThreadMessageW(hk.thread_id, 0x0312, CANCEL_HOTKEY_ID, 0)
        _wait_until(lambda: len(fired) == 1, desc="cancel_triggered emitted")
        assert fired[0] == hk.thread_id
    finally:
        hk.stop()


# ---- EnginePool helpers --------------------------------------------------------------


def test_engine_pool_any_busy_and_cancel_all_only_touch_busy_engines(tmp_path):
    config = replace(ENGINE_CONFIG, workspace_dir=str(tmp_path), profiles_dir=str(tmp_path / "engines"))
    pool = EnginePool(config)
    pool.engines = {name: _FakeEngine(name) for name in ("claude", "agy", "hermes", "pi")}
    pool.active_engine_key = "claude"

    assert pool.any_busy() is False
    pool.engines["agy"].busy = True  # inactive engine is busy
    pool.engines["pi"].busy = True
    assert pool.is_busy() is False
    assert pool.any_busy() is True

    assert pool.cancel_all() == 2
    assert pool.engines["claude"].cancel_calls == 0
    assert pool.engines["hermes"].cancel_calls == 0
    assert pool.engines["agy"].cancel_calls == 1
    assert pool.engines["pi"].cancel_calls == 1
    assert pool.any_busy() is False


# ---- PromptBarWindow single-source sync & cancel tests -------------------------------


@pytest.mark.medium
def test_prompt_bar_syncs_cancel_hotkey_across_all_lifecycle_paths(tmp_path):
    app, bar, pool, hk, turns, run_host = _make_prompt_bar(tmp_path)
    try:
        assert hk.active is False

        # 1. Queue changed (submitted) -> active
        pool.engines["claude"].busy = True
        pool.signals.queue_changed.emit("claude", 1)
        assert hk.active is True

        # 2. queue_changed(0) while turn is STILL running -> stays active (reads real state)
        pool.signals.queue_changed.emit("claude", 0)
        assert hk.active is True

        # 3. Answered (done_received) -> released
        pool.engines["claude"].busy = False
        pool.signals.done_received.emit("claude", "ok", None)
        assert hk.active is False

        # 4. Failed / timed out / #162a start failure (error_received) -> released
        pool.engines["agy"].busy = True
        pool.signals.turn_started.emit("agy", None)
        assert hk.active is True
        pool.engines["agy"].busy = False
        pool.signals.error_received.emit("agy", "failed", None)
        assert hk.active is False

        # 5. Discarded (turn_discarded) -> released
        pool.engines["claude"].busy = True
        pool.signals.queue_changed.emit("claude", 1)
        assert hk.active is True
        pool.engines["claude"].busy = False
        pool.signals.turn_discarded.emit("claude", None)
        assert hk.active is False

        # 6. Middle-man start and end -> active then released
        turns.set_busy(True)
        assert hk.active is True
        turns.set_busy(False)
        assert hk.active is False

        # 7. Switch engine while old engine is still busy -> stays active!
        pool.engines["claude"].busy = True
        pool.signals.queue_changed.emit("claude", 1)
        assert hk.active is True
        bar.cycle_model()  # switches to agy (idle), claude still busy
        assert pool.active_engine_key == "agy"
        assert hk.active is True

        # 8. Global Shift+Esc cancels inactive busy frontline engine AND middle-man,
        # never touches run_host (orchestrator/workers), never takes focus.
        turns.set_busy(True)
        assert hk.active is True
        hk.cancel_triggered.emit()
        assert pool.engines["claude"].cancel_calls == 1
        assert pool.engines["agy"].cancel_calls == 0
        assert pool.engines["hermes"].cancel_calls == 0
        assert pool.engines["pi"].cancel_calls == 0
        assert turns.cancel_calls == 1
        assert run_host.calls == []
        # Middle-man finishes asynchronously and releases the hotkey.
        turns.set_busy(False)
        assert hk.active is False
    finally:
        bar.response_card.close()
        bar.close()


def test_cleanup_steps_stops_cancel_hotkey_when_provided():
    listener = types.SimpleNamespace(stop=lambda: None)
    cancel_hk = types.SimpleNamespace(stop=lambda: None)
    host = types.SimpleNamespace(shutdown=lambda: None)
    pool = types.SimpleNamespace(shutdown=lambda: None)

    steps = main_module.cleanup_steps(
        listener, host, pool, lambda: None, lambda: None, cancel_hotkey=cancel_hk
    )
    names = [name for name, _ in steps]
    assert names[0] == "hotkey listener"
    assert names[1] == "cancel hotkey"
    assert dict(steps)["cancel hotkey"] is cancel_hk.stop


# ---- #162 fix regressions (H1, L1) ---------------------------------------------------


def _spin_qt(seconds: float):
    from PyQt6.QtCore import QCoreApplication
    end = time.time() + seconds
    while time.time() < end:
        QCoreApplication.processEvents()
        time.sleep(0.01)


def _wait_qt(predicate, timeout=3.0, desc="condition"):
    from PyQt6.QtCore import QCoreApplication
    end = time.time() + timeout
    while not predicate():
        assert time.time() < end, f"timed out waiting for {desc}"
        QCoreApplication.processEvents()
        time.sleep(0.01)


def _make_bar_with_fake_claude(tmp_path, script_source: str, turn_timeout_sec: float = 5.0):
    import textwrap
    from src.cli_session import ClaudeSession

    class _CmdClaude(ClaudeSession):
        def __init__(self, signals, config, cmd):
            super().__init__(signals, config)
            self._cmd = cmd

        def _command(self):
            return list(self._cmd)

    app = _ensure_qapp()
    script = tmp_path / "fake_claude_early.py"
    script.write_text(textwrap.dedent(script_source), encoding="utf-8")
    cfg = replace(
        ENGINE_CONFIG,
        workspace_dir=str(tmp_path),
        claude_workspace_dir=str(tmp_path),
        hermes_workspace_dir=str(tmp_path),
        profiles_dir=str(tmp_path / "engines"),
        turn_timeout_sec=turn_timeout_sec,
    )
    pool = EnginePool(cfg)
    pool.engines["claude"] = _CmdClaude(pool.signals, cfg, [sys.executable, str(script)])
    pool.active_engine_key = "claude"
    bar = PromptBarWindow(
        pool,
        command_queue=None,
        recorder=None,
        stack=WindowStack(lambda *a, **k: None),
        overlay=None,
        run_host=None,
        state_path=str(tmp_path / "state.json"),
    )
    hk = _FakeCancelHotkey()
    bar.set_cancel_hotkey(hk)
    return app, bar, pool, hk


@pytest.mark.medium
def test_early_answer_then_timeout_releases_cancel_hotkey(tmp_path):
    """H1 (Case A): early reply followed by turn timeout before `result` must release Shift+Esc."""
    _, bar, pool, hk = _make_bar_with_fake_claude(
        tmp_path,
        """\
        import json, sys, time
        for line in sys.stdin:
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "model": "fake"}) + "\\n")
            sys.stdout.write(json.dumps({
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Done! [POINT:none]"}]}
            }) + "\\n")
            sys.stdout.flush()
            time.sleep(5.0)
        """,
        turn_timeout_sec=30.0,  # shortened below, once busy has been asserted
    )
    done_seen = []
    pool.signals.done_received.connect(lambda *a: done_seen.append(a))
    try:
        pool.send_prompt(TurnContext(prompt="hello"))
        _wait_qt(lambda: len(done_seen) == 1, timeout=3.0, desc="early done_received")
        assert pool.any_busy() is True
        assert hk.active is True

        # Only now start the short timeout, so it cannot fire before the asserts above.
        session = pool.get_active_engine()
        with session.lock:
            session.config = replace(session.config, turn_timeout_sec=0.2)
            session._arm_watchdog(session.current)
        _wait_qt(lambda: not pool.any_busy(), timeout=3.0, desc="timeout clears busy")
        _spin_qt(0.25)
        assert hk.active is False
    finally:
        pool.shutdown()
        bar.response_card.close()
        bar.close()


@pytest.mark.medium
def test_early_answer_then_exit_releases_cancel_hotkey(tmp_path):
    """H1 (Case B): early reply followed by process exit before `result` must release Shift+Esc."""
    _, bar, pool, hk = _make_bar_with_fake_claude(
        tmp_path,
        """\
        import json, os, sys, time
        for line in sys.stdin:
            sys.stdout.write(json.dumps({"type": "system", "subtype": "init", "model": "fake"}) + "\\n")
            sys.stdout.write(json.dumps({
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Done! [POINT:none]"}]}
            }) + "\\n")
            sys.stdout.flush()
            while not os.path.exists("exit_now"):  # the test says when to exit
                time.sleep(0.01)
            sys.exit(1)
        """,
        turn_timeout_sec=30.0,
    )
    done_seen = []
    pool.signals.done_received.connect(lambda *a: done_seen.append(a))
    try:
        pool.send_prompt(TurnContext(prompt="hello"))
        _wait_qt(lambda: len(done_seen) == 1, timeout=3.0, desc="early done_received")
        assert pool.any_busy() is True
        assert hk.active is True

        (tmp_path / "exit_now").touch()  # the fake's cwd is tmp_path
        _wait_qt(lambda: not pool.any_busy(), timeout=3.0, desc="exit clears busy")
        _spin_qt(0.25)
        assert hk.active is False
    finally:
        pool.shutdown()
        bar.response_card.close()
        bar.close()


@pytest.mark.medium
def test_cancel_hotkey_stop_before_start_clears_queue_ready():
    """L1: stop() before start() must leave _queue_ready False and never register."""
    regs = []
    hk = GlobalCancelHotkey(
        register_fn=lambda hid, mods, vk: (regs.append(hid) or True),
        unregister_fn=lambda hid: None,
        log_fn=lambda msg: None,
    )
    hk.stop()
    hk.start()
    assert hk.wait(1000)
    assert regs == []
    assert hk._queue_ready is False
