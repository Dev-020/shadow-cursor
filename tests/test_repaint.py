"""
Tests for the overlay repaint decision (backlog #018), per layer since #029.

The overlay is two windows now, so each layer decides for itself over the one snapshot the
tick builds: the cursor layer must not repaint because a highlight appeared, and the drawings
layer must not repaint because the pointer moved. Both halves are asserted here.

Run: python -m pytest tests/test_repaint.py
No Qt, no display: src/repaint.py is pure functions over plain tuples.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.config import ANIMATION_CONFIG
from src.repaint import (
    OverlaySnapshot,
    bubble_rect,
    cursor_layer_changed,
    cursor_rect,
    dirty_rects,
    pill_rect,
    should_force_full_repaint,
)

CURSOR_SIZE = 24.0


def make_snapshot(**overrides) -> OverlaySnapshot:
    base = dict(
        cursor_x=500.0,
        cursor_y=400.0,
        cursor_angle=-135.0,
        cursor_scale=1.0,
        cursor_color="#1e293b",
        mode="idle_shadow",
        label="",
        label_size=(0.0, 0.0),
        geometry=(1920, 1200),
    )
    base.update(overrides)
    return OverlaySnapshot(**base)


def covers(rects, x, y):
    """True when any rectangle contains the point."""
    return any(rx <= x <= rx + rw and ry <= y <= ry + rh for rx, ry, rw, rh in rects)


# ---- skipping ------------------------------------------------------------

def test_identical_frame_paints_nothing():
    snap = make_snapshot()
    assert dirty_rects(snap, make_snapshot(), CURSOR_SIZE) == []


def test_movement_below_the_threshold_paints_nothing():
    previous = make_snapshot()
    half_step = ANIMATION_CONFIG.repaint_move_epsilon / 2
    settled = make_snapshot(cursor_x=500.0 + half_step, cursor_y=400.0 + half_step)
    assert dirty_rects(previous, settled, CURSOR_SIZE) == []


def test_first_frame_paints_everything():
    assert dirty_rects(None, make_snapshot(), CURSOR_SIZE) is None


# ---- partial repaints ----------------------------------------------------

def test_moved_cursor_paints_both_old_and_new_positions():
    previous = make_snapshot()
    current = make_snapshot(cursor_x=900.0, cursor_y=700.0)
    rects = dirty_rects(previous, current, CURSOR_SIZE)
    assert rects is not None and len(rects) == 2
    assert covers(rects, 500.0, 400.0), "old pointer position must be erased"
    assert covers(rects, 900.0, 700.0), "new pointer position must be drawn"


def test_rotation_and_scale_changes_repaint():
    previous = make_snapshot()
    for changed in (make_snapshot(cursor_angle=0.0),
                    make_snapshot(cursor_scale=1.35),
                    make_snapshot(cursor_color="#3b82f6")):
        rects = dirty_rects(previous, changed, CURSOR_SIZE)
        # A pointer-only change repaints rectangles rather than the whole screen
        assert rects, f"expected a repaint for {changed}"
        assert rects is not None and len(rects) == 2


def test_cursor_rect_grows_with_scale_and_covers_the_tip():
    small = cursor_rect(make_snapshot(), CURSOR_SIZE)
    large = cursor_rect(make_snapshot(cursor_scale=1.35), CURSOR_SIZE)
    assert large[2] > small[2] and large[3] > small[3]
    assert covers([small], 500.0, 400.0)
    # The chevron's body trails the tip by cursor_size in whatever direction it points
    assert covers([small], 500.0 - CURSOR_SIZE, 400.0 - CURSOR_SIZE)
    assert covers([small], 500.0 + CURSOR_SIZE, 400.0 + CURSOR_SIZE)


def test_dwelling_cursor_move_also_repaints_the_bubble():
    previous = make_snapshot(mode="dwelling", label="Save button", label_size=(80.0, 16.0))
    current = make_snapshot(mode="dwelling", label="Save button", label_size=(80.0, 16.0),
                            cursor_x=520.0, cursor_y=420.0)
    rects = dirty_rects(previous, current, CURSOR_SIZE)
    assert rects is not None and len(rects) == 4  # cursor and bubble, old and new


def test_bubble_rect_only_while_the_bubble_shows():
    assert bubble_rect(make_snapshot(label="Save", label_size=(40.0, 16.0))) is None  # idle_shadow
    assert bubble_rect(make_snapshot(mode="dwelling", label="", label_size=(0.0, 0.0))) is None
    assert bubble_rect(make_snapshot(mode="returning", label="Save", label_size=(40.0, 16.0))) is not None


def test_bubble_rect_stays_on_screen_near_the_edges():
    corner = make_snapshot(mode="dwelling", label="Save", label_size=(40.0, 16.0),
                           cursor_x=1919.0, cursor_y=1.0)
    rect = bubble_rect(corner)
    assert rect is not None
    x, y, w, h = rect
    assert x >= 0 and y >= 0
    assert x + w <= 1920 + 20 and y + h <= 1200 + 20  # clamped, plus antialias padding


# ---- full repaints -------------------------------------------------------

def test_cursor_layer_changes_force_a_full_repaint_of_it():
    previous = make_snapshot()
    assert dirty_rects(previous, make_snapshot(geometry=(3840, 2160)), CURSOR_SIZE) is None
    assert dirty_rects(previous, make_snapshot(mode="flying"), CURSOR_SIZE) is None





def test_label_text_change_forces_a_full_repaint():
    previous = make_snapshot(mode="dwelling", label="Save", label_size=(40.0, 16.0))
    current = make_snapshot(mode="dwelling", label="Cancel", label_size=(56.0, 16.0))
    assert dirty_rects(previous, current, CURSOR_SIZE) is None


def test_safety_valve_fires_on_its_interval_only():
    assert should_force_full_repaint(0)
    assert should_force_full_repaint(120)
    assert not should_force_full_repaint(119)
    assert not should_force_full_repaint(121)
    assert not should_force_full_repaint(60, interval=0)  # disabled


# ---- the AmbientRunPill (#038 O7, decision 21) ---------------------------------------------

PILL = ("● run-0021 · 2 working · 3/5 done", "#e9e9ed", 0)
PILL_BOX = (1100.0, 12.0, 260.0, 28.0)


def test_an_unchanged_pill_adds_no_repaint():
    previous = make_snapshot(pill=PILL, pill_box=PILL_BOX)
    assert dirty_rects(previous, make_snapshot(pill=PILL, pill_box=PILL_BOX), CURSOR_SIZE) == []


def test_a_changed_pill_dirties_its_old_and_new_rectangles_only():
    previous = make_snapshot(pill=PILL, pill_box=PILL_BOX)
    current = make_snapshot(pill=(PILL[0].replace("3/5", "4/5"), PILL[1], 0), pill_box=(1102.0, 12.0, 256.0, 28.0))
    rects = dirty_rects(previous, current, CURSOR_SIZE)
    assert rects == [pill_rect(previous), pill_rect(current)]
    assert not covers(rects, 500.0, 400.0)  # the resting cursor isn't repainted for it
    x, y, w, h = PILL_BOX
    assert covers(rects, x, y) and covers(rects, x + w + 2, y + h + 3)  # the box and its shadow


def test_the_pill_appearing_or_going_dirties_one_rectangle():
    hidden, shown = make_snapshot(), make_snapshot(pill=PILL, pill_box=PILL_BOX)
    assert dirty_rects(hidden, shown, CURSOR_SIZE) == [pill_rect(shown)]
    assert dirty_rects(shown, hidden, CURSOR_SIZE) == [pill_rect(shown)]
    assert pill_rect(hidden) is None


def test_the_pill_never_forces_a_full_repaint_of_the_cursor_layer():
    previous = make_snapshot()
    current = make_snapshot(pill=PILL, pill_box=PILL_BOX, cursor_x=520.0)
    assert not cursor_layer_changed(previous, current)
    rects = dirty_rects(previous, current, CURSOR_SIZE)
    assert rects is not None and len(rects) == 3  # the cursor, old and new, then the pill
    assert rects[-1] == pill_rect(current)
