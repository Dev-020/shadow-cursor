"""
Tests for CapsulePresence state machine and capsule presence timings (#114 P3 S1).
"""

from __future__ import annotations
import dataclasses
from unittest.mock import MagicMock
import pytest
from PyQt6.QtCore import Qt, QPointF, QEvent
from PyQt6.QtGui import QMouseEvent, QKeyEvent
from PyQt6.QtWidgets import QApplication
import win32gui

from test_prompt_bar_transcript import Bar
from src.config import CAPSULE_CONFIG, CapsuleConfig
from src.capsule_presence import (
    STATE_FADING,
    STATE_GONE,
    STATE_HELD,
    STATE_SHOWN,
    CapsulePresence,
)

pytestmark = pytest.mark.medium


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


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


def test_capsule_presence_defaults():
    """Defaults read 3.0 s hold, 220 ms fade duration, 100 ms tick."""
    cfg = CapsuleConfig()
    assert cfg.hold_after_focus_sec == 3.0
    assert cfg.fade_duration_ms == 220
    assert cfg.presence_tick_ms == 100


def test_capsule_presence_summon_and_focus_in():
    """summon -> held, alpha 1, needs_tick True; focus_in -> shown, needs_tick False, interval 0."""
    clock = FakeClock()
    presence = CapsulePresence(clock=clock)

    assert presence.state == STATE_GONE
    assert presence.alpha == 0.0
    assert presence.has_focus is False
    assert presence.needs_tick() is False

    res = presence.summon()
    assert res is True
    assert presence.state == STATE_HELD
    assert presence.has_focus is False
    assert presence.alpha == 1.0
    assert presence.needs_tick() is True
    assert presence.tick_interval_ms() == 100

    res = presence.focus_in()
    assert res is True
    assert presence.state == STATE_SHOWN
    assert presence.has_focus is True
    assert presence.alpha == 1.0
    assert presence.needs_tick() is False
    assert presence.tick_interval_ms() == 0


def test_capsule_presence_restart_hold():
    """restart_hold resets hold timer in held; returns False in shown, fading, gone."""
    clock = FakeClock(100.0)
    p = CapsulePresence(clock=clock)

    # In gone
    assert p.state == STATE_GONE
    assert p.restart_hold() is False

    # In held
    p.summon()
    assert p.state == STATE_HELD
    clock.advance(2.5)
    assert p.restart_hold() is True
    assert p.state == STATE_HELD
    clock.advance(2.5)
    # Still held because countdown was restarted from +2.5s
    assert p.tick() is False
    assert p.state == STATE_HELD
    clock.advance(0.6)
    # Now elapsed is 3.1s since restart -> transitions to fading
    assert p.tick() is True
    assert p.state == STATE_FADING

    # In fading
    assert p.restart_hold() is False
    assert p.state == STATE_FADING

    # In shown
    p.focus_in()
    assert p.state == STATE_SHOWN
    assert p.restart_hold() is False
    assert p.state == STATE_SHOWN


def test_capsule_presence_focus_out_and_fade_decay():
    """focus_out -> held; +2.9s tick stays held; +3.0s tick -> fading (16ms); +110ms alpha 0.5; +220ms -> gone."""
    clock = FakeClock(100.0)
    presence = CapsulePresence(clock=clock)
    presence.summon()
    presence.focus_in()
    assert presence.state == STATE_SHOWN

    res = presence.focus_out()
    assert res is True
    assert presence.state == STATE_HELD
    assert presence.has_focus is False
    assert presence.needs_tick() is True
    assert presence.tick_interval_ms() == 100

    # Advance 2.9 s: still held
    clock.advance(2.9)
    res_tick = presence.tick()
    assert res_tick is False
    assert presence.state == STATE_HELD
    assert presence.alpha == 1.0

    # Advance another 0.1 s (+3.0 s total): transitions to fading
    clock.advance(0.1)
    res_tick = presence.tick()
    assert res_tick is True
    assert presence.state == STATE_FADING
    assert presence.tick_interval_ms() == 16

    # +110 ms into fade: alpha is 0.5 (± 0.01)
    clock.advance(0.110)
    assert abs(presence.alpha - 0.5) <= 0.01

    # +220 ms total into fade (+110 ms more): transitions to gone
    clock.advance(0.110)
    res_tick = presence.tick()
    assert res_tick is True
    assert presence.state == STATE_GONE
    assert presence.alpha == 0.0
    assert presence.needs_tick() is False
    assert presence.tick_interval_ms() == 0


def test_capsule_presence_focus_in_recovers_from_held_and_fading():
    """focus_in while held -> shown with countdown cleared; focus_in while fading -> shown with alpha 1."""
    clock = FakeClock(200.0)
    presence = CapsulePresence(clock=clock)

    # 1. Recover while held
    presence.summon()
    presence.focus_in()
    presence.focus_out()
    assert presence.state == STATE_HELD

    clock.advance(2.0)
    presence.focus_in()
    assert presence.state == STATE_SHOWN
    assert presence.has_focus is True

    # 10 s of ticks do not cause fade
    clock.advance(10.0)
    presence.tick()
    assert presence.state == STATE_SHOWN
    assert presence.alpha == 1.0

    # 2. Recover while fading
    presence.focus_out()
    clock.advance(3.0)
    presence.tick()
    assert presence.state == STATE_FADING
    clock.advance(0.050)
    assert presence.alpha < 1.0

    presence.focus_in()
    assert presence.state == STATE_SHOWN
    assert presence.alpha == 1.0
    assert presence.has_focus is True
    assert presence.needs_tick() is False


def test_capsule_presence_dismiss_and_gone_behavior():
    """dismiss from shown, held, fading -> gone; focus_in and tick in gone change nothing."""
    clock = FakeClock(300.0)

    # From shown
    p1 = CapsulePresence(clock=clock)
    p1.summon()
    p1.focus_in()
    assert p1.dismiss() is True
    assert p1.state == STATE_GONE

    # From held
    p2 = CapsulePresence(clock=clock)
    p2.summon()
    assert p2.dismiss() is True
    assert p2.state == STATE_GONE

    # From fading
    p3 = CapsulePresence(clock=clock)
    p3.summon()
    clock.advance(3.0)
    p3.tick()
    assert p3.state == STATE_FADING
    assert p3.dismiss() is True
    assert p3.state == STATE_GONE

    # Operations in gone change nothing
    assert p3.focus_in() is False
    assert p3.state == STATE_GONE
    assert p3.tick() is False
    assert p3.state == STATE_GONE
    assert p3.dismiss() is False


def test_capsule_presence_zero_durations():
    """hold_after_focus_sec = 0 -> fading at first tick; fade_duration_ms = 0 -> gone at first tick in fading."""
    clock = FakeClock(400.0)

    # 1. Zero hold
    cfg_zero_hold = dataclasses.replace(CAPSULE_CONFIG, hold_after_focus_sec=0.0)
    p_zero_hold = CapsulePresence(cfg_zero_hold, clock=clock)
    p_zero_hold.summon()
    assert p_zero_hold.state == STATE_HELD
    res = p_zero_hold.tick()
    assert res is True
    assert p_zero_hold.state == STATE_FADING

    # 2. Zero fade
    cfg_zero_fade = dataclasses.replace(CAPSULE_CONFIG, fade_duration_ms=0)
    p_zero_fade = CapsulePresence(cfg_zero_fade, clock=clock)
    p_zero_fade.summon()
    clock.advance(3.0)
    p_zero_fade.tick()
    assert p_zero_fade.state == STATE_FADING
    res = p_zero_fade.tick()
    assert res is True
    assert p_zero_fade.state == STATE_GONE


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _close_capsule_presence_windows(qapp):
    """Close and delete any top-level widgets opened by capsule presence tests (#119 Wanted 1)."""
    from PyQt6 import sip
    from PyQt6.QtCore import QCoreApplication

    before = {
        sip.unwrapinstance(w)
        for w in qapp.topLevelWidgets()
        if not sip.isdeleted(w)
    }
    yield
    for w in list(qapp.topLevelWidgets()):
        if sip.isdeleted(w):
            continue
        if sip.unwrapinstance(w) in before:
            continue
        try:
            w.close()
        except Exception:
            pass
        try:
            w.deleteLater()
        except Exception:
            pass
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    qapp.processEvents()


def test_capsule_window_fade_lifecycle_and_text_preserved(qapp, tmp_path, monkeypatch):
    clock = FakeClock(100.0)
    set_fg_calls = []
    monkeypatch.setattr(win32gui, "SetForegroundWindow", lambda hwnd: set_fg_calls.append(hwnd))
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(True)
        assert w.presence.state == STATE_SHOWN
        assert w.isVisible()

        w.input_box.setText("draft")
        w._set_window_focus(False)
        assert w.presence.state == STATE_HELD

        # +3.0 s and timer tick -> fading
        clock.advance(3.0)
        w.presence_timer.timeout.emit()
        assert w.presence.state == STATE_FADING
        assert not w.model_btn.isVisible()
        assert not w.input_box.isVisible()
        assert not w.camera_btn.isVisible()
        assert not w.send_divider.isVisible()
        assert not w.send_btn.isVisible()
        assert w.presence_timer.interval() == 16

        # +110 ms into fade: mid-fade alpha check
        clock.advance(0.110)
        w.presence_timer.timeout.emit()
        assert 0.45 <= w._presence_alpha <= 0.55
        assert w.windowOpacity() == 1.0
        assert w.graphicsEffect() is None
        assert w.container.graphicsEffect() is None

        # +110 ms more (+220 ms total into fade) and tick -> gone, window hidden, text preserved, no SetForegroundWindow
        clock.advance(0.110)
        w.presence_timer.timeout.emit()
        assert w.presence.state == STATE_GONE
        assert not w.isVisible()
        assert w.remembered_text == "draft"
        assert set_fg_calls == []

        # Next show_bar: controls visible, alpha 1, text back
        w.show_bar()
        assert w.isVisible()
        assert w._presence_alpha == 1.0
        assert w.model_btn.isVisible()
        assert w.input_box.isVisible()
        assert w.camera_btn.isVisible()
        assert w.send_divider.isVisible()
        assert w.send_btn.isVisible()
        assert w.input_box.text() == "draft"
    finally:
        w.close()
        bar.close()


def test_capsule_window_focus_recovery_while_held_and_fading(qapp, tmp_path, monkeypatch):
    clock = FakeClock(200.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(True)
        assert w.presence.state == STATE_SHOWN

        # 1. Recover while held
        w._set_window_focus(False)
        assert w.presence.state == STATE_HELD
        clock.advance(1.5)
        w._set_window_focus(True)
        assert w.presence.state == STATE_SHOWN
        assert w._presence_alpha == 1.0
        assert w.input_box.isVisible()

        # 10 s of ticks do not fade
        clock.advance(10.0)
        w._on_presence_tick()
        assert w.isVisible()
        assert w.presence.state == STATE_SHOWN

        # 2. Recover while fading
        w._set_window_focus(False)
        clock.advance(3.0)
        w._on_presence_tick()
        assert w.presence.state == STATE_FADING
        assert not w.input_box.isVisible()

        w._set_window_focus(True)
        assert w.presence.state == STATE_SHOWN
        assert w._presence_alpha == 1.0
        assert w.input_box.isVisible()

        clock.advance(10.0)
        w._on_presence_tick()
        assert w.isVisible()
        assert w.presence.state == STATE_SHOWN
    finally:
        w.close()
        bar.close()


def test_capsule_window_toggle_bar_while_held(qapp, tmp_path, monkeypatch):
    clock = FakeClock(300.0)
    sentinel_hwnd = 12345
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: sentinel_hwnd)
    import src.prompt_bar as pb
    monkeypatch.setattr(pb.time, "time", lambda: clock.now)

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w.input_box.setText("preserve me")
        w._set_window_focus(True)
        w._set_window_focus(False)
        assert w.presence.state == STATE_HELD

        pos0 = (w.x(), w.y())
        activate_count = 0
        orig_activate = w.activateWindow

        def spy_activate():
            nonlocal activate_count
            activate_count += 1
            orig_activate()

        w.activateWindow = spy_activate
        w.previous_hwnd = 0

        # Advance beyond double tap threshold (0.6 s)
        clock.advance(1.0)
        w.toggle_bar()

        assert w.isVisible()
        assert activate_count >= 1
        assert w.focusWidget() is w.input_box
        assert w.input_box.text() == "preserve me"
        assert (w.x(), w.y()) == pos0
        assert w.presence.state == STATE_SHOWN
        assert w.previous_hwnd == sentinel_hwnd

        # Second toggle within 0.6 s calls fake HUD summon
        fake_hud = MagicMock()
        w.set_hud(fake_hud)
        clock.advance(0.1)
        w.toggle_bar()
        assert fake_hud.summon.called
        assert not w.isVisible()

        # Toggle while shown with focus hides as before
        clock.advance(2.0)
        w.show_bar()
        w._set_window_focus(True)
        assert w.isVisible()
        clock.advance(1.0)
        w.toggle_bar()
        assert not w.isVisible()
    finally:
        w.close()
        bar.close()


def test_capsule_window_toggle_bar_while_fading(qapp, tmp_path, monkeypatch):
    clock = FakeClock(350.0)
    sentinel_hwnd = 54321
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: sentinel_hwnd)
    import src.prompt_bar as pb
    monkeypatch.setattr(pb.time, "time", lambda: clock.now)

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(False)
        clock.advance(3.0)
        w._on_presence_tick()
        assert w.presence.state == STATE_FADING
        assert not w.input_box.isVisible()

        clock.advance(1.0)  # beyond double-tap threshold
        w.toggle_bar()

        assert w.isVisible()
        assert w.presence.state == STATE_SHOWN
        assert w._presence_alpha == 1.0
        assert w.previous_hwnd == sentinel_hwnd
        assert w.model_btn.isVisible()
        assert w.input_box.isVisible()
        assert w.camera_btn.isVisible()
        assert w.send_divider.isVisible()
        assert w.send_btn.isVisible()
    finally:
        w.close()
        bar.close()


def test_capsule_window_drag_in_progress_pauses_fade(qapp, tmp_path, monkeypatch):
    clock = FakeClock(400.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(False)
        assert w.presence.state == STATE_HELD

        # Start drag via real mouse press in the edge band
        _mouse_press(w.container, w.width() - 2, 20)
        assert w._resize_edge == "right"

        # 5 s of ticks: does not fade
        clock.advance(5.0)
        w._on_presence_tick()
        assert w.isVisible()
        assert w.presence.state == STATE_HELD

        # Release drag
        w._end_drag()
        assert w._resize_edge is None

        # After release, holds for 3.0 s then fades: still held at +2.9 s, fading at +3.0 s
        clock.advance(2.9)
        w._on_presence_tick()
        assert w.presence.state == STATE_HELD
        clock.advance(0.1)
        w._on_presence_tick()
        assert w.presence.state == STATE_FADING
    finally:
        w.close()
        bar.close()


def test_capsule_window_hide_bar_while_fading(qapp, tmp_path, monkeypatch):
    clock = FakeClock(500.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(False)
        clock.advance(3.0)
        w._on_presence_tick()
        assert w.presence.state == STATE_FADING

        w.hide_bar(restore_focus=True)
        assert w.presence.state == STATE_GONE
        assert not w.presence_timer.isActive()

        w.show_bar()
        assert w.isVisible()
        assert w._presence_alpha == 1.0
        assert w.input_box.isVisible()
    finally:
        w.close()
        bar.close()


def test_capsule_window_timer_inactive_when_shown_and_gone(qapp, tmp_path, monkeypatch):
    clock = FakeClock(600.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(True)
        assert w.presence.state == STATE_SHOWN
        assert not w.presence_timer.isActive()

        w.hide_bar()
        assert w.presence.state == STATE_GONE
        assert not w.presence_timer.isActive()
    finally:
        w.close()
        bar.close()


def test_capsule_window_no_forbidden_fade_paths(qapp, tmp_path, monkeypatch):
    clock = FakeClock(700.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        # setWindowOpacity must not be called
        monkeypatch.setattr(w, "setWindowOpacity", MagicMock(side_effect=RuntimeError("setWindowOpacity forbidden")))

        w.show_bar()
        w._set_window_focus(True)

        # Count setStyleSheet calls during the fade
        ss_calls = {}
        for name, widget in [
            ("window", w),
            ("container", w.container),
            ("model_btn", w.model_btn),
            ("input_box", w.input_box),
            ("camera_btn", w.camera_btn),
            ("send_divider", w.send_divider),
            ("send_btn", w.send_btn),
        ]:
            ss_calls[name] = 0
            orig = widget.setStyleSheet

            def make_spy(n, fn):
                return lambda s: (ss_calls.__setitem__(n, ss_calls[n] + 1), fn(s))

            widget.setStyleSheet = make_spy(name, orig)

        # Trigger fade
        w._set_window_focus(False)
        clock.advance(3.0)
        w._on_presence_tick()  # -> fading
        clock.advance(0.110)
        w._on_presence_tick()  # alpha 0.5
        clock.advance(0.110)
        w._on_presence_tick()  # -> gone

        for name, count in ss_calls.items():
            assert count == 0, f"setStyleSheet called on {name} during fade"

        assert w.graphicsEffect() is None
        assert w.container.graphicsEffect() is None
        assert w.model_btn.graphicsEffect() is None
        assert w.input_box.graphicsEffect() is None
        assert w.camera_btn.graphicsEffect() is None
        assert w.send_divider.graphicsEffect() is None
        assert w.send_btn.graphicsEffect() is None
    finally:
        w.close()
        bar.close()


def test_capsule_container_paints_with_presence_alpha(qapp, tmp_path, monkeypatch):
    clock = FakeClock(800.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(False)

        # Hide controls as in fading so only container surface fill is grabbed
        for ctrl in w._control_widgets():
            ctrl.setVisible(False)

        # Grab window at alpha 1.0
        w._presence_alpha = 1.0
        w.container.update()
        qapp.processEvents()
        img_full = w.grab().toImage()
        px = w.width() // 2
        py = w.height() // 2
        alpha_full = float(img_full.pixelColor(px, py).alpha())
        assert alpha_full > 100

        border_alpha_full = float(img_full.pixelColor(px, 0).alpha())
        assert border_alpha_full > 50

        # Grab window at alpha 0.5
        w._presence_alpha = 0.5
        w.container.update()
        qapp.processEvents()
        img_half = w.grab().toImage()
        alpha_half = float(img_half.pixelColor(px, py).alpha())
        border_alpha_half = float(img_half.pixelColor(px, 0).alpha())

        # Expect about half the shown alpha (± 15 %)
        expected = alpha_full * 0.5
        assert abs(alpha_half - expected) <= (alpha_full * 0.15), (alpha_half, expected, alpha_full)

        expected_border = border_alpha_full * 0.5
        # With full-accent focus ring (A2), antialiased border alpha at 0.5 presence blends higher over surface
        assert abs(border_alpha_half - expected_border) <= (border_alpha_full * 0.15), (border_alpha_half, expected_border, border_alpha_full)
    finally:
        w.close()
        bar.close()


def test_capsule_window_summon_without_activation_fades(qapp, tmp_path, monkeypatch):
    """When show_bar() is called and activation is refused (no _set_window_focus), the presence timer is active and hides after 3.22 s (F1)."""
    clock = FakeClock(100.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        assert w.presence.state == STATE_HELD
        assert w.isVisible()
        assert w.presence_timer.isActive()
        assert w.presence_timer.interval() == 100

        # Advance 3.0 s (hold time): timer tick transitions to fading
        clock.advance(3.0)
        w.presence_timer.timeout.emit()
        assert w.presence.state == STATE_FADING
        assert w.presence_timer.isActive()
        assert w.presence_timer.interval() == 16

        # Advance 0.22 s (fade duration) -> total 3.22 s: timer tick transitions to gone and hides
        clock.advance(0.220)
        w.presence_timer.timeout.emit()
        assert w.presence.state == STATE_GONE
        assert not w.isVisible()
    finally:
        w.close()
        bar.close()


def test_capsule_window_draft_preserved_on_keypress_after_fade(qapp, tmp_path, monkeypatch):
    """After capsule fades and is reshown, typing a key appends to the draft instead of overwriting (F2)."""
    clock = FakeClock(200.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(True)
        w.input_box.setText("hello")
        w._set_window_focus(False)

        # Let it fade away
        clock.advance(3.0)
        w.presence_timer.timeout.emit()
        clock.advance(0.220)
        w.presence_timer.timeout.emit()
        assert not w.isVisible()
        assert w.remembered_text == "hello"

        # Next show_bar
        w.show_bar()
        assert w.input_box.text() == "hello"
        assert not w.input_box.textCursor().hasSelection()
        assert w.input_box.textCursor().position() == len("hello")

        # Simulate typing a key '!'
        key_event = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_Exclam,
            Qt.KeyboardModifier.NoModifier,
            "!",
        )
        w.input_box.keyPressEvent(key_event)
        assert w.input_box.text() == "hello!"
    finally:
        w.close()
        bar.close()


def test_capsule_window_refused_refocus_recheck_activation(qapp, tmp_path, monkeypatch):
    """When toggle_bar re-focuses a held capsule but activation is refused, _recheck_activation restores held with active timer (F4)."""
    clock = FakeClock(300.0)
    monkeypatch.setattr(win32gui, "GetCursorPos", lambda: (500, 500))
    import src.prompt_bar as pb
    monkeypatch.setattr(pb.time, "time", lambda: clock.now)

    bar = Bar(qapp, tmp_path, monkeypatch, presence_clock=clock)
    try:
        w = bar.window
        w.show_bar()
        w._set_window_focus(True)
        w._set_window_focus(False)
        assert w.presence.state == STATE_HELD

        clock.advance(1.0)
        w.toggle_bar()
        assert w.presence.state == STATE_SHOWN

        # Activation was refused: isActiveWindow is False
        monkeypatch.setattr(w, "isActiveWindow", lambda: False)
        w._recheck_activation()

        assert w.presence.state == STATE_HELD
        assert w.presence_timer.isActive()
        assert w.presence_timer.interval() == 100
    finally:
        w.close()
        bar.close()
