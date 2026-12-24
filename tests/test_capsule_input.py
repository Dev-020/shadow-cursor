"""Tests for the capsule's multi-line wrapping input and keys (#114 P2 S1)."""
# QT_QPA_PLATFORM: offscreen-safe (measured 2026-12-23, 14/14 passed; #151).
import os
import pathlib
import sys
import tempfile
import time
import pytest
from PyQt6.QtCore import Qt, QEvent, QPoint
from PyQt6.QtGui import QFont, QKeyEvent, QFocusEvent
from PyQt6.QtWidgets import QApplication
from PyQt6.QtTest import QTest

from src.config import CAPSULE_CONFIG
from src.prompt_bar import (
    CAPSULE_PLACEHOLDER,
    PromptTextEdit,
    count_wrapped_lines,
)
from test_prompt_bar_transcript import Bar


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.mark.medium
def test_count_wrapped_lines(qapp):
    """count_wrapped_lines handles empty text, newlines, and wrap widths."""
    font = QFont("Segoe UI", 10)
    # Empty -> 1
    assert count_wrapped_lines("", font, 300.0) == 1

    # Three newline-separated short lines -> 3
    assert count_wrapped_lines("one\ntwo\nthree", font, 300.0) == 3

    # Long line wraps to more lines at 100 px than at 400 px
    long_line = "The quick brown fox jumps over the lazy dog. " * 5
    lines_100 = count_wrapped_lines(long_line, font, 100.0)
    lines_400 = count_wrapped_lines(long_line, font, 400.0)
    assert lines_100 > lines_400


@pytest.mark.medium
def test_capsule_height_growth_and_scrolling(qapp, tmp_path, monkeypatch):
    """Capsule height follows wrapped lines: 44, 63, 82, 101, capping at 101 with scrolling."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        qapp.processEvents()

        # 1 line -> 44 px capsule, 20 px input
        assert w.height() == 44
        assert w.input_box.height() == 20

        # 2 lines -> 63 px capsule, 39 px input
        w.input_box.setText("Line 1\nLine 2")
        qapp.processEvents()
        assert w.height() == 63
        assert w.input_box.height() == 39

        # 3 lines -> 82 px capsule, 58 px input
        w.input_box.setText("Line 1\nLine 2\nLine 3")
        qapp.processEvents()
        assert w.height() == 82
        assert w.input_box.height() == 58

        # 4 lines -> 101 px capsule, 77 px input
        w.input_box.setText("Line 1\nLine 2\nLine 3\nLine 4")
        qapp.processEvents()
        assert w.height() == 101
        assert w.input_box.height() == 77

        # 6 lines -> capped at 101 px capsule, 77 px input, and vertical scrollbar scrolls
        w.input_box.setText("Line 1\nLine 2\nLine 3\nLine 4\nLine 5\nLine 6")
        qapp.processEvents()
        assert w.height() == 101
        assert w.input_box.height() == 77
        assert w.input_box.verticalScrollBar().maximum() > 0
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_input_keys(qapp, tmp_path, monkeypatch):
    """Key bindings: Tab cycles model; arrows move cursor, Enter inserts newline, Ctrl+Space submits."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        # #119: prevent OS activation on the live desktop so stray keys cannot reach the window during processEvents().
        w.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        w.show()
        qapp.processEvents()

        # Initial active engine (explicitly set so prior state cannot affect the cycle)
        bar.pool.set_active_engine("claude")
        initial_engine = bar.pool.active_engine_key

        # 1. Tab calls cycle_model
        tab_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w.input_box, tab_event)
        qapp.processEvents()
        assert bar.pool.active_engine_key != initial_engine
        engine_after_tab = bar.pool.active_engine_key

        # 2. Shift+Tab does nothing (Backtab swallowed)
        backtab_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
        QApplication.sendEvent(w.input_box, backtab_event)
        qapp.processEvents()
        assert bar.pool.active_engine_key == engine_after_tab

        # 3. Up and Down do NOT cycle model, and move the text cursor across lines in a 3-line text
        w.input_box.setText("Line 1\nLine 2\nLine 3")
        qapp.processEvents()
        # Put cursor at end of line 3
        w.input_box.setCursorPosition(len(w.input_box.text()))
        pos_line3 = w.input_box.cursorPosition()

        up_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w.input_box, up_event)
        qapp.processEvents()
        assert bar.pool.active_engine_key == engine_after_tab
        pos_line2 = w.input_box.cursorPosition()
        assert pos_line2 < pos_line3

        down_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w.input_box, down_event)
        qapp.processEvents()
        assert bar.pool.active_engine_key == engine_after_tab
        assert w.input_box.cursorPosition() > pos_line2

        # 4. Enter inserts a newline '\n'
        w.input_box.setText("First")
        w.input_box.setCursorPosition(len(w.input_box.text()))
        enter_event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w.input_box, enter_event)
        qapp.processEvents()
        assert w.input_box.text() == "First\n"

        # 5. Ctrl + Space calls submit_prompt
        submitted = False
        monkeypatch.setattr(w, "submit_prompt", lambda: nonlocal_submit())

        def nonlocal_submit():
            nonlocal submitted
            submitted = True

        ctrl_space = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
        QApplication.sendEvent(w.input_box, ctrl_space)
        qapp.processEvents()
        assert submitted is True

        # 6. With send_btn or model_btn focused, real key dispatch: Up doesn't cycle and Tab does (#115)
        for btn in (w.send_btn, w.model_btn):
            btn.setFocus()
            qapp.processEvents()
            engine_before = bar.pool.active_engine_key

            QTest.keyClick(btn, Qt.Key.Key_Up)
            qapp.processEvents()
            assert bar.pool.active_engine_key == engine_before

            shift_tab_event = QKeyEvent(
                QEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier
            )
            QApplication.sendEvent(btn, shift_tab_event)
            qapp.processEvents()
            assert bar.pool.active_engine_key == engine_before

            QTest.keyClick(btn, Qt.Key.Key_Tab)
            qapp.processEvents()
            assert bar.pool.active_engine_key != engine_before
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_input_shims_and_remembered_text(qapp, tmp_path, monkeypatch):
    """Text shims (text, setText, clear, placeholderText, cursorPosition) and remembered text restore."""
    import win32gui

    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        qapp.processEvents()

        # shims
        assert w.input_box.placeholderText() == CAPSULE_PLACEHOLDER
        w.input_box.setText("Hello world")
        assert w.input_box.text() == "Hello world"
        assert w.send_btn.has_content is True

        w.input_box.setCursorPosition(5)
        assert w.input_box.cursorPosition() == 5

        w.input_box.clear()
        assert w.input_box.text() == ""
        assert w.send_btn.has_content is False

        # Remembered text restored and selected at show_bar
        w.remembered_text = "Pending question"
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
        monkeypatch.setattr(w, "show", lambda: None)
        w.show_bar()
        qapp.processEvents()

        assert w.input_box.text() == "Pending question"
        assert not w.input_box.textCursor().hasSelection()
        assert w.input_box.textCursor().position() == len("Pending question")
        assert w.send_btn.has_content is True
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_input_focus_glow_repaint(qapp, tmp_path, monkeypatch):
    """Focus in/out on the PromptTextEdit updates the container (focus glow)."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        qapp.processEvents()

        updates = 0
        orig_update = w.container.update

        def _counted_update():
            nonlocal updates
            updates += 1
            orig_update()

        monkeypatch.setattr(w.container, "update", _counted_update)

        QApplication.sendEvent(w.input_box, QFocusEvent(QEvent.Type.FocusIn))
        assert updates == 1
        QApplication.sendEvent(w.input_box, QFocusEvent(QEvent.Type.FocusOut))
        assert updates == 2
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_growth_direction_above_cursor(qapp, tmp_path, monkeypatch):
    """When capsule is summoned above cursor, growing 1->3 lines keeps bottom edge and moves y up by 38."""
    import win32gui
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
        monkeypatch.setattr(w, "show", lambda: None)
        w.show_bar()
        qapp.processEvents()

        assert w._anchor_below is False
        assert w.height() == 44
        y0 = w.y()
        bottom_edge = y0 + 44

        w.input_box.setText("Line 1\nLine 2\nLine 3")
        qapp.processEvents()

        assert w.height() == 82
        assert w.y() == y0 - 38
        assert w.y() + w.height() == bottom_edge
        assert w.leash_state.current_y == float(w.y())
        assert w.leash_state.target_y == float(w.y())
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_growth_direction_below_cursor(qapp, tmp_path, monkeypatch):
    """When capsule is summoned below cursor (cursor near top), growing keeps top edge (y)."""
    import win32gui
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        monkeypatch.setattr(win32gui, "SetWindowPos", lambda *args, **kwargs: 0)
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 10))
        monkeypatch.setattr(w, "show", lambda: None)
        w.show_bar()
        qapp.processEvents()

        assert w._anchor_below is True
        assert w.height() == 44
        y0 = w.y()

        w.input_box.setText("Line 1\nLine 2\nLine 3")
        qapp.processEvents()

        assert w.height() == 82
        assert w.y() == y0
        assert w.leash_state.current_y == float(y0)
        assert w.leash_state.target_y == float(y0)
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_growth_clamped_near_bottom_of_screen(qapp, tmp_path, monkeypatch):
    """Capsule near bottom of screen clamps growth 10 px inside the monitor."""
    from src.win32_window import get_virtual_screen_geometry
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        qapp.processEvents()

        from src.hud import monitor_rect_for_point
        vx, vy, vw, vh = get_virtual_screen_geometry()
        # Put window near bottom and set _anchor_below so it grows downward
        w._anchor_below = True
        w.move(500, vy + vh - 60)
        assert w.height() == 44
        sx, sy, sw, sh = monitor_rect_for_point(500 + w.width() // 2, vy + vh - 60)

        w.input_box.setText("Line 1\nLine 2\nLine 3")
        qapp.processEvents()

        assert w.height() == 82
        # Clamped so bottom edge is <= sy + sh - 10
        assert w.y() + w.height() <= sy + sh - 10
        assert w.y() == sy + sh - 82 - 10
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_leash_tick_after_growth_in_deadzone_stationary(qapp, tmp_path, monkeypatch):
    """After height growth, a leash tick with cursor inside deadzone does not move the window."""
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
        qapp.processEvents()

        # Grow
        w.input_box.setText("Line 1\nLine 2\nLine 3")
        qapp.processEvents()
        assert w.height() == 82

        w.leash_state.last_typing_time = 0.0

        gx, gy = w.x(), w.y()
        # Place cursor inside deadzone (touching or close to capsule center)
        monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (gx + 50, gy + w.height() + 10))
        w._on_leash_tick()

        assert w.x() == gx
        assert w.y() == gy
    finally:
        bar.close()


@pytest.mark.medium
def test_prompt_text_edit_placeholder_repaint_on_change(qapp):
    """F2: PromptTextEdit.setPlaceholderText calls viewport().update() only on change."""
    from src.prompt_bar import PromptTextEdit
    edit = PromptTextEdit()
    edit.show()
    qapp.processEvents()

    updates = []
    orig_update = edit.viewport().update
    edit.viewport().update = lambda: (updates.append(1), orig_update())

    edit.setPlaceholderText("New placeholder")
    assert len(updates) >= 1
    assert edit.placeholderText() == "New placeholder"

    count_before = len(updates)
    edit.setPlaceholderText("New placeholder")
    assert len(updates) == count_before
    edit.close()


def test_compute_summon_anchor_width_600_flips():
    """compute_summon_anchor with width=600 flips right edge at 1400 px, whereas 420 does not."""
    from src.capsule_physics import compute_summon_anchor
    screen_rect = (0, 0, 1920, 1080)

    # At x=1400, default width 420: 1400 + 18 + 420 = 1838 <= 1900 -> no flip
    tx_420, _ = compute_summon_anchor(1400, 500, screen_rect)
    assert tx_420 == 1418

    # At x=1400, width 600: 1400 + 18 + 600 = 2018 > 1900 -> flips!
    tx_600, _ = compute_summon_anchor(1400, 500, screen_rect, width=600)
    assert tx_600 == 1400 - 18 - 600
    assert tx_600 == 782


@pytest.mark.medium
def test_capsule_icons_center_on_last_line_1_to_4_lines(qapp, tmp_path, monkeypatch):
    """L1: For 1, 2, 3, 4 lines of text, badge, camera, and send vertical centers align with last line (within 1 px)."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        qapp.processEvents()

        # Check 1 to 4 lines
        sample_texts = [
            "",  # 1 line
            "Line 1\nLine 2",  # 2 lines
            "Line 1\nLine 2\nLine 3",  # 3 lines
            "Line 1\nLine 2\nLine 3\nLine 4",  # 4 lines
        ]

        for idx, text in enumerate(sample_texts, start=1):
            w.input_box.setText(text)
            qapp.processEvents()

            expected_h = 44 + (idx - 1) * 19
            assert w.height() == expected_h

            # Input position
            inp_top = w.input_box.mapTo(w, QPoint(0, 0)).y()
            if idx == 1:
                assert inp_top == 12  # Input top is at 12 on one line

            inp_height = w.input_box.height()
            expected_center = inp_top + inp_height - 10
            if idx == 1:
                assert expected_center == 22

            # Badge center
            badge_pos = w.model_btn.mapTo(w, QPoint(0, 0))
            badge_center = badge_pos.y() + w.model_btn.height() / 2.0
            assert abs(badge_center - expected_center) <= 1.0, f"Badge center {badge_center} vs {expected_center} on line {idx}"

            # Camera center
            cam_pos = w.camera_btn.mapTo(w, QPoint(0, 0))
            cam_center = cam_pos.y() + w.camera_btn.height() / 2.0
            assert abs(cam_center - expected_center) <= 1.0, f"Camera center {cam_center} vs {expected_center} on line {idx}"

            # Send center
            send_pos = w.send_btn.mapTo(w, QPoint(0, 0))
            send_center = send_pos.y() + w.send_btn.height() / 2.0
            assert abs(send_center - expected_center) <= 1.0, f"Send center {send_center} vs {expected_center} on line {idx}"

            # Divider center
            div_pos = w.send_divider.mapTo(w, QPoint(0, 0))
            div_center = div_pos.y() + w.send_divider.height() / 2.0
            assert abs(div_center - cam_center) <= 1.0, f"Divider center {div_center} vs camera center {cam_center}"
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_send_divider_geometry_and_layout(qapp, tmp_path, monkeypatch):
    """L2: send_divider exists, 1x18, sits between camera_btn and send_btn in layout and x, center matches camera."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        qapp.processEvents()

        assert hasattr(w, "send_divider")
        assert w.send_divider is not None
        assert w.send_divider.width() == 1
        assert w.send_divider.height() == 18

        # Sits between camera_btn and send_btn in x
        cam_x = w.camera_btn.mapTo(w, QPoint(0, 0)).x()
        div_x = w.send_divider.mapTo(w, QPoint(0, 0)).x()
        send_x = w.send_btn.mapTo(w, QPoint(0, 0)).x()

        assert cam_x + w.camera_btn.width() <= div_x
        assert div_x + w.send_divider.width() <= send_x

        # Center within 1 px of camera's
        cam_c = w.camera_btn.mapTo(w, QPoint(0, 0)).y() + w.camera_btn.height() / 2.0
        div_c = w.send_divider.mapTo(w, QPoint(0, 0)).y() + w.send_divider.height() / 2.0
        assert abs(div_c - cam_c) <= 1.0
    finally:
        bar.close()


@pytest.mark.medium
def test_capsule_horizontal_scrollbar_stays_zero_at_4_lines(qapp, tmp_path, monkeypatch):
    """#126: Typing 3-4 wrapped lines, forcing scroll offset, and resizing keeps horizontalScrollBar at 0."""
    bar = Bar(qapp, tmp_path, monkeypatch)
    try:
        w = bar.window
        w.show()
        qapp.processEvents()
        hbar = w.input_box.horizontalScrollBar()
        w.input_box.setText("longer line one with enough words to wrap across multiple lines in the capsule input box " * 2)
        qapp.processEvents()
        assert hbar.value() == 0
        hbar.setRange(0, 100)
        hbar.setValue(42)
        assert hbar.value() == 0
        w.setFixedWidth(360)
        qapp.processEvents()
        assert hbar.value() == 0
        hbar.setRange(0, 100)
        hbar.setValue(42)
        assert hbar.value() == 0
    finally:
        bar.close()
