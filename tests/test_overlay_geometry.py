"""
#038 issue 19: the overlay is not a "full-screen app" to Windows (at 100 % display scaling: at
other scales Qt sizes the window in device-independent pixels, see src/overlay_geometry.py).

Windows turns on Do Not Disturb while a window's rectangle contains a monitor's (measured with
the overlay's real flags: the exact virtual desktop and a 1 px larger one read QUNS_BUSY, 1 px
short on any edge reads QUNS_ACCEPTS_NOTIFICATIONS). These tests pin the rectangle the overlay
takes for fake monitor layouts, and that it never equals or contains a monitor's. Qt appears only
in the last tests, offscreen, with the monitor list faked; no real window is shown.
"""

import queue
import sys

import pytest

from src import win32_window
from src.overlay_geometry import (contained_monitors, contains, desktop_bounds, hud_rect,
                                  local_point, overlay_rect, trimmed_edges)

# name -> (monitors as (left, top, right, bottom), the edges expected to lose a pixel)
LAYOUTS = {
    "one laptop screen": ([(0, 0, 1920, 1200)], ("bottom",)),
    "two side by side, same height": ([(0, 0, 1920, 1080), (1920, 0, 3840, 1080)], ("bottom",)),
    "second screen on the left (negative x)": ([(-1920, 0, 0, 1080), (0, 0, 1920, 1080)], ("bottom",)),
    "different heights, tops aligned": ([(0, 0, 1920, 1200), (1920, 0, 4480, 1440)], ("top",)),
    "different heights, bottoms aligned": ([(0, 240, 1920, 1440), (1920, 0, 4480, 1440)], ("bottom",)),
    "different heights, centred": ([(0, 120, 1920, 1320), (1920, 0, 4480, 1440)], ("bottom", "left")),
    "stacked vertically, laptop under": ([(0, -1440, 2560, 0), (320, 0, 2240, 1200)], ("bottom", "top")),
    "stacked, same width": ([(0, -1080, 1920, 0), (0, 0, 1920, 1080)], ("right",)),
    "2x2 grid": ([(0, 0, 1920, 1080), (1920, 0, 3840, 1080),
                  (0, 1080, 1920, 2160), (1920, 1080, 3840, 2160)], ("bottom", "top")),
    "three in a row, middle taller": ([(-1920, 100, 0, 1180), (0, 0, 2560, 1440),
                                       (2560, 100, 4480, 1180)], ("bottom", "right", "left")),
    "portrait beside landscape": ([(0, 0, 1080, 1920), (1080, 400, 3000, 1480)], ("bottom", "right")),
    "L shape": ([(0, 0, 1920, 1080), (1920, 0, 3840, 1080), (0, 1080, 1920, 2160)], ("bottom", "top")),
}


def as_ltrb(rect):
    x, y, w, h = rect
    return (x, y, x + w, y + h)


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_the_overlay_rectangle_never_equals_or_contains_a_monitor(name):
    monitors, _ = LAYOUTS[name]
    rect = overlay_rect(monitors)
    outer = as_ltrb(rect)
    for monitor in monitors:
        assert outer != monitor, f"{name}: the overlay is exactly {monitor}"
        assert not contains(outer, monitor), f"{name}: the overlay contains {monitor}"
    assert contained_monitors(rect, monitors) == ()


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_the_rectangle_is_the_desktop_less_one_pixel_on_the_chosen_edges(name):
    monitors, edges = LAYOUTS[name]
    assert trimmed_edges(monitors) == edges
    left, top, right, bottom = desktop_bounds(monitors)
    expected = (left + ("left" in edges), top + ("top" in edges),
                right - ("right" in edges), bottom - ("bottom" in edges))
    assert as_ltrb(overlay_rect(monitors)) == expected


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_every_monitor_pixel_but_one_edge_row_stays_drawable(name):
    """The cost is at most one row or column per trimmed edge: every monitor, shrunk by one pixel
    on each side, still lies inside the overlay, so pointing and drawing reach it."""
    monitors, _ = LAYOUTS[name]
    outer = as_ltrb(overlay_rect(monitors))
    for left, top, right, bottom in monitors:
        assert contains(outer, (left + 1, top + 1, right - 1, bottom - 1))


def test_the_one_laptop_screen_loses_only_its_bottom_row():
    assert overlay_rect([(0, 0, 1920, 1200)]) == (0, 0, 1920, 1199)


def test_a_monitor_touching_no_desktop_edge_is_the_known_limit():
    """A small screen between two portrait ones touches no edge of the desktop's bounding box, so
    no one-pixel trim can exclude it: all four edges are trimmed, the outer screens are fine, and
    `contained_monitors` names the one Windows may still count as covered (the overlay logs it)."""
    middle = (1080, 500, 2000, 1400)
    monitors = [(0, 0, 1080, 1920), middle, (2000, 0, 3080, 1920)]
    assert trimmed_edges(monitors) == ("bottom", "top", "right", "left")
    rect = overlay_rect(monitors)
    assert as_ltrb(rect) == (1, 1, 3079, 1919)
    assert contained_monitors(rect, monitors) == (middle,)


def test_without_a_monitor_list_the_virtual_screen_loses_its_bottom_row():
    assert overlay_rect([], virtual=(-1920, 0, 3840, 1080)) == (-1920, 0, 3840, 1079)
    with pytest.raises(ValueError):
        overlay_rect([])


def test_empty_monitor_rectangles_are_ignored():
    assert overlay_rect([(0, 0, 1920, 1080), (5, 5, 5, 5)]) == (0, 0, 1920, 1079)


# --- get_overlay_geometry: the Windows reads behind a faked monitor list ---------------------

def test_get_overlay_geometry_uses_the_monitor_list(monkeypatch):
    monkeypatch.setattr(win32_window, "get_monitor_rects",
                        lambda: [(0, 0, 1920, 1200), (1920, 0, 4480, 1440)])
    monkeypatch.setattr(win32_window, "get_virtual_screen_geometry", lambda: (0, 0, 4480, 1440))
    assert win32_window.get_overlay_geometry() == (0, 1, 4480, 1439)


def test_get_overlay_geometry_falls_back_to_the_virtual_screen(monkeypatch):
    def broken():
        raise OSError("no monitors")
    monkeypatch.setattr(win32_window, "get_monitor_rects", broken)
    monkeypatch.setattr(win32_window, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1080))
    assert win32_window.get_overlay_geometry() == (0, 0, 1920, 1079)


def test_get_overlay_geometry_logs_a_monitor_it_cannot_exclude(monkeypatch):
    monkeypatch.setattr(win32_window, "get_monitor_rects",
                        lambda: [(0, 0, 1080, 1920), (1080, 500, 2000, 1400), (2000, 0, 3080, 1920)])
    monkeypatch.setattr(win32_window, "get_virtual_screen_geometry", lambda: (0, 0, 3080, 1920))
    lines = []
    win32_window.get_overlay_geometry(log=lines.append)
    assert len(lines) == 1 and "(1080, 500, 2000, 1400)" in lines[0]


# --- the overlay's two layer windows take that rectangle -------------------------------------

@pytest.fixture(scope="module")
def app():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


@pytest.mark.medium
@pytest.mark.parametrize("name", ["one laptop screen", "different heights, tops aligned",
                                  "second screen on the left (negative x)"])
def test_both_overlay_layers_take_the_rectangle_and_contain_no_monitor(app, monkeypatch, name):
    import src.overlay.window as overlay_module
    monitors, _ = LAYOUTS[name]
    bounds = desktop_bounds(monitors)
    monkeypatch.setattr(win32_window, "get_monitor_rects", lambda: list(monitors))
    monkeypatch.setattr(win32_window, "get_virtual_screen_geometry",
                        lambda: (bounds[0], bounds[1], bounds[2] - bounds[0], bounds[3] - bounds[1]))
    overlay = overlay_module.OverlayWindow(queue.Queue())
    overlay.timer.stop()
    try:
        expected = overlay_rect(monitors)
        assert (overlay.vx, overlay.vy, overlay.vw, overlay.vh) == expected
        for window in (overlay, overlay.drawings):
            g = window.geometry()
            assert (g.x(), g.y(), g.width(), g.height()) == expected
            assert contained_monitors((g.x(), g.y(), g.width(), g.height()), monitors) == ()
    finally:
        overlay.close()


@pytest.mark.medium
def test_a_cursor_command_lands_on_the_same_global_point_when_the_top_row_is_trimmed(app, monkeypatch):
    """With the top edge trimmed the window's origin moves down a pixel; the global-to-local
    conversion uses that origin, so the pointer still lands where the agent pointed."""
    import src.overlay.window as overlay_module
    monitors = [(0, 0, 1920, 1200), (1920, 0, 4480, 1440)]
    monkeypatch.setattr(win32_window, "get_monitor_rects", lambda: list(monitors))
    monkeypatch.setattr(win32_window, "get_virtual_screen_geometry", lambda: (0, 0, 4480, 1440))
    overlay = overlay_module.OverlayWindow(queue.Queue())
    overlay.timer.stop()
    try:
        assert (overlay.vx, overlay.vy) == (0, 1)
        overlay._apply_command({"action": "cursor", "x": 500, "y": 300, "label": "", "duration": 1})
        assert overlay.active_flight.evaluate(1.0) == pytest.approx((500 - 0, 300 - 1))
    finally:
        overlay.close()


# --- nit N2: a point clamped onto a trimmed row or column is still drawn ---------------------

def test_local_point_is_relative_to_the_origin_and_clamped_to_the_window():
    rect = (-1920, 1, 3840, 1439)
    assert local_point(0, 300, rect) == (1920.0, 299.0)
    assert local_point(-1920, 1, rect) == (0.0, 0.0)
    assert local_point(1919, 1439, rect) == (3839.0, 1438.0)
    # the trimmed row above (y == 0) and anything past the far edges land on the window's edge
    assert local_point(500, 0, rect) == (2420.0, 0.0)
    assert local_point(1920, 1440, rect) == (3839.0, 1438.0)
    assert local_point(-5000, -5000, rect) == (0.0, 0.0)


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_every_point_bounds_clamps_is_drawn_inside_the_overlay(name):
    """src/bounds.py clamps an off-screen point to the nearest on-monitor pixel, which on a
    trimmed edge is outside the overlay's rectangle; drawn through `local_point` it is inside."""
    from src.bounds import clamp_point
    monitors, _ = LAYOUTS[name]
    rect = overlay_rect(monitors)
    _x, _y, w, h = rect
    for m in monitors:
        cx, cy = (m[0] + m[2]) // 2, (m[1] + m[3]) // 2
        for px, py in [(cx, m[3] + 500), (cx, m[1] - 500), (m[2] + 500, cy), (m[0] - 500, cy),
                       (cx, m[3] - 1), (m[2] - 1, cy), (m[0], m[1]), (m[2] - 1, m[3] - 1)]:
            gx, gy, _ = clamp_point(px, py, monitors)
            lx, ly = local_point(gx, gy, rect)
            assert 0 <= lx <= w - 1 and 0 <= ly <= h - 1, (px, py, gx, gy, lx, ly)
            # a point on the window moves by at most the one trimmed pixel
            assert abs(lx - (gx - rect[0])) <= 1 and abs(ly - (gy - rect[1])) <= 1


@pytest.mark.medium
def test_cursor_markers_and_highlights_on_the_trimmed_bottom_row_are_drawn_on_the_last_row(app, monkeypatch):
    import src.overlay.window as overlay_module
    monitors = [(0, 0, 1920, 1200)]
    monkeypatch.setattr(win32_window, "get_monitor_rects", lambda: list(monitors))
    monkeypatch.setattr(win32_window, "get_virtual_screen_geometry", lambda: (0, 0, 1920, 1200))
    overlay = overlay_module.OverlayWindow(queue.Queue())
    overlay.timer.stop()
    try:
        assert (overlay.vw, overlay.vh) == (1920, 1199)
        overlay._apply_command({"action": "cursor", "x": 960, "y": 1199, "label": "", "duration": 1})
        assert overlay.active_flight.evaluate(1.0) == pytest.approx((960, 1198))
        overlay._apply_command({"action": "cursors", "markers": [{"x": 1919, "y": 1199, "label": "m"}]})
        markers = [d for d in overlay.store.drawings() if d.kind == "marker"]
        assert (markers[0].geometry["x"], markers[0].geometry["y"]) == (1919, 1198)
        overlay._apply_command({"action": "highlight", "regions": [{"x": 10, "y": 1199, "w": 40, "h": 1}]})
        highlights = [d for d in overlay.store.drawings() if d.kind == "highlight"]
        h = highlights[0]
        assert (h.geometry["x"], h.geometry["y"], h.geometry["w"], h.geometry["h"]) == (10, 1198, 40, 1)
    finally:
        overlay.close()


# --- hud_rect (#062 H2): monitor margin clamp and full-screen avoidance ----------------------

HUD_CASES = {
    "oversized request": (
        (100, 100, 3000, 2000),
        (0, 0, 1920, 1080),
        8,
        (8, 8, 1904, 1064),
    ),
    "off left edge": (
        (-50, 200, 700, 434),
        (0, 0, 1920, 1080),
        8,
        (8, 200, 700, 434),
    ),
    "off top edge": (
        (200, -40, 700, 434),
        (0, 0, 1920, 1080),
        8,
        (200, 8, 700, 434),
    ),
    "off right edge": (
        (1500, 200, 700, 434),
        (0, 0, 1920, 1080),
        8,
        (1212, 200, 700, 434),
    ),
    "off bottom edge": (
        (200, 800, 700, 434),
        (0, 0, 1920, 1080),
        8,
        (200, 638, 700, 434),
    ),
    "exactly monitor size": (
        (0, 0, 1920, 1080),
        (0, 0, 1920, 1080),
        8,
        (8, 8, 1904, 1064),
    ),
    "second monitor at negative coordinates": (
        (-2100, -500, 700, 434),
        (-1920, -400, 1920, 1080),
        8,
        (-1912, -392, 700, 434),
    ),
    "second monitor at negative coordinates, off bottom-right": (
        (-500, 400, 700, 434),
        (-1920, -400, 1920, 1080),
        8,
        (-708, 238, 700, 434),
    ),
}


@pytest.mark.parametrize("name", sorted(HUD_CASES))
def test_hud_rect_clamps_inside_the_margin_box_and_never_contains_the_monitor(name):
    requested, monitor, margin, expected = HUD_CASES[name]
    result = hud_rect(requested, monitor, margin)
    assert result == expected, f"{name}: got {result}, expected {expected}"

    result_ltrb = as_ltrb(result)
    monitor_ltrb = as_ltrb(monitor)
    mx, my, mw, mh = monitor
    margin_box_ltrb = (mx + margin, my + margin, mx + mw - margin, my + mh - margin)

    assert contains(margin_box_ltrb, result_ltrb), f"{name}: {result_ltrb} outside {margin_box_ltrb}"
    assert not contains(result_ltrb, monitor_ltrb), f"{name}: {result_ltrb} contains {monitor_ltrb}"

