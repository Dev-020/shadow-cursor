"""Tests for the capsule's width resize and capsule.json persistence (#114 P2 S3)."""
import json
import os
import pathlib
import sys
import tempfile
import time
import pytest
from PyQt6.QtCore import Qt, QPoint, QPointF
from PyQt6.QtGui import QFont, QMouseEvent
from PyQt6.QtWidgets import QApplication

from src.config import CAPSULE_CONFIG
from src.prompt_bar import (
    PromptBarWindow,
    load_capsule_width,
    save_capsule_width,
    count_wrapped_lines,
)
from test_prompt_bar_transcript import Bar

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def isolate_capsule_state(tmp_path, monkeypatch):
    """Isolate capsule.json per test in tmp_path."""
    capsule_json = tmp_path / "capsule.json"
    monkeypatch.setattr(CAPSULE_CONFIG, "state_path", str(capsule_json))
    return capsule_json


def _mouse_press(widget, x: float, y: float, button=Qt.MouseButton.LeftButton) -> QMouseEvent:
    gx = float(widget.x()) + float(x)
    gy = float(widget.y()) + float(y)
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(float(x), float(y)),
        QPointF(gx, gy),
        button,
        button,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mousePressEvent(ev)
    return ev


def _mouse_move_global(
    widget,
    gx: float,
    gy: float,
    buttons=Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    lx = float(gx) - float(widget.x())
    ly = float(gy) - float(widget.y())
    ev = QMouseEvent(
        QMouseEvent.Type.MouseMove,
        QPointF(lx, ly),
        QPointF(float(gx), float(gy)),
        Qt.MouseButton.NoButton,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mouseMoveEvent(ev)
    return ev


def _mouse_release_global(
    widget,
    gx: float,
    gy: float,
    button=Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    lx = float(gx) - float(widget.x())
    ly = float(gy) - float(widget.y())
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(lx, ly),
        QPointF(float(gx), float(gy)),
        button,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mouseReleaseEvent(ev)
    return ev


def test_capsule_right_edge_drag_widens_and_left_edge_fixed(qapp, tmp_path, monkeypatch):
    """Right-edge drag widens the capsule while keeping the left edge fixed."""
    state_file = tmp_path / "capsule.json"
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(400, 200)
        qapp.processEvents()

        w0 = w.width()
        x0 = w.x()
        y0 = w.y()
        h0 = w.height()
        assert w0 == 420

        # Hover in right grab band (width - 2 px)
        _mouse_move_global(w, x0 + w0 - 2, w.y() + 20, buttons=Qt.MouseButton.NoButton)
        assert w.cursor().shape() == Qt.CursorShape.SizeHorCursor

        # Press on right edge
        _mouse_press(w, w0 - 2, 20)
        assert w._resize_edge == "right"

        # Drag +100 px to the right
        gx_drag = x0 + w0 - 2 + 100
        _mouse_move_global(w, gx_drag, w.y() + 20)
        _mouse_release_global(w, gx_drag, w.y() + 20)

        assert w.width() == 520
        assert w.x() == x0
        assert w.y() == y0
        assert w.height() == h0
        assert load_capsule_width(state_file) == 520
    finally:
        bar.close()


def test_capsule_left_edge_drag_widens_and_right_edge_fixed(qapp, tmp_path, monkeypatch):
    """Left-edge drag widens the capsule while keeping the right edge fixed."""
    state_file = tmp_path / "capsule.json"
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(400, 200)
        qapp.processEvents()

        w0 = w.width()
        x0 = w.x()
        right0 = x0 + w0

        # Hover in left grab band (2 px)
        _mouse_move_global(w, x0 + 2, w.y() + 20, buttons=Qt.MouseButton.NoButton)
        assert w.cursor().shape() == Qt.CursorShape.SizeHorCursor

        # Press on left edge
        _mouse_press(w, 2, 20)
        assert w._resize_edge == "left"

        # Drag -80 px to the left (widening by 80 px)
        gx_drag = x0 + 2 - 80
        _mouse_move_global(w, gx_drag, w.y() + 20)
        _mouse_release_global(w, gx_drag, w.y() + 20)

        assert w.width() == 500
        assert w.x() == x0 - 80
        assert w.x() + w.width() == right0
        assert load_capsule_width(state_file) == 500
    finally:
        bar.close()


def test_capsule_width_clamped_min_max(qapp, tmp_path, monkeypatch):
    """Width is clamped at CapsuleConfig.min_width (320) and max_width (900)."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(400, 200)
        qapp.processEvents()

        # 1. Shrink below min_width (420 - 200 = 220 -> clamps to 320)
        _mouse_press(w, w.width() - 2, 20)
        _mouse_move_global(w, w.x() + w.width() - 2 - 200, w.y() + 20)
        _mouse_release_global(w, w.x() + w.width() - 2 - 200, w.y() + 20)
        assert w.width() == CAPSULE_CONFIG.min_width
        assert w.width() == 320

        # 2. Expand above max_width (320 + 700 = 1020 -> clamps to 900)
        _mouse_press(w, w.width() - 2, 20)
        _mouse_move_global(w, w.x() + w.width() - 2 + 700, w.y() + 20)
        _mouse_release_global(w, w.x() + w.width() - 2 + 700, w.y() + 20)
        assert w.width() == CAPSULE_CONFIG.max_width
        assert w.width() == 900
    finally:
        bar.close()


def test_capsule_width_clamped_on_narrow_monitor(qapp, tmp_path, monkeypatch):
    """On a narrow monitor, width is clamped to monitor width - 20 px."""
    import src.hud
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(50, 100)
        qapp.processEvents()

        # Mock monitor rect as 500px wide
        monkeypatch.setattr(src.hud, "monitor_rect_for_point", lambda *args, **kwargs: (0, 0, 500, 800))

        # Drag beyond 480 px (500 - 20)
        _mouse_press(w, w.width() - 2, 20)
        _mouse_move_global(w, w.x() + w.width() - 2 + 300, w.y() + 20)
        _mouse_release_global(w, w.x() + w.width() - 2 + 300, w.y() + 20)

        # Max width on this monitor is 500 - 20 = 480
        assert w.width() == 480
    finally:
        bar.close()


def test_capsule_leash_paused_during_drag_and_stationary_after_release(qapp, tmp_path, monkeypatch):
    """During drag the leash timer is stopped; after release it runs and one tick in deadzone does not move."""
    import win32gui
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (700, 500))
        monkeypatch.setattr(w, "activateWindow", lambda: None)
        w.show()
        w.move(500, 400)
        w.leash_state.current_x, w.leash_state.current_y = 500.0, 400.0
        w.leash_state.target_x, w.leash_state.target_y = 500.0, 400.0
        w.leash_timer.start(16)
        qapp.processEvents()

        assert w.leash_timer.isActive()

        # Left-edge drag widening by 80 px (x moves left by 80 px)
        x0 = w.x()
        _mouse_press(w, 2, 20)
        assert not w.leash_timer.isActive()

        _mouse_move_global(w, x0 + 2 - 80, w.y() + 20)
        _mouse_release_global(w, x0 + 2 - 80, w.y() + 20)
        assert w.leash_timer.isActive()
        assert w.x() == x0 - 80

        w.leash_state.last_typing_time = 0.0

        # Tick with cursor inside deadzone -> window stays stationary
        gx, gy = w.x(), w.y()
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (gx + 3, gy + w.height() + 10))
        w._on_leash_tick()
        assert w.x() == gx
        assert w.y() == gy
    finally:
        bar.close()


def test_capsule_drag_retains_focus(qapp, tmp_path, monkeypatch):
    """Drag retains focus on the input box without focus stealing."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.input_box.setFocus()
        qapp.processEvents()
        assert w.focusWidget() is w.input_box

        # Edge drag
        _mouse_press(w, w.width() - 2, 20)
        _mouse_move_global(w, w.x() + w.width() - 2 + 30, w.y() + 20)
        _mouse_release_global(w, w.x() + w.width() - 2 + 30, w.y() + 20)

        assert w.focusWidget() is w.input_box
    finally:
        bar.close()


def test_capsule_json_persistence_and_fallbacks(qapp, tmp_path, monkeypatch):
    """capsule.json handles missing, corrupt, wrong type, out-of-range, and unwritable paths."""
    state_file = tmp_path / "custom_capsule.json"

    # 1. Missing file -> default 420
    assert load_capsule_width(state_file) == 420

    # 2. Not JSON -> default 420
    state_file.write_text("not json", encoding="utf-8")
    assert load_capsule_width(state_file) == 420

    # 3. Wrong type {"width": "wide"} -> default 420
    state_file.write_text(json.dumps({"width": "wide"}), encoding="utf-8")
    assert load_capsule_width(state_file) == 420

    # 4. Out of range {"width": 5000} -> default 420
    state_file.write_text(json.dumps({"width": 5000}), encoding="utf-8")
    assert load_capsule_width(state_file) == 420

    # 5. Out of range {"width": 100} -> default 420
    state_file.write_text(json.dumps({"width": 100}), encoding="utf-8")
    assert load_capsule_width(state_file) == 420

    # 6. Save to unwritable path returns False without raising
    unwritable_path = "Z:\\nonexistent_drive_12345\\impossible_dir\\capsule.json"
    assert save_capsule_width(unwritable_path, 500) is False

    # 7. Valid save -> load succeeds
    assert save_capsule_width(state_file, 550) is True
    assert load_capsule_width(state_file) == 550

    # 8. New PromptBarWindow on that path initializes with saved width
    import win32gui
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = PromptBarWindow(
            bar.pool,
            bar.commands,
            recorder=bar.window.recorder,
            state_path=str(state_file),
        )
        assert w.width() == 550
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
        monkeypatch.setattr(w, "show", lambda: None)
        w.show_bar()
        assert w.width() == 550
        w.close()
    finally:
        bar.close()


def test_capsule_wrapping_follows_width_resize(qapp, tmp_path, monkeypatch):
    """At 420 px a test prompt wraps to 3 lines; dragging to 700 px drops it to 2 lines and shrinks height."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(200, 400)
        qapp.processEvents()

        assert w.width() == 420

        # Prompt chosen to wrap to 3 lines at 420 px and 2 lines at 700 px
        test_text = "This prompt text wraps to three lines at four hundred twenty px width and two at seven hundred px."
        w.input_box.setText(test_text)
        qapp.processEvents()

        # Verify initial 3-line wrap at 420 px
        vw_420 = float(w.input_box.viewport().width())
        assert count_wrapped_lines(test_text, w.input_box.font(), vw_420) == 3
        assert w.height() == 82

        # Drag right edge from 420 px to 700 px (+280 px)
        x0 = w.x()
        _mouse_press(w, w.width() - 2, 20)
        _mouse_move_global(w, x0 + 420 - 2 + 280, w.y() + 20)
        _mouse_release_global(w, x0 + 420 - 2 + 280, w.y() + 20)

        assert w.width() == 700
        # Drops to 2 lines, height shrinks from 82 to 63
        assert w.height() == 63
    finally:
        bar.close()


def test_capsule_width_drag_keeps_anchored_edge(qapp, tmp_path, monkeypatch):
    """F1 (S1): Width drag changing line count keeps the anchored edge and updates leash target_y."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(400, 400)
        qapp.processEvents()

        text = "This prompt text wraps to three lines at four hundred twenty px width and two at seven hundred px."
        w.input_box.setText(text)
        qapp.processEvents()

        vw = float(w.input_box.viewport().width())
        assert count_wrapped_lines(text, w.input_box.font(), vw) == 3
        assert w.height() == 82

        # 1. Above cursor (_anchor_below = False): bottom edge (y + height) stays constant
        w._anchor_below = False
        y0, h0 = w.y(), w.height()
        bottom0 = y0 + h0
        x0, w0 = w.x(), w.width()
        gy = y0 + 20

        _mouse_press(w, w0 - 2, 20)
        # Move 1 (+160 px)
        _mouse_move_global(w, x0 + w0 - 2 + 160, gy)
        assert w.y() + w.height() == bottom0
        assert w.leash_state.current_y == float(w.y())
        assert w.leash_state.target_y == float(w.y())

        # Move 2 (+320 px to 740 px)
        _mouse_move_global(w, x0 + w0 - 2 + 320, gy)
        assert w.y() + w.height() == bottom0
        assert w.leash_state.current_y == float(w.y())
        assert w.leash_state.target_y == float(w.y())

        # Release
        _mouse_release_global(w, x0 + w0 - 2 + 320, gy)
        assert w.y() + w.height() == bottom0
        assert w.leash_state.current_y == float(w.y())
        assert w.leash_state.target_y == float(w.y())
        assert w.height() < h0  # Assert height actually changed

        # 2. Below cursor (_anchor_below = True): top edge (y) stays constant
        w.setFixedWidth(420)
        w.move(400, 400)
        w._anchor_below = True
        w._update_input_height()
        assert w.height() == 82
        y_top0 = w.y()
        x0, w0 = w.x(), w.width()
        gy = y_top0 + 20

        _mouse_press(w, w0 - 2, 20)
        # Move 1 (+160 px)
        _mouse_move_global(w, x0 + w0 - 2 + 160, gy)
        assert w.y() == y_top0
        assert w.leash_state.current_y == float(w.y())
        assert w.leash_state.target_y == float(w.y())

        # Move 2 (+320 px to 740 px)
        _mouse_move_global(w, x0 + w0 - 2 + 320, gy)
        assert w.y() == y_top0
        assert w.leash_state.current_y == float(w.y())
        assert w.leash_state.target_y == float(w.y())

        # Release
        _mouse_release_global(w, x0 + w0 - 2 + 320, gy)
        assert w.y() == y_top0
        assert w.leash_state.current_y == float(w.y())
        assert w.leash_state.target_y == float(w.y())
        assert w.height() < 82
    finally:
        bar.close()


def test_capsule_saved_width_clamped_to_monitor_at_summon(qapp, tmp_path, monkeypatch):
    """F3 (N1): Saved width 900 is clamped on an 853 px monitor to 833, leaving _width 900; on 1920 px it is 900."""
    import win32gui
    import src.hud
    state_file = tmp_path / "capsule.json"
    save_capsule_width(state_file, 900)

    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = PromptBarWindow(
            bar.pool,
            bar.commands,
            recorder=bar.window.recorder,
            state_path=str(state_file),
        )
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (400, 300))
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)

        # 1. Monitor 853 px wide
        monkeypatch.setattr(src.hud, "monitor_rect_for_point", lambda *args, **kwargs: (0, 0, 853, 533))
        w.show_bar()
        assert w.width() == 833  # 853 - 20
        assert w._width == 900   # saved value kept
        w.hide_bar(restore_focus=False)

        # 2. Monitor 1920 px wide
        monkeypatch.setattr(src.hud, "monitor_rect_for_point", lambda *args, **kwargs: (0, 0, 1920, 1080))
        w.show_bar()
        assert w.width() == 900
        assert w._width == 900
        w.close()
    finally:
        bar.close()


def test_capsule_drag_interrupted_by_hide_does_not_survive(qapp, tmp_path, monkeypatch):
    """F4 (N2): Drag interrupted by hide does not survive into next summon; NoButton move ends drag and saves."""
    import win32gui
    state_file = tmp_path / "capsule.json"
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)
        w.show_bar()
        qapp.processEvents()

        # Press in the right band
        x0, y0, W0 = w.x(), w.y(), w.width()
        _mouse_press(w, W0 - 2, 10)
        assert w._resize_edge == "right"

        # Hide while button held
        w.hide_bar(restore_focus=False)
        assert w._resize_edge is None

        # Next summon
        w.show_bar()
        qapp.processEvents()
        assert w._resize_edge is None
        W1 = w.width()

        # Move with NoButton held over capsule
        _mouse_move_global(w, w.x() + W1 // 2 + 100, w.y() + 10, buttons=Qt.MouseButton.NoButton)
        assert w.width() == W1
        assert w._resize_edge is None

        # Press then move with NoButton ends the drag and saves
        _mouse_press(w, w.width() - 2, 10)
        assert w._resize_edge == "right"
        assert not w.leash_timer.isActive()

        _mouse_move_global(w, w.x() + w.width() - 2 + 50, w.y() + 10, buttons=Qt.MouseButton.NoButton)
        assert w._resize_edge is None
        assert w.leash_timer.isActive()
        assert load_capsule_width(state_file) == w.width()
    finally:
        bar.close()


def test_capsule_left_edge_drag_narrows_and_right_edge_fixed(qapp, tmp_path, monkeypatch):
    """F6: Left-edge drag narrowing by 60 px (from 420 to 360) keeps the right edge fixed."""
    state_file = tmp_path / "capsule.json"
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(400, 200)
        qapp.processEvents()

        w0 = w.width()
        x0 = w.x()
        right0 = x0 + w0
        assert w0 == 420

        # Press on left edge (2 px inside)
        _mouse_press(w, 2, 20)
        assert w._resize_edge == "left"

        # Drag +60 px to the right (narrowing by 60 px)
        gx_drag = x0 + 2 + 60
        _mouse_move_global(w, gx_drag, w.y() + 20)
        _mouse_release_global(w, gx_drag, w.y() + 20)

        assert w.width() == 360
        assert w.x() == x0 + 60
        assert w.x() + w.width() == right0
        assert load_capsule_width(state_file) == 360
    finally:
        bar.close()


def test_capsule_press_inside_edge_does_not_resize_and_input_receives_click(qapp, tmp_path, monkeypatch):
    """F6: Press 20 px inside left edge does not start resize (_resize_edge is None) and reaches input."""
    from PyQt6.QtTest import QTest
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(400, 200)
        qapp.processEvents()

        # Press 20 px inside left edge does not start resize
        _mouse_press(w, 20, 20)
        assert w._resize_edge is None

        # Press on input starts no resize and input receives click / focus
        w.setFocus()
        qapp.processEvents()
        QTest.mouseClick(w.input_box.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(10, 5))
        assert w._resize_edge is None
        assert w.focusWidget() is w.input_box
    finally:
        bar.close()


def test_capsule_resize_drag_through_container_dispatch(qapp, tmp_path, monkeypatch):
    """F6: Real Qt dispatch via QTest on w.container resizes capsule and keeps focus on input_box."""
    from PyQt6.QtTest import QTest
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        w.move(400, 400)
        w.input_box.setFocus()
        qapp.processEvents()
        assert w.focusWidget() is w.input_box

        W = w.width()
        x0 = w.x()
        QTest.mousePress(w.container, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(W - 2, 20))
        assert w._resize_edge == "right"
        QTest.mouseMove(w.container, QPoint(W - 2 + 60, 20))
        QTest.mouseRelease(w.container, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(W - 2 + 60, 20))
        qapp.processEvents()

        assert w.width() == W + 60
        assert w.x() == x0
        assert w.focusWidget() is w.input_box
    finally:
        bar.close()
