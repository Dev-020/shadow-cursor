"""
#178: the overlay follows the screens when they change without a restart.

All tests fake `get_overlay_geometry`, `get_primary_screen_geometry`, and the native window
rectangle helpers (`get_window_rect`, `set_window_rect`) so no real second screen is needed.
"""

import queue
import sys

import pytest
from PyQt6.QtCore import QObject, QRect, pyqtSignal
from PyQt6.QtWidgets import QApplication

from src.config import ANIMATION_CONFIG
from src.overlay import window as overlay_window_mod
from src.overlay.window import DrawingsWindow, OverlayWindow


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


class _FakeQuickLayer:
    """Minimal stand-in for QuickDrawingLayer when testing geometry propagation."""

    def __init__(self, rect):
        self.rect = tuple(rect)
        self.view_width = float(rect[2])
        self.synced = []
        self._visible = True
        self._hwnd = 123456

    def set_overlay_geometry(self, rect):
        self.rect = tuple(rect)
        self.view_width = float(rect[2])

    def setGeometry(self, x, y, w, h):
        self.rect = (x, y, w, h)

    def isVisible(self):
        return self._visible

    def setVisible(self, visible):
        self._visible = visible

    def winId(self):
        return self._hwnd

    def sync(self, store=None, force_full=False):
        self.synced.append((store.revision if store is not None else None, force_full))

    def close(self):
        pass


class _FakeScreen(QObject):
    geometryChanged = pyqtSignal(QRect)


def _make_overlay(monkeypatch, initial_rect=(0, 0, 1920, 1079), initial_primary=(0, 0, 1920, 1080)):
    state = {
        "rect": initial_rect,
        "primary": initial_primary,
        "native_rect": initial_rect,
        "mouse": (100, 100),
        "set_rect_calls": [],
        "protect_calls": [],
        "restack_calls": 0,
    }

    monkeypatch.setattr(
        overlay_window_mod,
        "get_overlay_geometry",
        lambda log=None: state["rect"],
    )
    monkeypatch.setattr(
        overlay_window_mod,
        "get_primary_screen_geometry",
        lambda: state["primary"],
    )
    monkeypatch.setattr(
        overlay_window_mod,
        "get_window_rect",
        lambda hwnd: state["native_rect"],
    )

    def fake_set_window_rect(hwnd, rect):
        state["set_rect_calls"].append((hwnd, tuple(rect)))
        state["native_rect"] = tuple(rect)

    monkeypatch.setattr(overlay_window_mod, "set_window_rect", fake_set_window_rect)
    monkeypatch.setattr(
        overlay_window_mod,
        "protect_layer_handle",
        lambda layer: state["protect_calls"].append(layer),
    )
    monkeypatch.setattr(
        overlay_window_mod,
        "get_current_mouse_pos",
        lambda: state["mouse"],
    )

    ov = OverlayWindow(queue.Queue())
    ov.timer.stop()

    monkeypatch.setattr(ov.stack, "_apply", lambda plan: None)

    orig_restack = ov.stack.restack

    def counted_restack():
        state["restack_calls"] += 1
        return orig_restack()

    monkeypatch.setattr(ov.stack, "restack", counted_restack)
    return ov, state


def test_updates_all_geometry_copies_clears_drawings_and_resets_pointer(app, monkeypatch, capsys):
    ov, state = _make_overlay(monkeypatch)
    try:
        # Simulate a Quick layer active with the widgets fallback held aside.
        fallback = ov.drawings
        quick = _FakeQuickLayer(state["rect"])
        ov._widgets_drawings = fallback
        ov.drawings = quick

        # Seed a drawing, an active pointer flight, a queued command, and a cached pill box.
        ov.command_queue.put({"action": "highlight", "regions": [{"x": 100, "y": 100, "w": 50, "h": 40, "label": "Box"}]})
        ov._process_commands()
        assert len(ov.store.drawings()) == 1
        ov._start_flight(300.0, 200.0, "Look here", 5.0, "#ff0000")
        assert ov.mode == "flying"
        assert ov.current_label == "Look here"
        pill = ("Running", "#ffffff", 1)
        old_pill_box = ov._pill_box(pill)
        assert old_pill_box is not None

        # Queue a command BEFORE the screen change; it must survive the refresh.
        ov.command_queue.put({"action": "cursor", "x": -1000, "y": 500, "duration": 2.0})

        # Simulate extending a second screen to the left (negative origin) and changing primary.
        state["rect"] = (-1920, 0, 3840, 1079)
        state["primary"] = (0, 0, 1920, 1080)
        state["mouse"] = (-500, 400)
        state["native_rect"] = (0, 0, 1920, 1079)
        ov._applied_native_rect = (0, 0, 1920, 1079)

        assert ov.refresh_geometry() is True

        # Every copy of the geometry updated.
        assert (ov.vx, ov.vy, ov.vw, ov.vh) == (-1920, 0, 3840, 1079)
        assert quick.rect == (-1920, 0, 3840, 1079)
        assert quick.view_width == 3840.0
        assert (fallback.vx, fallback.vy, fallback.vw, fallback.vh) == (-1920, 0, 3840, 1079)
        assert ov.store.overlay_size == (3840.0, 1079.0)
        assert ov.primary_geometry == (0, 0, 1920, 1080)

        # Pill box cache invalidated and recomputed relative to the new virtual origin.
        new_pill_box = ov._pill_box(pill)
        assert new_pill_box is not None
        assert new_pill_box[0] == pytest.approx(old_pill_box[0] + 1920.0)

        # Drawings cleared (marked leaving).
        assert all(d.state == "leaving" for d in ov.store.drawings())
        assert quick.synced[-1][1] is True

        # Pointer flight and label reset, cursor moved to the mouse in new local coords.
        assert ov.mode == "idle_shadow"
        assert ov.current_label == ""
        assert ov.cursor_x == pytest.approx((-500 - (-1920)) + ANIMATION_CONFIG.shadow_offset_x)
        assert ov.cursor_y == pytest.approx(400 + ANIMATION_CONFIG.shadow_offset_y)

        # Queued command kept and lands at the right local coordinate under the new desktop.
        assert not ov.command_queue.empty()
        ov._process_commands()
        assert ov.mode == "flying"
        assert ov.active_flight.p2 == pytest.approx((-1000 - (-1920), 500.0))

        # Printed line reports old rect, native rect before applying, and new rect.
        out = capsys.readouterr().out
        assert (
            "[Shadow Cursor] The screens changed: overlay was set to (0, 0, 1920, 1079), "
            "its window was at (0, 0, 1920, 1079), now set to (-1920, 0, 3840, 1079)."
        ) in out
    finally:
        ov.close()


def test_nothing_changes_and_nothing_printed(app, monkeypatch, capsys):
    ov, state = _make_overlay(monkeypatch)
    try:
        ov.command_queue.put({"action": "cursors", "markers": [{"x": 100, "y": 100, "label": "Keep"}]})
        ov._process_commands()
        capsys.readouterr()

        assert ov.refresh_geometry() is False
        assert capsys.readouterr().out == ""
        assert len(ov.store.drawings()) == 1
        assert ov.store.drawings()[0].state != "leaving"
        assert state["set_rect_calls"] == []
    finally:
        ov.close()


def test_watchdog_catches_change_without_signal(app, monkeypatch):
    ov, state = _make_overlay(monkeypatch)
    try:
        state["rect"] = (0, 0, 3840, 1079)
        ov.topmost_tick = 119
        ov._animation_tick()

        assert (ov.vx, ov.vy, ov.vw, ov.vh) == (0, 0, 3840, 1079)
        assert ov.store.overlay_size == (3840.0, 1079.0)
        assert state["restack_calls"] == 1  # unconditional watchdog restack still runs
    finally:
        ov.close()


def test_moved_window_is_put_back_even_when_desktop_rect_matches(app, monkeypatch, capsys):
    ov, state = _make_overlay(monkeypatch)
    try:
        ov.show()
        state["protect_calls"].clear()
        state["set_rect_calls"].clear()
        state["restack_calls"] = 0
        capsys.readouterr()

        # Windows moved the native window by a whole screen, while desktop rect stayed identical.
        state["native_rect"] = (1920, 0, 1920, 1079)

        assert ov.refresh_geometry() is True

        # set_window_rect forces the native HWND back even though Qt already had (0, 0, 1920, 1079).
        assert (int(ov.winId()), (0, 0, 1920, 1079)) in state["set_rect_calls"]
        assert state["native_rect"] == (0, 0, 1920, 1079)
        assert ov in state["protect_calls"]
        assert ov.drawings in state["protect_calls"]
        assert state["restack_calls"] == 1

        out = capsys.readouterr().out
        assert (
            "[Shadow Cursor] The screens changed: overlay was set to (0, 0, 1920, 1079), "
            "its window was at (1920, 0, 1920, 1079), now set to (0, 0, 1920, 1079)."
        ) in out
    finally:
        ov.close()


def test_no_loop_at_scaled_display_when_native_rect_differs_from_desktop(app, monkeypatch, capsys):
    ov, state = _make_overlay(monkeypatch)
    try:
        # Simulate a 150 % scaled display: asking for (0, 0, 1920, 1079) lands at (0, 0, 1280, 719).
        def scaled_set_window_rect(hwnd, rect):
            state["set_rect_calls"].append((hwnd, tuple(rect)))
            state["native_rect"] = (0, 0, 1280, 719)

        monkeypatch.setattr(overlay_window_mod, "set_window_rect", scaled_set_window_rect)
        ov.show()
        capsys.readouterr()

        # First change applies and records the read-back native rect (0, 0, 1280, 719).
        state["rect"] = (0, 0, 1920, 1080)
        assert ov.refresh_geometry() is True
        assert ov._applied_native_rect == (0, 0, 1280, 719)
        capsys.readouterr()

        # Subsequent checks must NOT loop even though native_rect != desktop rect.
        assert ov.refresh_geometry() is False
        assert ov.refresh_geometry() is False
        assert capsys.readouterr().out == ""
    finally:
        ov.close()


def test_hidden_fallback_layer_not_passed_to_protect_layer_handle(app, monkeypatch):
    ov, state = _make_overlay(monkeypatch)
    try:
        ov.show()
        fallback = ov.drawings
        quick = _FakeQuickLayer(state["rect"])
        ov._widgets_drawings = fallback
        ov.drawings = quick
        fallback.setVisible(False)
        state["protect_calls"].clear()

        state["rect"] = (0, 0, 2560, 1439)
        assert ov.refresh_geometry() is True

        # Hidden fallback gets geometry updated, but NOT protect_layer_handle (which passes SWP_SHOWWINDOW).
        assert (fallback.vx, fallback.vy, fallback.vw, fallback.vh) == (0, 0, 2560, 1439)
        assert fallback not in state["protect_calls"]
        assert ov in state["protect_calls"]
        assert quick in state["protect_calls"]
    finally:
        ov.close()


def test_contained_monitor_warning_prints_only_when_change_applied(app, monkeypatch, capsys):
    ov, state = _make_overlay(monkeypatch)
    try:
        warning = "[Shadow Cursor] The overlay still covers monitor(s) [(1080, 500, 2000, 1400)] entirely."

        def warn_geometry(log=None):
            if log is not None:
                log(warning)
            return state["rect"]

        monkeypatch.setattr(overlay_window_mod, "get_overlay_geometry", warn_geometry)
        capsys.readouterr()

        # No change: the warning must NOT print.
        assert ov.refresh_geometry() is False
        assert capsys.readouterr().out == ""

        # Change applied: the warning prints along with the screen-change line.
        state["rect"] = (0, 0, 3080, 1919)
        assert ov.refresh_geometry() is True
        out = capsys.readouterr().out
        assert warning in out
        assert "[Shadow Cursor] The screens changed:" in out
    finally:
        ov.close()


def test_watchdog_restacks_even_if_refresh_geometry_raises(app, monkeypatch):
    ov, state = _make_overlay(monkeypatch)
    try:
        def boom():
            raise RuntimeError("geometry read failed")

        monkeypatch.setattr(ov, "refresh_geometry", boom)
        ov.topmost_tick = 119
        ov._animation_tick()

        assert state["restack_calls"] == 1
    finally:
        ov.close()


def test_screen_signals_connected_and_burst_debounces_to_one_refresh(app, monkeypatch):
    ov, state = _make_overlay(monkeypatch)
    try:
        refresh_calls = []
        orig_refresh = ov.refresh_geometry

        def tracked_refresh():
            refresh_calls.append(1)
            return orig_refresh()

        monkeypatch.setattr(ov, "refresh_geometry", tracked_refresh)
        ov._screen_change_timer.timeout.disconnect()
        ov._screen_change_timer.timeout.connect(tracked_refresh)

        # Adding a new screen watches its geometryChanged signal too.
        new_screen = _FakeScreen()
        ov._on_screen_added(new_screen)
        assert new_screen in ov._connected_screens

        # A burst of signals restarts the single-shot timer and fires only once.
        ov._screen_change_timer.setInterval(30)
        new_screen.geometryChanged.emit(QRect(0, 0, 2560, 1440))
        app.primaryScreenChanged.emit(app.primaryScreen())
        new_screen.geometryChanged.emit(QRect(0, 0, 3840, 1080))
        assert ov._screen_change_timer.isSingleShot() is True
        assert ov._screen_change_timer.isActive() is True

        # Wait for the single-shot timer via the Qt event loop.
        deadline_ms = 200
        elapsed = 0
        from PyQt6.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        QTimer.singleShot(deadline_ms, loop.quit)
        loop.exec()

        assert len(refresh_calls) == 1

        # Removing the screen disconnects it.
        ov._on_screen_removed(new_screen)
        assert new_screen not in ov._connected_screens
    finally:
        ov.close()
