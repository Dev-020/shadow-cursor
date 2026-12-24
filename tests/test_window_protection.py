"""
Focus protection and click-through, the two hard rules (the project's Key Rules 1 and 2), checked
without ever showing a window (backlog #042).

Covered here: the five extended styles `configure_overlay_window` applies, `SWP_NOACTIVATE`
on both `SetWindowPos` call sites, the Qt flags and attributes on the overlay, the prompt bar
and the response card, the ~2 s topmost watchdog, and a static guard so a new `SetWindowPos`
or `SetForegroundWindow` call added anywhere in `src/` is caught too.

The behavioural half (the foreground window really staying put, a click really reaching the
window underneath) needs a mapped window and lives in tests/test_desktop_protection.py.

Run: python -m pytest tests/test_window_protection.py
"""

import ast
import os
import queue
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
import win32con
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QShowEvent, QWindow
from PyQt6.QtWidgets import QApplication, QWidget

import src.focus_tracker as focus_tracker_module
import src.overlay.protection as protection_module
import src.overlay.window as overlay_module
import src.prompt_bar as prompt_bar_module
from src import win32_window, zorder
from src.cli_session import EnginePool
from src.prompt_bar import PromptBarWindow, ResponseCard

from window_protection import (
    EX_STYLE_BITS,
    FOREGROUND_ALLOWED,
    GIVE_FOCUS_BACK_ALLOWED,
    assert_overlay_protected,
    decode_ex_style,
    donor_window,
    give_focus_back_sites,
    install_recording_win32,
    is_click_through,
    missing_ex_styles,
    read_ex_style,
    read_source,
    setforegroundwindow_sites,
    setwindowpos_violations,
    source_files,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def overlay(app):
    window = overlay_module.OverlayWindow(queue.Queue())
    window.timer.stop()  # drive ticks by hand; the window is never shown
    yield window
    window.close()


# --- configure_overlay_window and reassert_topmost, through a recording win32gui ---------

def test_configure_overlay_window_sets_all_five_extended_styles(monkeypatch):
    recorder = install_recording_win32(monkeypatch)
    win32_window.configure_overlay_window(0x1234)
    assert_overlay_protected(recorder.applied_ex_style, "configure_overlay_window")


def test_configure_overlay_window_keeps_styles_the_window_already_had(monkeypatch):
    WS_EX_ACCEPTFILES = 0x00000010
    recorder = install_recording_win32(monkeypatch, initial_ex_style=WS_EX_ACCEPTFILES)
    win32_window.configure_overlay_window(0x1234)
    applied = recorder.applied_ex_style
    assert_overlay_protected(applied)
    assert applied & WS_EX_ACCEPTFILES, "existing extended styles must be OR-ed, not replaced"


def test_configure_overlay_window_positions_without_activating(monkeypatch):
    recorder = install_recording_win32(monkeypatch)
    win32_window.configure_overlay_window(0x1234)
    call = recorder.last_window_pos
    assert call["insert_after"] == win32con.HWND_TOPMOST
    assert call["flags"] & win32_window.SWP_NOACTIVATE, (
        f"SetWindowPos flags {hex(call['flags'])} dropped SWP_NOACTIVATE: showing the overlay "
        f"would steal focus from the user's application"
    )


def test_reassert_topmost_never_activates(monkeypatch):
    recorder = install_recording_win32(monkeypatch)
    win32_window.reassert_topmost(0x1234)
    call = recorder.last_window_pos
    assert call["insert_after"] == win32con.HWND_TOPMOST
    expected = win32_window.SWP_NOMOVE | win32_window.SWP_NOSIZE | win32_window.SWP_NOACTIVATE
    assert call["flags"] == expected, (
        f"the topmost watchdog runs every ~2 s; flags {hex(call['flags'])} must be "
        f"{hex(expected)} so it never activates or moves the overlay"
    )


def test_apply_stacking_reorders_without_activating_or_moving_anything(monkeypatch):
    """
    The #029 restack runs every ~2 s and whenever the card appears. It must only reorder:
    activating would break hard rule 1, and SWP_SHOWWINDOW would map a window the app hid.
    """
    recorder = install_recording_win32(monkeypatch)
    plan = [(0xC0, zorder.HWND_TOPMOST), (0xCA, 0xC0), (0xD0, 0xCA)]
    win32_window.apply_stacking(plan)

    assert [(c["hwnd"], c["insert_after"]) for c in recorder.set_window_pos_calls] == plan, (
        "the layers must be restacked in the planned order, front to back"
    )
    expected = win32_window.SWP_NOMOVE | win32_window.SWP_NOSIZE | win32_window.SWP_NOACTIVATE
    for call in recorder.set_window_pos_calls:
        assert call["flags"] == expected, (
            f"restacking {hex(call['hwnd'])} with flags {hex(call['flags'])}: must be "
            f"{hex(expected)} exactly, so the reassert never activates, moves, resizes or shows"
        )
        assert (call["x"], call["y"], call["width"], call["height"]) == (0, 0, 0, 0)


def test_apply_stacking_skips_null_handles(monkeypatch):
    recorder = install_recording_win32(monkeypatch)
    win32_window.apply_stacking([(0, zorder.HWND_TOPMOST), (0xD0, zorder.HWND_TOPMOST)])
    assert [c["hwnd"] for c in recorder.set_window_pos_calls] == [0xD0]


def test_apply_stacking_does_nothing_for_an_empty_plan(monkeypatch):
    recorder = install_recording_win32(monkeypatch)
    win32_window.apply_stacking([])
    assert recorder.set_window_pos_calls == []


def test_reassert_topmost_ignores_a_null_handle(monkeypatch):
    recorder = install_recording_win32(monkeypatch)
    win32_window.reassert_topmost(0)
    assert recorder.set_window_pos_calls == []


def test_configure_overlay_window_ignores_a_null_handle(monkeypatch):
    recorder = install_recording_win32(monkeypatch)
    win32_window.configure_overlay_window(0)
    assert recorder.set_window_long_calls == [] and recorder.set_window_pos_calls == []


# --- the real Win32 round trip, on a window that is never seen --------------------------

@pytest.mark.medium
def test_a_real_window_carries_every_protection_bit(app):
    """
    The donor carries none of the overlay's Qt flags (Qt extended style 0x0), so each bit read
    back is evidence about `configure_overlay_window` rather than about Qt.
    """
    with donor_window() as (_widget, hwnd):
        before = read_ex_style(hwnd)
        assert missing_ex_styles(before) == list(EX_STYLE_BITS), (
            f"the donor should start with no protection bits, had {decode_ex_style(before)}"
        )
        win32_window.configure_overlay_window(hwnd)
        assert_overlay_protected(read_ex_style(hwnd), f"donor window {hwnd}")


# --- Qt-side flags and attributes on the overlay ----------------------------------------

@pytest.mark.medium
def test_overlay_keeps_its_qt_focus_and_clickthrough_flags(overlay):
    def check():
        flags = overlay.windowFlags()
        for flag in (Qt.WindowType.FramelessWindowHint, Qt.WindowType.WindowStaysOnTopHint,
                     Qt.WindowType.Tool, Qt.WindowType.WindowDoesNotAcceptFocus):
            assert flags & flag, f"OverlayWindow lost {flag}"
        for attribute in (Qt.WidgetAttribute.WA_TranslucentBackground,
                          Qt.WidgetAttribute.WA_TransparentForMouseEvents,
                          Qt.WidgetAttribute.WA_ShowWithoutActivating):
            assert overlay.testAttribute(attribute), f"OverlayWindow lost {attribute}"

    check()

    # #038 O7 (decision 21): the AmbientRunPill is painted by this window and changes none of
    # it -- the same flags and attributes, and no new window -- while it shows a run and a notice.
    flags_before = overlay.windowFlags()
    windows_before = set(QApplication.topLevelWidgets())
    overlay.pill.on_live_summary(SimpleNamespace(run_id="run-0021", workers_by_state={"working": 2},
                                                 tasks_done=3, tasks_total=5, unread_attention=1))
    overlay.pill.on_notification(SimpleNamespace(urgency="urgent", text="Run run-0021 failed"))
    overlay.topmost_tick = 1
    overlay._repaint_what_changed()
    overlay._repaint_what_changed()
    assert overlay._last_painted.pill  # it was really drawn
    assert not isinstance(overlay.pill, QWidget)
    assert overlay.windowFlags() == flags_before
    assert set(QApplication.topLevelWidgets()) == windows_before
    check()


@pytest.mark.medium
def test_overlay_native_handle_is_non_activating_before_it_is_shown(overlay):
    """
    Qt supplies TOPMOST, LAYERED, NOACTIVATE and TOOLWINDOW from the window flags alone, but
    not TRANSPARENT: click-through exists only because `configure_overlay_window` runs in
    `showEvent`. Pinned here so that dependency cannot be lost silently.
    """
    ex_style = read_ex_style(int(overlay.winId()))
    assert missing_ex_styles(ex_style) == ["TRANSPARENT"], (
        f"expected Qt alone to give everything but TRANSPARENT, got {decode_ex_style(ex_style)}"
    )


@pytest.mark.medium
def test_show_event_applies_the_win32_protection(overlay, monkeypatch):
    configured, excluded = [], []
    monkeypatch.setattr(protection_module, "configure_overlay_window", configured.append)
    monkeypatch.setattr(protection_module, "exclude_from_screen_capture", excluded.append)
    overlay.showEvent(QShowEvent())  # called directly: the window is still never shown
    assert configured == [int(overlay.winId())]
    assert excluded == [int(overlay.winId())]


def pretend_mapped(monkeypatch, *windows):
    """
    Reports the windows as on screen without showing any of them.

    A hidden layer is deliberately left out of the stacking plan (anchoring to a window that is
    not topmost would clear WS_EX_TOPMOST), so a plan can only be asserted for mapped windows —
    and this suite never puts a window on the user's screen.
    """
    for window in windows:
        monkeypatch.setattr(window, "isVisible", lambda: True)


@pytest.mark.medium
def test_topmost_watchdog_fires_every_two_seconds_and_restacks_in_order(overlay, monkeypatch):
    """
    The ~2 s watchdog (the cadence part of this test predates #029) now reasserts the whole
    layer order rather than raising one window, so the card can no longer be buried by the
    next reassert. Both the cadence and the order are asserted.
    """
    applied = []
    pretend_mapped(monkeypatch, overlay, overlay.drawings)
    monkeypatch.setattr(overlay.stack, "_apply", applied.append)
    for _ in range(240):  # 240 ticks at the 60 FPS timer interval is ~4 s
        overlay._animation_tick()

    cursor_hwnd, drawings_hwnd = int(overlay.winId()), int(overlay.drawings.winId())
    expected = [(cursor_hwnd, zorder.HWND_TOPMOST), (drawings_hwnd, cursor_hwnd)]
    assert applied == [expected] * 2, (
        "expected two restacks in ~4 s, each putting the cursor layer over the drawings layer"
    )


@pytest.mark.medium
def test_the_watchdog_restack_survives_a_hidden_layer(overlay, monkeypatch):
    """A hidden layer is skipped, never used as an anchor (it would clear WS_EX_TOPMOST)."""
    applied = []
    pretend_mapped(monkeypatch, overlay)
    monkeypatch.setattr(overlay.stack, "_apply", applied.append)
    monkeypatch.setattr(overlay.drawings, "isVisible", lambda: False)
    overlay.topmost_tick = 119
    overlay._animation_tick()
    assert applied == [[(int(overlay.winId()), zorder.HWND_TOPMOST)]]


# --- both overlay layers carry the same protections -------------------------------------

@pytest.mark.medium
def test_the_drawings_layer_has_the_same_qt_flags_and_attributes(overlay):
    """
    #029 added a second full-screen window. It is click-through and non-activating for the same
    reason the first one is, and `apply_layer_protection` is the single place both get it.
    """
    drawings = overlay.drawings
    flags = drawings.windowFlags()
    for flag in (Qt.WindowType.FramelessWindowHint, Qt.WindowType.WindowStaysOnTopHint,
                 Qt.WindowType.Tool, Qt.WindowType.WindowDoesNotAcceptFocus):
        assert flags & flag, f"DrawingsWindow lost {flag}"
    for attribute in (Qt.WidgetAttribute.WA_TranslucentBackground,
                      Qt.WidgetAttribute.WA_TransparentForMouseEvents,
                      Qt.WidgetAttribute.WA_ShowWithoutActivating):
        assert drawings.testAttribute(attribute), f"DrawingsWindow lost {attribute}"


@pytest.mark.medium
def test_the_drawings_layer_is_protected_and_capture_excluded_when_shown(overlay, monkeypatch):
    """A layer window the model can see in its own screenshots would have it point at itself."""
    configured, excluded = [], []
    monkeypatch.setattr(protection_module, "configure_overlay_window", configured.append)
    monkeypatch.setattr(protection_module, "exclude_from_screen_capture", excluded.append)
    overlay.drawings.showEvent(QShowEvent())  # called directly: the window is never shown
    assert configured == [int(overlay.drawings.winId())]
    assert excluded == [int(overlay.drawings.winId())]


@pytest.mark.medium
def test_apply_layer_protection_is_what_gives_a_layer_its_qt_flags(app):
    """The helper is the one place a new layer picks the rules up; a bare widget has none."""
    widget = QWidget()
    try:
        assert not widget.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        protection_module.apply_layer_protection(widget)
        assert widget.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
        assert widget.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert widget.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert widget.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    finally:
        widget.close()


@pytest.mark.medium
def test_apply_window_protection_sets_all_five_flags_on_qwindow(app):
    """The QWindow equivalent of apply_layer_protection (#081 A2a, plan §4.3 and decision 8)."""
    window = QWindow()
    try:
        assert not is_click_through(window)
        protection_module.apply_window_protection(window)
        flags = window.flags()
        for flag in (
            Qt.WindowType.FramelessWindowHint,
            Qt.WindowType.WindowStaysOnTopHint,
            Qt.WindowType.Tool,
            Qt.WindowType.WindowDoesNotAcceptFocus,
            Qt.WindowType.WindowTransparentForInput,
        ):
            assert flags & flag, f"QWindow lost {flag}"
        assert is_click_through(window)
    finally:
        window.close()


@pytest.mark.medium
def test_is_click_through_catches_missing_transparent_for_input_on_qwindow(app):
    """Negative control: dropping WindowTransparentForInput is caught by is_click_through."""
    window = QWindow()
    try:
        protection_module.apply_window_protection(window)
        assert is_click_through(window)
        # Drop WindowTransparentForInput
        window.setFlags(window.flags() & ~Qt.WindowType.WindowTransparentForInput)
        assert not is_click_through(window)
    finally:
        window.close()


@pytest.mark.medium
def test_is_click_through_on_qwidget_and_qwindow(app):
    """is_click_through checks WA_TransparentForMouseEvents on QWidget or WindowTransparentForInput on QWindow."""
    widget = QWidget()
    try:
        assert not is_click_through(widget)
        widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        assert is_click_through(widget)
        widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        assert not is_click_through(widget)
    finally:
        widget.close()

    window = QWindow()
    try:
        assert not is_click_through(window)
        window.setFlags(Qt.WindowType.WindowTransparentForInput)
        assert is_click_through(window)
        window.setFlags(Qt.WindowType.FramelessWindowHint)
        assert not is_click_through(window)
    finally:
        window.close()


@pytest.mark.medium
def test_every_painting_layer_of_the_overlay_is_click_through(overlay):
    """
    The registry check: whatever windows the overlay paints into, all of them pass clicks on.
    Adding a third layer without `apply_layer_protection` fails here.
    """
    for window in (overlay, overlay.drawings):
        assert is_click_through(window), f"{type(window).__name__} would swallow the user's clicks"
        assert window.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents), (
            f"{type(window).__name__} would swallow the user's clicks"
        )
        assert window.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus


@pytest.mark.medium
def test_the_two_layers_cover_the_same_area(overlay):
    """They must line up exactly: coordinates are shared and neither may clip the other."""
    assert overlay.drawings.geometry() == overlay.geometry()
    assert (overlay.drawings.vx, overlay.drawings.vy,
            overlay.drawings.vw, overlay.drawings.vh) == (overlay.vx, overlay.vy, overlay.vw, overlay.vh)


@pytest.mark.medium
def test_neither_layer_contains_a_monitor_so_windows_never_sees_a_full_screen_app(overlay):
    """#038 issue 19: a window whose rectangle contains a monitor's is a full-screen app to
    Windows, which then turns on Do Not Disturb. Both layers keep one pixel off an edge, on this
    machine's real monitors (tests/test_overlay_geometry.py covers other layouts). This checks
    Qt's geometry; the native window matches it at 100 % display scaling only (see
    src/overlay_geometry.py's "Limits")."""
    from src.overlay_geometry import contained_monitors
    monitors = win32_window.get_monitor_rects()
    for window in (overlay, overlay.drawings):
        g = window.geometry()
        assert contained_monitors((g.x(), g.y(), g.width(), g.height()), monitors) == ()


@pytest.mark.medium
def test_the_layers_are_shown_and_hidden_together(overlay, monkeypatch):
    """
    `setVisible` funnels show(), hide() and close(), so mirroring it there is what keeps the
    drawings layer from ever being on screen without the cursor layer, or left behind.

    Driven through `_mirror_layers` so this headless test maps no window: the real show path is
    covered by the gated desktop tests.
    """
    shown = []
    monkeypatch.setattr(overlay.drawings, "setVisible", shown.append)
    monkeypatch.setattr(overlay.stack, "_apply", lambda plan: None)
    overlay._mirror_layers(True)
    overlay._mirror_layers(False)
    assert shown == [True, False]


@pytest.mark.medium
def test_showing_the_overlay_reasserts_the_order_immediately(overlay, monkeypatch):
    """Otherwise the first ~2 s after startup runs in whatever order the windows happened to map."""
    applied = []
    pretend_mapped(monkeypatch, overlay, overlay.drawings)
    monkeypatch.setattr(overlay.drawings, "setVisible", lambda visible: None)
    monkeypatch.setattr(overlay.stack, "_apply", applied.append)
    overlay._mirror_layers(True)
    assert applied and applied[-1][0][1] == zorder.HWND_TOPMOST
    applied.clear()
    overlay._mirror_layers(False)
    assert applied == [], "hiding must not restack: a hidden layer is not in the plan"


@pytest.mark.medium
def test_dismissing_the_card_hides_it_rather_than_closing_it(app, monkeypatch):
    """
    `quitOnLastWindowClosed` is true, so a window that closes itself can end the application.
    The card comes and goes on every answer, and it must only ever hide.
    """
    quit_requests = []
    app.lastWindowClosed.connect(lambda: quit_requests.append(True))
    card = ResponseCard()
    closed = []
    monkeypatch.setattr(card, "close", lambda: closed.append(True))
    try:
        card.dismiss()
        assert closed == [], "the card closed itself; hiding is what keeps the app alive"
        assert not card.isVisible()
    finally:
        monkeypatch.undo()
        card.close()
        app.processEvents()
    assert quit_requests == [], "dismissing the card asked the application to quit"


@pytest.mark.medium
def test_closing_the_overlay_closes_the_drawings_layer(app):
    """No orphan full-screen window is left behind on shutdown."""
    window = overlay_module.OverlayWindow(queue.Queue())
    window.timer.stop()
    drawings = window.drawings
    window.close()
    app.processEvents()
    assert not drawings.isVisible()
    assert drawings.isHidden()


# --- static guard over src/ --------------------------------------------------------------

def test_every_setwindowpos_call_in_src_passes_swp_noactivate():
    violations = []
    for name, path in source_files():
        violations += setwindowpos_violations(read_source(path), name)
    assert violations == [], "\n".join(violations)


def test_setforegroundwindow_is_only_used_to_return_focus():
    unexpected = []
    for name, path in source_files():
        sites = setforegroundwindow_sites(read_source(path))
        if sites and name not in FOREGROUND_ALLOWED:
            unexpected.append(f"{name}: SetForegroundWindow at line(s) {sites}")
    assert unexpected == [], (
        "Shadow Cursor must never call SetForegroundWindow on its own windows "
        "(the project's Key Rule 1). Allowed: "
        + "; ".join(f"{k} ({v})" for k, v in FOREGROUND_ALLOWED.items())
        + "\n" + "\n".join(unexpected)
    )


def test_give_focus_back_is_only_used_by_allowed_modules():
    unexpected = []
    for name, path in source_files():
        sites = give_focus_back_sites(read_source(path))
        if sites and name not in GIVE_FOCUS_BACK_ALLOWED:
            unexpected.append(f"{name}: give_focus_back at line(s) {sites}")
    assert unexpected == [], (
        "Only allowlisted interactive prompt modules may call give_focus_back "
        "(the project's Key Rule 1). Allowed: "
        + "; ".join(f"{k} ({v})" for k, v in GIVE_FOCUS_BACK_ALLOWED.items())
        + "\n" + "\n".join(unexpected)
    )


def test_focus_tracker_calls_setforegroundwindow_only_inside_give_focus_back():
    source_map = dict(source_files())
    tree = ast.parse(read_source(source_map["focus_tracker.py"]))
    all_lines = set(setforegroundwindow_sites(read_source(source_map["focus_tracker.py"])))
    inside_lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "give_focus_back":
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    called = getattr(child.func, "attr", None) or getattr(child.func, "id", None)
                    if called == "SetForegroundWindow":
                        inside_lines.add(child.lineno)
    assert all_lines, "expected SetForegroundWindow inside focus_tracker.give_focus_back"
    assert all_lines == inside_lines, (
        f"focus_tracker.py calls SetForegroundWindow outside give_focus_back: "
        f"{sorted(all_lines - inside_lines)}"
    )


def test_src_still_has_the_setwindowpos_calls_this_guard_is_about():
    """If the calls move or vanish, the guard above would pass vacuously."""
    total = 0
    for _name, path in source_files():
        total += read_source(path).count("SetWindowPos(")
    assert total >= 2, "expected the configure and reassert call sites to still exist"


# --- negative controls: the helpers above really do reject a broken window ---------------

@pytest.mark.parametrize("removed", ["NOACTIVATE", "TRANSPARENT", "TOPMOST", "LAYERED", "TOOLWINDOW"])
def test_the_style_assertion_rejects_a_window_missing_a_bit(removed):
    protected = 0
    for bit in EX_STYLE_BITS.values():
        protected |= bit
    with pytest.raises(AssertionError) as caught:
        assert_overlay_protected(protected & ~EX_STYLE_BITS[removed])
    assert removed in str(caught.value)


def test_the_setwindowpos_scanner_rejects_a_call_without_noactivate():
    source = (
        "win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,\n"
        "                      SWP_NOMOVE | SWP_NOSIZE)\n"
    )
    violations = setwindowpos_violations(source, "fake.py")
    assert violations == ["fake.py:1: SetWindowPos without SWP_NOACTIVATE"]


def test_the_setwindowpos_scanner_accepts_a_call_with_noactivate():
    source = (
        "win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,\n"
        "                      SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)\n"
    )
    assert setwindowpos_violations(source, "fake.py") == []


def test_the_setwindowpos_scanner_reports_an_unfamiliar_call_shape():
    source = "win32gui.SetWindowPos(hwnd, flags=SWP_NOACTIVATE)\n"
    assert "unexpected signature" in setwindowpos_violations(source, "fake.py")[0]


def test_the_foreground_scanner_finds_a_call():
    assert setforegroundwindow_sites("win32gui.SetForegroundWindow(hwnd)\n") == [1]


def test_the_give_focus_back_scanner_finds_a_call():
    assert give_focus_back_sites("give_focus_back(set(), hwnd, had_focus=True)\n") == [1]
    assert give_focus_back_sites("focus_tracker.give_focus_back(set(), hwnd, had_focus=True)\n") == [1]


# --- prompt bar and response card --------------------------------------------------------

@pytest.fixture
def prompt_bar(app):
    window = PromptBarWindow(EnginePool())
    yield window
    window.response_card.dismiss()
    window.engine_pool.shutdown()
    window.close()


@pytest.mark.medium
def test_response_card_is_a_non_activating_tool_window(app):
    """
    The card gets WS_EX_NOACTIVATE only because Qt maps WindowDoesNotAcceptFocus to it; it
    never goes through `configure_overlay_window`. Both halves are pinned, so losing either
    the flag or Qt's mapping shows up here.
    """
    card = ResponseCard()
    try:
        assert card.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
        assert card.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        ex_style = read_ex_style(int(card.winId()))
        assert ex_style & EX_STYLE_BITS["NOACTIVATE"], (
            f"the response card would take focus from the user: {decode_ex_style(ex_style)}"
        )
    finally:
        card.close()


class FakeForegroundWin32:
    """Replaces `win32gui` inside src.prompt_bar and src.focus_tracker so no real window ever changes focus."""

    def __init__(self, foreground=0xBEEF):
        self.foreground = foreground
        self.restored = []

    def GetForegroundWindow(self):
        return self.foreground

    def SetForegroundWindow(self, hwnd):
        self.restored.append(hwnd)


def _silence(prompt_bar, monkeypatch):
    """Keeps show_bar()/hide_bar() from putting anything on screen or moving focus."""
    for name in ("show", "raise_", "activateWindow", "hide"):
        monkeypatch.setattr(prompt_bar, name, lambda *args: None)
    fake = FakeForegroundWin32()
    monkeypatch.setattr(prompt_bar_module, "win32gui", fake)
    monkeypatch.setattr(focus_tracker_module, "win32gui", fake)
    return fake


@pytest.mark.medium
def test_prompt_bar_borrows_the_foreground_window_and_gives_it_back(prompt_bar, monkeypatch):
    """
    The bar is the one window allowed to take focus (it is a text input). The rule it must
    obey is that `hide_bar` hands focus back to whatever the user was using.
    """
    fake = _silence(prompt_bar, monkeypatch)
    prompt_bar.show_bar()
    assert prompt_bar.previous_hwnd == fake.foreground
    prompt_bar.hide_bar(restore_focus=True)
    assert fake.restored == [fake.foreground]


@pytest.mark.medium
def test_prompt_bar_leaves_focus_alone_when_asked_not_to_restore(prompt_bar, monkeypatch):
    fake = _silence(prompt_bar, monkeypatch)
    prompt_bar.show_bar()
    prompt_bar.hide_bar(restore_focus=False)
    assert fake.restored == []


@pytest.mark.medium
def test_the_card_is_deliberately_not_click_through_but_still_never_takes_focus(prompt_bar):
    """
    The one layer that must keep receiving clicks: `mousePressEvent` dismisses it early. That is
    why it never goes through `configure_overlay_window`, which would add WS_EX_TRANSPARENT.
    """
    card = prompt_bar.response_card
    assert not card.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert card.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert read_ex_style(int(card.winId())) & EX_STYLE_BITS["NOACTIVATE"]


@pytest.mark.medium
def test_the_bar_and_the_card_take_their_place_in_the_overlay_layer_stack(app, monkeypatch):
    """
    The whole point of #029, end to end: with everything on screen the order is bar, shadow
    cursor, response card, drawings — so highlights can no longer cover the answer, and the
    cursor is still drawn over it.
    """
    applied = []
    overlay = overlay_module.OverlayWindow(queue.Queue())
    overlay.timer.stop()
    bar = PromptBarWindow(EnginePool(), stack=overlay.stack)
    try:
        pretend_mapped(monkeypatch, overlay, overlay.drawings, bar, bar.response_card)
        monkeypatch.setattr(overlay.stack, "_apply", applied.append)
        overlay.stack.restack()
        assert zorder.plan_layer_names(overlay.stack.layers()) == ["bar", "cursor", "card", "drawings"]

        handles = [int(bar.winId()), int(overlay.winId()),
                   int(bar.response_card.winId()), int(overlay.drawings.winId())]
        assert applied[-1] == [
            (handles[0], zorder.HWND_TOPMOST),
            (handles[1], handles[0]),
            (handles[2], handles[1]),
            (handles[3], handles[2]),
        ]
    finally:
        bar.response_card.dismiss()
        bar.engine_pool.shutdown()
        bar.close()
        overlay.close()


@pytest.mark.medium
def test_showing_the_card_reasserts_the_order_at_once(prompt_bar, monkeypatch):
    """Otherwise the card is above the cursor until the overlay's next ~2 s watchdog."""
    applied = []
    monkeypatch.setattr(prompt_bar.response_card, "show", lambda: None)  # nothing reaches the screen
    monkeypatch.setattr(prompt_bar.stack, "_apply", applied.append)
    monkeypatch.setattr(prompt_bar.stack, "layers",
                        lambda: [zorder.Layer("card", 0xCA, True), zorder.Layer("drawings", 0xD0, True)])
    prompt_bar.response_card.show_response("claude", "an answer", duration_sec=0)
    assert applied == [[(0xCA, zorder.HWND_TOPMOST), (0xD0, 0xCA)]]


@pytest.mark.medium
def test_showing_the_bar_reasserts_the_order_at_once(prompt_bar, monkeypatch):
    applied = []
    _silence(prompt_bar, monkeypatch)
    monkeypatch.setattr(prompt_bar.stack, "_apply", applied.append)
    monkeypatch.setattr(prompt_bar.stack, "layers", lambda: [zorder.Layer("bar", 0xB1, True)])
    prompt_bar.show_bar()
    assert applied == [[(0xB1, zorder.HWND_TOPMOST)]]


@pytest.mark.medium
def test_a_failing_restack_does_not_break_the_turn(prompt_bar, monkeypatch):
    """A Z-order hiccup must not take the answer down with it; the watchdog retries in ~2 s."""
    def boom(_plan):
        raise OSError("SetWindowPos failed")

    monkeypatch.setattr(prompt_bar.stack, "_apply", boom)
    monkeypatch.setattr(prompt_bar.stack, "layers", lambda: [zorder.Layer("card", 0xCA, True)])
    prompt_bar.restack_layers()  # must not raise


@pytest.mark.medium
def test_prompt_bar_is_deliberately_not_click_through(prompt_bar):
    """
    Documented exception to hard rule 2 (the project's Key Rule 2): the bar must receive typing and
    clicks. Pinned so that making it click-through is a deliberate change, not an accident.
    """
    assert not prompt_bar.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
