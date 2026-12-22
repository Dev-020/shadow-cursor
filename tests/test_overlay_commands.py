"""
Overlay command handling for guidance visuals: markers with expiry, highlight regions,
clear, and the drawing path. The window is never shown, so nothing appears on screen.
Run: python -m pytest tests/test_overlay_commands.py
"""

import os
import queue
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtGui import QImage, QPainter
from PyQt6.QtWidgets import QApplication

from src.overlay.drawing.model import DrawingStore
from src.overlay.window import OverlayWindow

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def overlay(app):
    window = OverlayWindow(queue.Queue())
    window.timer.stop()  # drive ticks by hand
    yield window
    window.close()


def send(overlay, *commands):
    for command in commands:
        overlay.command_queue.put(command)
    overlay._process_commands()


def test_highlight_regions_are_placed_in_overlay_coordinates(overlay):
    send(overlay, {"action": "highlight", "regions": [{"x": overlay.vx + 100, "y": overlay.vy + 50, "w": 300, "h": 120, "label": "Panel"}],
                   "clear_existing": True, "duration": 15})
    highlights = [d for d in overlay.store.drawings() if d.kind == "highlight"]
    assert len(highlights) == 1
    region = highlights[0]
    assert (region.geometry["x"], region.geometry["y"], region.geometry["w"], region.geometry["h"], region.props["label"]) == (100, 50, 300, 120, "Panel")


def test_new_highlights_replace_old_ones(overlay):
    clock = [1000.0]
    overlay.store = DrawingStore(
        clock=lambda: clock[0],
        geometry=(overlay.vx, overlay.vy, overlay.vw, overlay.vh),
    )
    region = {"x": 0, "y": 0, "w": 10, "h": 10, "label": "a"}
    send(overlay, {"action": "highlight", "regions": [region, region]})
    send(overlay, {"action": "highlight", "regions": [region], "clear_existing": True})
    assert len([d for d in overlay.store.drawings() if d.kind == "highlight" and d.state != "leaving"]) == 1
    clock[0] += 0.41
    overlay._animation_tick()
    assert len([d for d in overlay.store.drawings() if d.kind == "highlight"]) == 1


def test_markers_and_highlights_expire_but_persistent_markers_stay(overlay):
    clock = [1000.0]
    overlay.store = DrawingStore(
        clock=lambda: clock[0],
        geometry=(overlay.vx, overlay.vy, overlay.vw, overlay.vh),
    )
    send(overlay,
         {"action": "cursors", "markers": [{"x": 5, "y": 5, "label": "1. Step"}], "clear_existing": True, "duration": 0.2},
         {"action": "highlight", "regions": [{"x": 0, "y": 0, "w": 10, "h": 10, "label": ""}], "duration": 0.2})
    overlay._animation_tick()
    markers = [d for d in overlay.store.drawings() if d.kind == "marker"]
    highlights = [d for d in overlay.store.drawings() if d.kind == "highlight"]
    assert len(markers) == 1 and len(highlights) == 1
    clock[0] += 0.3
    overlay._animation_tick()
    assert all(d.state == "leaving" for d in overlay.store.drawings() if d.expires_at is not None)
    clock[0] += 0.41
    overlay._animation_tick()
    assert [d for d in overlay.store.drawings() if d.kind == "marker"] == []
    assert [d for d in overlay.store.drawings() if d.kind == "highlight"] == []

    # HTTP bridge callers that pass no duration keep default outside lifetime (30s)
    send(overlay, {"action": "cursors", "markers": [{"x": 5, "y": 5, "label": "pin"}], "clear_existing": True})
    clock[0] += 0.3
    overlay._animation_tick()
    assert len([d for d in overlay.store.drawings() if d.kind == "marker"]) == 1


def test_clear_removes_every_guidance_visual(overlay):
    send(overlay,
         {"action": "cursors", "markers": [{"x": 5, "y": 5, "label": "pin"}]},
         {"action": "highlight", "regions": [{"x": 0, "y": 0, "w": 10, "h": 10, "label": "box"}]},
         {"action": "caption", "text": "Banner", "duration": 10},
         {"action": "clear"})
    assert overlay.store.drawings() == () and overlay.store.captions() == ()


def test_full_answer_applies_on_the_same_tick_through_the_rate_limiter(overlay):
    send(overlay,
         {"action": "clear"},
         {"action": "highlight", "regions": [{"x": 0, "y": 0, "w": 10, "h": 10, "label": "box"}], "duration": 15},
         {"action": "cursors", "markers": [{"x": 5, "y": 5, "label": "1. Step"}], "duration": 15},
         {"action": "caption", "text": "Banner", "duration": 15},
         {"action": "cursor", "x": overlay.vx + 50, "y": overlay.vy + 60, "label": "here", "duration": 3})
    highlights = [d for d in overlay.store.drawings() if d.kind == "highlight"]
    markers = [d for d in overlay.store.drawings() if d.kind == "marker"]
    assert len(highlights) == 1 and len(markers) == 1
    captions = overlay.store.captions()
    assert len(captions) == 1 and captions[0].props["text"] == "Banner"
    assert overlay.mode == "flying" and overlay.current_label == "here"


def test_command_flood_is_throttled_by_the_overlay(overlay):
    for i in range(20):
        send(overlay, {"action": "caption", "text": f"flash {i}", "duration": 5})
    # Burst allows the first few; the rest wait, coalesced, instead of flashing through
    captions = overlay.store.captions()
    assert len(captions) == 3
    assert captions[0].props["text"] == "flash 4"
    assert overlay.limiter.pending and overlay.limiter.pending[-1]["text"] == "flash 19"


def test_guidance_visuals_paint_without_errors(overlay):
    send(overlay,
         {"action": "cursors", "markers": [{"x": 40, "y": 40, "label": "1. Step"}], "duration": 5},
         {"action": "highlight", "regions": [{"x": 20, "y": 0, "w": 200, "h": 80, "label": "Top edge box"}], "duration": 5},
         {"action": "caption", "text": "A very long caption " * 40, "duration": 5})
    # Since #029 the guidance visuals are painted by the drawings layer, one window further back
    drawings = overlay.drawings
    image = QImage(400, 300, QImage.Format.Format_ARGB32)
    painter = QPainter(image)
    try:
        for d in overlay.store.drawings():
            if d.kind == "highlight":
                drawings._draw_highlight(painter, d)
            elif d.kind == "marker":
                drawings._draw_marker(painter, d)
        for c in overlay.store.captions():
            drawings._draw_caption(painter, c.props["text"])
    finally:
        painter.end()


def test_fallback_painter_parses_css_rgba_consistently(overlay):
    from types import SimpleNamespace
    from PyQt6.QtGui import QColor
    from src.overlay.window import _qcolor_with_alpha
    from src.theme import OPACITY_DRAWING_FILL, OPACITY_MARKER_FILL

    drawings = overlay.drawings
    rgba = "rgba(20, 180, 90, 0.8)"
    expected_edge = _qcolor_with_alpha(rgba)
    expected_marker_fill = _qcolor_with_alpha(rgba, OPACITY_MARKER_FILL)
    expected_hl_fill = _qcolor_with_alpha(rgba, OPACITY_DRAWING_FILL)

    marker = SimpleNamespace(geometry={"x": 60, "y": 60}, props={"color": rgba, "label": ""})
    highlight = SimpleNamespace(geometry={"x": 20, "y": 20, "w": 100, "h": 60}, props={"color": rgba, "label": ""})

    # Paint marker on a transparent canvas so inner dot, fill and outer ring are directly readable.
    m_img = QImage(120, 120, QImage.Format.Format_ARGB32)
    m_img.fill(0)
    p = QPainter(m_img)
    try:
        drawings._draw_marker(p, marker)
    finally:
        p.end()

    dot = m_img.pixelColor(60, 60)
    ring = m_img.pixelColor(70, 60)
    fill = m_img.pixelColor(66, 60)
    assert (dot.red(), dot.green(), dot.blue()) == (expected_edge.red(), expected_edge.green(), expected_edge.blue())
    assert (ring.red(), ring.green(), ring.blue()) == (expected_edge.red(), expected_edge.green(), expected_edge.blue())
    assert fill.green() > fill.red() + 50 and fill.green() > fill.blue() + 20
    assert abs(fill.green() - expected_marker_fill.green()) <= 3

    # Paint highlight on a transparent canvas so border and fill are directly readable.
    h_img = QImage(160, 120, QImage.Format.Format_ARGB32)
    h_img.fill(0)
    p = QPainter(h_img)
    try:
        drawings._draw_highlight(p, highlight)
    finally:
        p.end()

    border = h_img.pixelColor(20, 50)
    h_fill = h_img.pixelColor(70, 50)
    assert (border.red(), border.green(), border.blue()) == (expected_edge.red(), expected_edge.green(), expected_edge.blue())
    # Qt's rasterizer rounds RGB channels slightly when un-premultiplying alpha=41.
    assert h_fill.alpha() == expected_hl_fill.alpha()
    assert abs(h_fill.red() - expected_hl_fill.red()) <= 3
    assert abs(h_fill.green() - expected_hl_fill.green()) <= 3
    assert abs(h_fill.blue() - expected_hl_fill.blue()) <= 3

    # Hex, colour word, and invalid strings continue to match QColor(val) for strokes/dots.
    for sample in ("#14b45a", "cyan", "not-a-color"):
        q = QColor(sample)
        q_edge = (q.red(), q.green(), q.blue())
        sm = SimpleNamespace(geometry={"x": 60, "y": 60}, props={"color": sample, "label": ""})
        sh = SimpleNamespace(geometry={"x": 20, "y": 20, "w": 100, "h": 60}, props={"color": sample, "label": ""})
        img = QImage(160, 120, QImage.Format.Format_ARGB32)
        img.fill(0)
        p = QPainter(img)
        try:
            drawings._draw_marker(p, sm)
        finally:
            p.end()
        assert (img.pixelColor(60, 60).red(), img.pixelColor(60, 60).green(), img.pixelColor(60, 60).blue()) == q_edge
        assert (img.pixelColor(70, 60).red(), img.pixelColor(70, 60).green(), img.pixelColor(70, 60).blue()) == q_edge

        img.fill(0)
        p = QPainter(img)
        try:
            drawings._draw_highlight(p, sh)
        finally:
            p.end()
        assert (img.pixelColor(20, 50).red(), img.pixelColor(20, 50).green(), img.pixelColor(20, 50).blue()) == q_edge


def test_the_drawings_layer_reads_the_overlay_state_it_paints(overlay):
    clock = [1000.0]
    overlay.store = DrawingStore(
        clock=lambda: clock[0],
        geometry=(overlay.vx, overlay.vy, overlay.vw, overlay.vh),
    )
    """
    The drawings window holds no state of its own (#029): expiry, clearing and coordinate
    mapping stay in OverlayWindow, and this layer paints whatever is there at the time.
    """
    send(overlay,
         {"action": "cursors", "markers": [{"x": 5, "y": 5, "label": "pin"}]},
         {"action": "highlight", "regions": [{"x": 0, "y": 0, "w": 10, "h": 10, "label": "box"}]},
         {"action": "caption", "text": "Banner", "duration": 10})
    drawings = overlay.drawings
    assert drawings.source is overlay
    assert (drawings.vx, drawings.vy, drawings.vw, drawings.vh) == (overlay.vx, overlay.vy, overlay.vw, overlay.vh)

    send(overlay, {"action": "clear"})
    assert [d for d in overlay.store.drawings() if d.state != "leaving"] == [] and overlay.store.captions() == ()
    clock[0] += 0.41
    overlay._animation_tick()
    assert overlay.store.drawings() == () and overlay.store.captions() == ()
