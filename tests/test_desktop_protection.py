"""
The behavioural half of the focus and click-through rules (backlog #042): with the overlay
actually on screen, the foreground window does not change, and a click at overlay coordinates
reaches the window underneath.

These need a real, interactive Windows desktop, so they are skipped unless
`SHADOW_CURSOR_DESKTOP_TESTS=1` is set. They briefly show two windows of their own (a small
target window and the real full-screen transparent overlay) and never inject input: the click
is probed with `WindowFromPoint`, which walks the same per-pixel hit-test path a real click
takes, without moving the user's mouse.

Two things make or break the probe:

* The probe point must sit on an **opaque painted pixel** of the overlay. Layered windows
  hit-test per pixel, so over a transparent area the click reaches the window underneath even
  with `WS_EX_TRANSPARENT` removed, and the test would pass for the wrong reason. The tests
  place a marker pin (an opaque 8 px disc, `OverlayWindow._draw_marker`) under the point, and
  `test_the_probe_would_notice_a_missing_transparent_style` proves that setup really is
  sensitive by clearing the style at runtime and watching the probe flip.
* Since #018 the overlay no longer repaints every frame. Placing a marker changes the scene,
  which forces a full repaint, and `_paint_pin` additionally calls `repaint()` and asserts the
  frame carrying the pin is the one recorded as painted.

Run: SHADOW_CURSOR_DESKTOP_TESTS=1 python -m pytest -q tests/test_desktop_protection.py
"""
# QT_QPA_PLATFORM: desktop-only (skipped without SHADOW_CURSOR_DESKTOP_TESTS=1; it reads the real
# Win32 foreground window, WindowFromPoint and the desktop Z-order; #151).

import math
import os
import queue
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
import win32con
import win32gui
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QWidget

from src import win32_window, zorder
from src.config import ANIMATION_CONFIG, VISUAL_CONFIG
from src.overlay.window import OverlayWindow
from src.prompt_bar import ResponseCard

from window_protection import (
    EX_STYLE_BITS,
    GA_ROOT,
    assert_overlay_protected,
    decode_ex_style,
    read_ex_style,
)

OPAQUE_SQUARE_QML = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "qml", "OpaqueSquare.qml")
)

QUICK_LAYER_TIMING: dict[str, float] = {}
POSITIVE_CONTROL_CLEARED_STYLE: dict[str, str] = {}


def quick_test_factory(engine, geometry, protect=None, *args, **kwargs):
    from PyQt6.QtQuick import QQuickWindow
    from src.overlay.drawing.layer import create_quick_layer

    kwargs.setdefault("source", OPAQUE_SQUARE_QML)
    kwargs.setdefault("set_graphics_api", QQuickWindow.setGraphicsApi)
    layer = create_quick_layer(engine, geometry, protect=protect, **kwargs)
    t_create = time.perf_counter()
    swapped = [False]

    def on_swap():
        if not swapped[0]:
            swapped[0] = True
            delta = time.perf_counter() - t_create
            QUICK_LAYER_TIMING["first_frame_swapped_delta"] = delta
            print(f"\n[quick layer] first frameSwapped in {delta:.4f}s")

    layer.frameSwapped.connect(on_swap)
    layer._frame_swapped_flag = swapped
    return layer

pytestmark = [
    pytest.mark.large,
    pytest.mark.skipif(
        os.environ.get("SHADOW_CURSOR_DESKTOP_TESTS") != "1",
        reason="needs a real interactive Windows desktop; set SHADOW_CURSOR_DESKTOP_TESTS=1",
    ),
]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture(scope="module", autouse=True)
def environment(app):
    """Printed so a gated run records the display it ran on (backlog #042 Q6)."""
    screen = app.primaryScreen()
    print(
        f"\n[desktop tests] devicePixelRatio={screen.devicePixelRatio()} "
        f"logicalDpi={screen.logicalDotsPerInch()} "
        f"virtual_screen={win32_window.get_virtual_screen_geometry()} "
        f"monitors={win32_window.get_monitor_rects()}"
    )


def pump(app, seconds=0.2):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.01)


# The windows a probe may legitimately see above or at its point: the target and the overlay's
# layers. The `target` fixture fills it; `root_window_at` reads it (#081 A0 fix).
_EXPECTED_AT_PROBE: set[int] = set()
_CURRENT_TARGET: dict = {}  # the target's hwnd while a `target` fixture is live

DWMWA_CLOAKED = 14


def _is_cloaked(hwnd):
    import ctypes
    from ctypes import wintypes

    value = wintypes.DWORD(0)
    try:
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value),
        )
    except OSError:
        return False
    return result == 0 and value.value != 0


def covering_windows(point, target_hwnd):
    """
    The visible top-level windows in front of the target whose frame contains `point`, other
    than the target and the overlay's own layers. Walks the desktop's Z-order from the front down
    to the target. Hidden, cloaked and click-through (`WS_EX_TRANSPARENT`) windows are skipped:
    none of them can take the click.
    """
    covering = []
    handle = win32gui.GetWindow(win32gui.GetDesktopWindow(), win32con.GW_CHILD)
    while handle and handle != target_hwnd:
        if handle not in _EXPECTED_AT_PROBE and win32gui.IsWindowVisible(handle)                 and not _is_cloaked(handle)                 and not read_ex_style(handle) & EX_STYLE_BITS["TRANSPARENT"]:
            left, top, right, bottom = win32gui.GetWindowRect(handle)
            if left <= point[0] < right and top <= point[1] < bottom:
                covering.append(handle)
        handle = win32gui.GetWindow(handle, win32con.GW_HWNDNEXT)
    return covering


def root_window_at(point, target_hwnd=None):
    """The top-level window Windows would route a click at `point` to.

    When the target window is known (the fixtures record it), a probe point covered by some
    other window fails here, naming that window, instead of surfacing as a misleading
    click-through failure.
    """
    target_hwnd = target_hwnd or _CURRENT_TARGET.get("hwnd")
    if target_hwnd:
        covering = covering_windows(point, target_hwnd)
        assert not covering, (
            f"the probe point {point} is covered by another window, so the probe cannot tell "
            f"whether a click passes through the overlay: "
            + ", ".join(describe(hwnd) for hwnd in covering)
            + ". Move or minimise it and rerun."
        )
    return win32gui.GetAncestor(win32gui.WindowFromPoint(point), GA_ROOT)


def describe(hwnd):
    try:
        return f"{hwnd} {win32gui.GetWindowText(hwnd)!r}"
    except Exception:
        return str(hwnd)


@pytest.fixture
def target(app, request):
    """An ordinary small window for the overlay to sit on top of.

    #081 A0 fix: it is put in the topmost band (without activating it), so another application's
    window that happens to cover the probe point cannot sit above it and swallow the probe. The
    overlay's layers are then restacked above it, so a click through the overlay lands on the
    target and a click on an opaque overlay pixel would hit the overlay.
    """
    window = QWidget()
    window.setWindowTitle("shadow-cursor #042 target")
    window.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus)
    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
    window.setGeometry(300, 300, 320, 220)
    window.show()
    pump(app)
    hwnd = int(window.winId())
    win32gui.SetWindowPos(
        hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
        win32_window.SWP_NOMOVE | win32_window.SWP_NOSIZE | win32_window.SWP_NOACTIVATE,
    )
    _EXPECTED_AT_PROBE.add(hwnd)
    _CURRENT_TARGET["hwnd"] = hwnd
    if "overlay" in request.fixturenames:
        overlay_window = request.getfixturevalue("overlay")
        _EXPECTED_AT_PROBE.update({int(overlay_window.winId()), int(overlay_window.drawings.winId())})
        overlay_window.stack.restack()
    pump(app)
    try:
        yield window
    finally:
        _CURRENT_TARGET.clear()
        _EXPECTED_AT_PROBE.clear()
        window.close()
        pump(app, 0.1)


@pytest.fixture(params=["widgets", "quick"])
def overlay(app, request):
    """The real overlay, shown, with its 60 FPS timer driven by hand.

    Parametrized over the drawings layer (engine 'widgets' and 'quick') per #081 Decision 9.
    """
    engine = request.param
    factory = quick_test_factory if engine == "quick" else None
    window = OverlayWindow(queue.Queue(), drawing_engine=engine, quick_layer_factory=factory)
    window.timer.stop()
    window.show()
    pump(app)
    if engine == "quick":
        swapped = getattr(window.drawings, "_frame_swapped_flag", [False])
        deadline = time.time() + 5.0
        while not swapped[0] and time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert swapped[0], "Qt Quick layer did not emit frameSwapped within 5s"
        pump(app, 0.1)
    try:
        yield window
    finally:
        window.close()
        pump(app, 0.1)


def target_centre(target):
    """The centre of the target window in physical screen pixels (its real frame, not the
    geometry it was asked for: measured (300,300,320,220) -> (292,269,628,528))."""
    left, top, right, bottom = win32gui.GetWindowRect(int(target.winId()))
    return (left + right) // 2, (top + bottom) // 2


def paint_pin(app, overlay, point):
    """
    Puts an opaque marker pin at a global screen point and makes sure it is on screen.

    Since #029 the pin belongs to the drawings layer, so this probes the *lower* of the two
    overlay windows. `park_cursor` below does the same for the upper one.
    """
    gx, gy = point
    if overlay.drawing_engine == "quick":
        root = overlay.drawings.rootObject()
        assert root is not None, "Quick layer has no rootObject"
        sx = int((gx - overlay.vx) - 100)
        sy = int((gy - overlay.vy) - 100)
        root.setProperty("squareX", sx)
        root.setProperty("squareY", sy)
        pump(app, 0.3)
        return

    overlay.command_queue.put({
        "action": "cursors",
        "markers": [{"x": gx, "y": gy, "label": ""}],
        "clear_existing": True,
    })
    overlay._animation_tick()
    assert overlay.store.drawings(), "the marker command was dropped before it could be painted"
    # Since #081 A2b the drawings layer repaints on revision changes.
    assert overlay.drawings._last_painted_revision == overlay.store.revision, (
        "the frame carrying the pin was not the frame recorded as painted (#081 A2b store sync)"
    )
    overlay.drawings.repaint()
    pump(app, 0.3)


def park_cursor(app, overlay, point):
    """
    Parks the shadow cursor with its tip at a global screen point and returns a point that is
    solidly inside its opaque body — the cursor layer's equivalent of the marker pin.

    The chevron is drawn with its tip at the cursor position, reaching `cursor_size` backwards
    along its heading; a point a third of the way back along that axis is inside the filled
    polygon at any rotation, so this mirrors `OverlayWindow._draw_cursor` rather than guessing.
    """
    gx, gy = point
    overlay.mode = "dwelling"
    overlay.current_label = ""            # no bubble: the probe is about the pointer itself
    overlay.dwell_start_time = time.time()
    overlay.dwell_duration = 3600.0       # stays parked for the length of the test
    overlay.cursor_angle = ANIMATION_CONFIG.idle_cursor_angle
    overlay.cursor_scale = 1.0
    overlay.cursor_x, overlay.cursor_y = gx - overlay.vx, gy - overlay.vy
    overlay._animation_tick()
    painted = overlay._last_painted
    assert painted is not None and painted.mode == "dwelling", (
        "the frame carrying the parked cursor was not the frame recorded as painted"
    )
    overlay.repaint()
    pump(app, 0.3)

    back = VISUAL_CONFIG.cursor_size * 0.34
    radians = math.radians(overlay.cursor_angle)
    # Qt's painter rotation, applied to the polygon point (-back, 0)
    return (int(round(gx - back * math.cos(radians))),
            int(round(gy - back * math.sin(radians))))


def test_the_overlay_does_not_take_the_foreground_window(app, overlay):
    """Acceptance criterion #2: showing the overlay and reasserting topmost must not move focus."""
    overlay_hwnd = int(overlay.winId())
    drawings_hwnd = int(overlay.drawings.winId())
    before = win32gui.GetForegroundWindow()

    for step in ("after show", "after event pump", "after topmost reassert"):
        if step == "after event pump":
            pump(app, 0.3)
        elif step == "after topmost reassert":
            overlay.topmost_tick = 119  # the next tick is the ~2 s watchdog
            overlay._animation_tick()
            pump(app, 0.2)
        foreground = win32gui.GetForegroundWindow()
        assert foreground not in (overlay_hwnd, drawings_hwnd), (
            f"an overlay layer became the foreground window {step}: {describe(foreground)}"
        )
        if foreground != before:
            pytest.skip(
                f"the foreground window changed {step} for an unrelated reason "
                f"({describe(before)} -> {describe(foreground)}); rerun without touching the desktop"
            )


def test_overlay_and_drawings_layers_have_all_required_extended_styles(overlay):
    """Both layers must have TOPMOST, TRANSPARENT, LAYERED, NOACTIVATE, TOOLWINDOW."""
    for layer, name in ((overlay, "cursor layer"), (overlay.drawings, "drawings layer")):
        hwnd = int(layer.winId())
        style = read_ex_style(hwnd)
        assert_overlay_protected(style, f"{name} ({overlay.drawing_engine})")


def test_drawings_layer_geometry_and_visibility_track_overlay(app, overlay):
    """The drawings layer geometry matches the overlay; it is shown, hidden and closed with it."""
    drawings = overlay.drawings
    assert (drawings.x(), drawings.y(), drawings.width(), drawings.height()) == (
        overlay.x(), overlay.y(), overlay.width(), overlay.height()
    )
    assert drawings.isVisible()

    overlay.setVisible(False)
    pump(app, 0.1)
    assert not drawings.isVisible()

    overlay.setVisible(True)
    pump(app, 0.1)
    assert drawings.isVisible()

    overlay.close()
    pump(app, 0.1)
    assert not drawings.isVisible()


def test_a_click_at_overlay_coordinates_lands_on_the_window_underneath(app, overlay, target):
    """Acceptance criterion #3, probed on an opaque pixel of the drawings layer (a marker pin)."""
    point = target_centre(target)
    paint_pin(app, overlay, point)
    hit = root_window_at(point)
    for layer, name in ((overlay, "cursor layer"), (overlay.drawings, "drawings layer")):
        assert hit != int(layer.winId()), (
            f"a click at {point} would hit the {name} instead of passing through"
        )
    assert hit == int(target.winId()), (
        f"a click at {point} reached {describe(hit)}, expected {describe(int(target.winId()))}"
    )


def test_a_click_on_the_shadow_cursor_lands_on_the_window_underneath(app, overlay, target):
    """
    The same criterion for the *upper* layer (#029). The marker pin above is painted by the
    drawings window, so without this the cursor layer's click-through would be untested: the
    probe would sit over one of its transparent pixels and pass for the wrong reason.
    """
    point = park_cursor(app, overlay, target_centre(target))
    hit = root_window_at(point)
    assert hit != int(overlay.winId()), (
        f"a click at {point}, on the shadow cursor itself, would hit the cursor layer"
    )
    assert hit == int(target.winId()), (
        f"a click at {point} reached {describe(hit)}, expected {describe(int(target.winId()))}"
    )


def test_click_through_survives_a_topmost_reassert(app, overlay, target):
    point = target_centre(target)
    paint_pin(app, overlay, point)
    win32_window.reassert_topmost(int(overlay.winId()))
    pump(app, 0.2)
    assert root_window_at(point) == int(target.winId()), (
        "the ~2 s topmost watchdog left the overlay swallowing clicks"
    )


@pytest.mark.parametrize("layer_name", ["drawings", "cursor"])
def test_the_probe_would_notice_a_missing_transparent_style(app, overlay, target, layer_name):
    """
    Positive control for the tests above, once per layer: with `WS_EX_TRANSPARENT` cleared at
    runtime the same probe must return that layer's window. If it does not, nothing opaque is
    painted where the probe looks and the click-through assertions would be passing vacuously.

    Only the live window's style is touched; `src/` is not modified and the bit is restored.
    """
    centre = target_centre(target)
    if layer_name == "drawings":
        paint_pin(app, overlay, centre)
        point, layer = centre, overlay.drawings
    else:
        point, layer = park_cursor(app, overlay, centre), overlay
    overlay_hwnd = int(layer.winId())
    original = read_ex_style(overlay_hwnd)
    assert original & EX_STYLE_BITS["TRANSPARENT"], decode_ex_style(original)

    def apply(ex_style):
        win32gui.SetWindowLong(overlay_hwnd, win32con.GWL_EXSTYLE, ex_style)
        win32gui.SetWindowPos(
            overlay_hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
            win32_window.SWP_NOMOVE | win32_window.SWP_NOSIZE | win32_window.SWP_NOACTIVATE,
        )
        pump(app, 0.3)

    try:
        apply(original & ~EX_STYLE_BITS["TRANSPARENT"])
        assert root_window_at(point) == overlay_hwnd, (
            f"probe point {point} is not on an opaque overlay pixel: even without "
            f"WS_EX_TRANSPARENT the click passed through, so the click-through tests prove nothing"
        )
    finally:
        apply(original)
    POSITIVE_CONTROL_CLEARED_STYLE[f"{overlay.drawing_engine}_{layer_name}"] = "WS_EX_TRANSPARENT"
    print(f"\n[positive control] {overlay.drawing_engine} {layer_name}: cleared WS_EX_TRANSPARENT")
    assert root_window_at(point) == int(target.winId()), "failed to restore WS_EX_TRANSPARENT"


def band_order(hwnds):
    """
    The named windows in real Z-order, front to back, by walking the desktop's child list.

    `GetWindow(GW_HWNDNEXT)` walks from the front of the Z-order backwards, and the topmost
    band comes first, so this is what Windows would composite.
    """
    names = {hwnd: name for name, hwnd in hwnds.items()}
    order = []
    handle = win32gui.GetWindow(win32gui.GetDesktopWindow(), win32con.GW_CHILD)
    while handle:
        if handle in names:
            order.append(names[handle])
        handle = win32gui.GetWindow(handle, win32con.GW_HWNDNEXT)
    return order


def test_the_layers_are_stacked_in_the_wanted_order(app, overlay):
    """
    Backlog #029 end to end on a real desktop: the response card sits under the shadow cursor
    and over everything the model drew, and it stays there after a reassert.

    This is the bug the item was filed for: the overlay used to raise itself above the card
    every ~2 s, so highlights and their labels covered the answer.
    """
    card = ResponseCard()
    try:
        card.show_response("claude", "The answer must stay readable.", duration_sec=0)
        pump(app, 0.3)
        overlay.stack.register("card", lambda: (int(card.winId()), card.isVisible()))

        hwnds = {"cursor": int(overlay.winId()), "card": int(card.winId()),
                 "drawings": int(overlay.drawings.winId())}
        overlay.stack.restack()
        pump(app, 0.2)
        assert band_order(hwnds) == ["cursor", "card", "drawings"], (
            f"wanted cursor over card over drawings, got {band_order(hwnds)}"
        )

        # A foreign window winning the topmost band (here: the drawings layer raising itself,
        # which is exactly what the old reassert_topmost did to the card)
        win32_window.reassert_topmost(hwnds["drawings"])
        pump(app, 0.2)
        assert band_order(hwnds)[0] == "drawings", "the scramble did not take effect"

        # ...and the next ~2 s watchdog puts it right again
        overlay.topmost_tick = 119
        overlay._animation_tick()
        pump(app, 0.2)
        assert band_order(hwnds) == ["cursor", "card", "drawings"], (
            f"the watchdog did not restore the order, got {band_order(hwnds)}"
        )
    finally:
        card.dismiss()
        card.close()
        pump(app, 0.1)


def test_restacking_the_layers_does_not_move_the_foreground_window(app, overlay):
    """
    The restack runs every ~2 s and whenever the card appears. Neither overlay layer may become
    the foreground window, and the window the user is working in must keep it.
    """
    before = win32gui.GetForegroundWindow()
    ours = {int(overlay.winId()), int(overlay.drawings.winId())}
    for _ in range(3):
        overlay.topmost_tick = 119
        overlay._animation_tick()
        pump(app, 0.2)
        foreground = win32gui.GetForegroundWindow()
        assert foreground not in ours, (
            f"an overlay layer became the foreground window during a restack: {describe(foreground)}"
        )
        if foreground != before:
            pytest.skip(
                f"the foreground window changed for an unrelated reason "
                f"({describe(before)} -> {describe(foreground)}); rerun without touching the desktop"
            )


def test_both_layers_are_excluded_from_screen_capture_only_during_a_capture(app, overlay):
    """
    #029 added a window; a layer the capture APIs can see during Shadow Cursor's own grab would put
    its drawings into the screenshot the model answers about. Since #031 the layers are capturable
    by default (the Snipping Tool and screen sharing show them) and excluded only inside
    `CAPTURE_EXCLUSION.during_capture()`, which both `src/screen_capture.py` grabs run in.
    `GetWindowDisplayAffinity` reads it back.
    """
    import ctypes

    from src.capture_exclusion import CAPTURE_EXCLUSION, WDA_NONE

    def affinities():
        result = {}
        for layer, name in ((overlay, "cursor layer"), (overlay.drawings, "drawings layer")):
            affinity = ctypes.c_uint32(0)
            ok = ctypes.windll.user32.GetWindowDisplayAffinity(int(layer.winId()), ctypes.byref(affinity))
            assert ok, f"could not read the display affinity of the {name}"
            result[name] = affinity.value
        return result

    assert not CAPTURE_EXCLUSION.hidden, "the session toggle is on, so the default cannot be read"
    assert affinities() == {"cursor layer": WDA_NONE, "drawings layer": WDA_NONE}, (
        "a layer is hidden from screen capture by default"
    )
    with CAPTURE_EXCLUSION.during_capture():
        inside = affinities()
    assert inside == {"cursor layer": win32_window.WDA_EXCLUDEFROMCAPTURE,
                      "drawings layer": win32_window.WDA_EXCLUDEFROMCAPTURE}, (
        f"a layer is visible to screen capture during Shadow Cursor's own grab ({inside}): the "
        f"model would see Shadow Cursor in its own screenshot"
    )
    assert affinities() == {"cursor layer": WDA_NONE, "drawings layer": WDA_NONE}, (
        "a layer stayed hidden after the capture ended"
    )


def test_the_response_card_does_not_take_focus(app):
    """The card appears while the user keeps typing in their own application."""
    before = win32gui.GetForegroundWindow()
    card = ResponseCard()
    try:
        card.show_response("claude", "Focus must stay where it was.", duration_sec=0.0)
        pump(app, 0.3)
        card_hwnd = int(card.winId())
        foreground = win32gui.GetForegroundWindow()
        assert foreground != card_hwnd, "the response card took the foreground window"
        if foreground != before:
            pytest.skip(
                f"the foreground window changed for an unrelated reason "
                f"({describe(before)} -> {describe(foreground)})"
            )
    finally:
        card.dismiss()
        card.close()
        pump(app, 0.1)


def test_quick_layer_marker_click_through_and_focus(app, target):
    """
    #081 A2b S3: queues a real cursors command through the overlay (the real
    DrawingLayer.qml, not the opaque square), waits for frameSwapped, and checks
    that WindowFromPoint at the marker's centre returns the window underneath
    while the foreground never changes.
    """
    point = target_centre(target)
    gx, gy = point
    before = win32gui.GetForegroundWindow()

    swapped = [False]

    def factory(engine, geometry, protect=None):
        from PyQt6.QtQuick import QQuickWindow
        from src.overlay.drawing.layer import create_quick_layer

        layer = create_quick_layer(
            engine,
            geometry,
            protect=protect,
            set_graphics_api=QQuickWindow.setGraphicsApi,
        )
        layer.frameSwapped.connect(lambda: swapped.__setitem__(0, True))
        return layer

    overlay_window = OverlayWindow(
        queue.Queue(),
        drawing_engine="quick",
        quick_layer_factory=factory,
    )
    overlay_window.timer.stop()
    overlay_window.show()
    pump(app, 0.2)

    deadline = time.time() + 5.0
    while not swapped[0] and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert swapped[0], "Qt Quick layer did not emit initial frameSwapped within 5s"
    pump(app, 0.1)

    _EXPECTED_AT_PROBE.update({int(overlay_window.winId()), int(overlay_window.drawings.winId())})
    overlay_window.stack.restack()
    pump(app, 0.1)

    try:
        swapped[0] = False
        overlay_window.command_queue.put({
            "action": "cursors",
            "markers": [{"x": gx, "y": gy, "label": "real-quick-marker"}],
            "clear_existing": True,
        })
        overlay_window._animation_tick()
        assert overlay_window.store.drawings(), "marker was not added to the store"
        from src.overlay.drawing.listmodel import ROLE_KIND
        assert overlay_window.drawings.model.rowCount() == 1
        assert overlay_window.drawings.model.data(overlay_window.drawings.model.index(0, 0), ROLE_KIND) == "marker"

        deadline = time.time() + 5.0
        while not swapped[0] and time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert swapped[0], "Qt Quick layer did not emit frameSwapped after marker command"
        pump(app, 0.2)

        hit = root_window_at(point)
        overlay_hwnd = int(overlay_window.winId())
        drawings_hwnd = int(overlay_window.drawings.winId())
        assert hit != overlay_hwnd, f"click at {point} would hit cursor layer"
        assert hit != drawings_hwnd, f"click at {point} would hit drawings layer"
        assert hit == int(target.winId()), (
            f"click at {point} reached {describe(hit)}, expected {describe(int(target.winId()))}"
        )

        foreground = win32gui.GetForegroundWindow()
        assert foreground not in (overlay_hwnd, drawings_hwnd), (
            f"an overlay layer became the foreground window: {describe(foreground)}"
        )
        if foreground != before:
            pytest.skip(
                f"the foreground window changed for an unrelated reason ({describe(before)} -> {describe(foreground)})"
            )
    finally:
        overlay_window.close()
        pump(app, 0.1)


def test_quick_layer_highlight_draw_on_and_glow_click_through_and_focus(app, target):
    """
    #081 A3 S2: queues a real highlight command with draw_on and glow, waits for
    draw_on to finish, checks that WindowFromPoint at the box centre returns the window
    underneath while the foreground never changes, then waits fade_out_ms after a clear
    and checks the model has no rows.
    """
    point = target_centre(target)
    gx, gy = point
    before = win32gui.GetForegroundWindow()

    swapped = [False]

    def factory(engine, geometry, protect=None):
        from PyQt6.QtQuick import QQuickWindow
        from src.overlay.drawing.layer import create_quick_layer

        layer = create_quick_layer(
            engine,
            geometry,
            protect=protect,
            set_graphics_api=QQuickWindow.setGraphicsApi,
        )
        layer.frameSwapped.connect(lambda: swapped.__setitem__(0, True))
        return layer

    overlay_window = OverlayWindow(
        queue.Queue(),
        drawing_engine="quick",
        quick_layer_factory=factory,
    )
    overlay_window.timer.stop()
    overlay_window.show()
    pump(app, 0.2)

    deadline = time.time() + 5.0
    while not swapped[0] and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert swapped[0], "Qt Quick layer did not emit initial frameSwapped within 5s"
    pump(app, 0.1)

    _EXPECTED_AT_PROBE.update({int(overlay_window.winId()), int(overlay_window.drawings.winId())})
    overlay_window.stack.restack()
    pump(app, 0.1)

    try:
        swapped[0] = False
        # Queue highlight with draw_on and glow centered around the target center
        w, h = 200, 100
        overlay_window.command_queue.put({
            "action": "highlight",
            "regions": [{"x": gx - w // 2, "y": gy - h // 2, "w": w, "h": h, "label": "test-box"}],
            "effects": [{"type": "draw_on", "duration_ms": 300}, {"type": "glow", "radius": 15}],
            "clear_existing": True,
        })
        overlay_window._animation_tick()
        assert overlay_window.store.drawings(), "highlight was not added to the store"
        from src.overlay.drawing.listmodel import ROLE_KIND
        assert overlay_window.drawings.model.rowCount() == 1
        assert overlay_window.drawings.model.data(overlay_window.drawings.model.index(0, 0), ROLE_KIND) == "highlight"

        # Wait for draw-on animation (300ms) to finish (trim.end reaches 1.0)
        from PyQt6.QtCore import QObject
        from PyQt6.QtQml import QQmlProperty
        deadline = time.time() + 5.0
        rp = None
        while time.time() < deadline:
            pump(app, 0.02)
            if rp is None:
                root = overlay_window.drawings.rootObject()
                for ch in root.childItems() if root else []:
                    it = ch.property("item")
                    if it is not None:
                        rp = it.findChild(QObject, "rectPath")
                        if rp is not None:
                            break
            if rp is not None:
                te = QQmlProperty(rp, "trim.end").read()
                if te is not None and abs(float(te) - 1.0) < 1e-4:
                    break
        assert rp is not None, "rectPath not found"
        assert abs(float(QQmlProperty(rp, "trim.end").read()) - 1.0) < 1e-4, "draw-on trim.end did not reach 1"

        hit = root_window_at(point)
        overlay_hwnd = int(overlay_window.winId())
        drawings_hwnd = int(overlay_window.drawings.winId())
        assert hit != overlay_hwnd, f"click at {point} would hit cursor layer"
        assert hit != drawings_hwnd, f"click at {point} would hit drawings layer"
        assert hit == int(target.winId()), (
            f"click at {point} reached {describe(hit)}, expected {describe(int(target.winId()))}"
        )

        foreground = win32gui.GetForegroundWindow()
        assert foreground not in (overlay_hwnd, drawings_hwnd), (
            f"an overlay layer became the foreground window: {describe(foreground)}"
        )
        if foreground != before:
            pytest.skip(
                f"the foreground window changed for an unrelated reason ({describe(before)} -> {describe(foreground)})"
            )

        # Clear and verify fade-out leaves model empty
        overlay_window.command_queue.put({"action": "clear"})
        overlay_window._animation_tick()
        # Item is now leaving; after fade_out_ms (400ms), tick removes it
        time.sleep(0.50)
        overlay_window._animation_tick()
        assert overlay_window.drawings.model.rowCount() == 0
        assert overlay_window.store.drawings() == ()
    finally:
        overlay_window.close()
        pump(app, 0.1)


def test_click_through_text_note_with_formula_quick(app, target):
    """
    #081 A4a S2 desktop test:
    places a text note with a formula through a real command (with the real renderer if it loads, else the fake),
    waits until the model's math segment has a URL, checks click-through at the note's centre and that
    the foreground never changed, then clears and checks the model has no rows and MathImages holds nothing pinned.
    """
    gx, gy, gw, gh = target.geometry().getRect()
    point = (gx + gw // 2, gy + gh // 2)
    before = win32gui.GetForegroundWindow()

    swapped = [False]

    def factory(engine, geometry, protect=None, *args, **kwargs):
        from PyQt6.QtQuick import QQuickWindow
        from src.overlay.drawing.layer import create_quick_layer

        kwargs.setdefault("set_graphics_api", QQuickWindow.setGraphicsApi)
        layer = create_quick_layer(engine, geometry, protect=protect, **kwargs)
        layer.frameSwapped.connect(lambda: swapped.__setitem__(0, True))
        return layer

    overlay_window = OverlayWindow(
        queue.Queue(),
        drawing_engine="quick",
        quick_layer_factory=factory,
    )
    overlay_window.timer.stop()
    overlay_window.show()
    pump(app, 0.2)

    deadline = time.time() + 5.0
    while not swapped[0] and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert swapped[0], "Qt Quick layer did not emit initial frameSwapped within 5s"
    pump(app, 0.1)

    _EXPECTED_AT_PROBE.update({int(overlay_window.winId()), int(overlay_window.drawings.winId())})
    overlay_window.stack.restack()
    pump(app, 0.1)

    try:
        from src.overlay.drawing.listmodel import ROLE_SEGMENTS

        # Place text note with formula centered over the target probe point
        overlay_window.command_queue.put({
            "action": "text",
            "x": point[0] - 60,
            "y": point[1] - 20,
            "text": "Note $E=mc^2$",
            "clear_existing": True,
        })
        overlay_window._animation_tick()
        assert overlay_window.store.drawings(), "text note was not added to the store"
        assert overlay_window.drawings.model.rowCount() == 1

        # Wait until the model's math segment has a URL
        deadline = time.time() + 5.0
        math_url = ""
        while time.time() < deadline:
            pump(app, 0.05)
            overlay_window._animation_tick()
            segments = overlay_window.drawings.model.data(
                overlay_window.drawings.model.index(0, 0), ROLE_SEGMENTS
            )
            for seg in segments or []:
                if seg.get("kind") == "math" and seg.get("url"):
                    math_url = seg["url"]
                    break
            if math_url:
                break
        assert math_url.startswith("image://math/"), f"math segment url was not set within 5s: {math_url}"
        assert overlay_window.drawings.math_images.pinned_bytes > 0

        # Check that the QML Image item loaded the formula from the provider (sourceSize > 1x1)
        root_obj = overlay_window.drawings.rootObject()
        imgs = []
        def walk(o):
            for c in o.childItems():
                if c.metaObject().className().startswith("QQuickImage"):
                    imgs.append(c)
                walk(c)
        walk(root_obj)
        formula_imgs = [i for i in imgs if str(i.property("source").toString()).startswith("image://math/")]
        assert len(formula_imgs) >= 1, "no QML Image showing the formula"
        assert formula_imgs[0].property("sourceSize").width() > 1, f"Image failed to load from provider: sourceSize {formula_imgs[0].property('sourceSize')}"

        # Check click-through at note's centre
        hit = root_window_at(point)
        overlay_hwnd = int(overlay_window.winId())
        drawings_hwnd = int(overlay_window.drawings.winId())
        assert hit != overlay_hwnd, f"click at {point} would hit cursor layer"
        assert hit != drawings_hwnd, f"click at {point} would hit drawings layer"
        assert hit == int(target.winId()), (
            f"click at {point} reached {describe(hit)}, expected {describe(int(target.winId()))}"
        )

        foreground = win32gui.GetForegroundWindow()
        assert foreground not in (overlay_hwnd, drawings_hwnd), (
            f"an overlay layer became the foreground window: {describe(foreground)}"
        )
        if foreground != before:
            pytest.skip(
                f"the foreground window changed for an unrelated reason ({describe(before)} -> {describe(foreground)})"
            )

        # Clear and verify fade-out leaves model empty and MathImages unpinned
        overlay_window.command_queue.put({"action": "clear"})
        overlay_window._animation_tick()
        # Item is now leaving; after fade_out_ms (400ms), tick removes it
        time.sleep(0.50)
        overlay_window._animation_tick()
        assert overlay_window.drawings.model.rowCount() == 0
        assert overlay_window.store.drawings() == ()
        assert overlay_window.drawings.math_images.pinned_bytes == 0
        assert len(overlay_window.drawings.math_images._pinned) == 0
    finally:
        overlay_window.close()
        pump(app, 0.1)



def test_quick_image_and_projective_group_click_through_and_cleanup(app, target):
    """
    #081 A4b S3 desktop test:
    registers a PNG, places an image and a projective group (a quad highlight and a marker)
    through real commands, checks click-through at the image's centre and inside the quad
    and that the foreground never changed, then clears and checks the model has no rows
    and the registry shows nothing pinned.
    """
    gx, gy, gw, gh = target.geometry().getRect()
    before = win32gui.GetForegroundWindow()

    swapped = [False]

    def factory(engine, geometry, protect=None, *args, **kwargs):
        from PyQt6.QtQuick import QQuickWindow
        from src.overlay.drawing.layer import create_quick_layer

        kwargs.setdefault("set_graphics_api", QQuickWindow.setGraphicsApi)
        layer = create_quick_layer(engine, geometry, protect=protect, **kwargs)
        layer.frameSwapped.connect(lambda: swapped.__setitem__(0, True))
        return layer

    overlay_window = OverlayWindow(
        queue.Queue(),
        drawing_engine="quick",
        quick_layer_factory=factory,
    )
    overlay_window.timer.stop()
    overlay_window.show()
    pump(app, 0.2)

    deadline = time.time() + 5.0
    while not swapped[0] and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert swapped[0], "Qt Quick layer did not emit initial frameSwapped within 5s"
    pump(app, 0.1)

    _EXPECTED_AT_PROBE.update({int(overlay_window.winId()), int(overlay_window.drawings.winId())})
    overlay_window.stack.restack()
    pump(app, 0.1)

    try:
        from quick_layer_test_helpers import make_test_png
        png = make_test_png(120, 100, 0xFF38BDF8)
        fig_id = overlay_window.figures.register_png(png)
        assert fig_id is not None

        # Image centre probe point inside target window
        img_x, img_y, img_w, img_h = gx + 20, gy + 20, 80, 60
        pt_image = (img_x + img_w // 2, img_y + img_h // 2)

        # Place image command
        overlay_window.command_queue.put({
            "action": "image",
            "x": img_x,
            "y": img_y,
            "w": img_w,
            "h": img_h,
            "image_id": fig_id,
        })

        # Projective group inside target window: quad highlight + marker
        quad_from = [[0, 0], [100, 0], [100, 80], [0, 80]]
        quad_to = [
            [gx + 110, gy + 20],
            [gx + 180, gy + 25],
            [gx + 175, gy + 85],
            [gx + 105, gy + 80],
        ]
        pt_quad = (gx + 140, gy + 50)  # Inside the quad

        overlay_window.command_queue.put({
            "action": "group",
            "transform": {
                "quad": {
                    "from": quad_from,
                    "to": quad_to,
                }
            },
            "children": [
                {"kind": "highlight", "x": 0, "y": 0, "w": 100, "h": 80, "label": "GQuad"},
                {"kind": "marker", "x": 50, "y": 40, "label": "GM"},
            ],
        })

        overlay_window._animation_tick()
        pump(app, 0.1)

        assert len(overlay_window.store.drawings()) >= 4  # image, group, highlight, marker
        assert overlay_window.drawings.model.rowCount() >= 4
        assert overlay_window.figures.pinned_count > 0

        overlay_hwnd = int(overlay_window.winId())
        drawings_hwnd = int(overlay_window.drawings.winId())
        target_hwnd = int(target.winId())

        # Probe 1: click-through at image centre
        hit_img = root_window_at(pt_image)
        assert hit_img != overlay_hwnd, f"click at image centre {pt_image} hit cursor layer"
        assert hit_img != drawings_hwnd, f"click at image centre {pt_image} hit drawings layer"
        assert hit_img == target_hwnd, f"click at {pt_image} reached {describe(hit_img)}, expected {describe(target_hwnd)}"

        # Probe 2: click-through inside projective quad
        hit_quad = root_window_at(pt_quad)
        assert hit_quad != overlay_hwnd, f"click at quad {pt_quad} hit cursor layer"
        assert hit_quad != drawings_hwnd, f"click at quad {pt_quad} hit drawings layer"
        assert hit_quad == target_hwnd, f"click at {pt_quad} reached {describe(hit_quad)}, expected {describe(target_hwnd)}"

        # Foreground window never changed to overlay/drawings
        foreground = win32gui.GetForegroundWindow()
        assert foreground not in (overlay_hwnd, drawings_hwnd), (
            f"an overlay layer became the foreground window: {describe(foreground)}"
        )
        if foreground != before:
            pytest.skip(
                f"the foreground window changed for an unrelated reason ({describe(before)} -> {describe(foreground)})"
            )

        # Clear and verify fade-out leaves model empty and registry shows nothing pinned
        overlay_window.command_queue.put({"action": "clear"})
        overlay_window._animation_tick()
        time.sleep(0.50)
        overlay_window._animation_tick()

        assert overlay_window.drawings.model.rowCount() == 0
        assert overlay_window.store.drawings() == ()
        assert overlay_window.figures.pinned_count == 0
    finally:
        overlay_window.close()
        pump(app, 0.1)
