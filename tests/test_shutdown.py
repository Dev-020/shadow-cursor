"""
Clean shutdown wiring (src/shutdown.py, backlog #034). No display or real CLI needed.
Run: python -m pytest tests/test_shutdown.py
"""

import os
import signal
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtWidgets import QApplication

from src.shutdown import install_quit_on_interrupt, make_cleanup


class FakeApp:
    def __init__(self):
        self.quit_calls = 0

    def quit(self):
        self.quit_calls += 1


@pytest.fixture
def restore_signal_handlers():
    names = ["SIGINT"] + (["SIGBREAK"] if hasattr(signal, "SIGBREAK") else [])
    saved = {name: signal.getsignal(getattr(signal, name)) for name in names}
    app = QApplication.instance() or QApplication([])  # kept referenced: timers need a live app
    yield app
    for name, handler in saved.items():
        signal.signal(getattr(signal, name), handler)


@pytest.mark.medium
def test_ctrl_c_quits_the_app_once(restore_signal_handlers):
    app, logs = FakeApp(), []
    timer = install_quit_on_interrupt(app, interval_ms=50, log=logs.append)
    handler = signal.getsignal(signal.SIGINT)
    handler(signal.SIGINT, None)
    handler(signal.SIGINT, None)  # a second press while quitting
    assert app.quit_calls == 1
    assert logs == ["Interrupt received, quitting..."]
    assert timer.isActive() and timer.interval() == 50
    timer.stop()


@pytest.mark.medium
@pytest.mark.skipif(not hasattr(signal, "SIGBREAK"), reason="Windows only")
def test_ctrl_break_uses_the_same_handler(restore_signal_handlers):
    app = FakeApp()
    timer = install_quit_on_interrupt(app, log=lambda m: None)
    signal.getsignal(signal.SIGBREAK)(signal.SIGBREAK, None)
    assert app.quit_calls == 1
    timer.stop()


def test_cleanup_runs_steps_in_order_once_and_survives_a_failure():
    order, logs = [], []

    def failing_listener():
        order.append("hotkey")
        raise RuntimeError("listener already gone")

    cleanup = make_cleanup([("hotkey listener", failing_listener),
                            ("engine processes", lambda: order.append("engines"))], log=logs.append)
    cleanup()
    cleanup()  # aboutToQuit firing twice must not stop engines twice
    assert order == ["hotkey", "engines"]
    assert logs == ["Shutting down...", "shutdown: hotkey listener failed: listener already gone", "Stopped."]
