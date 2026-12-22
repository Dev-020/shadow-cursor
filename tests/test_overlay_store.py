"""
Tests for #081 A2b S1: the drawing store is the one source of what the overlay draws.

Covers:
  - commands from each owner land in the store with that owner (D2);
  - an agent's clear removes only its drawings and only its flight (D3, D15) and never visual state;
  - captions stack: newest first, at most 3, own lifetimes (D13);
  - outside drawings go after 30 s with a fake clock (D12);
  - guards: raising command dropped and next applies, raising _draw_* doesn't escape paintEvent,
    rate-limited logger with fake clock (D14);
  - total pointer commands: NaN, infinities, booleans, strings, huge numbers, bad colour, long label;
  - the widgets layer repaints on a revision change and not otherwise (D7).
"""

import math
import queue
import sys
import time
from typing import Any, List

import pytest
from PyQt6.QtCore import QRect
from PyQt6.QtGui import QPaintEvent
from PyQt6.QtWidgets import QApplication

from src.config import ANIMATION_CONFIG, VISUAL_CONFIG
from src.overlay.drawing.model import (
    AddCaption,
    DrawingLimits,
    DrawingStore,
    KIND_CAPTION,
    KIND_HIGHLIGHT,
    KIND_MARKER,
    Owner,
    PutItems,
)
from src.overlay.window import (
    OverlayWindow,
    RateLimitedErrorLogger,
    _is_finite_number,
    log_rate_limited_error,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def overlay(app):
    window = OverlayWindow(queue.Queue())
    window.timer.stop()
    yield window
    window.close()


def send(overlay, *commands):
    # In S1, dispatch directly to _apply_command to test overlay and drawing store logic
    # without legacy limiter batch coalescing (owner-aware limiter is S2).
    for cmd in commands:
        overlay._apply_command(cmd)


# -- 1. Commands from each owner land in the store with that owner (D2) -----------------------

@pytest.mark.medium
def test_commands_from_each_owner_land_in_store_with_that_owner(overlay):
    send(overlay,
         {"action": "cursors", "owner": "frontline", "markers": [{"x": 100, "y": 100, "label": "fl"}]},
         {"action": "highlight", "owner": "middleman", "regions": [{"x": 200, "y": 200, "w": 50, "h": 50, "label": "mm"}]},
         {"action": "caption", "owner": "orchestrator", "text": "orch caption", "duration": 10},
         {"action": "cursors", "owner": "outside", "markers": [{"x": 300, "y": 300, "label": "out"}]})

    drawings = overlay.store.drawings()
    captions = overlay.store.captions()

    fl_marker = [d for d in drawings if d.props.get("label") == "fl"][0]
    assert fl_marker.owner == Owner.FRONTLINE

    mm_hl = [d for d in drawings if d.props.get("label") == "mm"][0]
    assert mm_hl.owner == Owner.MIDDLEMAN

    orch_cap = [c for c in captions if c.props.get("text") == "orch caption"][0]
    assert orch_cap.owner == Owner.ORCHESTRATOR

    out_marker = [d for d in drawings if d.props.get("label") == "out"][0]
    assert out_marker.owner == Owner.OUTSIDE


# -- 2. Agent clear removes only its drawings and flight, never visual state (D3, D15) --------

@pytest.mark.medium
def test_agent_clear_removes_only_its_drawings_and_only_its_flight(overlay):
    # Frontline starts a flight and visual state, and draws a marker
    overlay.set_cursor_state("thinking", elapsed=2.0)
    send(overlay,
         {"action": "cursor", "owner": "frontline", "x": overlay.vx + 150, "y": overlay.vy + 150, "label": "fl-target"},
         {"action": "cursors", "owner": "frontline", "markers": [{"x": 150, "y": 150, "label": "fl-pin"}]})

    # Middleman draws a highlight and caption
    send(overlay,
         {"action": "highlight", "owner": "middleman", "regions": [{"x": 50, "y": 50, "w": 20, "h": 20, "label": "mm-box"}]},
         {"action": "caption", "owner": "middleman", "text": "mm-caption", "duration": 10})

    assert overlay.pointer.flight_owner == Owner.FRONTLINE
    assert overlay.pointer.mode == "flying"
    assert overlay.pointer.cursor_state == "thinking"
    # store.drawings() includes all live drawings (1 marker, 1 highlight, 1 caption = 3)
    assert len(overlay.store.drawings()) == 3
    assert len(overlay.store.captions()) == 1

    # Middleman sends a clear: removes middleman's drawings, does NOT stop frontline's flight or visual state
    send(overlay, {"action": "clear", "owner": "middleman"})

    # Middleman drawings in leaving state, captions band excludes leaving captions
    assert [d for d in overlay.store.drawings() if d.owner == Owner.MIDDLEMAN and d.state != "leaving"] == []
    assert [c for c in overlay.store.captions() if c.owner == Owner.MIDDLEMAN] == []

    # Frontline drawings, flight and visual state remain intact
    assert [d for d in overlay.store.drawings() if d.owner == Owner.FRONTLINE] != []
    assert overlay.pointer.flight_owner == Owner.FRONTLINE
    assert overlay.pointer.mode == "flying"
    assert overlay.pointer.cursor_state == "thinking"
    assert overlay.pointer.turn_started_at is not None

    # Frontline sends clear: marks frontline drawings leaving and stops frontline flight, visual state stays thinking
    send(overlay, {"action": "clear", "owner": "frontline"})

    assert [d for d in overlay.store.drawings() if d.owner == Owner.FRONTLINE and d.state != "leaving"] == []
    assert overlay.pointer.mode == "idle_shadow"
    assert overlay.pointer.flight_owner is None
    assert overlay.pointer.cursor_state == "thinking"
    assert overlay.pointer.turn_started_at is not None


# -- 3. Captions stack: newest first, at most 3, own lifetimes (D13) -------------------------

@pytest.mark.medium
def test_captions_stack_newest_first_at_most_3_with_own_lifetimes(overlay):
    clock = [100.0]
    overlay.store = DrawingStore(
        clock=lambda: clock[0],
        geometry=(overlay.vx, overlay.vy, overlay.vw, overlay.vh),
        limits=DrawingLimits(max_captions=3),
    )

    send(overlay, {"action": "caption", "owner": "frontline", "text": "cap 1", "duration": 10.0})
    clock[0] += 1.0
    send(overlay, {"action": "caption", "owner": "frontline", "text": "cap 2", "duration": 20.0})
    clock[0] += 1.0
    send(overlay, {"action": "caption", "owner": "middleman", "text": "cap 3", "duration": 30.0})

    caps = overlay.store.captions()
    assert len(caps) == 3
    assert [c.props["text"] for c in caps] == ["cap 3", "cap 2", "cap 1"]

    # 4th caption pushes oldest ("cap 1") out
    clock[0] += 1.0
    send(overlay, {"action": "caption", "owner": "outside", "text": "cap 4", "duration": 40.0})

    caps = overlay.store.captions()
    assert len(caps) == 3
    assert [c.props["text"] for c in caps] == ["cap 4", "cap 3", "cap 2"]

    # Advance clock past cap 2's expiry (expires at 101.0 + 20.0 = 121.0)
    clock[0] = 125.0
    overlay._animation_tick()

    caps = overlay.store.captions()
    assert len(caps) == 2
    assert [c.props["text"] for c in caps] == ["cap 4", "cap 3"]


# -- 4. Outside drawings go after 30 s with fake clock (D12) ---------------------------------

@pytest.mark.medium
def test_outside_drawings_expire_after_30_seconds_with_fake_clock(overlay):
    clock = [1000.0]
    overlay.store = DrawingStore(
        clock=lambda: clock[0],
        geometry=(overlay.vx, overlay.vy, overlay.vw, overlay.vh),
        limits=DrawingLimits(outside_default_lifetime_sec=30.0),
    )

    send(overlay,
         {"action": "cursors", "owner": "outside", "markers": [{"x": 10, "y": 10, "label": "out-m"}]},
         {"action": "highlight", "owner": "outside", "regions": [{"x": 20, "y": 20, "w": 30, "h": 30, "label": "out-hl"}]})

    assert len(overlay.store.drawings()) == 2

    # At t = 1029.9 (29.9s later): drawings still live
    clock[0] = 1029.9
    overlay._animation_tick()
    assert len(overlay.store.drawings()) == 2

    # At t = 1030.1 (30.1s later): drawings expired -> state is leaving
    clock[0] = 1030.1
    overlay._animation_tick()
    assert all(d.state == "leaving" for d in overlay.store.drawings())
    assert len(overlay.store.drawings()) == 2

    # At t = 1030.51 (after 400ms fade out): drawings removed
    clock[0] = 1030.51
    overlay._animation_tick()
    assert len(overlay.store.drawings()) == 0


# -- 5. Guards: raising command dropped, next command applies, raising _draw_* ---------------

@pytest.mark.medium
def test_guard_raising_command_dropped_and_next_applies(overlay, monkeypatch):
    class ExplodingDrawingStore:
        def __init__(self, real_store):
            self._real = real_store
            self.fail_once = True

        def apply(self, op):
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("Store exploded!")
            self._real.apply(op)

        def __getattr__(self, name):
            return getattr(self._real, name)

    exploder = ExplodingDrawingStore(overlay.store)
    overlay.store = exploder

    # Command 1 will trigger apply and raise RuntimeError
    # Command 2 will succeed
    send(overlay,
         {"action": "cursors", "markers": [{"x": 10, "y": 10, "label": "failing"}]},
         {"action": "cursors", "markers": [{"x": 20, "y": 20, "label": "succeeding"}]})

    drawings = overlay.store.drawings()
    assert len(drawings) == 1
    assert drawings[0].props["label"] == "succeeding"


@pytest.mark.medium
def test_guard_raising_draw_does_not_escape_paintevent(overlay, monkeypatch):
    send(overlay, {"action": "cursors", "markers": [{"x": 50, "y": 50, "label": "p"}]})

    def blow_up(*args, **kwargs):
        raise RuntimeError("Painter boom!")

    monkeypatch.setattr(overlay.drawings, "_draw_marker", blow_up)

    # Calling paintEvent directly must not raise
    overlay.drawings.paintEvent(QPaintEvent(QRect(0, 0, 100, 100)))

    # OverlayWindow paintEvent with failing _draw_cursor must not raise
    monkeypatch.setattr(overlay, "_draw_cursor", blow_up)
    overlay.paintEvent(QPaintEvent(QRect(0, 0, 100, 100)))


# -- 6. Rate-limited error logger with fake clock (D14) ---------------------------------------

def test_rate_limited_error_logger_with_fake_clock():
    clock = [10.0]
    logged_errors: List[str] = []

    class FakeLogger:
        def error(self, msg, *args):
            formatted = msg % args if args else msg
            logged_errors.append(formatted)

    rl_logger = RateLimitedErrorLogger(clock=lambda: clock[0], logger_instance=FakeLogger())

    err = ValueError("bad value")

    # 1. First error at t=10.0 is logged
    rl_logger.log("test_scope", err, details="info1")
    assert len(logged_errors) == 1
    assert "test_scope: ValueError: bad value (info1)" in logged_errors[-1]

    # 2. Repeated errors within 1 second are suppressed
    clock[0] = 10.2
    rl_logger.log("test_scope", err, details="info2")
    clock[0] = 10.5
    rl_logger.log("test_scope", err, details="info3")
    assert len(logged_errors) == 1

    # 3. After 1 second, error is logged and mentions suppressed count (2 suppressed)
    clock[0] = 11.1
    rl_logger.log("test_scope", err, details="info4")
    assert len(logged_errors) == 3
    assert "2 error(s) suppressed for ValueError" in logged_errors[-2]
    assert "test_scope: ValueError: bad value (info4)" in logged_errors[-1]


# -- 7. Total pointer commands never raise and give documented values (D4) --------------------

@pytest.mark.medium
def test_total_pointer_commands_cursor(overlay):
    # NaN and infinities in coordinates are dropped
    send(overlay, {"action": "cursor", "x": float("nan"), "y": 100})
    assert overlay.pointer.mode == "idle_shadow"

    send(overlay, {"action": "cursor", "x": 100, "y": float("inf")})
    assert overlay.pointer.mode == "idle_shadow"

    send(overlay, {"action": "cursor", "x": 100, "y": float("-inf")})
    assert overlay.pointer.mode == "idle_shadow"

    # Booleans in coordinates are dropped (not finite numbers)
    send(overlay, {"action": "cursor", "x": True, "y": 100})
    assert overlay.pointer.mode == "idle_shadow"

    send(overlay, {"action": "cursor", "x": 100, "y": False})
    assert overlay.pointer.mode == "idle_shadow"

    # Non-numbers in coordinates are dropped
    send(overlay, {"action": "cursor", "x": "100", "y": 100})
    assert overlay.pointer.mode == "idle_shadow"

    # Duration clamping [0, 30] and fallback
    send(overlay, {"action": "cursor", "x": 100, "y": 100, "duration": 50.0})
    assert overlay.pointer.dwell_duration == 30.0

    send(overlay, {"action": "cursor", "x": 100, "y": 100, "duration": -5.0})
    assert overlay.pointer.dwell_duration == 0.0

    send(overlay, {"action": "cursor", "x": 100, "y": 100, "duration": "not-a-number"})
    assert overlay.pointer.dwell_duration == ANIMATION_CONFIG.default_dwell_sec

    # Color validation and fallback
    send(overlay, {"action": "cursor", "x": 100, "y": 100, "color": "#00FF00"})
    assert overlay.pointer.cursor_color.name() == "#00ff00"

    send(overlay, {"action": "cursor", "x": 100, "y": 100, "color": "invalid-color-value"})
    assert overlay.pointer.cursor_color.name() == VISUAL_CONFIG.primary_color.lower()

    # Label cutting to max_label_chars (120) with ellipsis
    long_label = "A" * 150
    send(overlay, {"action": "cursor", "x": 100, "y": 100, "label": long_label})
    assert len(overlay.pointer.current_label) == 120
    assert overlay.pointer.current_label.endswith("…")
    assert overlay.pointer.current_label == "A" * 119 + "…"

    # Non-string label becomes ""
    send(overlay, {"action": "cursor", "x": 100, "y": 100, "label": 12345})
    assert overlay.pointer.current_label == ""


@pytest.mark.medium
def test_total_pointer_commands_cursor_state(overlay):
    # Non-string state is dropped
    overlay.set_cursor_state("idle")
    send(overlay, {"action": "cursor_state", "state": 123})
    assert overlay.pointer.cursor_state == "idle"

    send(overlay, {"action": "cursor_state", "state": None})
    assert overlay.pointer.cursor_state == "idle"

    # Non-finite elapsed is treated as None
    send(overlay, {"action": "cursor_state", "state": "thinking", "elapsed": float("nan")})
    assert overlay.pointer.cursor_state == "thinking"
    assert overlay.pointer.turn_started_at is not None

    send(overlay, {"action": "cursor_state", "state": "idle", "elapsed": float("inf")})
    assert overlay.pointer.cursor_state == "idle"
    assert overlay.pointer.turn_started_at is None

    # Badge text cutting to 60 characters
    long_badge = "B" * 80
    send(overlay, {"action": "cursor_state", "state": "approval_waiting", "badge_text": long_badge})
    assert len(overlay.pointer.approval_badge_text) == 60
    assert overlay.pointer.approval_badge_text.endswith("…")

    # Non-string badge text is ignored / treated as None
    send(overlay, {"action": "cursor_state", "state": "approval_waiting", "badge_text": 9999})
    assert overlay.pointer.approval_badge_text == "B" * 59 + "…"


# -- 8. Widgets layer repaints on revision change and not otherwise (D7) ----------------------

@pytest.mark.medium
def test_widgets_layer_repaints_on_revision_change_and_not_otherwise(overlay):
    drawings = overlay.drawings
    updates = []
    drawings.update = lambda: updates.append(drawings._last_painted_revision)

    # First sync: _last_painted_revision is None, so it repaints
    assert drawings._last_painted_revision is None
    drawings.sync(overlay.store)
    assert len(updates) == 1
    assert drawings._last_painted_revision == overlay.store.revision

    # Second sync without revision change: does NOT repaint
    drawings.sync(overlay.store)
    assert len(updates) == 1

    # Adding a command bumps revision: next sync repaints
    send(overlay, {"action": "cursors", "markers": [{"x": 50, "y": 50, "label": "test"}]})
    drawings.sync(overlay.store)
    assert len(updates) == 2
    assert drawings._last_painted_revision == overlay.store.revision

    # Another sync without changes: does not repaint
    drawings.sync(overlay.store)
    assert len(updates) == 2

    # force_full=True repaints even when revision is unchanged
    drawings.sync(overlay.store, force_full=True)
    assert len(updates) == 3


# -- 9. Clear-all (Decision 8) -----------------------------------------------------------------

@pytest.mark.medium
def test_overlay_clear_all_empties_store_resets_flight_keeps_visual_state_and_purges_queue(overlay):
    clock = [1000.0]
    overlay.store = DrawingStore(
        clock=lambda: clock[0],
        geometry=(overlay.vx, overlay.vy, overlay.vw, overlay.vh),
    )
    # Setup visual state
    overlay.set_cursor_state("thinking", elapsed=5.0, badge_text="Hold on")
    # Draw items into the store
    overlay._apply_command({"action": "cursors", "owner": "frontline", "markers": [{"x": 10, "y": 10, "label": "m"}]})
    overlay._apply_command({"action": "highlight", "owner": "middleman", "regions": [{"x": 20, "y": 20, "w": 30, "h": 30, "label": "h"}]})
    overlay._apply_command({"action": "caption", "owner": "orchestrator", "text": "orch caption"})
    # Start flight
    overlay._apply_command({"action": "cursor", "owner": "frontline", "x": 100, "y": 100})

    assert overlay.pointer.mode == "flying"
    assert overlay.pointer.flight_owner == Owner.FRONTLINE
    assert len(overlay.store.drawings()) == 3
    assert len(overlay.store.captions()) == 1

    # Queue commands in command_queue and in limiter.pending while throttled
    overlay.command_queue.put({"action": "caption", "text": "in queue"})
    overlay.limiter.pending.append({"action": "caption", "text": "in pending"})
    overlay.limiter.throttling = True

    # Call clear_all
    overlay.clear_all()

    # 1. Store marks all drawings leaving, captions are emptied immediately
    assert len(overlay.store.captions()) == 0
    assert all(d.state == "leaving" for d in overlay.store.drawings())
    clock[0] += 0.41
    overlay._animation_tick()
    assert len(overlay.store.drawings()) == 0
    assert len(overlay.store.captions()) == 0

    # 2. Flight is reset whoever started it
    assert overlay.pointer.mode == "idle_shadow"
    assert overlay.pointer.flight_owner is None

    # 3. Visual state is untouched
    assert overlay.pointer.cursor_state == "thinking"
    assert overlay.pointer.turn_started_at is not None
    assert overlay.pointer.approval_badge_text == "Hold on"

    # 4. Command queue is drained
    assert overlay.command_queue.empty()

    # 5. Limiter pending is emptied and throttling reset
    assert overlay.limiter.pending == []
    assert overlay.limiter.throttling is False


@pytest.mark.medium
def test_widgets_layer_skips_leaving_drawings(overlay, monkeypatch):
    """The widgets fallback layer ignores drawings whose state is leaving (Decision 8)."""
    send(overlay,
         {"action": "cursors", "markers": [{"x": 10, "y": 10, "label": "pin"}]},
         {"action": "highlight", "regions": [{"x": 20, "y": 20, "w": 30, "h": 30, "label": "box"}]})
    assert len(overlay.store.drawings()) == 2

    # Clear them: state becomes leaving
    send(overlay, {"action": "clear"})
    drawings = overlay.store.drawings()
    assert len(drawings) == 2
    assert all(d.state == "leaving" for d in drawings)

    # Paint event on DrawingsWindow should skip them
    painted_markers = []
    painted_highlights = []
    monkeypatch.setattr(overlay.drawings, "_draw_marker", lambda p, m: painted_markers.append(m))
    monkeypatch.setattr(overlay.drawings, "_draw_highlight", lambda p, h: painted_highlights.append(h))

    overlay.drawings.paintEvent(QPaintEvent(QRect(0, 0, 100, 100)))
    assert painted_markers == []
    assert painted_highlights == []

