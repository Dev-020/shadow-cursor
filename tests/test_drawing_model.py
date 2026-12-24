"""
The drawing store (#081 A1b S1): owners, replace rules, stacking captions, lifetimes, caps and
paint order. Qt-free, driven by a fake clock; nothing here opens a window.
"""

import dataclasses
import logging
import subprocess
import sys
import types

import pytest

from src.config import VisualConfig
from src.overlay.drawing.model import (
    AddCaption, AddText, ClearOwner, Drawing, DrawingLimits, DrawingStore, Effect, Owner, PutGroup, PutImage, PutItems,
    PutStrokes, KIND_LINE, KIND_PATH,
    EFFECT_COLOUR_TO, EFFECT_DRAW_ON, EFFECT_FADE, EFFECT_GLOW, EFFECT_ORDER, EFFECT_PULSE,
    KIND_CAPTION, KIND_GROUP, KIND_HIGHLIGHT, KIND_IMAGE, KIND_MARKER, KIND_TEXT, parse_effects,
)
from src.overlay.drawing.transform import Transform

RECT = (0, 0, 1920, 1079)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def make_store(clock=None, rect=RECT, **limits):
    clock = clock or FakeClock()
    return DrawingStore(clock=clock, geometry=rect, limits=DrawingLimits(**limits)), clock


def markers(owner, *points, replace=True, duration=None, label=""):
    return PutItems(owner, "marker", tuple(({"x": x, "y": y}, {"label": label, "color": "#10B981"})
                                           for x, y in points), replace, duration)


def highlights(owner, *rects, replace=True, duration=None, label=""):
    return PutItems(owner, "highlight",
                    tuple(({"x": x, "y": y, "w": w, "h": h}, {"label": label, "color": "#38BDF8"})
                          for x, y, w, h in rects), replace, duration)


def of(store, owner, kind=None):
    return [d for d in store.drawings() if d.owner == owner and (kind is None or d.kind == kind)]


def assert_only_the_frontline_one_expires(store, clock):
    """For a 5 s frontline drawing and a default outside one, just applied in that order."""
    frontline, outside = store.drawings()
    assert frontline.expires_at == clock.now + 5.0
    assert outside.expires_at == clock.now + store.limits.outside_default_lifetime_sec
    clock.now += 5.1
    store.tick()
    assert [d.state for d in of(store, Owner.FRONTLINE)] == ["leaving"]
    clock.now += 1.0
    store.tick()
    assert [d.owner for d in store.drawings()] == [Owner.OUTSIDE]


def texts(store):
    return [d.props["text"] for d in store.captions()]


# -- replace rules, per owner and kind ---------------------------------------------------------

def test_markers_replace_the_same_owners_markers_by_default():
    store, clock = make_store()
    store.apply(markers(Owner.OUTSIDE, (10, 10), (20, 20)))
    store.apply(markers(Owner.OUTSIDE, (30, 30)))
    assert [(d.geometry["x"], d.geometry["y"]) for d in of(store, Owner.OUTSIDE) if d.state != "leaving"] == [(30, 30)]
    clock.now += 0.40
    store.tick()
    assert [(d.geometry["x"], d.geometry["y"]) for d in of(store, Owner.OUTSIDE)] == [(30, 30)]


def test_replace_false_appends():
    store, _ = make_store()
    store.apply(markers(Owner.OUTSIDE, (10, 10)))
    store.apply(markers(Owner.OUTSIDE, (30, 30), replace=False))
    assert [(d.geometry["x"], d.geometry["y"]) for d in of(store, Owner.OUTSIDE)] == [(10, 10), (30, 30)]


def test_replacing_never_touches_another_owners_drawings_or_the_same_owners_other_kind():
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (1, 1)))
    store.apply(markers(Owner.OUTSIDE, (2, 2)))
    store.apply(highlights(Owner.OUTSIDE, (5, 5, 10, 10)))
    store.apply(markers(Owner.OUTSIDE, (3, 3)))
    assert [d.geometry["x"] for d in of(store, Owner.FRONTLINE)] == [1]
    assert [d.geometry["x"] for d in of(store, Owner.OUTSIDE, "marker") if d.state != "leaving"] == [3]
    clock.now += 0.40
    store.tick()
    assert [d.geometry["x"] for d in of(store, Owner.OUTSIDE, "marker")] == [3]
    assert len(of(store, Owner.OUTSIDE, "highlight")) == 1


def test_highlights_replace_per_owner_too_and_an_empty_replace_clears_that_kind():
    store, clock = make_store()
    store.apply(highlights(Owner.MIDDLEMAN, (0, 0, 5, 5)))
    store.apply(highlights(Owner.OUTSIDE, (0, 0, 6, 6)))
    store.apply(highlights(Owner.MIDDLEMAN, (1, 1, 7, 7)))
    assert [d.geometry["w"] for d in of(store, Owner.MIDDLEMAN) if d.state != "leaving"] == [7.0]
    assert [d.geometry["w"] for d in of(store, Owner.OUTSIDE) if d.state != "leaving"] == [6.0]
    revision = store.revision
    store.apply(highlights(Owner.MIDDLEMAN))  # clear_existing with no regions
    assert [d for d in of(store, Owner.MIDDLEMAN) if d.state != "leaving"] == []
    clock.now += 0.40
    store.tick()
    assert of(store, Owner.MIDDLEMAN) == [] and len(of(store, Owner.OUTSIDE)) == 1
    assert store.revision == revision + 2  # apply bump + tick removal bump


# -- the drawings themselves -------------------------------------------------------------------

def test_marker_and_highlight_shapes_and_ids():
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (100, 200), label="here"))
    store.apply(highlights(Owner.FRONTLINE, (10, 20, 30.5, 40), label="box"))
    highlight, marker = store.drawings()
    assert (marker.kind, marker.owner, dict(marker.geometry), dict(marker.props)) == (
        "marker", Owner.FRONTLINE, {"x": 100.0, "y": 200.0}, {"label": "here", "color": "#10B981"})
    assert (highlight.kind, dict(highlight.geometry), dict(highlight.props)) == (
        "highlight", {"x": 10.0, "y": 20.0, "w": 30.5, "h": 40.0}, {"label": "box", "color": "#38BDF8"})
    assert marker.created_at == clock.now and marker.expires_at is None
    assert (len(marker.effects), marker.effects[0].kind, marker.state, marker.parent) == (1, "fade", "entering", None)
    assert (marker.id, highlight.id) == ("d1", "d2") and (marker.z, highlight.z) == (1, 2)
    clock.now += 0.20
    store.tick()
    assert [d.state for d in store.drawings()] == ["shown", "shown"]


def test_ids_are_never_reused_after_a_removal():
    store, clock = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    store.clear(Owner.OUTSIDE)
    clock.now += 0.40
    store.tick()
    store.apply(markers(Owner.OUTSIDE, (2, 2)))
    assert [d.id for d in store.drawings()] == ["d2"]


def test_a_caption_has_text_props_and_empty_geometry():
    store, _ = make_store()
    store.apply(AddCaption(Owner.FRONTLINE, "hello", 4.0))
    (caption,) = store.drawings()
    assert (caption.kind, dict(caption.geometry), dict(caption.props)) == ("caption", {}, {"text": "hello"})


def test_drawing_is_frozen_and_its_mappings_are_read_only():
    store, _ = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    (d,) = store.drawings()
    with pytest.raises(dataclasses.FrozenInstanceError):
        d.z = 99
    with pytest.raises(TypeError):
        d.geometry["x"] = 5
    with pytest.raises(TypeError):
        d.props["label"] = "x"
    assert isinstance(d, Drawing)


def test_mutating_the_callers_dicts_after_apply_does_not_change_the_drawing():
    store, _ = make_store()
    geometry, props = {"x": 5, "y": 6}, {"label": "a", "color": "#fff"}
    store.apply(PutItems(Owner.OUTSIDE, "marker", ((geometry, props),)))
    geometry["x"], props["label"] = 500, "changed"
    (d,) = store.drawings()
    assert (d.geometry["x"], d.props["label"]) == (5.0, "a")


# -- clamping ----------------------------------------------------------------------------------

def test_points_are_local_to_the_overlay_and_clamped_like_local_point():
    store, _ = make_store(rect=(-1920, 10, 1920 + 1280, 1079))
    store.apply(markers(Owner.OUTSIDE, (-1920, 10), (0, 100), (5000, 5000), (-9000, -9000)))
    points = [(d.geometry["x"], d.geometry["y"]) for d in store.drawings()]
    assert points == [(0.0, 0.0), (1920.0, 90.0), (3199.0, 1078.0), (0.0, 0.0)]


def test_a_highlight_corner_is_clamped_but_its_size_is_not():
    store, _ = make_store()
    store.apply(highlights(Owner.OUTSIDE, (5000, -50, 300, 200)))
    (d,) = store.drawings()
    assert dict(d.geometry) == {"x": 1919.0, "y": 0.0, "w": 300.0, "h": 200.0}


def test_set_geometry_applies_to_drawings_added_later_only():
    store, _ = make_store(rect=(0, 0, 1000, 1000))
    store.apply(markers(Owner.OUTSIDE, (500, 500)))
    store.set_geometry((100, 100, 1000, 1000))
    store.apply(markers(Owner.OUTSIDE, (500, 500), replace=False))
    assert [(d.geometry["x"], d.geometry["y"]) for d in store.drawings()] == [(500.0, 500.0), (400.0, 400.0)]


# -- paint order -------------------------------------------------------------------------------

def test_paint_order_is_highlights_then_markers_then_captions_by_z():
    store, _ = make_store()
    store.apply(AddCaption(Owner.OUTSIDE, "c1"))
    store.apply(markers(Owner.FRONTLINE, (1, 1)))
    store.apply(highlights(Owner.MIDDLEMAN, (2, 2, 3, 3)))
    store.apply(markers(Owner.OUTSIDE, (4, 4), replace=False))
    store.apply(highlights(Owner.OUTSIDE, (5, 5, 3, 3)))
    store.apply(AddCaption(Owner.OUTSIDE, "c2"))
    order = [(d.kind, d.z) for d in store.drawings()]
    assert [k for k, _ in order] == ["highlight", "highlight", "marker", "marker", "caption", "caption"]
    for kind in ("highlight", "marker", "caption"):
        zs = [z for k, z in order if k == kind]
        assert zs == sorted(zs)


# -- captions ----------------------------------------------------------------------------------

def test_captions_stack_newest_first_and_are_never_replaced():
    store, clock = make_store()
    for text in ("one", "two", "three"):
        clock.now += 1
        store.apply(AddCaption(Owner.FRONTLINE, text, 10))
    assert texts(store) == ["three", "two", "one"]


def test_each_caption_keeps_its_own_lifetime_so_the_oldest_goes_first():
    store, clock = make_store()
    store.apply(AddCaption(Owner.FRONTLINE, "one", 4))   # until 1004
    clock.now += 2
    store.apply(AddCaption(Owner.FRONTLINE, "two", 4))   # until 1006
    clock.now += 2.0
    assert store.tick() is True
    assert texts(store) == ["two"]
    clock.now += 2.0
    assert store.tick() is True
    assert texts(store) == []


def test_a_fourth_caption_pushes_the_oldest_out_across_owners():
    store, clock = make_store()
    for owner, text in ((Owner.OUTSIDE, "a"), (Owner.FRONTLINE, "b"), (Owner.MIDDLEMAN, "c")):
        clock.now += 1
        store.apply(AddCaption(owner, text, 30))
    clock.now += 1
    store.apply(AddCaption(Owner.FRONTLINE, "d", 30))
    assert texts(store) == ["d", "c", "b"]


def test_the_oldest_is_decided_by_created_at_then_z():
    store, _ = make_store()  # all four arrive at the same instant: z breaks the tie
    for text in ("a", "b", "c", "d"):
        store.apply(AddCaption(Owner.FRONTLINE, text, 30))
    assert texts(store) == ["d", "c", "b"]


def test_clear_removes_only_that_owners_captions():
    store, _ = make_store()
    store.apply(AddCaption(Owner.OUTSIDE, "mine"))
    store.apply(AddCaption(Owner.FRONTLINE, "theirs"))
    store.apply(AddCaption(Owner.OUTSIDE, "mine too"))
    store.clear(Owner.OUTSIDE)
    assert texts(store) == ["theirs"]


@pytest.mark.parametrize("text", ["", " ", "\n\t  ", None])
def test_empty_or_blank_caption_text_adds_nothing(text):
    store, _ = make_store()
    revision = store.revision
    store.apply(AddCaption(Owner.FRONTLINE, text, 4))
    assert store.drawings() == () and store.revision == revision


def test_caption_text_collapses_line_breaks_to_single_space():
    store, _ = make_store()
    store.apply(AddCaption(Owner.FRONTLINE, "  spaced \r\n out \n multiline \u2028\u2029 text ", 4))
    assert texts(store) == ["  spaced   out   multiline   text "]


def test_labels_collapse_line_breaks_to_single_space():
    store, _ = make_store()
    store.apply(PutItems(Owner.FRONTLINE, "marker", (
        ({"x": 10, "y": 20}, {"label": "line1\nline2\r\nline3"}),
    )))
    store.apply(PutItems(Owner.FRONTLINE, "highlight", (
        ({"x": 30, "y": 40, "w": 50, "h": 60}, {"label": "hl1\u2028hl2\u2029hl3"}),
    )))
    drawings = store.drawings()
    hl = [d for d in drawings if d.kind == "highlight"][0]
    marker = [d for d in drawings if d.kind == "marker"][0]
    assert marker.props["label"] == "line1 line2 line3"
    assert hl.props["label"] == "hl1 hl2 hl3"


# -- lifetimes ---------------------------------------------------------------------------------

def test_a_positive_duration_expires_on_tick_and_not_before():
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (1, 1), duration=5))
    (d,) = store.drawings()
    assert d.expires_at == 1005.0
    clock.now = 1004.999
    assert store.tick() is True and len(store.drawings()) == 1 and store.drawings()[0].state == "shown"
    assert store.tick() is False
    clock.now = 1005.0
    assert store.tick() is True and len(store.drawings()) == 1 and store.drawings()[0].state == "leaving"
    clock.now = 1005.40
    assert store.tick() is True and store.drawings() == ()


@pytest.mark.parametrize("duration", [None, 0, 0.0, -3, float("nan"), float("inf"), True])
def test_a_non_outside_drawing_without_a_usable_duration_lives_until_cleared(duration):
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (1, 1), duration=duration))
    store.apply(highlights(Owner.MIDDLEMAN, (1, 1, 2, 2), duration=duration))
    assert [d.expires_at for d in store.drawings()] == [None, None]
    clock.now += 0.20
    assert store.tick() is True and [d.state for d in store.drawings()] == ["shown", "shown"]
    clock.now += 10_000
    assert store.tick() is False and len(store.drawings()) == 2


@pytest.mark.parametrize("duration", [None, 0, -1, float("nan"), float("inf")])
def test_an_outside_drawing_without_a_usable_duration_gets_30_seconds(duration):
    store, clock = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1), duration=duration))
    store.apply(highlights(Owner.OUTSIDE, (1, 1, 2, 2), duration=duration))
    store.apply(AddCaption(Owner.OUTSIDE, "late", duration))
    assert {d.expires_at for d in store.drawings()} == {1030.0}
    clock.now += 0.20
    assert store.tick() is True and all(d.state == "shown" for d in store.drawings())
    clock.now = 1029.9
    assert store.tick() is False
    clock.now = 1030.0
    assert store.tick() is True and all(d.state == "leaving" for d in store.drawings())
    clock.now = 1030.40
    assert store.tick() is True and store.drawings() == ()


def test_an_outside_drawing_can_still_ask_for_any_positive_duration():
    store, _ = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1), duration=300))
    assert store.drawings()[0].expires_at == 1300.0


def test_the_outside_default_comes_from_the_limits():
    store, _ = make_store(outside_default_lifetime_sec=7.5)
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    assert store.drawings()[0].expires_at == 1007.5


@pytest.mark.parametrize("duration", [0, 0.0, -2])
def test_a_non_outside_caption_with_a_duration_of_zero_or_less_is_not_added(duration):
    store, _ = make_store()
    store.apply(AddCaption(Owner.FRONTLINE, "live", 10))
    revision = store.revision
    store.apply(AddCaption(Owner.FRONTLINE, "blink", duration))
    store.apply(AddCaption(Owner.MIDDLEMAN, "blink", duration))
    assert texts(store) == ["live"] and store.revision == revision


def test_a_zero_duration_caption_never_pushes_a_live_one_out():
    store, _ = make_store()
    for text in ("a", "b", "c"):
        store.apply(AddCaption(Owner.FRONTLINE, text, 30))
    store.apply(AddCaption(Owner.FRONTLINE, "blink", 0))
    assert texts(store) == ["c", "b", "a"]


def test_a_non_outside_caption_with_no_duration_lives_until_cleared():
    store, clock = make_store()
    store.apply(AddCaption(Owner.MIDDLEMAN, "stays", None))
    clock.now += 0.20
    assert store.tick() is True and store.drawings()[0].state == "shown"
    clock.now += 1_000_000
    assert store.tick() is False and texts(store) == ["stays"]


# -- the caps ----------------------------------------------------------------------------------

def test_items_past_the_per_command_cap_are_dropped_keeping_the_first():
    store, _ = make_store(max_items_per_command=3)
    store.apply(markers(Owner.OUTSIDE, *[(i, i) for i in range(10)]))
    assert [d.geometry["x"] for d in store.drawings()] == [0.0, 1.0, 2.0]


def test_a_label_is_cut_to_exactly_the_cap_ending_in_an_ellipsis():
    store, _ = make_store(max_label_chars=10)
    store.apply(markers(Owner.OUTSIDE, (1, 1), label="x" * 50))
    store.apply(highlights(Owner.OUTSIDE, (1, 1, 2, 2), label="y" * 50))
    store.apply(markers(Owner.OUTSIDE, (2, 2), label="z" * 10, replace=False))  # at the cap: untouched
    labels = {d.kind: d.props["label"] for d in store.drawings()}
    assert labels["highlight"] == "y" * 9 + "…" and len(labels["highlight"]) == 10
    marker_labels = [d.props["label"] for d in of(store, Owner.OUTSIDE, "marker")]
    assert marker_labels == ["x" * 9 + "…", "z" * 10]


def test_a_caption_is_cut_to_exactly_the_cap_ending_in_an_ellipsis():
    store, _ = make_store(max_caption_chars=20)
    store.apply(AddCaption(Owner.FRONTLINE, "w" * 100, 4))
    (text,) = texts(store)
    assert text == "w" * 19 + "…" and len(text) == 20


def test_the_default_text_caps_are_120_and_240():
    store, _ = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1), label="a" * 500))
    store.apply(AddCaption(Owner.OUTSIDE, "b" * 500))
    assert len(of(store, Owner.OUTSIDE, "marker")[0].props["label"]) == 120
    assert len(texts(store)[0]) == 240


def test_past_its_cap_an_owners_own_oldest_go_first_of_any_kind():
    store, _ = make_store(max_drawings_per_owner=4)
    store.apply(markers(Owner.OUTSIDE, (1, 1), (2, 2), (3, 3)))
    store.apply(highlights(Owner.OUTSIDE, (9, 9, 1, 1)))
    store.apply(AddCaption(Owner.OUTSIDE, "newest"))
    # Under F1, pushed-out drawings are removed at once straight after apply() with no tick
    assert [d.id for d in sorted(of(store, Owner.OUTSIDE), key=lambda d: d.z)] == ["d2", "d3", "d4", "d5"]
    assert "d1" not in [d.id for d in store.drawings()]
    assert texts(store) == ["newest"]


def test_a_command_larger_than_the_owner_cap_keeps_its_newest_items():
    store, _ = make_store(max_drawings_per_owner=2)
    store.apply(markers(Owner.OUTSIDE, (1, 1), (2, 2), (3, 3), (4, 4)))
    # Straight after apply, with no tick and no filter
    assert [d.geometry["x"] for d in store.drawings()] == [3.0, 4.0]


def test_a_full_owner_never_removes_or_blocks_another_owner():
    store, _ = make_store()  # defaults: 50 per owner
    for owner in (Owner.FRONTLINE, Owner.MIDDLEMAN, Owner.OUTSIDE):
        store.apply(markers(owner, *[(i, i) for i in range(50)], replace=False))
    assert len(store.drawings()) == 150
    for owner in (Owner.FRONTLINE, Owner.MIDDLEMAN, Owner.OUTSIDE):
        assert len(of(store, owner)) == 50
    # outside pushes one more: only outside's own oldest goes; the others stay full
    store.apply(markers(Owner.OUTSIDE, (99, 99), replace=False))
    # Straight after apply, with no tick and no filter
    assert len(of(store, Owner.OUTSIDE)) == 50 and len(of(store, Owner.FRONTLINE)) == 50
    assert len(of(store, Owner.MIDDLEMAN)) == 50 and len(store.drawings()) == 150
    assert of(store, Owner.OUTSIDE)[-1].geometry["x"] == 99.0
    assert 0.0 not in [d.geometry["x"] for d in of(store, Owner.OUTSIDE)]  # its oldest went


def test_the_only_cross_owner_rule_is_the_three_captions():
    store, _ = make_store(max_captions=2)
    store.apply(markers(Owner.FRONTLINE, *[(i, i) for i in range(40)], replace=False))
    store.apply(AddCaption(Owner.FRONTLINE, "a"))
    store.apply(AddCaption(Owner.OUTSIDE, "b"))
    store.apply(AddCaption(Owner.MIDDLEMAN, "c"))
    assert texts(store) == ["c", "b"]
    assert len(of(store, Owner.FRONTLINE, "marker")) == 40  # the caption cap took no markers


def test_enforcing_owner_cap_before_caption_cap_preserves_other_owners_captions():
    store, _ = make_store(max_drawings_per_owner=2)
    store.apply(AddCaption(Owner.MIDDLEMAN, "m", 30))
    store.apply(AddCaption(Owner.FRONTLINE, "f1", 30))
    store.apply(markers(Owner.FRONTLINE, (1, 1), replace=False))
    store.apply(AddCaption(Owner.OUTSIDE, "o", 30))
    store.apply(AddCaption(Owner.FRONTLINE, "f2", 30))
    assert texts(store) == ["f2", "o", "m"]


def test_there_is_no_total_cap_anywhere():
    assert "max_drawings" not in {f.name for f in dataclasses.fields(DrawingLimits)}
    assert "max_drawings" not in {f.name for f in dataclasses.fields(VisualConfig)}


def test_each_cap_is_logged_once_per_cap_and_owner(caplog):
    store, _ = make_store(max_drawings_per_owner=2, max_items_per_command=3, max_label_chars=5,
                          max_caption_chars=5, max_captions=1)
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.model"):
        for _ in range(3):
            store.apply(markers(Owner.OUTSIDE, *[(i, i) for i in range(6)], replace=False, label="long label"))
            store.apply(AddCaption(Owner.OUTSIDE, "a long caption"))
            store.apply(AddCaption(Owner.OUTSIDE, "another long caption"))
        store.apply(markers(Owner.FRONTLINE, *[(i, i) for i in range(6)], replace=False, label="long label"))
    messages = [r.getMessage() for r in caplog.records]
    for cap in ("max_drawings_per_owner", "max_items_per_command", "max_label_chars",
                "max_caption_chars", "max_captions"):
        assert sum(1 for m in messages if cap in m and "owner outside" in m) == 1, (cap, messages)
    # a different owner hitting the same caps is logged for its own
    assert sum(1 for m in messages if "owner frontline" in m) >= 1
    assert sum(1 for m in messages if "max_items_per_command" in m and "owner frontline" in m) == 1


# -- clears, revision and tick -----------------------------------------------------------------

def test_clear_removes_every_kind_of_that_owner_and_leaves_the_others():
    store, clock = make_store()
    for owner in (Owner.FRONTLINE, Owner.OUTSIDE):
        store.apply(markers(owner, (1, 1)))
        store.apply(highlights(owner, (1, 1, 2, 2)))
        store.apply(AddCaption(owner, "hi"))
    store.clear(Owner.OUTSIDE)
    assert [d for d in of(store, Owner.OUTSIDE) if d.state != "leaving"] == [] and len(of(store, Owner.FRONTLINE)) == 3
    clock.now += 0.40
    store.tick()
    assert of(store, Owner.OUTSIDE) == [] and len(of(store, Owner.FRONTLINE)) == 3


def test_clear_owner_op_does_the_same_as_clear():
    store, clock = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    store.apply(markers(Owner.FRONTLINE, (2, 2)))
    store.apply(ClearOwner(Owner.OUTSIDE))
    assert [d.owner for d in store.drawings() if d.state != "leaving"] == [Owner.FRONTLINE]
    clock.now += 0.40
    store.tick()
    assert [d.owner for d in store.drawings()] == [Owner.FRONTLINE]


def test_clear_all_removes_everything_including_the_users():
    store, clock = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    store.apply(AddCaption(Owner.FRONTLINE, "x"))
    store.clear_all()
    assert all(d.state == "leaving" for d in store.drawings()) and store.captions() == ()
    clock.now += 0.40
    store.tick()
    assert store.drawings() == () and store.captions() == ()


def test_revision_bumps_once_per_call_that_changes_something_and_only_then():
    store, clock = make_store()
    assert store.revision == 0
    store.apply(markers(Owner.OUTSIDE, (1, 1), (2, 2), (3, 3), duration=5))  # three drawings, one bump
    assert store.revision == 1
    store.apply(AddCaption(Owner.OUTSIDE, "  "))     # nothing added
    store.clear(Owner.FRONTLINE)                     # nothing to remove
    store.apply(ClearOwner(Owner.MIDDLEMAN))
    assert store.tick() is False                     # nothing expired
    assert store.revision == 1
    clock.now += 5
    assert store.tick() is True and store.revision == 2   # three expire, one bump
    assert store.tick() is False and store.revision == 2
    store.clear_all()                                # already empty
    assert store.revision == 2
    store.apply(AddCaption(Owner.OUTSIDE, "x"))
    assert store.revision == 3
    store.clear(Owner.OUTSIDE)
    assert store.revision == 4
    store.apply(AddCaption(Owner.OUTSIDE, "y"))
    store.clear_all()
    assert store.revision == 6


def test_a_replace_that_removes_and_adds_is_one_bump():
    store, _ = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    revision = store.revision
    store.apply(markers(Owner.OUTSIDE, (2, 2)))
    assert store.revision == revision + 1


# -- the operation boundary --------------------------------------------------------------------

@pytest.mark.parametrize("op", [None, "clear", {"action": "clear"}, 5, types.SimpleNamespace()])
def test_apply_raises_type_error_on_a_foreign_op(op):
    store, _ = make_store()
    with pytest.raises(TypeError):
        store.apply(op)
    assert store.revision == 0


def test_put_items_rejects_a_kind_that_is_not_a_marker_or_highlight():
    store, _ = make_store()
    with pytest.raises(ValueError):
        store.apply(PutItems(Owner.OUTSIDE, "caption", (({"x": 1, "y": 1}, {}),)))


# -- limits from the config --------------------------------------------------------------------

def test_limits_default_to_the_documented_numbers():
    assert DrawingLimits() == DrawingLimits(
        max_drawings_per_owner=50, max_items_per_command=50, max_captions=3,
        max_label_chars=120, max_caption_chars=240, outside_default_lifetime_sec=30.0,
        fade_in_ms=200, fade_out_ms=400, pulse_period_ms=1600, pulse_amount=0.20,
        glow_radius=12, draw_on_ms=800, colour_to_ms=800, max_animating=8,
        max_note_chars=400, max_note_lines=8, text_note_color="#F8FAFC",
        text_note_outline_max_chars=40, text_note_max_width=420, text_note_font_px=15,
        max_formulas_per_note=8, max_pinned_math_bytes=32 * 1024 * 1024,
        caption_font_px=16,
        max_image_bytes=64 * 1024 * 1024, max_image_dimension=4096, max_unshown_images=8,
    )


def test_limits_from_the_visual_config_match_the_defaults():
    assert DrawingLimits.from_visual_config(VisualConfig()) == DrawingLimits()


def test_limits_shared_defaults_agree_with_visual_config_types_and_values():
    from dataclasses import fields
    vc = {f.name: f.default for f in fields(VisualConfig)}
    dl = {f.name: f.default for f in fields(DrawingLimits)}
    shared = [name for name in dl if name in vc]
    assert len(shared) == 27
    for name in shared:
        assert dl[name] == vc[name] and type(dl[name]) is type(vc[name]), name


def test_limits_read_each_name_off_the_config_object():
    cfg = types.SimpleNamespace(
        max_drawings_per_owner=7, max_items_per_command=8, max_captions=2,
        max_label_chars=9, max_caption_chars=10, outside_default_lifetime_sec=11.0,
        fade_in_ms=130, fade_out_ms=260, pulse_period_ms=1300, pulse_amount=0.2,
        glow_radius=15, draw_on_ms=600, colour_to_ms=450, max_animating=5,
        max_note_chars=100, max_note_lines=4, text_note_color="#FFFFFF",
        text_note_outline_max_chars=20, text_note_max_width=300, text_note_font_px=14,
        max_formulas_per_note=3, max_pinned_math_bytes=1024,
        caption_font_px=18,
        max_image_bytes=2048, max_image_dimension=1024, max_unshown_images=4,
    )
    assert DrawingLimits.from_visual_config(cfg) == DrawingLimits(
        7, 8, 2, 9, 10, 11.0, 130, 260, 1300, 0.2, 15, 600, 450, 5,
        100, 4, "#FFFFFF", 20, 300, 14, 3, 1024, 18,
        2048, 1024, 4,
    )


# -- S1: state lifecycles and transitions (Decision 4) -----------------------------------------

def test_state_lifecycle_create_entering_shown():
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (10, 20)))
    (d,) = store.drawings()
    assert d.state == "entering"
    assert d.leave_at is None

    # Before fade_in_ms (200ms): remains entering, tick is False
    clock.now += 0.199
    assert store.tick() is False
    assert store.drawings()[0].state == "entering"

    # At or after fade_in_ms: moves to shown, tick is True
    clock.now += 0.002
    assert store.tick() is True
    assert store.drawings()[0].state == "shown"


def test_state_leaving_paths():
    # 1. Expiry path
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (1, 1), duration=2.0))
    clock.now += 2.0
    assert store.tick() is True
    (d,) = store.drawings()
    assert d.state == "leaving"
    assert d.leave_at == 1002.0
    clock.now += 0.40  # fade_out_ms
    assert store.tick() is True
    assert store.drawings() == ()

    # 2. Replacement path
    store, clock = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    store.apply(markers(Owner.OUTSIDE, (2, 2), replace=True))
    d1, d2 = store.drawings()
    assert d1.state == "leaving" and d1.leave_at == 1000.0
    assert d2.state == "entering"
    clock.now += 0.40
    store.tick()
    assert [d.id for d in store.drawings()] == ["d2"]

    # 3. Owner clear path
    store, clock = make_store()
    store.apply(markers(Owner.MIDDLEMAN, (1, 1)))
    store.clear(Owner.MIDDLEMAN)
    (d,) = store.drawings()
    assert d.state == "leaving" and d.leave_at == 1000.0
    clock.now += 0.40
    store.tick()
    assert store.drawings() == ()

    # 4. Caption cap push-out path (decision 5: a pushed-out caption becomes leaving and fades)
    store, clock = make_store(max_captions=1)
    store.apply(AddCaption(Owner.OUTSIDE, "first"))
    store.apply(AddCaption(Owner.OUTSIDE, "second"))
    d1, d2 = store.drawings()
    assert d1.state == "leaving" and d1.leave_at == 1000.0
    assert d2.state == "entering"
    clock.now += 0.40
    store.tick()
    assert [d.id for d in store.drawings()] == ["d2"]

    # 5. Clear all path
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (1, 1)))
    store.clear_all()
    (d,) = store.drawings()
    assert d.state == "leaving" and d.leave_at == 1000.0
    clock.now += 0.40
    store.tick()
    assert store.drawings() == ()


def test_leaving_during_entering():
    store, clock = make_store()
    store.apply(markers(Owner.FRONTLINE, (1, 1)))
    assert store.drawings()[0].state == "entering"

    # Cleared while still entering (at t=1000.05, well before 1000.20)
    clock.now += 0.05
    store.clear(Owner.FRONTLINE)
    (d,) = store.drawings()
    assert d.state == "leaving"
    assert d.leave_at == 1000.05

    # Removed at leave_at + fade_out_ms
    clock.now += 0.40
    assert store.tick() is True
    assert store.drawings() == ()


def test_zero_ms_fade():
    store, clock = make_store(fade_in_ms=0, fade_out_ms=0)
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    assert store.drawings()[0].state == "entering"

    # Next tick immediately passes through to shown
    assert store.tick() is True
    assert store.drawings()[0].state == "shown"

    # Clear marks leaving
    store.clear(Owner.OUTSIDE)
    assert store.drawings()[0].state == "leaving"

    # Next tick immediately removes
    assert store.tick() is True
    assert store.drawings() == ()


def test_revision_bumps_on_state_transitions():
    store, clock = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1), duration=1.0))
    rev_after_add = store.revision

    # Entering -> shown transition bumps revision
    clock.now += 0.20
    assert store.tick() is True
    assert store.revision == rev_after_add + 1

    # No change: no bump
    assert store.tick() is False
    assert store.revision == rev_after_add + 1

    # Shown -> leaving transition on expiry bumps revision
    clock.now += 0.80
    assert store.tick() is True
    assert store.revision == rev_after_add + 2

    # Leaving -> removed transition bumps revision
    clock.now += 0.40
    assert store.tick() is True
    assert store.revision == rev_after_add + 3


# -- S1: captions with leaving (Decision 5) ----------------------------------------------------

def test_captions_leaving_slot_and_count():
    store, clock = make_store(max_captions=3)
    for text in ("c1", "c2", "c3"):
        clock.now += 1.0
        store.apply(AddCaption(Owner.FRONTLINE, text, 10.0))

    assert texts(store) == ["c3", "c2", "c1"]

    # 4th caption pushes oldest (c1) out into leaving state
    clock.now += 1.0
    store.apply(AddCaption(Owner.FRONTLINE, "c4", 10.0))

    # store.captions() returns only active (non-leaving) captions
    assert texts(store) == ["c4", "c3", "c2"]

    # All 4 are in drawings(), with c1 marked leaving
    all_caps = [d for d in store.drawings() if d.kind == "caption"]
    assert len(all_caps) == 4
    c1 = [d for d in all_caps if d.props["text"] == "c1"][0]
    assert c1.state == "leaving"

    # Leaving caption does not block new additions
    clock.now += 0.40
    store.tick()
    assert len([d for d in store.drawings() if d.kind == "caption"]) == 3


# -- F1: owner cap holds across leaving drawings and removals ---------------------------------

def test_owner_cap_flood_with_replace_leaves_at_most_cap_per_owner():
    store, clock = make_store(max_drawings_per_owner=50)
    for _ in range(16):
        store.apply(markers(Owner.OUTSIDE, *[(i, i) for i in range(50)], replace=True))
        assert len(of(store, Owner.OUTSIDE)) <= 50
        clock.now += 0.016
    assert len(of(store, Owner.OUTSIDE)) == 50


def test_owner_cap_leaving_drawings_go_first_then_oldest_live():
    store, clock = make_store(max_drawings_per_owner=3)
    # Add 2 markers
    store.apply(markers(Owner.OUTSIDE, (1, 1), (2, 2), replace=False))
    # Replace with 1 marker: (1, 1) and (2, 2) become leaving, (3, 3) enters. Total 3 <= 3
    store.apply(markers(Owner.OUTSIDE, (3, 3), replace=True))
    drawings = of(store, Owner.OUTSIDE)
    assert len(drawings) == 3
    assert [d.id for d in drawings if d.state == "leaving"] == ["d1", "d2"]
    assert [d.id for d in drawings if d.state != "leaving"] == ["d3"]

    # Now add (4, 4) with replace=False. Total would be 4 > cap 3.
    # Leaving drawings go first! Oldest leaving is d1.
    store.apply(markers(Owner.OUTSIDE, (4, 4), replace=False))
    drawings = of(store, Owner.OUTSIDE)
    assert len(drawings) == 3
    # d1 was removed outright; d2 is still leaving; d3, d4 are live
    assert [d.id for d in drawings] == ["d2", "d3", "d4"]
    assert drawings[0].id == "d2" and drawings[0].state == "leaving"

    # Now add (5, 5) with replace=False. Total would be 4 > cap 3.
    # Next leaving drawing is d2.
    store.apply(markers(Owner.OUTSIDE, (5, 5), replace=False))
    drawings = of(store, Owner.OUTSIDE)
    assert len(drawings) == 3
    # d2 was removed outright; no leaving drawings remain; d3, d4, d5 are live
    assert [d.id for d in drawings] == ["d3", "d4", "d5"]
    assert all(d.state != "leaving" for d in drawings)

    # Now add (6, 6) with replace=False. With NO leaving drawings present,
    # oldest live one (d3) is removed outright (gone from drawings(), never leaving)!
    store.apply(markers(Owner.OUTSIDE, (6, 6), replace=False))
    drawings = of(store, Owner.OUTSIDE)
    assert len(drawings) == 3
    assert [d.id for d in drawings] == ["d4", "d5", "d6"]
    assert "d3" not in [d.id for d in store.drawings()]
    assert all(d.state != "leaving" for d in drawings)


def test_owner_cap_replacing_under_cap_still_fades_old():
    store, clock = make_store(max_drawings_per_owner=50)
    store.apply(markers(Owner.OUTSIDE, (1, 1), (2, 2), (3, 3)))
    assert len(of(store, Owner.OUTSIDE)) == 3
    # Replace 3 with 3: total 6 <= 50, so the 3 old markers become leaving and fade
    store.apply(markers(Owner.OUTSIDE, (4, 4), (5, 5), (6, 6), replace=True))
    drawings = of(store, Owner.OUTSIDE)
    assert len(drawings) == 6
    leaving = [d for d in drawings if d.state == "leaving"]
    live = [d for d in drawings if d.state != "leaving"]
    assert len(leaving) == 3 and [d.id for d in leaving] == ["d1", "d2", "d3"]
    assert len(live) == 3 and [d.id for d in live] == ["d4", "d5", "d6"]
    # After fade_out_ms (0.40s), tick removes leaving
    clock.now += 0.40
    store.tick()
    assert len(of(store, Owner.OUTSIDE)) == 3
    assert [d.id for d in of(store, Owner.OUTSIDE)] == ["d4", "d5", "d6"]


def test_owner_cap_does_not_touch_another_owner_at_cap():
    store, clock = make_store(max_drawings_per_owner=50)
    # FRONTLINE at its cap of 50
    store.apply(markers(Owner.FRONTLINE, *[(i, i) for i in range(50)], replace=False))
    assert len(of(store, Owner.FRONTLINE)) == 50

    # OUTSIDE floods with 16 replacing commands of 50
    for _ in range(16):
        store.apply(markers(Owner.OUTSIDE, *[(i, i) for i in range(50)], replace=True))
        clock.now += 0.016

    assert len(of(store, Owner.OUTSIDE)) == 50
    assert len(of(store, Owner.FRONTLINE)) == 50
    assert len(store.drawings()) == 100


# -- S1: animating cap (Decision 6) ------------------------------------------------------------

def test_animating_cap_newest_eight_pulse_across_owners():
    store, clock = make_store(max_animating=8)
    pulse_eff = (Effect(EFFECT_PULSE, types.MappingProxyType({"period_ms": 1200, "amount": 0.15})),)

    # Add 5 pulsing markers from FRONTLINE
    store.apply(PutItems(Owner.FRONTLINE, "marker", tuple(({"x": i, "y": i}, {}) for i in range(5)), effects=pulse_eff))
    # Add 5 pulsing markers from OUTSIDE
    store.apply(PutItems(Owner.OUTSIDE, "marker", tuple(({"x": i + 5, "y": i + 5}, {}) for i in range(5)), replace=False, effects=pulse_eff))

    drawings = store.drawings()
    assert len(drawings) == 10
    # The 8 newest by z (d3 through d10) have animate == True
    # The 2 oldest by z (d1 and d2) have animate == False
    animating_ids = [d.id for d in drawings if d.animate]
    assert len(animating_ids) == 8
    assert animating_ids == [f"d{i}" for i in range(3, 11)]
    assert not drawings[0].animate  # d1
    assert not drawings[1].animate  # d2


def test_animating_cap_leaving_frees_slot_and_bumps_revision():
    store, clock = make_store(max_animating=8)
    pulse_eff = (Effect(EFFECT_PULSE, types.MappingProxyType({"period_ms": 1200, "amount": 0.15})),)

    # Add 9 pulsing markers
    store.apply(PutItems(Owner.OUTSIDE, "marker", tuple(({"x": i, "y": i}, {}) for i in range(9)), effects=pulse_eff))
    drawings = store.drawings()
    assert not drawings[0].animate  # d1 oldest is off
    assert all(d.animate for d in drawings[1:])  # d2..d9 are on

    rev_before = store.revision
    # The newest marker (d9) is cleared -> becomes leaving
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 99, "y": 99}, {}),), replace=True, effects=pulse_eff))
    # Old ones (d1..d9) are marked leaving; d10 is the single new item
    # Among remaining non-leaving items (d10), animate is True
    d10 = [d for d in store.drawings() if d.id == "d10"][0]
    assert d10.animate is True
    # All leaving items have animate == False
    assert all(not d.animate for d in store.drawings() if d.state == "leaving")


def test_animating_flag_false_without_pulse():
    store, _ = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    (d,) = store.drawings()
    assert d.animate is False


# -- S1: effect parsing and resolution (Decision 2) -------------------------------------------

def test_effect_parsing_defaults_and_clamping():
    # Clamping out-of-range values
    effects = parse_effects([
        {"type": "fade", "in_ms": 5000, "out_ms": -50},
        {"type": "pulse", "period_ms": 100, "amount": 0.9},
        {"type": "glow", "radius": 100},
        {"type": "draw_on", "duration_ms": 10},
        {"type": "colour_to", "colour": "#fff", "duration_ms": 9999},
    ])
    eff_by_kind = {e.kind: e.params for e in effects}
    assert eff_by_kind["fade"]["in_ms"] == 2000
    assert eff_by_kind["fade"]["out_ms"] == 0
    assert eff_by_kind["pulse"]["period_ms"] == 300
    assert eff_by_kind["pulse"]["amount"] == 0.5
    assert eff_by_kind["glow"]["radius"] == 40
    assert eff_by_kind["draw_on"]["duration_ms"] == 50
    assert eff_by_kind["colour_to"]["duration_ms"] == 5000


def test_effect_parsing_drops_invalid_params_and_keeps_only_explicit():
    effects = parse_effects([
        {"type": "pulse", "period_ms": "slow", "amount": None},
        {"type": "glow", "radius": [10]},
    ])
    eff_by_kind = {e.kind: e.params for e in effects}
    assert eff_by_kind["pulse"] == {}
    assert eff_by_kind["glow"] == {}


def test_effect_defaults_come_from_store_limits_f3():
    # A store built with custom limits resolves missing params from limits
    store, _ = make_store(pulse_period_ms=900, draw_on_ms=700)
    raw_effects = parse_effects(["pulse", "draw_on"])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 1, "y": 1}, {}),), effects=raw_effects))
    marker = store.drawings()[0]
    pulse_eff = [e for e in marker.effects if e.kind == "pulse"][0]
    draw_on_eff = [e for e in marker.effects if e.kind == "draw_on"][0]
    assert pulse_eff.params["period_ms"] == 900
    assert draw_on_eff.params["duration_ms"] == 700

    # An explicit period_ms still wins over limits
    raw_with_explicit = parse_effects([{"type": "pulse", "period_ms": 1500}])
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 2, "y": 2}, {}),), replace=True, effects=raw_with_explicit))
    marker2 = [d for d in store.drawings() if d.state != "leaving"][0]
    pulse_eff2 = [e for e in marker2.effects if e.kind == "pulse"][0]
    assert pulse_eff2.params["period_ms"] == 1500


def test_effect_parsing_clamps_large_ints_f2():
    eff_pos = parse_effects([{"type": "pulse", "period_ms": 10**400}])[0]
    assert eff_pos.params["period_ms"] == 5000

    eff_neg = parse_effects([{"type": "pulse", "period_ms": -(10**400)}])[0]
    assert eff_neg.params["period_ms"] == 300


def test_effect_parsing_bad_item_drops_only_itself():
    class BrokenDict(dict):
        def get(self, key, default=None):
            raise RuntimeError("broken item")

    effects = parse_effects([BrokenDict(), "glow"])
    assert len(effects) == 1
    assert effects[0].kind == "glow"


def test_effect_resolution_applies_to_kinds():
    store, _ = make_store()
    raw_effects = parse_effects([
        "pulse",
        {"type": "glow", "radius": 15},
        {"type": "draw_on", "duration_ms": 300},
        {"type": "colour_to", "colour": "#f00"},
    ])

    # Caption: only fade and colour_to apply; pulse, glow, draw_on are dropped
    store.apply(AddCaption(Owner.FRONTLINE, "test", effects=raw_effects))
    cap = store.drawings()[0]
    cap_kinds = [e.kind for e in cap.effects]
    assert cap_kinds == ["fade", "colour_to"]

    # Marker: fade, pulse, glow, draw_on, colour_to all apply
    store.apply(PutItems(Owner.FRONTLINE, "marker", (({"x": 1, "y": 1}, {"color": "#10B981"}),), effects=raw_effects))
    marker = [d for d in store.drawings() if d.kind == "marker"][0]
    marker_kinds = [e.kind for e in marker.effects]
    assert marker_kinds == ["fade", "pulse", "glow", "draw_on", "colour_to"]
    # Glow colour is omitted when not given (follows drawing colour in QML)
    glow_eff = [e for e in marker.effects if e.kind == "glow"][0]
    assert "colour" not in glow_eff.params

    # Glow with explicit colour keeps it
    store.apply(PutItems(Owner.FRONTLINE, "marker", (({"x": 2, "y": 2}, {}),),
                         effects=parse_effects([{"type": "glow", "colour": "#00ff00"}])))
    m_with_glow = [d for d in store.drawings() if d.kind == "marker"][-1]
    g_eff = [e for e in m_with_glow.effects if e.kind == "glow"][0]
    assert g_eff.params["colour"] == "#00ff00"


def test_effect_resolution_duplicates_and_cap_at_five():
    store, _ = make_store()
    # Duplicate kinds: last one wins
    raw_effects = parse_effects([
        {"type": "glow", "radius": 10},
        {"type": "glow", "radius": 25},
    ])
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    store.apply(PutItems(Owner.OUTSIDE, "marker", (({"x": 1, "y": 1}, {}),), effects=raw_effects))
    marker = [d for d in store.drawings() if d.kind == "marker"][-1]
    glows = [e for e in marker.effects if e.kind == "glow"]
    assert len(glows) == 1
    assert glows[0].params["radius"] == 25
    # Total effects never exceed 5
    assert len(marker.effects) <= 5


def test_effect_resolution_colour_to_without_colour_dropped():
    effects = parse_effects([{"type": "colour_to", "duration_ms": 200}])
    assert effects == ()


def test_parse_effects_never_raises():
    for bad in [None, 123, True, [None, "unknown", 456, {"no_type": 1}, {"type": 999}]]:
        res = parse_effects(bad)
        assert isinstance(res, tuple)


# -- A4a: text notes in the store (Decisions 2, 3, 4) ------------------------------------------

def test_text_note_geometry_props_and_paint_order():
    store, _ = make_store(rect=(100, 100, 800, 600))
    store.apply(AddCaption(Owner.OUTSIDE, "Caption 1"))
    store.apply(AddText(Owner.OUTSIDE, 150, 250, "Note 1", color="#FFFFFF", style="plate"))
    store.apply(markers(Owner.OUTSIDE, (120, 120)))
    store.apply(highlights(Owner.OUTSIDE, (110, 110, 50, 50)))

    drawings = store.drawings()
    # Paint order: highlights (0), markers (1), text (2), captions (3)
    kinds = [d.kind for d in drawings]
    assert kinds == [KIND_HIGHLIGHT, KIND_MARKER, KIND_TEXT, KIND_CAPTION]

    note = next(d for d in drawings if d.kind == KIND_TEXT)
    # Local point: 150 - 100 = 50, 250 - 100 = 150
    assert note.geometry == {"x": 50.0, "y": 150.0}
    assert note.props["text"] == "Note 1"
    assert note.props["color"] == "#FFFFFF"
    assert note.props["style"] == "plate"


def test_text_note_cut_max_note_chars_and_logged_once(caplog):
    store, _ = make_store(max_note_chars=10)
    with caplog.at_level(logging.WARNING):
        store.apply(AddText(Owner.FRONTLINE, 10, 10, "A" * 15))
        store.apply(AddText(Owner.FRONTLINE, 20, 20, "B" * 15))
    notes = [d for d in store.drawings() if d.kind == KIND_TEXT]
    assert len(notes) == 2
    assert notes[0].props["text"] == "A" * 9 + "…"
    assert notes[1].props["text"] == "B" * 9 + "…"
    # Logged once per owner
    records = [r for r in caplog.records if "max_note_chars" in r.message]
    assert len(records) == 1


def test_text_note_lines_rule_and_logged_once(caplog):
    store, _ = make_store(max_note_lines=3)
    multiline = "line1\r\nline2\nline3\nline4\nline5"
    with caplog.at_level(logging.WARNING):
        store.apply(AddText(Owner.OUTSIDE, 0, 0, multiline))
        store.apply(AddText(Owner.OUTSIDE, 0, 0, "a\nb\nc\nd"))
    notes = [d for d in store.drawings() if d.kind == KIND_TEXT]
    # Excess lines joined into line 3 with space
    assert notes[0].props["text"] == "line1\nline2\nline3 line4 line5"
    assert notes[1].props["text"] == "a\nb\nc d"
    records = [r for r in caplog.records if "max_note_lines" in r.message]
    assert len(records) == 1


def test_text_note_style_cleaning():
    store, _ = make_store()
    store.apply(AddText(Owner.OUTSIDE, 0, 0, "t1", style="outline"))
    store.apply(AddText(Owner.OUTSIDE, 0, 0, "t2", style="plate"))
    store.apply(AddText(Owner.OUTSIDE, 0, 0, "t3", style="auto"))
    store.apply(AddText(Owner.OUTSIDE, 0, 0, "t4", style="invalid_style"))
    notes = [d for d in store.drawings() if d.kind == KIND_TEXT]
    assert [d.props["style"] for d in notes] == ["outline", "plate", "auto", "auto"]


def test_text_note_default_accumulates_and_replace_marks_leaving():
    store, clock = make_store()
    # Default replace=False: notes accumulate
    store.apply(AddText(Owner.MIDDLEMAN, 10, 10, "Note A"))
    store.apply(AddText(Owner.MIDDLEMAN, 20, 20, "Note B"))
    active = [d for d in store.drawings() if d.kind == KIND_TEXT and d.state != "leaving"]
    assert len(active) == 2

    # replace=True: previous notes of that owner marked leaving
    store.apply(AddText(Owner.MIDDLEMAN, 30, 30, "Note C", replace=True))
    leaving = [d for d in store.drawings() if d.kind == KIND_TEXT and d.state == "leaving"]
    live = [d for d in store.drawings() if d.kind == KIND_TEXT and d.state != "leaving"]
    assert len(leaving) == 2
    assert len(live) == 1
    assert live[0].props["text"] == "Note C"


def test_text_note_lifetimes():
    store, clock = make_store()
    # Outside without positive duration: 30s default
    store.apply(AddText(Owner.OUTSIDE, 0, 0, "outside_default"))
    # Outside with positive duration: duration
    store.apply(AddText(Owner.OUTSIDE, 0, 0, "outside_5s", duration=5.0))
    # Frontline without duration: None (until cleared)
    store.apply(AddText(Owner.FRONTLINE, 0, 0, "frontline_indefinite"))
    # Frontline with duration: duration
    store.apply(AddText(Owner.FRONTLINE, 0, 0, "frontline_10s", duration=10.0))

    notes = {d.props["text"]: d for d in store.drawings() if d.kind == KIND_TEXT}
    assert notes["outside_default"].expires_at == 1000.0 + 30.0
    assert notes["outside_5s"].expires_at == 1000.0 + 5.0
    assert notes["frontline_indefinite"].expires_at is None
    assert notes["frontline_10s"].expires_at == 1000.0 + 10.0


def test_text_note_counts_toward_owner_cap_and_caption_band_ignores_them():
    store, _ = make_store(max_drawings_per_owner=2, max_captions=1)
    # Add caption and text note for OUTSIDE
    store.apply(AddCaption(Owner.OUTSIDE, "Cap 1"))
    store.apply(AddText(Owner.OUTSIDE, 0, 0, "Note 1"))
    assert len(store.drawings()) == 2
    assert len(store.captions()) == 1

    # Adding another text note exceeds max_drawings_per_owner (2): oldest drawing (Cap 1) removed
    store.apply(AddText(Owner.OUTSIDE, 10, 10, "Note 2"))
    drawings = store.drawings()
    assert len(drawings) == 2
    assert [d.kind for d in drawings] == [KIND_TEXT, KIND_TEXT]
    # Captions band is unaffected / ignores text notes
    assert store.captions() == ()


def test_text_note_effects_fade_only():
    store, _ = make_store()
    raw_effs = [
        {"type": "pulse", "period_ms": 1000},
        {"type": "glow", "radius": 20},
        {"type": "draw_on", "duration_ms": 500},
        {"type": "colour_to", "colour": "#FF0000"},
        {"type": "fade", "in_ms": 150, "out_ms": 350},
    ]
    store.apply(AddText(Owner.FRONTLINE, 0, 0, "Only fade", effects=parse_effects(raw_effs)))
    (note,) = [d for d in store.drawings() if d.kind == KIND_TEXT]
    # Only fade survived
    eff_kinds = [e.kind for e in note.effects]
    assert eff_kinds == [EFFECT_FADE]
    assert note.effects[0].params["in_ms"] == 150
    assert note.effects[0].params["out_ms"] == 350




# -- A4b: images and groups in the store (Decisions 2, 3, 4, 5) --------------------------------

def test_image_id_pattern_and_fit_and_clamping():
    store, _ = make_store(rect=(100, 100, 800, 600))

    # 1. Valid image id accepted
    rev_before = store.revision
    store.apply(PutImage(Owner.OUTSIDE, 150, 150, 200, 100, "fig-0123456789abcdef", fit="contain"))
    assert store.revision == rev_before + 1
    imgs = [d for d in store.drawings() if d.kind == KIND_IMAGE]
    assert len(imgs) == 1
    assert imgs[0].props["image_id"] == "fig-0123456789abcdef"
    assert imgs[0].props["fit"] == "contain"
    assert imgs[0].geometry == {"x": 50.0, "y": 50.0, "w": 200.0, "h": 100.0}

    # 2. Invalid image id rejected (no op)
    rev_before = store.revision
    store.apply(PutImage(Owner.OUTSIDE, 150, 150, 200, 100, "not-a-fig-id"))
    store.apply(PutImage(Owner.OUTSIDE, 150, 150, 200, 100, "fig-123"))
    store.apply(PutImage(Owner.OUTSIDE, 150, 150, 200, 100, "fig-0123456789ABCDEF"))  # uppercase hex rejected
    assert store.revision == rev_before
    assert len([d for d in store.drawings() if d.kind == KIND_IMAGE]) == 1

    # 3. Fit: "stretch" and invalid fit fallback to "contain"
    store.apply(PutImage(Owner.OUTSIDE, 200, 200, 100, 100, "fig-abcdef0123456789", fit="stretch"))
    imgs = [d for d in store.drawings() if d.kind == KIND_IMAGE]
    assert imgs[1].props["fit"] == "stretch"

    store.apply(PutImage(Owner.OUTSIDE, 200, 200, 100, 100, "fig-1111222233334444", fit="invalid_fit"))
    imgs = [d for d in store.drawings() if d.kind == KIND_IMAGE]
    assert imgs[2].props["fit"] == "contain"

    # 4. Geometry clamping: outside layer bounds clamped to layer size
    store.apply(PutImage(Owner.OUTSIDE, 0, 0, 2000, 2000, "fig-5555666677778888"))
    img_clamped = [d for d in store.drawings() if d.kind == KIND_IMAGE][-1]
    assert img_clamped.geometry["x"] == 0.0
    assert img_clamped.geometry["y"] == 0.0
    assert img_clamped.geometry["w"] == 800.0
    assert img_clamped.geometry["h"] == 600.0


def test_image_replace_and_accumulate():
    store, _ = make_store()

    # Accumulate by default (replace=False)
    store.apply(PutImage(Owner.FRONTLINE, 10, 10, 100, 100, "fig-0000000000000001", replace=False))
    store.apply(PutImage(Owner.FRONTLINE, 20, 20, 100, 100, "fig-0000000000000002", replace=False))
    assert len([d for d in store.drawings() if d.kind == KIND_IMAGE and d.state != "leaving"]) == 2

    # Replace=True replaces existing images of that owner
    store.apply(PutImage(Owner.FRONTLINE, 30, 30, 100, 100, "fig-0000000000000003", replace=True))
    active = [d for d in store.drawings() if d.kind == KIND_IMAGE and d.state != "leaving"]
    assert len(active) == 1
    assert active[0].props["image_id"] == "fig-0000000000000003"


def test_image_lifetimes_and_fade_only_effects():
    clock = FakeClock(1000.0)
    store, _ = make_store(clock=clock)

    # Outside default lifetime: 30s
    store.apply(PutImage(Owner.OUTSIDE, 10, 10, 100, 100, "fig-0000000000000001"))
    img_out = store.drawings()[0]
    assert img_out.expires_at == 1030.0

    # Non-outside without duration lives until cleared
    store.apply(PutImage(Owner.FRONTLINE, 10, 10, 100, 100, "fig-0000000000000002", duration=None))
    img_fl = store.drawings()[1]
    assert img_fl.expires_at is None

    # Explicit duration
    store.apply(PutImage(Owner.FRONTLINE, 10, 10, 100, 100, "fig-0000000000000003", duration=5.0))
    img_dur = store.drawings()[2]
    assert img_dur.expires_at == 1005.0

    # Effects: fade only (others dropped)
    raw_effs = parse_effects(["pulse", "glow", {"type": "fade", "in_ms": 150}])
    store.apply(PutImage(Owner.OUTSIDE, 10, 10, 100, 100, "fig-0000000000000004", effects=raw_effs))
    img_eff = store.drawings()[3]
    eff_kinds = [e.kind for e in img_eff.effects]
    assert eff_kinds == [EFFECT_FADE]
    assert img_eff.effects[0].params["in_ms"] == 150


def test_group_kind_children_mapping_and_clamping():
    store, _ = make_store(rect=(0, 0, 1920, 1080))
    # Translate by (+100, +200) and scale 2x
    trans = Transform.affine(2.0, 0.0, 0.0, 2.0, 100.0, 200.0)
    assert trans is not None

    children = (
        {"kind": "marker", "x": 10.0, "y": 20.0, "label": "M1", "color": "#10B981"},
        {"kind": "text", "x": 30.0, "y": 40.0, "text": "Note text", "color": "#FFFFFF", "style": "plate"},
        {"kind": "highlight", "x": 50.0, "y": 50.0, "w": 40.0, "h": 30.0, "label": "H1", "color": "#38BDF8"},
        {"kind": "image", "x": 10.0, "y": 10.0, "w": 100.0, "h": 80.0, "image_id": "fig-0123456789abcdef", "fit": "contain"},
    )
    store.apply(PutGroup(Owner.OUTSIDE, trans, children))

    drawings = store.drawings()
    # Group drawing exists with matrix props
    group = next(d for d in drawings if d.kind == KIND_GROUP)
    assert group.props["matrix"] == list(trans.matrix)
    assert group.geometry == {}

    # Marker child: mapped point (2*10+100, 2*20+200) = (120, 240)
    marker = next(d for d in drawings if d.kind == KIND_MARKER and d.parent == group.id)
    assert marker.geometry == {"x": 120.0, "y": 240.0}
    assert marker.props["label"] == "M1"

    # Text child: mapped point (2*30+100, 2*40+200) = (160, 280)
    text = next(d for d in drawings if d.kind == KIND_TEXT and d.parent == group.id)
    assert text.geometry == {"x": 160.0, "y": 280.0}
    assert text.props["text"] == "Note text"

    # Highlight child: becomes a quad in TL, TR, BR, BL order
    # TL: (50, 50) -> (200, 300)
    # TR: (90, 50) -> (280, 300)
    # BR: (90, 80) -> (280, 360)
    # BL: (50, 80) -> (200, 360)
    hl = next(d for d in drawings if d.kind == KIND_HIGHLIGHT and d.parent == group.id)
    assert hl.geometry["quad"] == [[200.0, 300.0], [280.0, 300.0], [280.0, 360.0], [200.0, 360.0]]
    assert hl.props["label"] == "H1"

    # Image child: unmapped rectangle (10, 10, 100, 80) plus "matrix" mapping to mapped quad
    img = next(d for d in drawings if d.kind == KIND_IMAGE and d.parent == group.id)
    assert img.geometry["x"] == 10.0
    assert img.geometry["y"] == 10.0
    assert img.geometry["w"] == 100.0
    assert img.geometry["h"] == 80.0
    assert "matrix" in img.geometry
    assert len(img.geometry["matrix"]) == 9


def test_group_image_child_out_of_bounds_dropped():
    store, _ = make_store(rect=(0, 0, 1000, 1000))
    # Transform that maps image far outside: > 1 layer size outside layer (e.g. x > 2000)
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 3000.0, 3000.0)
    assert trans is not None

    children = (
        {"kind": "image", "x": 0.0, "y": 0.0, "w": 100.0, "h": 100.0, "image_id": "fig-0123456789abcdef"},
    )
    store.apply(PutGroup(Owner.OUTSIDE, trans, children))
    # Image child was dropped because mapped corners are > 1 layer size outside
    imgs = [d for d in store.drawings() if d.kind == KIND_IMAGE]
    assert len(imgs) == 0


def test_group_nested_groups_and_bad_children_dropped():
    store, _ = make_store()
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    assert trans is not None

    children = (
        {"kind": "group", "children": []},  # nested group -> dropped
        {"kind": "marker"},  # missing coords -> dropped
        {"kind": "image", "x": 10, "y": 10, "w": 50, "h": 50, "image_id": "bad-id"},  # bad id -> dropped
        {"kind": "marker", "x": 50.0, "y": 50.0, "label": "valid"},  # valid child
    )
    store.apply(PutGroup(Owner.OUTSIDE, trans, children))

    drawings = store.drawings()
    # Exactly one group drawing and one marker child
    assert len(drawings) == 2
    assert drawings[0].kind == KIND_GROUP or drawings[1].kind == KIND_GROUP
    marker = next(d for d in drawings if d.kind == KIND_MARKER)
    assert marker.props["label"] == "valid"


def test_group_max_children_cap_and_logged_once():
    # G1: group children capped at min(max_drawings_per_owner - 1, max_items_per_command)
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    assert trans is not None

    # 1. A group of 49 children on an empty owner keeps all 50 drawings (1 group + 49 children)
    store, _ = make_store()
    children_49 = tuple({"kind": "marker", "x": float(i), "y": float(i)} for i in range(49))
    store.apply(PutGroup(Owner.OUTSIDE, trans, children_49))
    drawings = [d for d in store.drawings() if d.owner == Owner.OUTSIDE]
    assert len(drawings) == 50
    assert len([d for d in drawings if d.kind == KIND_GROUP]) == 1
    assert len([d for d in drawings if d.kind == KIND_MARKER]) == 49

    # 2. A group asked for 60 children keeps 49 and logs once
    store2, _ = make_store()
    children_60 = tuple({"kind": "marker", "x": float(i), "y": float(i)} for i in range(60))
    store2.apply(PutGroup(Owner.OUTSIDE, trans, children_60))
    drawings2 = [d for d in store2.drawings() if d.owner == Owner.OUTSIDE]
    assert len(drawings2) == 50
    assert len([d for d in drawings2 if d.kind == KIND_MARKER]) == 49
    assert ("max_drawings_per_owner", Owner.OUTSIDE) in store2._logged

    # 3. An owner with 45 markers sending a group of 10 keeps the whole new group and removes the oldest markers
    store3, _ = make_store()
    store3.apply(PutItems(Owner.FRONTLINE, KIND_MARKER, tuple(({"x": float(i), "y": float(i)}, {}) for i in range(45)), replace=False))
    assert len([d for d in store3.drawings() if d.owner == Owner.FRONTLINE]) == 45
    children_10 = tuple({"kind": "marker", "x": float(100 + i), "y": float(100 + i)} for i in range(10))
    store3.apply(PutGroup(Owner.FRONTLINE, trans, children_10, replace=False))
    fl_drawings = [d for d in store3.drawings() if d.owner == Owner.FRONTLINE]
    assert len(fl_drawings) == 50
    group_d = next(d for d in fl_drawings if d.kind == KIND_GROUP)
    group_kids = [d for d in fl_drawings if d.parent == group_d.id]
    assert len(group_kids) == 10
    old_markers = [d for d in fl_drawings if d.parent is None and d.kind == KIND_MARKER]
    assert len(old_markers) == 39

    # 4. An owner whose oldest drawing is a group of 30, sending a group of 30,
    # keeps the new group whole and removes the old one with all its children.
    store4, _ = make_store()
    children_30_a = tuple({"kind": "marker", "x": float(i), "y": float(i)} for i in range(30))
    store4.apply(PutGroup(Owner.FRONTLINE, trans, children_30_a, replace=False))
    assert len([d for d in store4.drawings() if d.owner == Owner.FRONTLINE]) == 31

    children_30_b = tuple({"kind": "marker", "x": float(100 + i), "y": float(100 + i)} for i in range(30))
    store4.apply(PutGroup(Owner.FRONTLINE, trans, children_30_b, replace=False))
    fl4_drawings = [d for d in store4.drawings() if d.owner == Owner.FRONTLINE]
    assert len(fl4_drawings) == 31
    new_group_d = next(d for d in fl4_drawings if d.kind == KIND_GROUP)
    new_kids = [d for d in fl4_drawings if d.parent == new_group_d.id]
    assert len(new_kids) == 30
    assert any(d.geometry["x"] >= 100 for d in new_kids)


def test_empty_or_all_invalid_children_group_is_no_op():
    # G2: group with no valid child after cleaning is no op (no drawing, no revision bump, clear_existing no op)
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    assert trans is not None

    store, _ = make_store()
    rev_before = store.revision

    # 1. children: [] gives no drawing and no revision bump
    store.apply(PutGroup(Owner.OUTSIDE, trans, ()))
    assert store.revision == rev_before
    assert len(store.drawings()) == 0

    # 2. all children invalid gives no drawing and no revision bump
    bad_children = (
        {"kind": "marker"},  # missing x/y
        {"kind": "image", "x": 10, "y": 10, "w": 50, "h": 50, "image_id": "not-a-fig"},
    )
    store.apply(PutGroup(Owner.OUTSIDE, trans, bad_children))
    assert store.revision == rev_before
    assert len(store.drawings()) == 0

    # 3. all children nested groups gives no drawing and no revision bump
    nested_groups = (
        {"kind": "group", "children": []},
        {"kind": "group", "children": [{"kind": "marker", "x": 1, "y": 1}]},
    )
    store.apply(PutGroup(Owner.OUTSIDE, trans, nested_groups))
    assert store.revision == rev_before
    assert len(store.drawings()) == 0

    # 4. clear_existing=True with no valid children does nothing (nothing replaced)
    store.apply(PutItems(Owner.OUTSIDE, KIND_MARKER, (({"x": 10, "y": 10}, {}),), replace=False))
    rev_after_marker = store.revision
    assert len(store.drawings()) == 1

    store.apply(PutGroup(Owner.OUTSIDE, trans, (), replace=True))
    assert store.revision == rev_after_marker
    active = [d for d in store.drawings() if d.state != "leaving"]
    assert len(active) == 1


def test_group_bad_transform_no_op():
    store, _ = make_store()
    rev_before = store.revision
    # None transform
    store.apply(PutGroup(Owner.OUTSIDE, None, ({"kind": "marker", "x": 10, "y": 10},)))
    assert store.revision == rev_before
    assert len(store.drawings()) == 0


def test_group_replace_owner_clear_expiry_and_clear_all():
    clock = FakeClock(1000.0)
    store, _ = make_store(clock=clock)
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    # 1. Add group with 2 children
    store.apply(PutGroup(Owner.FRONTLINE, trans, (
        {"kind": "marker", "x": 10, "y": 10},
        {"kind": "highlight", "x": 20, "y": 20, "w": 50, "h": 50},
    ), duration=10.0))
    assert len([d for d in store.drawings() if d.state != "leaving"]) == 3

    # 2. Expiry takes group and children together
    clock.now += 10.0
    store.tick()
    # All 3 transition to leaving together
    assert len([d for d in store.drawings() if d.state == "leaving"]) == 3
    # Advance past fade-out (0.4s)
    clock.now += 0.5
    store.tick()
    assert len(store.drawings()) == 0

    # 3. Replace=True replaces existing groups of that owner with their children
    store.apply(PutGroup(Owner.FRONTLINE, trans, ({"kind": "marker", "x": 10, "y": 10},)))
    assert len([d for d in store.drawings() if d.state != "leaving"]) == 2
    store.apply(PutGroup(Owner.FRONTLINE, trans, ({"kind": "marker", "x": 30, "y": 30},), replace=True))
    # The old group and child are leaving; the new group and child are entering/shown
    leaving = [d for d in store.drawings() if d.state == "leaving"]
    active = [d for d in store.drawings() if d.state != "leaving"]
    assert len(leaving) == 2
    assert len(active) == 2

    # 4. clear(owner) takes group and children together
    store.clear(Owner.FRONTLINE)
    assert len([d for d in store.drawings() if d.state != "leaving"]) == 0

    # 5. clear_all() takes group and children together
    clock.now += 1.0
    store.tick()
    store.apply(PutGroup(Owner.OUTSIDE, trans, ({"kind": "marker", "x": 50, "y": 50},)))
    assert len([d for d in store.drawings() if d.state != "leaving"]) == 2
    store.clear_all()
    assert len([d for d in store.drawings() if d.state != "leaving"]) == 0


def test_group_owner_cap_removes_group_with_all_children():
    # Owner cap = 4. Group has 1 group drawing + 3 children = 4 drawings.
    store, _ = make_store(max_drawings_per_owner=4)
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    # Put a group with 3 children -> 4 drawings total for FRONTLINE
    store.apply(PutGroup(Owner.FRONTLINE, trans, (
        {"kind": "marker", "x": 10, "y": 10},
        {"kind": "marker", "x": 20, "y": 20},
        {"kind": "marker", "x": 30, "y": 30},
    )))
    assert len([d for d in store.drawings() if d.owner == Owner.FRONTLINE]) == 4

    # Now add a standalone marker for FRONTLINE -> exceeds cap (5 > 4).
    # Under F1's rule, the group is oldest. Removing the group removes all 3 children too!
    store.apply(PutItems(Owner.FRONTLINE, KIND_MARKER, (({"x": 100, "y": 100}, {}),), replace=False))
    fl_drawings = [d for d in store.drawings() if d.owner == Owner.FRONTLINE]
    # The old group and its 3 children were evicted together; only the new standalone marker remains!
    assert len(fl_drawings) == 1
    assert fl_drawings[0].kind == KIND_MARKER
    assert fl_drawings[0].parent is None

# -- no Qt -------------------------------------------------------------------------------------

@pytest.mark.medium
def test_importing_the_model_loads_no_qt():
    code = ("import sys; import src.overlay.drawing.model; "
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('PyQt6', 'PyQt5', 'PySide6', 'PySide2')); "
            "print(bad); sys.exit(1 if bad else 0)")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_fig_id_with_a_trailing_newline_is_refused_as_an_image_and_a_group_child():
    store, _ = make_store(rect=(0, 0, 1000, 1000))
    bad_id = "fig-0123456789abcdef\n"
    store.apply(PutImage(Owner.OUTSIDE, 150, 150, 200, 100, bad_id))
    assert not [d for d in store.drawings() if d.kind == KIND_IMAGE]
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "image", "x": 10.0, "y": 10.0, "w": 100.0, "h": 80.0, "image_id": bad_id},
    )))
    assert not [d for d in store.drawings() if d.kind == KIND_IMAGE]


def test_group_marker_behind_the_vanishing_line_is_dropped():
    store, _ = make_store(rect=(0, 0, 1000, 1000))
    trans = Transform(1, 0, -0.01, 0, 1, 0, 0, 0, 1.0)  # w = 1 - 0.01 * x, zero at x = 100
    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "marker", "x": 50.0, "y": 10.0, "label": "front"},
        {"kind": "marker", "x": 300.0, "y": 10.0, "label": "behind"},
    )))
    labels = [d.props["label"] for d in store.drawings() if d.kind == KIND_MARKER]
    assert labels == ["front"]


def test_put_group_children_with_non_string_label_and_colour_are_cleaned_to_empty_strings():
    store, _ = make_store(rect=(0, 0, 1000, 1000))
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "marker", "x": 10.0, "y": 10.0, "label": {"a": 1}, "color": ["#fff"]},
        {"kind": "highlight", "x": 20.0, "y": 20.0, "w": 30.0, "h": 30.0, "label": ["x"], "color": {"r": 1}},
        {"kind": "text", "x": 5.0, "y": 5.0, "text": "note", "color": ["#fff"]},
    )))
    drawings = store.drawings()
    marker = next(d for d in drawings if d.kind == KIND_MARKER)
    highlight = next(d for d in drawings if d.kind == KIND_HIGHLIGHT)
    text = next(d for d in drawings if d.kind == KIND_TEXT)
    assert marker.props["label"] == "" and marker.props["color"] == ""
    assert highlight.props["label"] == "" and highlight.props["color"] == ""
    assert text.props["color"] == store._limits.text_note_color


# -- strokes: lines and paths (#068 P1) --------------------------------------------------------

def line_item(p1=(100, 100), p2=(300, 200), heads="end", width="normal", label="", color=""):
    return (KIND_LINE, {"points": [list(p1), list(p2)], "heads": heads, "width": width},
            {"label": label, "color": color})


def path_item(points, closed=False, smooth=False, width="normal", label="", color=""):
    return (KIND_PATH, {"points": [list(p) for p in points], "closed": closed, "smooth": smooth, "width": width},
            {"label": label, "color": color})


def test_a_line_is_stored_overlay_local_with_its_svg_and_width():
    store, _ = make_store(rect=(100, 50, 1920, 1080))
    store.apply(PutStrokes(Owner.FRONTLINE, (line_item((200, 150), (400, 250), heads="both", width="thick",
                                                       label="a\nb", color="#fff"),)))
    (d,) = store.drawings()
    assert d.kind == KIND_LINE and d.owner == Owner.FRONTLINE
    assert d.geometry["points"] == [[100.0, 100.0], [300.0, 200.0]]
    assert d.geometry["heads"] == "both" and d.geometry["width_px"] == 5
    assert d.geometry["svg"] == "M 100 100 L 300 200"
    assert d.props == {"label": "a b", "color": "#fff"}


def test_a_path_stores_closed_smooth_and_svg():
    store, _ = make_store()
    pts = [(10, 10), (200, 10), (200, 200)]
    store.apply(PutStrokes(Owner.OUTSIDE, (path_item(pts, closed=True), path_item(pts, smooth=True, width="thin"))))
    closed, smooth = store.drawings()
    assert closed.kind == KIND_PATH and closed.geometry["closed"] is True
    assert closed.geometry["svg"] == "M 10 10 L 200 10 L 200 200 Z" and closed.geometry["width_px"] == 3
    assert smooth.geometry["smooth"] is True and smooth.geometry["svg"].count("C") == 2
    assert smooth.geometry["width_px"] == 2


def test_two_point_closed_path_is_drawn_open_and_bad_width_and_heads_fall_back():
    store, _ = make_store()
    store.apply(PutStrokes(Owner.OUTSIDE, (path_item([(0, 0), (9, 9)], closed=True, width="huge"),
                                           line_item(heads="sideways"))))
    path, line = store.drawings()
    assert path.geometry["closed"] is False and "Z" not in path.geometry["svg"] and path.geometry["width_px"] == 3
    assert line.geometry["heads"] == "none"


def _only_path(items, rect=None):
    store, _ = make_store(rect=rect) if rect else make_store()
    store.apply(PutStrokes(Owner.OUTSIDE, tuple(items)))
    return store.drawings()


def test_a_path_ending_where_it_started_is_the_same_as_the_closed_path_without_the_repeat():
    a, b, c = (10, 10), (200, 10), (200, 200)
    repeated, plain = _only_path([path_item([a, b, c, a], closed=True, smooth=True),
                                  path_item([a, b, c], closed=True, smooth=True)])
    assert repeated.geometry["points"] == plain.geometry["points"]
    assert repeated.geometry["svg"] == plain.geometry["svg"]
    assert repeated.geometry["closed"] is True


def test_a_path_whose_last_point_equals_its_first_is_closed_without_the_flag():
    a, b, c = (10, 10), (200, 10), (200, 200)
    (closed,) = _only_path([path_item([a, b, c, a])])
    assert closed.geometry["closed"] is True and closed.geometry["points"] == [[10.0, 10.0], [200.0, 10.0], [200.0, 200.0]]
    (open_path,) = _only_path([path_item([a, b, c])])
    assert open_path.geometry["closed"] is False and "Z" not in open_path.geometry["svg"]


def test_a_there_and_back_path_is_the_open_line_between_its_two_points():
    a, b = (10, 10), (200, 10)
    for closed in (False, True):
        (path,) = _only_path([path_item([a, b, a], closed=closed)])
        assert path.geometry["closed"] is False and path.geometry["points"] == [[10.0, 10.0], [200.0, 10.0]]
        assert "Z" not in path.geometry["svg"]


def test_a_point_clamped_onto_the_first_point_closes_the_path():
    (path,) = _only_path([path_item([(0, 0), (100, 0), (100, 100), (-50, -50)])], rect=(0, 0, 1000, 500))
    assert path.geometry["closed"] is True
    assert path.geometry["points"] == [[0.0, 0.0], [100.0, 0.0], [100.0, 100.0]]


def test_stroke_points_are_clamped_to_the_overlay_and_bad_ones_skipped():
    store, _ = make_store(rect=(0, 0, 1000, 500))
    nan = float("nan")
    store.apply(PutStrokes(Owner.OUTSIDE, (path_item([(-50, -50), (nan, 5), (5000, 5000), ("x", 1)]),)))
    (d,) = store.drawings()
    assert d.geometry["points"] == [[0.0, 0.0], [999.0, 499.0]]


def test_a_stroke_left_with_one_distinct_point_is_not_stored():
    store, _ = make_store(rect=(0, 0, 100, 100))
    store.apply(PutStrokes(Owner.OUTSIDE, (line_item((500, 500), (900, 900)), path_item([(1, 1)]))))
    assert store.drawings() == ()


@pytest.mark.parametrize("count,kept", [(64, 64), (65, 64), (1000, 64)])
def test_a_path_keeps_its_first_64_points_and_logs_once(count, kept, caplog):
    store, _ = make_store()
    pts = [(i, (i * 7) % 300) for i in range(count)]
    with caplog.at_level(logging.WARNING):
        store.apply(PutStrokes(Owner.OUTSIDE, (path_item(pts),)))
        store.apply(PutStrokes(Owner.OUTSIDE, (path_item(pts),)))
    assert all(len(d.geometry["points"]) == kept for d in store.drawings())
    assert len([r for r in caplog.records if "max_points_per_path" in r.getMessage()]) == (1 if count > 64 else 0)


def test_the_point_cap_is_a_limit():
    assert DrawingLimits().max_points_per_path == 64
    assert VisualConfig().max_points_per_path == 64
    store, _ = make_store(max_points_per_path=5)
    store.apply(PutStrokes(Owner.OUTSIDE, (path_item([(i, i * 2) for i in range(9)]),)))
    assert len(store.drawings()[0].geometry["points"]) == 5


def test_strokes_expire_with_the_lifetime_and_fade_out():
    store, clock = make_store()
    store.apply(PutStrokes(Owner.FRONTLINE, (line_item(),), duration=5.0))
    store.apply(PutStrokes(Owner.OUTSIDE, (line_item(),)))
    assert_only_the_frontline_one_expires(store, clock)


def test_clearing_an_owner_leaves_only_that_owners_strokes_and_replace_works():
    store, clock = make_store()
    store.apply(PutStrokes(Owner.FRONTLINE, (line_item(),)))
    store.apply(PutStrokes(Owner.OUTSIDE, (line_item(), path_item([(0, 0), (5, 5), (9, 1)]))))
    store.apply(ClearOwner(Owner.OUTSIDE))
    assert sorted(d.state for d in of(store, Owner.OUTSIDE)) == ["leaving", "leaving"]
    assert of(store, Owner.FRONTLINE)[0].state != "leaving"
    store.apply(PutStrokes(Owner.FRONTLINE, (line_item(),), replace=True))
    assert [d.state for d in of(store, Owner.FRONTLINE)].count("leaving") == 1


def test_strokes_count_toward_the_owner_cap_and_items_per_command_cap():
    store, _ = make_store(max_drawings_per_owner=3, max_items_per_command=4)
    store.apply(PutStrokes(Owner.OUTSIDE, tuple(line_item((i, 1), (i, 50)) for i in range(1, 10))))
    live = [d for d in of(store, Owner.OUTSIDE) if d.state != "leaving"]
    assert [d.geometry["points"][0][0] for d in live] == [2.0, 3.0, 4.0]


def test_stroke_effects_resolve_and_pulse_is_dropped():
    store, _ = make_store()
    effects = parse_effects(["pulse", "glow", {"type": "draw_on", "duration_ms": 300}, {"type": "colour_to", "colour": "red"}])
    store.apply(PutStrokes(Owner.OUTSIDE, (line_item(), path_item([(0, 0), (5, 5)])), effects=effects))
    for d in store.drawings():
        kinds = [e.kind for e in d.effects]
        assert kinds == [EFFECT_FADE, EFFECT_GLOW, EFFECT_DRAW_ON, EFFECT_COLOUR_TO]
        assert d.animate is False
    assert dict(store.drawings()[0].effects[2].params) == {"duration_ms": 300}


def test_strokes_paint_above_boxes_and_pictures_and_under_pins_and_notes():
    store, _ = make_store()
    store.apply(AddText(Owner.OUTSIDE, 5, 5, "note"))
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    store.apply(PutStrokes(Owner.OUTSIDE, (line_item(), path_item([(0, 0), (5, 5)]))))
    store.apply(highlights(Owner.OUTSIDE, (0, 0, 10, 10)))
    assert [d.kind for d in store.drawings()] == [KIND_HIGHLIGHT, KIND_LINE, KIND_PATH, KIND_MARKER, KIND_TEXT]


def test_put_strokes_rejects_other_kinds():
    store, _ = make_store()
    with pytest.raises(ValueError):
        store.apply(PutStrokes(Owner.OUTSIDE, (("marker", {"points": []}, {}),)))


# -- ellipses, marks and spotlights (#068 P2) --------------------------------------------------

def ellipse_item(x=400, y=300, rx=80, ry=None, width="normal", label="", color=""):
    geometry = {"x": x, "y": y, "rx": rx, "width": width}
    if ry is not None:
        geometry["ry"] = ry
    return ("ellipse", geometry, {"label": label, "color": color})


def mark_item(x=100, y=200, w=300, h=24, style="underline", width="normal", label="", color=""):
    return ("mark", {"x": x, "y": y, "w": w, "h": h, "style": style, "width": width}, {"label": label, "color": color})


def spot(x=400, y=300, r=100):
    return ({"cx": x, "cy": y, "r": r}, {})


def spots(owner, *items, **kw):
    from src.overlay.drawing.model import PutSpotlights
    return PutSpotlights(owner, tuple(spot(*i) if isinstance(i, tuple) else i for i in items), **kw)


def test_an_ellipse_is_stored_overlay_local_with_its_svg_and_label_anchor():
    from src.overlay.drawing.model import KIND_ELLIPSE
    store, _ = make_store(rect=(100, 50, 1920, 1080))
    store.apply(PutStrokes(Owner.FRONTLINE, (ellipse_item(500, 350, 80, 40, width="thick"), ellipse_item(500, 350, 60))))
    oval, circle = store.drawings()
    assert oval.kind == KIND_ELLIPSE
    assert oval.geometry["cx"] == 400.0 and oval.geometry["cy"] == 300.0
    assert (oval.geometry["rx"], oval.geometry["ry"], oval.geometry["width_px"]) == (80.0, 40.0, 5)
    assert oval.geometry["svg"] == "M 320 300 A 80 40 0 1 0 480 300 A 80 40 0 1 0 320 300 Z"
    assert oval.geometry["label_at"] == [400.0, 260.0]
    assert circle.geometry["ry"] == 60.0 == circle.geometry["rx"]
    assert "points" not in oval.geometry and "heads" not in oval.geometry


def test_ellipse_radii_are_clamped_and_bad_ones_not_stored():
    store, _ = make_store()
    store.apply(PutStrokes(Owner.OUTSIDE, (ellipse_item(rx=1, ry=99999), ellipse_item(rx=0), ellipse_item(rx=float("nan")),
                                           ellipse_item(x=float("inf")), ellipse_item(x=-5000, y=99999))))
    first, last = store.drawings()
    assert (first.geometry["rx"], first.geometry["ry"]) == (4.0, 4000.0)
    assert (last.geometry["cx"], last.geometry["cy"]) == (0.0, 1078.0)


def test_a_mark_underline_sits_below_the_box_and_a_strike_through_in_the_middle():
    from src.overlay.drawing.model import KIND_MARK
    store, _ = make_store(rect=(100, 50, 1920, 1080))
    store.apply(PutStrokes(Owner.OUTSIDE, (mark_item(200, 250, 300, 24, width="thick"),
                                           mark_item(200, 250, 300, 24, style="strike"),
                                           mark_item(200, 250, 300, 24, style="wavy"))))
    under, strike, other = store.drawings()
    assert under.kind == KIND_MARK and under.geometry["style"] == "underline"
    assert under.geometry["points"] == [[100.0, 228.5], [400.0, 228.5]]  # bottom 224 + 2 + 5 / 2
    assert under.geometry["svg"] == "M 100 228.5 L 400 228.5" and under.geometry["label_at"] == [250.0, 200.0]
    assert strike.geometry["style"] == "strike" and strike.geometry["points"] == [[100.0, 212.0], [400.0, 212.0]]
    assert strike.geometry["label_at"] == [250.0, 200.0]  # the box's top centre, whichever the style
    assert other.geometry["style"] == "underline" and under.geometry["width_px"] == 5
    assert "heads" not in under.geometry


def test_a_mark_without_a_usable_box_is_not_stored():
    store, _ = make_store(rect=(0, 0, 100, 100))
    store.apply(PutStrokes(Owner.OUTSIDE, (mark_item(w=0), mark_item(h=-3), mark_item(w=float("nan")),
                                           mark_item(x=500, y=500))))
    assert store.drawings() == ()


def test_ellipses_and_marks_take_fade_glow_draw_on_and_colour_change_not_pulse():
    store, _ = make_store()
    effects = parse_effects(["pulse", "glow", {"type": "draw_on", "duration_ms": 300}, {"type": "colour_to", "colour": "red"}])
    store.apply(PutStrokes(Owner.OUTSIDE, (ellipse_item(), mark_item()), effects=effects))
    for d in store.drawings():
        assert [e.kind for e in d.effects] == [EFFECT_FADE, EFFECT_GLOW, EFFECT_DRAW_ON, EFFECT_COLOUR_TO]
        assert d.animate is False


def test_ellipses_and_marks_replace_and_clear_with_the_other_strokes():
    store, _ = make_store()
    store.apply(PutStrokes(Owner.OUTSIDE, (ellipse_item(), mark_item(), line_item())))
    store.apply(PutStrokes(Owner.OUTSIDE, (line_item(),), replace=True))
    assert sorted(d.state for d in store.drawings()) == ["entering", "leaving", "leaving", "leaving"]
    store.apply(ClearOwner(Owner.OUTSIDE))
    assert {d.state for d in store.drawings()} == {"leaving"}


def test_spotlights_are_stored_overlay_local_with_fade_only_and_no_pulse():
    from src.overlay.drawing.model import KIND_SPOTLIGHT
    store, _ = make_store(rect=(100, 50, 1920, 1080))
    effects = parse_effects(["pulse", "glow", {"type": "draw_on"}, {"type": "colour_to", "colour": "red"}])
    store.apply(spots(Owner.FRONTLINE, (500, 350, 120), effects=effects))
    (d,) = store.drawings()
    assert d.kind == KIND_SPOTLIGHT and d.owner == Owner.FRONTLINE
    assert dict(d.geometry) == {"cx": 400.0, "cy": 300.0, "r": 120.0} and dict(d.props) == {}
    assert [e.kind for e in d.effects] == [EFFECT_FADE] and d.animate is False


def test_bad_spotlights_are_not_stored_and_the_radius_is_capped():
    store, _ = make_store()
    store.apply(spots(Owner.OUTSIDE, (1, 1, 0), (1, 1, -4), (1, 1, float("nan")), (float("nan"), 1, 50),
                      ({"cx": 1, "cy": 1}, {}), (5, 5, 99999)))
    (d,) = store.drawings()
    assert d.geometry["r"] == 4000.0


def test_spotlights_expire_replace_and_clear_per_owner():
    store, clock = make_store()
    store.apply(spots(Owner.FRONTLINE, (10, 10, 50), duration=5.0))
    store.apply(spots(Owner.OUTSIDE, (20, 20, 50)))
    assert_only_the_frontline_one_expires(store, clock)
    store.apply(spots(Owner.OUTSIDE, (30, 30, 50), replace=True))
    assert [d.state for d in of(store, Owner.OUTSIDE)].count("leaving") == 1
    store.apply(ClearOwner(Owner.OUTSIDE))
    assert {d.state for d in store.drawings()} == {"leaving"}


def test_a_ninth_spotlight_sends_the_oldest_leaving_across_owners_and_logs_once_per_owner(caplog):
    store, _ = make_store()
    owners = [Owner.FRONTLINE, Owner.OUTSIDE]
    with caplog.at_level(logging.WARNING):
        for i in range(8):
            store.apply(spots(owners[i % 2], (10 * i, 10, 50)))
        assert [d.state for d in store.drawings()].count("leaving") == 0
        store.apply(spots(Owner.MIDDLEMAN, (500, 10, 50)))
        store.apply(spots(Owner.MIDDLEMAN, (600, 10, 50)))
    ordered = store.drawings()
    assert [d.state == "leaving" for d in ordered] == [True, True] + [False] * 8
    assert [d.owner for d in ordered[:2]] == [Owner.FRONTLINE, Owner.OUTSIDE]
    assert len([r for r in caplog.records if "max_spotlights" in r.getMessage()]) == 2


def test_the_spotlight_cap_and_dim_are_limits_and_the_per_owner_cap_still_applies():
    assert DrawingLimits().max_spotlights == 8 and DrawingLimits().spotlight_dim == 0.40
    store, _ = make_store(max_spotlights=20, max_drawings_per_owner=3)
    store.apply(spots(Owner.OUTSIDE, *[(i * 10, 5, 50) for i in range(1, 7)]))
    live = [d for d in of(store, Owner.OUTSIDE) if d.state != "leaving"]
    assert [d.geometry["cx"] for d in live] == [40.0, 50.0, 60.0]


def test_the_new_kinds_paint_order():
    store, _ = make_store()
    store.apply(markers(Owner.OUTSIDE, (1, 1)))
    store.apply(PutStrokes(Owner.OUTSIDE, (mark_item(), ellipse_item(), line_item())))
    store.apply(spots(Owner.OUTSIDE, (5, 5, 50)))
    store.apply(highlights(Owner.OUTSIDE, (0, 0, 10, 10)))
    assert [d.kind for d in store.drawings()] == ["spotlight", "highlight", "mark", "ellipse", "line", "marker"]


def _openings(store):
    presence, circles = store.spotlight_openings()
    return round(presence, 6), tuple(tuple(round(v, 6) for v in c) for c in circles)


def test_openings_with_no_spotlight_are_nothing():
    store, _ = make_store()
    assert store.spotlight_openings() == (0.0, ())
    store.apply(PutStrokes(Owner.OUTSIDE, (ellipse_item(),)))
    assert store.spotlight_openings() == (0.0, ())


def test_openings_of_one_entering_one_shown_and_one_leaving_alone():
    store, clock = make_store()
    store.apply(spots(Owner.FRONTLINE, (100, 200, 80)))  # fade in 200 ms, out 400 ms
    clock.now += 0.1
    assert _openings(store) == (0.5, ((100.0, 200.0, 80.0),))
    clock.now += 0.2
    assert _openings(store) == (1.0, ((100.0, 200.0, 80.0),))
    store.tick()
    assert _openings(store) == (1.0, ((100.0, 200.0, 80.0),))
    store.apply(ClearOwner(Owner.FRONTLINE))
    clock.now += 0.1
    assert _openings(store) == (0.75, ((100.0, 200.0, 80.0),))  # the dim falls, the circle stays
    clock.now += 0.31
    assert store.spotlight_openings() == (0.0, ())


def test_a_spotlight_leaving_beside_a_shown_one_closes_its_circle_and_a_new_one_opens():
    store, clock = make_store()
    store.apply(spots(Owner.FRONTLINE, (100, 200, 80)))
    store.apply(spots(Owner.OUTSIDE, (500, 200, 60)))
    clock.now += 0.5
    store.tick()
    store.apply(ClearOwner(Owner.OUTSIDE))
    clock.now += 0.2  # halfway through the 400 ms fade-out
    assert _openings(store) == (1.0, ((100.0, 200.0, 80.0), (500.0, 200.0, 30.0)))
    clock.now += 0.15
    assert _openings(store) == (1.0, ((100.0, 200.0, 80.0), (500.0, 200.0, 7.5)))
    clock.now += 0.049  # radius 60 * 0.0025 = 0.15 px: left out
    assert _openings(store) == (1.0, ((100.0, 200.0, 80.0),))
    store.apply(spots(Owner.OUTSIDE, (900, 200, 40)))
    clock.now += 0.1  # entering beside a shown one: presence stays 1, its circle half open
    assert _openings(store)[1][-1] == (900.0, 200.0, 20.0) and _openings(store)[0] == 1.0


def test_openings_use_each_spotlights_own_fade_timing():
    store, clock = make_store()
    store.apply(spots(Owner.OUTSIDE, (10, 10, 100), effects=parse_effects([{"type": "fade", "in_ms": 1000, "out_ms": 1000}])))
    clock.now += 0.5
    assert _openings(store) == (0.5, ((10.0, 10.0, 100.0),))
    store.apply(spots(Owner.FRONTLINE, (50, 10, 100), effects=parse_effects([{"type": "fade", "in_ms": 0}])))
    assert _openings(store)[0] == 1.0


def test_a_mark_label_hangs_from_the_top_centre_of_its_clamped_box():
    store, _ = make_store(rect=(100, 50, 1920, 1080))
    store.apply(PutStrokes(Owner.OUTSIDE, (mark_item(200, 250, 300, 24), mark_item(200, 250, 300, 24, style="strike"),
                                           mark_item(0, 250, 300, 24))))
    under, strike, clamped = store.drawings()
    assert under.geometry["label_at"] == [250.0, 200.0] and strike.geometry["label_at"] == [250.0, 200.0]
    x1, x2 = clamped.geometry["points"][0][0], clamped.geometry["points"][1][0]
    assert x1 == 0.0 and clamped.geometry["label_at"] == [(x1 + x2) / 2.0, 200.0]


def test_a_spotlight_move_keeps_the_dim_at_full_strength_through_the_cross_fade():
    store, clock = make_store()
    store.apply(spots(Owner.OUTSIDE, (100, 200, 80)))
    clock.now += 1.0
    store.tick()
    store.apply(spots(Owner.OUTSIDE, (500, 200, 80), replace=True))  # replaces: the old leaves over 400 ms, the new enters over 200
    for _ in range(21):
        presence, circles = store.spotlight_openings()
        assert presence >= 0.99
        clock.now += 0.02
    clock.now += 0.1
    store.tick()
    assert _openings(store)[0] == 1.0 and len(_openings(store)[1]) == 1  # the old one has faded out and been dropped


def test_spotlights_entering_together_have_equal_presence_and_open_fully():
    store, clock = make_store()
    store.apply(spots(Owner.OUTSIDE, (100, 200, 80), (500, 200, 60)))
    clock.now += 0.1
    assert _openings(store) == (0.5, ((100.0, 200.0, 80.0), (500.0, 200.0, 60.0)))


def test_a_lone_spotlight_entering_shown_and_leaving_has_its_own_presence():
    store, clock = make_store()
    store.apply(spots(Owner.OUTSIDE, (100, 200, 80)))
    seen = []
    for _ in range(3):
        seen.append(_openings(store))
        clock.now += 0.1
    assert [p for p, _ in seen] == [0.0, 0.5, 1.0]
    assert seen[1] == (0.5, ((100.0, 200.0, 80.0),))
    store.apply(ClearOwner(Owner.OUTSIDE))
    clock.now += 0.2
    assert _openings(store) == (0.5, ((100.0, 200.0, 80.0),))


def test_a_spotlight_cleared_while_entering_fades_from_the_presence_it_had():
    store, clock = make_store()
    store.apply(spots(Owner.OUTSIDE, (100, 200, 80)))
    clock.now += 0.1  # halfway through the 200 ms fade-in
    store.apply(ClearOwner(Owner.OUTSIDE))
    for _ in range(21):
        assert store.spotlight_openings()[0] <= 0.5 + 1e-9
        clock.now += 0.02
    assert store.spotlight_openings() == (0.0, ())


def test_the_spotlights_the_cap_removes_in_the_same_command_never_open():
    store, clock = make_store()
    store.apply(spots(Owner.OUTSIDE, *[(i * 100 + 50, 200, 40) for i in range(10)]))
    presence, circles = store.spotlight_openings()
    assert presence == 0.0 and circles == ()
    clock.now += 0.1
    presence, circles = store.spotlight_openings()
    assert round(presence, 6) == 0.5 and len(circles) == 8
    assert {c[0] for c in circles} == {float(i * 100 + 50) for i in range(2, 10)}


def test_put_items_replace_skips_drawings_with_parent():
    store, _clock = make_store()
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    assert trans is not None
    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "marker", "x": 10.0, "y": 20.0, "label": "G1", "color": "#10B981"},
        {"kind": "highlight", "x": 5.0, "y": 5.0, "w": 20.0, "h": 10.0, "label": "H1", "color": "#38BDF8"},
    )))
    store.apply(PutItems(Owner.OUTSIDE, KIND_MARKER, (({"x": 50.0, "y": 50.0}, {"label": "M1"}),), replace=False))
    store.apply(PutItems(Owner.OUTSIDE, KIND_MARKER, (({"x": 60.0, "y": 60.0}, {"label": "M2"}),), replace=True))
    store.apply(PutItems(Owner.OUTSIDE, KIND_HIGHLIGHT, (({"x": 70.0, "y": 70.0, "w": 10.0, "h": 10.0}, {"label": "H2"}),), replace=True))

    live_labels = {d.props["label"] for d in store.drawings() if d.state != "leaving" and d.kind in (KIND_MARKER, KIND_HIGHLIGHT)}
    assert live_labels == {"G1", "H1", "M2", "H2"}


# -- #143 P4b pin tests for _put_group --------------------------------------------------------

def test_pin_put_group_rejects_non_transform_and_leaves_existing_untouched():
    clock = FakeClock(1000.0)
    store, _ = make_store(clock=clock)
    store.apply(PutItems(Owner.OUTSIDE, KIND_MARKER, (({"x": 1.0, "y": 2.0}, {}),)))
    rev = store.revision
    store.apply(PutGroup(Owner.OUTSIDE, "not-a-transform", ({"kind": "marker", "x": 5, "y": 5},), replace=True))
    assert store.revision == rev
    assert len(store.drawings()) == 1


def test_pin_put_group_skips_bad_children_and_keeps_valid_ones():
    store, _ = make_store(rect=(10, 20, 200, 100))
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    fig = "fig-0123456789abcdef"
    children = (
        None,
        "bad",
        {"kind": "unknown", "x": 1, "y": 1},
        {"kind": "group", "children": []},
        {"kind": "marker", "x": "bad", "y": 1},
        {"kind": "text", "x": 1, "y": None, "text": "x"},
        {"kind": "highlight", "x": 1, "y": 1, "w": "bad", "h": 10},
        {"kind": "image", "x": 1, "y": 1, "w": 0.9, "h": 10, "image_id": fig},
        {"kind": "image", "x": 1, "y": 1, "w": 10, "h": 0.9, "image_id": fig},
        {"kind": "image", "x": 1, "y": 1, "w": 10, "h": 10, "image_id": "bad"},
        # Image outside [-vw, 2*vw] x [-vh, 2*vh] in unclamped local coords (vx=10, vw=200 -> max 410).
        {"kind": "image", "x": 411, "y": 20, "w": 10, "h": 10, "image_id": fig},
        # Valid children of every kind.
        {"kind": "marker", "x": 15, "y": 25, "label": 123, "color": 456},
        {"kind": "highlight", "x": -50, "y": -50, "w": 40, "h": 30, "label": 999, "color": None},
        {"kind": "text", "x": 20, "y": 30, "text": "l1\nl2", "style": "bogus", "color": ""},
        # Image at left boundary: global x=-190 -> local x=-200 == -vw (kept, unclamped!).
        {"kind": "image", "x": -190, "y": 20, "w": 1, "h": 1, "image_id": fig, "fit": "bogus"},
        {"kind": "image", "x": 30, "y": 40, "w": 10, "h": 10, "image_id": fig, "fit": "stretch"},
    )
    store.apply(PutGroup(Owner.OUTSIDE, trans, children, effects=[{"type": "pulse"}, {"type": "fade", "in_ms": 111}]))

    drawings = store.drawings()
    group = next(d for d in drawings if d.kind == KIND_GROUP)
    assert [e.kind for e in group.effects] == [EFFECT_FADE]
    assert group.effects[0].params["in_ms"] == 111

    marker = next(d for d in drawings if d.kind == KIND_MARKER)
    assert marker.props == {"label": "", "color": ""}

    hl = next(d for d in drawings if d.kind == KIND_HIGHLIGHT)
    # Highlight corners are clamped via local_point to (0, 0).
    assert hl.geometry["quad"] == [[0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0]]
    assert hl.props == {"label": "", "color": ""}

    text = next(d for d in drawings if d.kind == KIND_TEXT)
    assert text.props == {"text": "l1\nl2", "color": store.limits.text_note_color, "style": "auto"}

    imgs = sorted((d for d in drawings if d.kind == KIND_IMAGE), key=lambda d: d.geometry["x"])
    assert len(imgs) == 2
    assert imgs[0].geometry["x"] == -190.0 and imgs[0].geometry["w"] == 1.0 and imgs[0].props["fit"] == "contain"
    # Unclamped mapping shifts global (-190, 20) by -vx = -10.0 -> local (-200, 0).
    assert imgs[0].geometry["matrix"][6] == -10.0
    assert imgs[1].props["fit"] == "stretch"


def test_pin_put_group_caps_and_cap_names(caplog):
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    # max_items_per_command strictly smaller than max_drawings_per_owner - 1 -> logs max_items_per_command.
    store_items, _ = make_store(max_drawings_per_owner=10, max_items_per_command=2)
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.model"):
        store_items.apply(PutGroup(Owner.OUTSIDE, trans, tuple({"kind": "marker", "x": i, "y": i} for i in range(4))))
    assert len([d for d in store_items.drawings() if d.kind == KIND_MARKER]) == 2
    assert any("max_items_per_command" in r.getMessage() for r in caplog.records)

    # Tie: (max_drawings_per_owner - 1) == max_items_per_command -> logs max_drawings_per_owner.
    caplog.clear()
    store_tie, _ = make_store(max_drawings_per_owner=3, max_items_per_command=2)
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.model"):
        store_tie.apply(PutGroup(Owner.OUTSIDE, trans, tuple({"kind": "marker", "x": i, "y": i} for i in range(4))))
    assert len([d for d in store_tie.drawings() if d.kind == KIND_MARKER]) == 2
    assert any("max_drawings_per_owner" in r.getMessage() for r in caplog.records)

    # Zero cap -> returns False and logs max_drawings_per_owner.
    caplog.clear()
    store_zero, _ = make_store(max_drawings_per_owner=0, max_items_per_command=0)
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.model"):
        store_zero.apply(PutGroup(Owner.OUTSIDE, trans, ({"kind": "marker", "x": 1, "y": 1},)))
    assert store_zero.drawings() == ()
    assert any("max_drawings_per_owner" in r.getMessage() for r in caplog.records)

    # Invalid children before truncation consume cap slots.
    store_trunc, _ = make_store(max_drawings_per_owner=10, max_items_per_command=2)
    store_trunc.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "marker"},
        {"kind": "marker"},
        {"kind": "marker", "x": 1, "y": 1},
    )))
    assert store_trunc.drawings() == ()


def test_pin_put_group_replace_scopes_to_owner_groups_only():
    store, _ = make_store()
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    store.apply(PutItems(Owner.FRONTLINE, KIND_MARKER, (({"x": 1, "y": 1}, {"label": "solo"}),)))
    store.apply(PutGroup(Owner.OUTSIDE, trans, ({"kind": "marker", "x": 2, "y": 2, "label": "other"},)))
    store.apply(PutGroup(Owner.FRONTLINE, trans, ({"kind": "marker", "x": 3, "y": 3, "label": "old"},)))
    store.apply(PutGroup(Owner.FRONTLINE, trans, ({"kind": "marker", "x": 4, "y": 4, "label": "new"},), replace=True))

    live = [d for d in store.drawings() if d.state != "leaving" and d.kind == KIND_MARKER]
    assert sorted(d.props["label"] for d in live) == ["new", "other", "solo"]
    leaving = [d for d in store.drawings() if d.state == "leaving" and d.kind == KIND_MARKER]
    assert [d.props["label"] for d in leaving] == ["old"]


def test_pin_put_group_invalid_children_with_replace_does_not_call_clock_or_replace():
    calls = []

    def counting_clock():
        calls.append(1)
        return 100.0

    store = DrawingStore(clock=counting_clock, geometry=RECT)
    trans = Transform.affine(1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    store.apply(PutGroup(Owner.FRONTLINE, trans, ({"kind": "marker", "x": 1, "y": 1},)))
    calls_before = len(calls)
    rev_before = store.revision
    store.apply(PutGroup(Owner.FRONTLINE, trans, ({"kind": "marker"},), replace=True))
    assert store.revision == rev_before
    # Only the outer apply() called clock(), not _put_group().
    assert len(calls) == calls_before + 1
    assert all(d.state != "leaving" for d in store.drawings())


def test_pin_put_group_degenerate_image_quad_is_dropped():
    store, _ = make_store(rect=(0, 0, 1000, 1000))
    # Vanishing line cuts right across the image's mapped corners so quad_to_quad rejects it or w<=0.
    trans = Transform(1, 0, -0.01, 0, 1, 0, 0, 0, 1.0)
    fig = "fig-0123456789abcdef"
    store.apply(PutGroup(Owner.OUTSIDE, trans, (
        {"kind": "image", "x": 50, "y": 10, "w": 100, "h": 100, "image_id": fig},
        {"kind": "marker", "x": 10, "y": 10, "label": "ok"},
    )))
    assert not [d for d in store.drawings() if d.kind == KIND_IMAGE]
    assert [d.props["label"] for d in store.drawings() if d.kind == KIND_MARKER] == ["ok"]
