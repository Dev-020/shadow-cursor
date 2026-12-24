"""
The HUD's width drag (#157): an outline follows the drag and the HUD takes the size once, on release.
# QT_QPA_PLATFORM: offscreen-safe (measured 2026-12-23, 33 passed offscreen; #151).

Everything goes through the mouse handlers; native messages are built and handed to `nativeEvent`.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes

import pytest
from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, Qt

import src.overlay.protection as protection_module
from hud_test_helpers import mouse_move_global, mouse_press, mouse_release_global
from src.hud import WA_INACTIVE, WM_CAPTURECHANGED
from src.hud_presence import STATE_CLEARING, STATE_IN_USE, load_hud_state
from test_hud import (  # noqa: F401 -- `app` and `fake_win32` are fixtures
    _CURSOR_INSIDE,
    _CURSOR_OUTSIDE,
    _FakeScreen,
    _ctx,
    _hover_woken_hud,
    _send_wm_activate,
    _step2_hud,
    app,
    fake_win32,
)

_POS = (300, 150)  # with the default 700 x 488 HUD on the 1920 x 1080 fake screen
_WIDTH_EDGES = ("right", "left", "bottom_left", "bottom_right")


@pytest.fixture
def protected(monkeypatch):
    """Records the handles the outline hands to Win32 instead of restacking or registering them."""
    seen = {"configured": [], "excluded": []}
    monkeypatch.setattr(protection_module, "configure_overlay_window", seen["configured"].append)
    monkeypatch.setattr(protection_module, "exclude_from_screen_capture", seen["excluded"].append)
    return seen


class _Geometries(QObject):
    """Every distinct geometry a widget is moved or resized to, and how often it was resized."""

    def __init__(self, widget) -> None:
        super().__init__()
        self.widget = widget
        self.seen: list[QRect] = []
        self.resizes = 0
        widget.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Move):
            self.resizes += event.type() == QEvent.Type.Resize
            geo = QRect(self.widget.geometry())
            if geo not in self.seen:
                self.seen.append(geo)
        return False


def _shown_hud(app, tmp_path, turns_of_text: int = 0):
    hud, presence, clock, thread, _pool, cfg = _step2_hud(
        tmp_path, screens=[_FakeScreen(0, 0, 1920, 1080)]
    )
    for i in range(turns_of_text):
        ctx = _ctx(f"ex-outline-{i}", f"Prompt {i}", surface="hud", submitted_at=1000.0 + i)
        thread.add_prompt(ctx, "claude")
        thread.add_reply(ctx, f"A reply long enough to wrap when the panel narrows, number {i}. " * 3, shown_on="panel")
    hud.summon(previous_hwnd=0x2222)
    hud.move(*_POS)
    app.processEvents()
    assert (hud.width(), hud.height()) == (cfg.width, cfg.bar_height + cfg.panel_height)
    return hud, presence, clock, thread, cfg


def _press_edge(hud, edge: str) -> QPoint:
    """Presses inside `edge`'s grab band and returns that point in global coordinates."""
    x = {"left": 2, "bottom_left": 2, "bottom": hud.width() // 2}.get(edge, hud.width() - 2)
    y = hud.height() - 2 if edge.startswith("bottom") else hud.live_bar_height() + 50
    start = QPoint(hud.x() + x, hud.y() + y)
    mouse_press(hud, x, y)
    assert hud._resize_edge == edge
    return start


def _move_by(hud, start: QPoint, dx: int, dy: int = 0) -> None:
    mouse_move_global(hud, start.x() + dx, start.y() + dy)


def _release_by(hud, start: QPoint, dx: int, dy: int = 0) -> None:
    mouse_release_global(hud, start.x() + dx, start.y() + dy)


def _outline_shown(hud) -> bool:
    return hud._resize_outline is not None and hud._resize_outline.isVisible()


# (edge, [(dx, dy, the outline's rectangle)]) -- x 300..1000, y 150..638, screen margin 8, min width 420
_DRAGS = [
    ("right", [(120, 0, (300, 150, 820, 488)), (5000, 0, (300, 150, 1612, 488)), (-5000, 0, (300, 150, 420, 488)),
               (120, 40, (300, 150, 820, 488))]),
    ("left", [(-120, 0, (180, 150, 820, 488)), (5000, 0, (580, 150, 420, 488)), (-5000, 0, (8, 150, 992, 488)),
              (-120, 0, (180, 150, 820, 488))]),
    ("bottom_right", [(-5000, -5000, (300, 150, 420, 268)), (120, 90, (300, 150, 820, 578))]),
    ("bottom_left", [(-5000, -5000, (8, 150, 992, 268)), (-120, 90, (180, 150, 820, 578))]),
]


@pytest.mark.medium
@pytest.mark.parametrize("edge,steps", _DRAGS, ids=[d[0] for d in _DRAGS])
def test_a_width_drag_moves_only_the_outline_and_the_release_sets_the_hud_once(
    app, tmp_path, fake_win32, protected, edge, steps
):
    hud, _presence, _clock, _thread, cfg = _shown_hud(app, tmp_path, turns_of_text=6)
    try:
        before = QRect(hud.geometry())
        window = _Geometries(hud)
        panel = _Geometries(hud.reading_panel)
        start = _press_edge(hud, edge)
        assert not _outline_shown(hud)

        for dx, dy, expected in steps:
            _move_by(hud, start, dx, dy)
            app.processEvents()
            assert hud.geometry() == before
            assert _outline_shown(hud)
            assert hud._resize_outline.geometry() == QRect(*expected)
        assert (window.seen, panel.resizes) == ([], 0)
        assert hud._hud_width == cfg.width and hud._panel_height == cfg.panel_height

        dx, dy, expected = steps[-1]
        _release_by(hud, start, dx, dy)
        app.processEvents()

        assert hud.geometry() == QRect(*expected)
        assert window.seen == [QRect(*expected)]
        assert panel.resizes == 1
        assert not _outline_shown(hud)
        assert hud._resize_edge is None
        saved = load_hud_state(tmp_path / "hud.json")
        assert saved.width == expected[2]
        if edge.startswith("bottom"):
            assert saved.panel_height == expected[3] - cfg.bar_height
    finally:
        hud.close()


@pytest.mark.medium
def test_a_bottom_drag_stays_live_and_shows_no_outline(app, tmp_path, fake_win32, protected):
    hud, _presence, _clock, _thread, cfg = _shown_hud(app, tmp_path)
    try:
        h0 = hud.height()
        start = _press_edge(hud, "bottom")
        _move_by(hud, start, 40, 60)
        assert (hud.width(), hud.height()) == (cfg.width, h0 + 60)
        assert hud._resize_outline is None

        _release_by(hud, start, 40, 60)
        assert (hud.width(), hud.height()) == (cfg.width, h0 + 60)
        assert hud._panel_height == cfg.panel_height + 60
        assert hud._resize_outline is None
    finally:
        hud.close()


@pytest.mark.medium
@pytest.mark.parametrize("edge", _WIDTH_EDGES)
def test_a_press_without_movement_shows_no_outline_and_changes_nothing(
    app, tmp_path, fake_win32, protected, edge
):
    hud, _presence, _clock, _thread, cfg = _shown_hud(app, tmp_path)
    try:
        before = QRect(hud.geometry())
        window = _Geometries(hud)
        start = _press_edge(hud, edge)
        _move_by(hud, start, 0)
        assert hud._resize_outline is None
        _release_by(hud, start, 0)

        assert hud.geometry() == before
        assert window.seen == []
        assert (hud._hud_width, hud._panel_height) == (cfg.width, cfg.panel_height)
        assert hud._resize_outline is None
    finally:
        hud.close()


@pytest.mark.medium
def test_a_drag_out_and_back_to_the_start_changes_nothing(app, tmp_path, fake_win32, protected):
    hud, _presence, _clock, _thread, cfg = _shown_hud(app, tmp_path)
    try:
        before = QRect(hud.geometry())
        window = _Geometries(hud)
        start = _press_edge(hud, "right")
        _move_by(hud, start, 150)
        _move_by(hud, start, 0)
        assert hud._resize_outline.geometry() == before
        _release_by(hud, start, 0)

        assert hud.geometry() == before
        assert window.seen == []
        assert hud._hud_width == cfg.width
        assert not _outline_shown(hud)
    finally:
        hud.close()


def _send_capture_changed(hud, gaining_hwnd: int = 0) -> None:
    msg = ctypes.wintypes.MSG()
    msg.message = WM_CAPTURECHANGED
    msg.lParam = gaining_hwnd
    hud.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg))


def _take_capture(hud, monkeypatch) -> None:
    # Faked: the real button state cannot be set from a test without moving the user's mouse
    monkeypatch.setattr(hud, "_left_button_down", lambda: True)
    _send_capture_changed(hud)


_CANCELS = {
    "hide": lambda hud, mp: hud.hide(),
    "close_button": lambda hud, mp: hud.close_hud(),
    "close_event": lambda hud, mp: hud.close(),
    "minimize": lambda hud, mp: hud.minimize_hud(),
    "summon": lambda hud, mp: hud.summon(previous_hwnd=0x2222),
    "deactivation": lambda hud, mp: _send_wm_activate(hud, WA_INACTIVE),
    "lost_capture": _take_capture,
}


@pytest.mark.medium
@pytest.mark.parametrize("cancel", list(_CANCELS))
@pytest.mark.parametrize("edge", ["right", "bottom_left"])
def test_a_cancelled_width_drag_hides_the_outline_and_keeps_the_size(
    app, tmp_path, fake_win32, protected, monkeypatch, cancel, edge
):
    hud, _presence, _clock, _thread, cfg = _shown_hud(app, tmp_path)
    try:
        size = (hud.width(), hud.height())
        start = _press_edge(hud, edge)
        _move_by(hud, start, -150 if edge == "right" else 150, 0)
        assert _outline_shown(hud)

        _CANCELS[cancel](hud, monkeypatch)

        assert not _outline_shown(hud)
        assert hud._resize_edge is None
        assert (hud._hud_width, hud._panel_height) == (cfg.width, cfg.panel_height)
        if cancel != "minimize":  # the icon; `close_hud` also rolls the HUD up to its bar
            assert hud.width() == size[0]
            assert hud.height() == (cfg.bar_height if cancel == "close_button" else size[1])
        # A release that arrives after all applies nothing
        _release_by(hud, start, -150, 0)
        assert (hud._hud_width, hud._panel_height) == (cfg.width, cfg.panel_height)
        assert not (tmp_path / "hud.json").exists() or load_hud_state(tmp_path / "hud.json").width is None
    finally:
        hud.close()


@pytest.mark.medium
def test_the_release_of_its_own_capture_keeps_the_drag(app, tmp_path, fake_win32, protected, monkeypatch):
    """Qt gives the capture up inside an ordinary release, before the release reaches the HUD."""
    hud, _presence, _clock, _thread, cfg = _shown_hud(app, tmp_path)
    try:
        start = _press_edge(hud, "right")
        _move_by(hud, start, 100)
        monkeypatch.setattr(hud, "_left_button_down", lambda: False)  # faked: see _take_capture
        _send_capture_changed(hud)
        assert hud._resize_edge == "right" and _outline_shown(hud)

        monkeypatch.setattr(hud, "_left_button_down", lambda: True)
        _send_capture_changed(hud, gaining_hwnd=int(hud.winId()))  # re-taken by the HUD itself
        assert hud._resize_edge == "right" and _outline_shown(hud)

        _release_by(hud, start, 100)
        assert hud.width() == cfg.width + 100
    finally:
        hud.close()


@pytest.mark.medium
def test_deactivation_leaves_a_bottom_drag_alone(app, tmp_path, fake_win32, protected):
    hud, _presence, _clock, _thread, _cfg = _shown_hud(app, tmp_path)
    try:
        h0 = hud.height()
        start = _press_edge(hud, "bottom")
        _send_wm_activate(hud, WA_INACTIVE)
        assert hud._resize_edge == "bottom"
        _move_by(hud, start, 0, 30)
        assert hud.height() == h0 + 30
    finally:
        hud.close()


@pytest.mark.medium
def test_the_outline_never_takes_focus_or_clicks_and_is_capture_protected(app, tmp_path, fake_win32, protected):
    hud, _presence, _clock, _thread, _cfg = _shown_hud(app, tmp_path)
    try:
        start = _press_edge(hud, "right")
        _move_by(hud, start, 100)
        outline = hud._resize_outline

        flags = outline.windowFlags()
        for flag in (
            Qt.WindowType.WindowDoesNotAcceptFocus,
            Qt.WindowType.WindowTransparentForInput,
            Qt.WindowType.WindowStaysOnTopHint,
            Qt.WindowType.FramelessWindowHint,
            Qt.WindowType.Tool,
        ):
            assert flags & flag == flag
        assert outline.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert outline.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert outline.isWindow() and outline.parentWidget() is hud  # owned, so it stays above the HUD
        assert protected["configured"] == [int(outline.winId())]
        assert protected["excluded"] == [int(outline.winId())]

        _release_by(hud, start, 100)
        start = _press_edge(hud, "right")
        _move_by(hud, start, -100)
        assert hud._resize_outline is outline  # one window, reused
        assert outline.isVisible()
    finally:
        hud.close()


@pytest.mark.medium
def test_the_outline_paints_only_its_border(app, tmp_path, fake_win32, protected):
    hud, _presence, _clock, _thread, _cfg = _shown_hud(app, tmp_path)
    try:
        start = _press_edge(hud, "right")
        _move_by(hud, start, 100)
        image = hud._resize_outline.grab().toImage()
        mid_x, mid_y = image.width() // 2, image.height() // 2
        assert image.pixelColor(mid_x, mid_y).alpha() == 0
        assert image.pixelColor(mid_x, 0).alpha() > 0
        assert image.pixelColor(0, mid_y).alpha() > 0
        assert image.pixelColor(0, 0).alpha() == 0  # the corner is rounded off
    finally:
        hud.close()


@pytest.mark.medium
@pytest.mark.parametrize("release_dx,expected_in_use", [(300, True), (-200, False)])
def test_no_decay_during_a_drag_and_the_pointer_matches_the_cursor_after_it(
    app, tmp_path, fake_win32, protected, release_dx, expected_in_use
):
    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        _hover_woken_hud(hud, presence, clock, fake_win32)  # in use by the pointer alone, no focus
        start = _press_edge(hud, "right")

        fake_win32["cursor_pos"] = (start.x() + 250, start.y())  # past the HUD's edge
        _move_by(hud, start, 250)
        hud.leaveEvent(QEvent(QEvent.Type.Leave))
        clock.advance(30.0)
        hud._on_presence_tick()
        assert presence.has_pointer is True
        assert presence.state == STATE_IN_USE

        cursor = (start.x() + release_dx, start.y()) if expected_in_use else _CURSOR_OUTSIDE
        fake_win32["cursor_pos"] = cursor
        _release_by(hud, start, release_dx)
        assert presence.has_pointer is expected_in_use
        assert presence.state == (STATE_IN_USE if expected_in_use else STATE_CLEARING)
    finally:
        hud.close()


@pytest.mark.medium
def test_a_cancelled_drag_drops_a_pointer_that_left(app, tmp_path, fake_win32, protected):
    hud, presence, clock, _thread, _pool, _cfg = _step2_hud(tmp_path)
    try:
        _hover_woken_hud(hud, presence, clock, fake_win32)
        start = _press_edge(hud, "right")
        _move_by(hud, start, 250)
        fake_win32["cursor_pos"] = _CURSOR_OUTSIDE
        _send_wm_activate(hud, WA_INACTIVE)
        assert presence.has_pointer is False
        assert presence.state == STATE_CLEARING
    finally:
        hud.close()


@pytest.mark.medium
def test_an_answer_streaming_in_mid_drag_leaves_the_outline_and_the_release_size(
    app, tmp_path, fake_win32, protected
):
    hud, _presence, _clock, thread, cfg = _shown_hud(app, tmp_path, turns_of_text=4)
    try:
        ctx = _ctx("ex-stream", "Explain this", surface="hud")
        thread.add_prompt(ctx, "claude")
        thread.mark_started(ctx)
        app.processEvents()
        before = QRect(hud.geometry())
        window = _Geometries(hud)
        start = _press_edge(hud, "left")
        _move_by(hud, start, -100)
        outline = QRect(hud._resize_outline.geometry())

        for words in (40, 200):
            thread.set_partial(ctx.exchange_id, "frontline", "streamed words " * words)
            app.processEvents()
        thread.add_reply(ctx, "streamed words " * 220, shown_on="panel")
        for _ in range(4):
            app.processEvents()

        assert thread.get(ctx.exchange_id).state == "answered"
        assert hud._resize_outline.geometry() == outline == QRect(200, 150, 800, 488)
        assert hud.geometry() == before and window.seen == []
        assert hud._hud_width == cfg.width

        _release_by(hud, start, -100)
        assert hud.geometry() == outline
        assert window.seen == [outline]
    finally:
        hud.close()


@pytest.mark.medium
def test_a_draft_that_rewraps_at_the_new_width_is_in_the_outline_and_the_release_sets_once(
    app, tmp_path, fake_win32, protected
):
    hud, _presence, _clock, _thread, cfg = _shown_hud(app, tmp_path)
    try:
        hud.input_box.setText("a draft of a handful of words that needs a second line when narrow")
        app.processEvents()
        bar_wide, bar_narrow = hud.live_bar_height(), hud.live_bar_height(cfg.min_width)
        assert bar_narrow > bar_wide  # the premise: the draft wraps differently at the two widths
        h0 = hud.height()
        window = _Geometries(hud)
        start = _press_edge(hud, "right")
        _move_by(hud, start, -5000)
        expected = QRect(_POS[0], _POS[1], cfg.min_width, h0 + bar_narrow - bar_wide)
        assert hud._resize_outline.geometry() == expected

        _release_by(hud, start, -5000)
        app.processEvents()
        assert window.seen == [expected]
        assert hud.top_bar.height() == bar_narrow
        assert hud._panel_height == cfg.panel_height
    finally:
        hud.close()
