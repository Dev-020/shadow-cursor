"""
Commands with owners (#081 A1b S2): `put_owned`, `owner_of` and `to_store_ops`. Qt-free; no window,
no bridge. The producers' stamps are tested beside their other tests (test_response_card.py for
the prompt bar, test_middleman_turns.py for the middle-man, test_bridge_payloads.py for the bridge).
"""

import logging
import queue
import subprocess
import sys

import pytest

from src.config import VISUAL_CONFIG
import src.overlay.drawing.commands as commands_module
from src.overlay.drawing.commands import (
    PointerCommand, ResetFlight, owner_of, put_owned, to_store_ops,
)
from src.overlay.drawing.model import AddCaption, AddText, ClearOwner, Owner, PutGroup, PutImage, PutItems, PutStrokes
from src.overlay.drawing.transform import Transform

NAN, INF = float("nan"), float("inf")


@pytest.fixture(autouse=True)
def fresh_logging_memory():
    commands_module._BAD_OWNERS_LOGGED.clear()
    commands_module._UNKNOWN_ACTIONS_LOGGED.clear()
    commands_module._BAD_TRANSFORMS_LOGGED.clear()
    commands_module._UNKNOWN_SHAPE_KINDS_LOGGED.clear()
    commands_module._SHAPE_CAP_LOGGED.clear()
    yield
    commands_module._BAD_OWNERS_LOGGED.clear()
    commands_module._UNKNOWN_ACTIONS_LOGGED.clear()
    commands_module._BAD_TRANSFORMS_LOGGED.clear()
    commands_module._UNKNOWN_SHAPE_KINDS_LOGGED.clear()
    commands_module._SHAPE_CAP_LOGGED.clear()


# -- put_owned ---------------------------------------------------------------------------------

@pytest.mark.parametrize("owner", [Owner.FRONTLINE, Owner.MIDDLEMAN, Owner.ORCHESTRATOR, Owner.OUTSIDE])
def test_put_owned_stamps_the_owner(owner):
    q = queue.Queue()
    put_owned(q, owner, {"action": "clear"})
    assert q.get_nowait() == {"action": "clear", "owner": owner.value}


def test_put_owned_overwrites_an_owner_the_payload_claims():
    q = queue.Queue()
    put_owned(q, Owner.OUTSIDE, {"action": "caption", "text": "hi", "owner": "frontline"})
    assert q.get_nowait()["owner"] == "outside"


def test_put_owned_leaves_the_callers_dict_alone():
    command = {"action": "caption", "text": "hi", "owner": "middleman"}
    q = queue.Queue()
    put_owned(q, Owner.FRONTLINE, command)
    assert command == {"action": "caption", "text": "hi", "owner": "middleman"}
    assert q.get_nowait() is not command


def test_put_owned_puts_a_copy_so_later_changes_do_not_reach_the_queue():
    command = {"action": "clear"}
    q = queue.Queue()
    put_owned(q, Owner.OUTSIDE, command)
    command["action"] = "caption"
    assert q.get_nowait()["action"] == "clear"


# -- owner_of ----------------------------------------------------------------------------------

@pytest.mark.parametrize("owner", [Owner.FRONTLINE, Owner.MIDDLEMAN, Owner.ORCHESTRATOR, Owner.OUTSIDE])
def test_owner_of_reads_each_valid_owner_back(owner):
    assert owner_of({"owner": owner.value}) is owner


@pytest.mark.parametrize("command", [
    {}, {"owner": None}, {"owner": "user"}, {"owner": "somebody"}, {"owner": ""}, {"owner": "Frontline"},
    {"owner": 5}, {"owner": ["frontline"]}, {"owner": True}, None, "frontline", 7, [],
])
def test_owner_of_anything_else_is_outside(command):
    assert owner_of(command) is Owner.OUTSIDE


def test_user_never_comes_through_the_queue():
    ops = to_store_ops({"action": "caption", "text": "x", "owner": "user"})
    assert ops == [AddCaption(Owner.OUTSIDE, "x", 4.0)]


def test_a_bad_owner_is_logged_once_per_distinct_value(caplog):
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        for _ in range(3):
            owner_of({"owner": "somebody"})
        owner_of({"owner": "someone else"})
        owner_of({"owner": "someone else"})
        owner_of({"owner": 5})
        owner_of({})
        owner_of({})
    assert len(caplog.records) == 4


# -- to_store_ops: the commands ----------------------------------------------------------------

def test_cursors_become_a_marker_put_with_the_defaults_of_today():
    ops = to_store_ops({"action": "cursors", "owner": "frontline",
                        "markers": [{"x": 10, "y": 20, "label": "a", "color": "#fff"}, {"x": 1.5, "y": 2}]})
    assert ops == [PutItems(
        Owner.FRONTLINE, "marker",
        (({"x": 10.0, "y": 20.0}, {"label": "a", "color": "#fff"}),
         ({"x": 1.5, "y": 2.0}, {"label": "", "color": "#10B981"})),
        True, None)]


def test_cursors_clear_existing_false_and_a_positive_duration():
    (op,) = to_store_ops({"action": "cursors", "owner": "outside", "markers": [{"x": 1, "y": 2}],
                          "clear_existing": False, "duration": 12})
    assert op.replace is False and op.duration == 12.0 and op.owner is Owner.OUTSIDE


@pytest.mark.parametrize("duration", [None, 0, -1, NAN, INF, -INF, True, "5", [], {}])
def test_cursors_a_duration_that_is_not_positive_and_finite_is_none(duration):
    (op,) = to_store_ops({"action": "cursors", "markers": [{"x": 1, "y": 2}], "duration": duration})
    assert op.duration is None


@pytest.mark.parametrize("value, expected", [(None, True), (True, True), (False, False), (0, False), (1, True)])
def test_clear_existing_missing_or_none_is_true_otherwise_its_truth(value, expected):
    (op,) = to_store_ops({"action": "cursors", "markers": [], "clear_existing": value})
    assert op.replace is expected


def test_missing_clear_existing_is_true():
    (op,) = to_store_ops({"action": "highlight", "regions": []})
    assert op.replace is True and op.items == ()


def test_an_empty_list_still_gives_the_replace_op():
    assert to_store_ops({"action": "cursors", "markers": []}) == [PutItems(Owner.OUTSIDE, "marker", (), True, None)]


def test_highlights_become_a_highlight_put_with_the_default_colour():
    (op,) = to_store_ops({"action": "highlight", "owner": "middleman", "duration": 8.0,
                          "regions": [{"x": 1, "y": 2, "w": 30, "h": 40, "label": "box"},
                                      {"x": 5, "y": 6, "w": 7, "h": 8, "color": "#abc"}]})
    assert op == PutItems(
        Owner.MIDDLEMAN, "highlight",
        (({"x": 1.0, "y": 2.0, "w": 30.0, "h": 40.0}, {"label": "box", "color": VISUAL_CONFIG.highlight_color}),
         ({"x": 5.0, "y": 6.0, "w": 7.0, "h": 8.0}, {"label": "", "color": "#abc"})),
        True, 8.0)


@pytest.mark.parametrize("bad", [None, 7, "", True, [], {}])
def test_a_colour_that_is_not_a_non_empty_string_becomes_the_default(bad):
    (marker,) = to_store_ops({"action": "cursors", "markers": [{"x": 1, "y": 1, "color": bad}]})
    (highlight,) = to_store_ops({"action": "highlight", "regions": [{"x": 1, "y": 1, "w": 2, "h": 2, "color": bad}]})
    assert marker.items[0][1]["color"] == "#10B981"
    assert highlight.items[0][1]["color"] == VISUAL_CONFIG.highlight_color


@pytest.mark.parametrize("bad", [None, 7, ["a"], {"a": 1}, True])
def test_a_label_that_is_not_a_string_becomes_empty(bad):
    (op,) = to_store_ops({"action": "cursors", "markers": [{"x": 1, "y": 1, "label": bad}]})
    assert op.items[0][1]["label"] == ""


@pytest.mark.parametrize("bad", [NAN, INF, -INF, True, False, "5", None, [], {}, 10 ** 400])
def test_a_bad_coordinate_drops_just_that_item(bad):
    good = {"x": 3, "y": 4}
    (op,) = to_store_ops({"action": "cursors", "markers": [{"x": bad, "y": 1}, good, {"x": 1, "y": bad}]})
    assert [dict(g) for g, _ in op.items] == [{"x": 3.0, "y": 4.0}]


@pytest.mark.parametrize("field", ["x", "y", "w", "h"])
@pytest.mark.parametrize("bad", [NAN, INF, -INF, True, "5", None, 10 ** 400])
def test_a_bad_highlight_number_drops_just_that_region(field, bad):
    good = {"x": 1, "y": 2, "w": 3, "h": 4}
    broken = dict(good, **{field: bad})
    (op,) = to_store_ops({"action": "highlight", "regions": [broken, good]})
    assert [dict(g) for g, _ in op.items] == [{"x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0}]


def test_missing_coordinates_default_to_zero_as_today():
    (marker,) = to_store_ops({"action": "cursors", "markers": [{}]})
    (highlight,) = to_store_ops({"action": "highlight", "regions": [{}]})
    assert dict(marker.items[0][0]) == {"x": 0.0, "y": 0.0}
    assert dict(highlight.items[0][0]) == {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}


@pytest.mark.parametrize("item", [None, 5, "x", [1, 2], [], True])
def test_an_item_that_is_not_a_dict_is_dropped(item):
    (op,) = to_store_ops({"action": "cursors", "markers": [item, {"x": 1, "y": 1}]})
    assert len(op.items) == 1


@pytest.mark.parametrize("action, key", [("cursors", "markers"), ("highlight", "regions")])
@pytest.mark.parametrize("bad", [None, 5, "text", {"x": 1}, True])
def test_a_list_field_that_is_not_a_list_gives_no_op(action, key, bad):
    assert to_store_ops({"action": action, key: bad}) == []
    assert to_store_ops({"action": action}) == []


def test_caption_becomes_an_add_caption():
    assert to_store_ops({"action": "caption", "owner": "frontline", "text": "hello", "duration": 15.0}) == [
        AddCaption(Owner.FRONTLINE, "hello", 15.0)]


@pytest.mark.parametrize("duration", [None, NAN, INF, -INF, True, "4", [], {}])
def test_caption_with_a_missing_or_unusable_duration_gets_four_seconds(duration):
    assert to_store_ops({"action": "caption", "text": "t", "duration": duration}) == [
        AddCaption(Owner.OUTSIDE, "t", 4.0)]
    assert to_store_ops({"action": "caption", "text": "t"}) == [AddCaption(Owner.OUTSIDE, "t", 4.0)]


@pytest.mark.parametrize("duration", [0, 0.0, -2])
def test_caption_keeps_a_duration_of_zero_or_less_for_the_store_to_judge(duration):
    assert to_store_ops({"action": "caption", "text": "t", "duration": duration}) == [
        AddCaption(Owner.OUTSIDE, "t", float(duration))]


@pytest.mark.parametrize("text", [None, 5, ["a"], {"a": 1}, True])
def test_caption_text_that_is_not_a_string_gives_no_op(text):
    assert to_store_ops({"action": "caption", "text": text}) == []


def test_caption_with_no_text_gives_an_add_caption_the_store_ignores():
    assert to_store_ops({"action": "caption"}) == [AddCaption(Owner.OUTSIDE, "", 4.0)]


@pytest.mark.parametrize("owner", [Owner.FRONTLINE, Owner.MIDDLEMAN, Owner.OUTSIDE])
def test_clear_gives_a_clear_owner_and_a_flight_reset_for_that_owner(owner):
    assert to_store_ops({"action": "clear", "owner": owner.value}) == [ClearOwner(owner), ResetFlight(owner)]


def test_clear_without_an_owner_is_the_outsides():
    assert to_store_ops({"action": "clear"}) == [ClearOwner(Owner.OUTSIDE), ResetFlight(Owner.OUTSIDE)]


@pytest.mark.parametrize("command", [
    {"action": "cursor", "x": 1, "y": 2, "label": "L", "duration": 3.0, "owner": "frontline"},
    {"action": "cursor_state", "state": "thinking", "elapsed": 2.5, "owner": "outside"},
    {"action": "cursor", "x": NAN},   # the pointer guards its own numbers (A2b)
])
def test_pointer_commands_pass_through_unchanged(command):
    (op,) = to_store_ops(command)
    assert isinstance(op, PointerCommand) and op.command is command


def test_an_unknown_action_gives_no_op_and_is_logged_once_per_name(caplog):
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        for _ in range(3):
            assert to_store_ops({"action": "dance"}) == []
        assert to_store_ops({"action": "sing"}) == []
        assert to_store_ops({"action": None}) == []
        assert to_store_ops({}) == []
    unknown = [r for r in caplog.records if "unknown action" in r.getMessage()]
    assert len(unknown) == 3  # dance, sing, None (a missing action is the same as None)


# -- to_store_ops is total ---------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    None, 5, 1.5, "cursors", b"x", [], [1, 2], (), {}, set(), True, object(),
    {"action": None}, {"action": 5}, {"action": ["cursors"]}, {"action": {"a": 1}}, {"action": NAN},
    {"action": "cursors", "markers": [None, [], {"x": {}}, {"x": [1]}, {"x": object()}, {"y": "a"}]},
    {"action": "cursors", "markers": [{"x": 1, "y": 2}], "clear_existing": object(), "duration": object()},
    {"action": "highlight", "regions": [{"x": NAN, "y": INF, "w": -INF, "h": True}], "duration": NAN},
    {"action": "highlight", "regions": [{"x": 1, "y": 2, "w": 3, "h": 4, "label": object(), "color": object()}]},
    {"action": "caption", "text": object(), "duration": object()},
    {"action": "caption", "text": "x", "duration": 10 ** 400},
    {"action": "clear", "owner": object()},
    {"action": "clear", "owner": ["frontline"]},
    {"action": "cursors", "markers": ["a" * 10 ** 5]},
])
def test_to_store_ops_never_raises_and_returns_a_list(command):
    assert isinstance(to_store_ops(command), list)


def test_to_store_ops_swallows_an_unexpected_error_and_logs_it(monkeypatch, caplog):
    def boom(_command):
        raise RuntimeError("bug")
    monkeypatch.setattr(commands_module, "_to_store_ops", boom)
    with caplog.at_level(logging.ERROR, logger="src.overlay.drawing.commands"):
        assert to_store_ops({"action": "clear"}) == []
    assert len(caplog.records) == 1


# -- effects in commands (Decision 3) ---------------------------------------------------------

def test_to_store_ops_parses_effects_on_cursors():
    cmd = {
        "action": "cursors",
        "markers": [{"x": 10, "y": 20}],
        "effects": ["pulse", {"type": "glow", "radius": 20}],
    }
    (op,) = to_store_ops(cmd)
    assert isinstance(op, PutItems)
    assert len(op.effects) == 2
    assert op.effects[0].kind == "pulse"
    assert op.effects[1].kind == "glow"
    assert op.effects[1].params["radius"] == 20


def test_to_store_ops_parses_effects_on_highlight():
    cmd = {
        "action": "highlight",
        "regions": [{"x": 10, "y": 20, "w": 30, "h": 40}],
        "effects": [{"type": "draw_on", "duration_ms": 300}],
    }
    (op,) = to_store_ops(cmd)
    assert isinstance(op, PutItems)
    assert len(op.effects) == 1
    assert op.effects[0].kind == "draw_on"
    assert op.effects[0].params["duration_ms"] == 300


def test_to_store_ops_parses_effects_on_caption():
    cmd = {
        "action": "caption",
        "text": "hello",
        "effects": [{"type": "colour_to", "colour": "#f00", "duration_ms": 600}],
    }
    (op,) = to_store_ops(cmd)
    assert isinstance(op, AddCaption)
    assert len(op.effects) == 1
    assert op.effects[0].kind == "colour_to"
    assert op.effects[0].params["colour"] == "#f00"
    assert op.effects[0].params["duration_ms"] == 600


def test_to_store_ops_omitted_effects_gives_empty_tuple():
    (marker_op,) = to_store_ops({"action": "cursors", "markers": [{"x": 1, "y": 1}]})
    assert marker_op.effects == ()

    (hl_op,) = to_store_ops({"action": "highlight", "regions": [{"x": 1, "y": 1, "w": 2, "h": 2}]})
    assert hl_op.effects == ()

    (cap_op,) = to_store_ops({"action": "caption", "text": "hey"})
    assert cap_op.effects == ()


def test_to_store_ops_malformed_effects_are_cleaned_never_raise():
    cmd = {
        "action": "cursors",
        "markers": [{"x": 1, "y": 1}],
        "effects": [None, 123, "unknown_kind", {"type": "colour_to"}, {"type": "glow", "radius": "bad"}],
    }
    (op,) = to_store_ops(cmd)
    assert isinstance(op, PutItems)
    # unknown_kind dropped, colour_to without colour dropped, None/123 dropped, glow with bad radius keeps only valid params (empty)
    assert len(op.effects) == 1
    assert op.effects[0].kind == "glow"
    assert op.effects[0].params == {}


@pytest.mark.parametrize(
    "period_ms, clamped", [(10**400, 5000), (-(10**400), 300)], ids=["huge", "huge_negative"],
)
def test_to_store_ops_large_int_effect_number_is_clamped_and_marker_kept(period_ms, clamped):
    cmd = {
        "action": "cursors",
        "markers": [{"x": 10, "y": 20}],
        "effects": [{"type": "pulse", "period_ms": period_ms}],
    }
    (op,) = to_store_ops(cmd)
    assert isinstance(op, PutItems)
    assert len(op.items) == 1
    assert len(op.effects) == 1
    assert op.effects[0].kind == "pulse"
    assert op.effects[0].params["period_ms"] == clamped


# -- A4a: text notes in to_store_ops (Decision 3) -----------------------------------------------

def test_text_command_valid_and_defaults():
    cmd = {"action": "text", "owner": "frontline", "x": 100, "y": 200, "text": "Hello"}
    (op,) = to_store_ops(cmd)
    assert isinstance(op, AddText)
    assert op.owner == Owner.FRONTLINE
    assert op.x == 100.0
    assert op.y == 200.0
    assert op.text == "Hello"
    assert op.color is None
    assert op.style == "auto"
    assert op.replace is False
    assert op.duration is None
    assert op.effects == ()


def test_text_command_all_fields_explicit():
    cmd = {
        "action": "text",
        "owner": "middleman",
        "x": 50.5,
        "y": 60.5,
        "text": "Explicit Note",
        "color": "#123456",
        "style": "plate",
        "clear_existing": True,
        "duration": 12.0,
        "effects": [{"type": "fade", "in_ms": 300, "out_ms": 500}],
    }
    (op,) = to_store_ops(cmd)
    assert isinstance(op, AddText)
    assert op.owner == Owner.MIDDLEMAN
    assert op.x == 50.5
    assert op.y == 60.5
    assert op.text == "Explicit Note"
    assert op.color == "#123456"
    assert op.style == "plate"
    assert op.replace is True
    assert op.duration == 12.0
    assert len(op.effects) == 1
    assert op.effects[0].kind == "fade"


@pytest.mark.parametrize("bad_x", [None, NAN, INF, -INF, "bad", [1], True, 10**500])
def test_text_command_bad_x_returns_empty(bad_x):
    cmd = {"action": "text", "x": bad_x, "y": 10, "text": "hi"}
    assert to_store_ops(cmd) == []


@pytest.mark.parametrize("bad_y", [None, NAN, INF, -INF, "bad", [1], True, 10**500])
def test_text_command_bad_y_returns_empty(bad_y):
    cmd = {"action": "text", "x": 10, "y": bad_y, "text": "hi"}
    assert to_store_ops(cmd) == []


@pytest.mark.parametrize("bad_text", [None, 123, True, ["hello"], {"t": "x"}])
def test_text_command_bad_text_returns_empty(bad_text):
    cmd = {"action": "text", "x": 10, "y": 20, "text": bad_text}
    assert to_store_ops(cmd) == []


def test_text_command_missing_fields():
    # Missing x, y default to 0.0, missing text defaults to ""
    (op,) = to_store_ops({"action": "text"})
    assert isinstance(op, AddText)
    assert op.x == 0.0
    assert op.y == 0.0
    assert op.text == ""
    assert op.color is None
    assert op.style == "auto"
    assert op.replace is False
    assert op.duration is None


def test_text_command_bad_color_and_style_fallbacks():
    cmd = {"action": "text", "x": 1, "y": 1, "text": "a", "color": 123, "style": 456}
    (op,) = to_store_ops(cmd)
    assert op.color is None
    assert op.style == "auto"


# -- no Qt -------------------------------------------------------------------------------------



# -- A4b: images and groups in to_store_ops (Decisions 3, 4) -----------------------------------

def test_image_command_parsing():
    # 1. Valid image command
    cmd = {
        "action": "image",
        "owner": "frontline",
        "x": 100,
        "y": 200,
        "w": 400,
        "h": 300,
        "image_id": "fig-0123456789abcdef",
        "fit": "stretch",
        "clear_existing": True,
        "duration": 15.0,
        "effects": [{"type": "fade", "in_ms": 100}],
    }
    ops = to_store_ops(cmd)
    assert len(ops) == 1
    op = ops[0]
    assert isinstance(op, PutImage)
    assert op.owner == Owner.FRONTLINE
    assert op.x == 100.0 and op.y == 200.0 and op.w == 400.0 and op.h == 300.0
    assert op.image_id == "fig-0123456789abcdef"
    assert op.fit == "stretch"
    assert op.replace is True
    assert op.duration == 15.0
    assert len(op.effects) == 1

    # 2. Defaults: fit="contain", clear_existing=False, duration=None
    cmd_min = {
        "action": "image",
        "x": 10,
        "y": 20,
        "w": 30,
        "h": 40,
        "image_id": "fig-abcdef0123456789",
    }
    ops_min = to_store_ops(cmd_min)
    assert len(ops_min) == 1
    op_min = ops_min[0]
    assert op_min.fit == "contain"
    assert op_min.replace is False
    assert op_min.duration is None

    # 3. Invalid image_id -> []
    assert to_store_ops({"action": "image", "x": 1, "y": 2, "w": 3, "h": 4, "image_id": "bad"}) == []
    assert to_store_ops({"action": "image", "x": 1, "y": 2, "w": 3, "h": 4, "image_id": 12345}) == []
    assert to_store_ops({"action": "image", "x": 1, "y": 2, "w": 3, "h": 4, "image_id": None}) == []

    # 4. Missing / bad geometry -> []
    assert to_store_ops({"action": "image", "image_id": "fig-0123456789abcdef"}) == []
    assert to_store_ops({"action": "image", "x": "bad", "y": 2, "w": 3, "h": 4, "image_id": "fig-0123456789abcdef"}) == []
    assert to_store_ops({"action": "image", "x": 1, "y": 2, "w": None, "h": 4, "image_id": "fig-0123456789abcdef"}) == []


def test_group_command_parsing(caplog):
    # 1. Group with affine transform
    cmd_affine = {
        "action": "group",
        "owner": "frontline",
        "transform": {"affine": [2.0, 0.0, 0.0, 2.0, 50.0, 50.0]},
        "children": [
            {"kind": "marker", "x": 10, "y": 10, "label": "M"},
            {"kind": "highlight", "x": 20, "y": 20, "w": 30, "h": 30, "color": "#38BDF8"},
            {"kind": "text", "x": 40, "y": 40, "text": "hello"},
            {"kind": "image", "x": 50, "y": 50, "w": 60, "h": 60, "image_id": "fig-0123456789abcdef"},
            {"kind": "group", "children": []},  # nested group dropped
            {"kind": "marker"},  # missing coords dropped
        ],
        "clear_existing": True,
        "duration": 20.0,
    }
    ops = to_store_ops(cmd_affine)
    assert len(ops) == 1
    op = ops[0]
    assert isinstance(op, PutGroup)
    assert op.owner == Owner.FRONTLINE
    assert op.replace is True
    assert op.duration == 20.0
    assert op.transform.is_affine()
    # 4 valid children kept (nested group and bad marker dropped)
    assert len(op.children) == 4
    assert [c["kind"] for c in op.children] == ["marker", "highlight", "text", "image"]

    # 2. Group with quad transform
    cmd_quad = {
        "action": "group",
        "transform": {
            "quad": {
                "from": [[0, 0], [100, 0], [100, 100], [0, 100]],
                "to": [[10, 20], [120, 15], [110, 95], [5, 105]],
            }
        },
        "children": [{"kind": "marker", "x": 5, "y": 5}],
    }
    ops_quad = to_store_ops(cmd_quad)
    assert len(ops_quad) == 1
    assert isinstance(ops_quad[0], PutGroup)
    assert not ops_quad[0].transform.is_affine()

    # 3. Bad transform -> [] (logged once per owner)
    with caplog.at_level(logging.WARNING):
        bad_1 = to_store_ops({"action": "group", "owner": "frontline", "transform": "not-a-dict"})
        bad_2 = to_store_ops({"action": "group", "owner": "frontline", "transform": {"affine": [0, 0, 0, 0, 0, 0]}})
    assert bad_1 == []
    assert bad_2 == []
    # Logged once for frontline
    assert sum("invalid transform" in r.message for r in caplog.records) == 1


def test_to_store_ops_fuzz_image_and_group():
    # Various malformed payloads with None, NaN, inf, wrong types, missing fields, huge ints
    fuzz_payloads = [
        None,
        {},
        {"action": "image"},
        {"action": "group"},
        {"action": "image", "x": NAN, "y": INF, "w": -1, "h": 0, "image_id": None},
        {"action": "image", "x": 10**50, "y": -10**50, "w": 100, "h": 100, "image_id": "fig-0123456789abcdef"},
        {"action": "image", "x": 10, "y": 20, "w": 30, "h": 40, "image_id": ["not", "a", "str"], "fit": 123},
        {"action": "group", "transform": None, "children": None},
        {"action": "group", "transform": {"affine": [NAN, INF, 0, 1, 0, 0]}, "children": "not-a-list"},
        {"action": "group", "transform": {"quad": {"from": [[NAN, 0]], "to": None}}},
        {"action": "group", "transform": {"affine": [1, 0, 0, 1, 0, 0]}, "children": [None, 123, "str", {}, {"kind": None}]},
        {"action": "group", "transform": {"affine": [1, 0, 0, 1, 0, 0]}, "children": [
            {"kind": "image", "x": NAN, "y": 0, "w": 10, "h": 10, "image_id": "fig-0123456789abcdef"},
            {"kind": "highlight", "x": 0, "y": 0, "w": INF, "h": 10},
            {"kind": "marker", "x": None, "y": None},
            {"kind": "text", "x": 0, "y": 0, "text": 12345},
        ]},
    ]
    for p in fuzz_payloads:
        try:
            res = to_store_ops(p)
            assert isinstance(res, list)
        except Exception as exc:
            pytest.fail(f"to_store_ops raised {type(exc).__name__} on input {p!r}: {exc}")

@pytest.mark.medium
def test_importing_the_model_and_commands_loads_no_qt():
    code = ("import sys; import src.overlay.drawing.model, src.overlay.drawing.commands; "
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('PyQt6', 'PyQt5', 'PySide6', 'PySide2')); "
            "print(bad); sys.exit(1 if bad else 0)")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.medium
def test_importing_the_bridge_loads_no_qt():
    code = ("import sys; import src.bridge; "
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('PyQt6', 'PyQt5', 'PySide6', 'PySide2')); "
            "print(bad); sys.exit(1 if bad else 0)")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr


def test_fig_id_with_a_trailing_newline_is_refused_as_an_image_and_a_group_child():
    bad_id = "fig-0123456789abcdef\n"
    assert to_store_ops({"action": "image", "x": 1, "y": 1, "w": 10, "h": 10, "image_id": bad_id}) == []
    ops = to_store_ops({
        "action": "group",
        "transform": {"affine": [1, 0, 0, 1, 0, 0]},
        "children": [{"kind": "image", "x": 1, "y": 1, "w": 10, "h": 10, "image_id": bad_id}],
    })
    assert len(ops) == 1 and ops[0].children == ()


def test_a_huge_integer_in_a_group_transform_is_logged_once_per_owner_without_a_traceback(caplog):
    cmd = {"action": "group", "owner": "frontline", "transform": {"affine": [10**400, 0, 0, 1, 0, 0]}, "children": []}
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        results = [to_store_ops(cmd) for _ in range(3)]
    assert results == [[], [], []]
    assert len(caplog.records) == 1
    assert caplog.records[0].exc_info is None
    assert "invalid transform" in caplog.records[0].getMessage()


def test_group_children_are_cleaned_like_top_level_drawings():
    ops = to_store_ops({
        "action": "group",
        "transform": {"affine": [1, 0, 0, 1, 0, 0]},
        "children": [
            {"kind": "marker", "x": 1, "y": 1, "label": {"a": 1}, "color": ["#fff"]},
            {"kind": "marker", "x": 2, "y": 2, "label": "ok", "color": ""},
            {"kind": "highlight", "x": 1, "y": 1, "w": 5, "h": 5, "label": ["x"], "color": {"r": 1}},
            {"kind": "text", "x": 1, "y": 1, "text": {"t": 1}, "color": ["#fff"]},
            {"kind": "text", "x": 2, "y": 2, "text": "kept", "color": "#123456"},
        ],
    })
    marker_bad, marker_empty, highlight, text_bad, text_ok = ops[0].children
    assert marker_bad["label"] == "" and marker_bad["color"] == commands_module.DEFAULT_MARKER_COLOR
    assert marker_empty["label"] == "ok" and marker_empty["color"] == commands_module.DEFAULT_MARKER_COLOR
    assert highlight["label"] == "" and highlight["color"] == VISUAL_CONFIG.highlight_color
    assert text_bad["text"] == "" and text_bad["color"] is None
    assert text_ok["text"] == "kept" and text_ok["color"] == "#123456"


def test_a_group_child_colour_alias_is_used_when_color_is_not_a_string():
    ops = to_store_ops({
        "action": "group",
        "transform": {"affine": [1, 0, 0, 1, 0, 0]},
        "children": [
            {"kind": "marker", "x": 1, "y": 1, "color": ["#f00"], "colour": "#0000ff"},
            {"kind": "marker", "x": 2, "y": 2, "color": "#111111", "colour": "#0000ff"},
            {"kind": "highlight", "x": 1, "y": 1, "w": 5, "h": 5, "color": "", "colour": "#0000ff"},
        ],
    })
    alias_used, color_wins, highlight = ops[0].children
    assert alias_used["color"] == "#0000ff"
    assert color_wins["color"] == "#111111"
    assert highlight["color"] == "#0000ff"


# -- shapes (#082 P1) --------------------------------------------------------------------------

def _shapes(shapes, **extra):
    return {"action": "shapes", "owner": "outside", "shapes": shapes, **extra}


MIXED_SHAPES = [
    {"kind": "marker", "x": 10, "y": 20, "label": "1. Open", "color": "#10B981"},
    {"kind": "highlight", "x": 0, "y": 0, "w": 300, "h": 200, "label": "Panel", "color": None},
    {"kind": "note", "x": 400, "y": 120, "text": "Here $a^2$", "color": None, "style": "outline"},
    {"kind": "marker", "x": 30, "y": 40},
    {"kind": "note", "x": 5, "y": 6, "text": "second", "color": "#123456"},
]


def test_shapes_mixes_every_kind_and_orders_the_operations():
    ops = to_store_ops(_shapes(MIXED_SHAPES, duration=15.0))
    assert [type(op) for op in ops] == [ClearOwner, PutItems, PutItems, AddText, AddText]
    assert ops[0] == ClearOwner(Owner.OUTSIDE)
    markers, highlights, note1, note2 = ops[1:]
    assert markers.kind == "marker" and markers.replace is False and markers.duration == 15.0
    assert markers.items == (({"x": 10.0, "y": 20.0}, {"label": "1. Open", "color": "#10B981"}),
                             ({"x": 30.0, "y": 40.0}, {"label": "", "color": commands_module.DEFAULT_MARKER_COLOR}))
    assert highlights.kind == "highlight" and highlights.replace is False
    assert highlights.items == (({"x": 0.0, "y": 0.0, "w": 300.0, "h": 200.0},
                                 {"label": "Panel", "color": VISUAL_CONFIG.highlight_color}),)
    assert (note1.x, note1.y, note1.text, note1.color, note1.style) == (400.0, 120.0, "Here $a^2$", None, "outline")
    assert (note2.x, note2.y, note2.text, note2.color, note2.style) == (5.0, 6.0, "second", "#123456", "auto")
    assert note1.replace is False and note2.replace is False
    assert not any(isinstance(op, ResetFlight) for op in ops)


def test_shapes_clear_existing_default_none_false_and_empty_lists():
    one = [{"kind": "marker", "x": 1, "y": 2}]
    assert isinstance(to_store_ops(_shapes(one))[0], ClearOwner)
    assert isinstance(to_store_ops(_shapes(one, clear_existing=None))[0], ClearOwner)
    assert not any(isinstance(op, ClearOwner) for op in to_store_ops(_shapes(one, clear_existing=False)))
    assert to_store_ops(_shapes([])) == [ClearOwner(Owner.OUTSIDE)]
    assert to_store_ops(_shapes([], clear_existing=False)) == []


@pytest.mark.parametrize("shapes", [None, "x", 5, {"kind": "marker"}, (), ("a",)])
def test_shapes_not_a_list_gives_nothing(shapes):
    assert to_store_ops({"action": "shapes", "shapes": shapes}) == []
    assert to_store_ops({"action": "shapes"}) == []


def test_a_bad_item_is_dropped_alone_and_an_unknown_kind_is_logged_once(caplog):
    shapes = [
        "nope", 5, None,
        {"kind": "marker", "x": NAN, "y": 1},
        {"kind": "marker", "x": 1, "y": 2, "label": "good"},
        {"kind": "circle", "x": 1, "y": 1},
        {"kind": "circle", "x": 2, "y": 2},
        {"kind": ["marker"], "x": 1, "y": 1},
        {"kind": "caption", "text": "no"},
        {"kind": "note", "x": 3, "y": 3, "text": {"t": 1}},
        {"kind": "note", "x": 3, "y": 3, "text": "kept"},
    ]
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        ops = to_store_ops(_shapes(shapes))
        to_store_ops(_shapes(shapes))
    assert [type(op) for op in ops] == [ClearOwner, PutItems, AddText]
    assert ops[1].items[0][1]["label"] == "good" and len(ops[1].items) == 1
    assert ops[2].text == "kept"
    messages = [r.getMessage() for r in caplog.records]
    assert sum("'circle'" in m for m in messages) == 1
    assert sum("'caption'" in m for m in messages) == 1


@pytest.mark.parametrize("bad", [NAN, INF, -INF, 10 ** 400, True, False, "5", None, [1]])
def test_shapes_numbers_must_be_plain_finite_numbers(bad):
    shapes = [
        {"kind": "marker", "x": bad, "y": 1},
        {"kind": "highlight", "x": 0, "y": 0, "w": bad, "h": 5},
        {"kind": "note", "x": 0, "y": bad, "text": "t"},
    ]
    assert to_store_ops(_shapes(shapes)) == [ClearOwner(Owner.OUTSIDE)]


def test_shapes_bad_colour_label_style_are_corrected():
    ops = to_store_ops(_shapes([
        {"kind": "marker", "x": 1, "y": 1, "label": ["x"], "color": 5},
        {"kind": "note", "x": 1, "y": 1, "text": "t", "color": "", "style": 7},
    ]))
    assert ops[1].items[0][1] == {"label": "", "color": commands_module.DEFAULT_MARKER_COLOR}
    assert ops[2].color is None and ops[2].style == "auto"


def test_shapes_item_cap_counts_across_kinds_and_logs_once_per_owner(caplog):
    cap = VISUAL_CONFIG.max_items_per_command
    shapes = [{"kind": "marker", "x": i, "y": 0} for i in range(cap)]
    shapes += [{"kind": "marker", "x": NAN, "y": 0}]  # bad items don't count
    shapes += [{"kind": "note", "x": 1, "y": 1, "text": "over"}, {"kind": "highlight", "x": 0, "y": 0, "w": 1, "h": 1}]
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        ops = to_store_ops(_shapes(shapes))
        to_store_ops(_shapes(shapes))
        to_store_ops({**_shapes(shapes), "owner": "frontline"})
    assert [type(op) for op in ops] == [ClearOwner, PutItems]
    assert len(ops[1].items) == cap
    assert sum("more than" in r.getMessage() for r in caplog.records) == 2  # outside and frontline


def test_shapes_cap_with_exactly_cap_items_is_silent(caplog):
    cap = VISUAL_CONFIG.max_items_per_command
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        ops = to_store_ops(_shapes([{"kind": "marker", "x": i, "y": 0} for i in range(cap)]))
    assert len(ops[1].items) == cap and not caplog.records


def test_shapes_duration_and_effects_are_on_every_operation():
    ops = to_store_ops(_shapes(MIXED_SHAPES, duration=7, effects=["fade", "pulse"]))
    payload_ops = ops[1:]
    assert len(payload_ops) == 4
    for op in payload_ops:
        assert op.duration == 7.0
        assert [e.kind for e in op.effects] == ["fade", "pulse"]
    assert ops[0] == ClearOwner(Owner.OUTSIDE)


@pytest.mark.parametrize("duration", [0, -1, NAN, INF, True, "5", None, 10 ** 400])
def test_shapes_bad_duration_means_no_duration(duration):
    ops = to_store_ops(_shapes(MIXED_SHAPES, duration=duration))
    assert all(op.duration is None for op in ops[1:])


def test_shapes_without_effects_key_has_empty_effects():
    assert all(op.effects == () for op in to_store_ops(_shapes(MIXED_SHAPES))[1:])


def test_shapes_owner_in_the_payload_is_overwritten_by_put_owned():
    q = queue.Queue()
    put_owned(q, Owner.OUTSIDE, {"action": "shapes", "owner": "middleman", "shapes": MIXED_SHAPES})
    ops = to_store_ops(q.get())
    assert ops[0] == ClearOwner(Owner.OUTSIDE)
    assert all(op.owner == Owner.OUTSIDE for op in ops)


def test_shapes_never_raises_on_odd_items():
    odd = [{"kind": "marker", "x": object(), "y": 1}, {"kind": object()}, {"kind": "note", "x": 1, "y": 1, "text": 3},
           {1: 2}, [], {"kind": "highlight"}]
    ops = to_store_ops(_shapes(odd))
    assert ops[0] == ClearOwner(Owner.OUTSIDE)


# -- strokes: line, arrow, path (#068 P1) ------------------------------------------------------

def _strokes_of(shapes, **extra):
    return [op for op in to_store_ops(_shapes(shapes, **extra)) if isinstance(op, PutStrokes)]


def test_line_and_arrow_default_heads_and_width():
    (op,) = _strokes_of([{"kind": "line", "from": [1, 2], "to": [30, 40]},
                         {"kind": "arrow", "from": [5, 6], "to": [70, 80], "width": "thick", "label": "go", "color": "red"},
                         {"kind": "arrow", "from": [0, 0], "to": [9, 9], "heads": "bogus", "width": "bogus"},
                         {"kind": "line", "from": [0, 0], "to": [9, 9], "heads": "both"}])
    assert op.owner == Owner.OUTSIDE and op.replace is False
    assert [kind for kind, _, _ in op.items] == ["line"] * 4
    geoms = [g for _, g, _ in op.items]
    assert [g["heads"] for g in geoms] == ["none", "end", "end", "both"]
    assert [g["width"] for g in geoms] == ["normal", "thick", "normal", "normal"]
    assert geoms[0]["points"] == [[1.0, 2.0], [30.0, 40.0]]
    assert op.items[1][2] == {"label": "go", "color": "red"}
    assert op.items[0][2] == {"label": "", "color": None}


def test_one_put_strokes_keeps_the_written_order_across_kinds_and_comes_after_the_others():
    ops = to_store_ops(_shapes([
        {"kind": "path", "points": [[0, 0], [5, 5]], "label": "p"},
        {"kind": "marker", "x": 1, "y": 1},
        {"kind": "arrow", "from": [0, 0], "to": [9, 9], "label": "a"},
        {"kind": "line", "from": [1, 1], "to": [9, 9], "label": "l"},
        {"kind": "note", "x": 1, "y": 2, "text": "t"},
    ], duration=7.0, effects=["glow"]))
    assert [type(op) for op in ops] == [ClearOwner, PutItems, AddText, PutStrokes]
    strokes = ops[3]
    assert [k for k, _, _ in strokes.items] == ["path", "line", "line"]
    assert [p["label"] for _, _, p in strokes.items] == ["p", "a", "l"]
    assert strokes.duration == 7.0 and [e.kind for e in strokes.effects] == ["glow"]


@pytest.mark.parametrize("bad", [None, "x", 5, [1], [1, 2, 3], ["a", 1], [NAN, 1], [1, INF], [True, 1], [1, False], {"x": 1, "y": 2}])
def test_a_line_with_a_bad_end_is_dropped_alone(bad):
    shapes = [{"kind": "line", "from": bad, "to": [5, 5]}, {"kind": "line", "from": [5, 5], "to": bad},
              {"kind": "arrow", "from": [0, 0], "to": [4, 4]}]
    (op,) = _strokes_of(shapes)
    assert len(op.items) == 1 and op.items[0][1]["points"] == [[0.0, 0.0], [4.0, 4.0]]


def test_a_line_with_equal_ends_is_dropped_and_tuples_are_accepted():
    assert _strokes_of([{"kind": "line", "from": [3, 3], "to": [3.0, 3.0]}]) == []
    (op,) = _strokes_of([{"kind": "line", "from": (1, 1), "to": (2, 3)}])
    assert op.items[0][1]["points"] == [[1.0, 1.0], [2.0, 3.0]]


def test_a_path_drops_bad_points_and_consecutive_duplicates():
    (op,) = _strokes_of([{"kind": "path", "points": [[0, 0], [0, 0], [NAN, 1], [True, 2], [1], [5, 5], [5, 5], [0, 0]]}])
    assert op.items[0][1]["points"] == [[0.0, 0.0], [5.0, 5.0], [0.0, 0.0]]
    assert op.items[0][1]["closed"] is False and op.items[0][1]["smooth"] is False


@pytest.mark.parametrize("points", [None, "ab", 5, {}, [], [[1, 1]], [[1, 1], [1, 1]], [[1, 1], [NAN, 2], [1, 1]]])
def test_a_path_with_fewer_than_two_distinct_points_is_dropped(points):
    assert _strokes_of([{"kind": "path", "points": points}]) == []
    assert _strokes_of([{"kind": "path"}]) == []


def test_closed_and_smooth_flags_and_the_two_point_closed_path():
    (op,) = _strokes_of([{"kind": "path", "points": [[0, 0], [5, 5], [9, 1]], "closed": True, "smooth": True},
                         {"kind": "path", "points": [[0, 0], [5, 5]], "closed": True},
                         {"kind": "path", "points": [[0, 0], [5, 5], [9, 1]], "closed": "yes", "smooth": 1}])
    assert [(g["closed"], g["smooth"]) for _, g, _ in op.items] == [(True, True), (False, False), (False, False)]


@pytest.mark.parametrize("count", [64, 65, 1000])
def test_a_long_path_reaches_the_store_and_is_cut_there_to_64(count):
    from src.overlay.drawing.model import DrawingStore
    ops = to_store_ops(_shapes([{"kind": "path", "points": [[i, i % 50] for i in range(count)]}]))
    store = DrawingStore(clock=lambda: 0.0, geometry=(0, 0, 2000, 1000))
    for op in ops:
        store.apply(op)
    (d,) = store.drawings()
    assert len(d.geometry["points"]) == 64


def test_stroke_items_count_toward_max_items_per_command():
    cap = VISUAL_CONFIG.max_items_per_command
    shapes = [{"kind": "arrow", "from": [0, 0], "to": [i + 1, 5]} for i in range(cap + 10)]
    (op,) = _strokes_of(shapes)
    assert len(op.items) == cap


def test_to_store_ops_stays_total_on_garbage_strokes():
    garbage = [None, 5, "x", [], {}, {"kind": "line"}, {"kind": "arrow", "from": {}, "to": []},
               {"kind": "path", "points": [[1e308, -1e308], [NAN, NAN]]},
               {"kind": "path", "points": [[10 ** 400, 1], [1, 2], [3, 4]]},
               {"kind": "line", "from": [1, 2], "to": [3, 4], "label": 5, "color": 7, "width": [], "heads": {}}]
    ops = to_store_ops(_shapes(garbage))
    assert isinstance(ops, list)
    for item in garbage:
        assert isinstance(to_store_ops(_shapes([item])), list)


# -- ellipse, mark, spotlight (#068 P2) --------------------------------------------------------

def _spotlights_of(shapes, **extra):
    from src.overlay.drawing.model import PutSpotlights
    return [op for op in to_store_ops(_shapes(shapes, **extra)) if isinstance(op, PutSpotlights)]


def test_ellipse_defaults_ry_to_rx_and_clamps_radii():
    (op,) = _strokes_of([{"kind": "ellipse", "x": 100, "y": 200, "rx": 80},
                         {"kind": "ellipse", "x": 1, "y": 2, "rx": 80, "ry": 40, "width": "thick", "label": "a", "color": "red"},
                         {"kind": "ellipse", "x": 1, "y": 2, "rx": 1, "ry": 99999},
                         {"kind": "ellipse", "x": 1, "y": 2, "rx": 50, "ry": NAN}])
    assert [i[0] for i in op.items] == ["ellipse"] * 4
    assert op.items[0][1] == {"x": 100.0, "y": 200.0, "rx": 80.0, "ry": 80.0, "width": "normal"}
    assert op.items[1][1]["ry"] == 40.0 and op.items[1][1]["width"] == "thick"
    assert op.items[1][2] == {"label": "a", "color": "red"}
    assert (op.items[2][1]["rx"], op.items[2][1]["ry"]) == (4.0, 4000.0)
    assert op.items[3][1]["ry"] == 50.0


@pytest.mark.parametrize("raw", [
    {"x": 1, "y": 2}, {"x": 1, "y": 2, "rx": 0}, {"x": 1, "y": 2, "rx": -5}, {"x": 1, "y": 2, "rx": NAN},
    {"x": 1, "y": 2, "rx": INF}, {"x": 1, "y": 2, "rx": True}, {"x": NAN, "y": 2, "rx": 9}, {"y": 2, "rx": 9},
    {"x": 1, "y": 2, "rx": "9"},
])
def test_an_ellipse_without_a_usable_centre_or_rx_is_dropped(raw):
    assert _strokes_of([{"kind": "ellipse", **raw}]) == []


def test_mark_style_width_and_box_cleaning():
    (op,) = _strokes_of([{"kind": "mark", "x": 10, "y": 20, "w": 300, "h": 24},
                         {"kind": "mark", "x": 10, "y": 20, "w": 300, "h": 24, "style": "strike", "width": "thin", "label": "l"},
                         {"kind": "mark", "x": 10, "y": 20, "w": 300, "h": 24, "style": "wavy"}])
    assert [i[0] for i in op.items] == ["mark"] * 3
    assert op.items[0][1] == {"x": 10.0, "y": 20.0, "w": 300.0, "h": 24.0, "style": "underline", "width": "normal"}
    assert op.items[1][1]["style"] == "strike" and op.items[1][1]["width"] == "thin"
    assert op.items[2][1]["style"] == "underline"


@pytest.mark.parametrize("raw", [
    {"x": 1, "y": 2, "w": 0, "h": 5}, {"x": 1, "y": 2, "w": 5, "h": 0}, {"x": 1, "y": 2, "w": -5, "h": 5},
    {"x": 1, "y": 2, "w": NAN, "h": 5}, {"x": 1, "y": 2, "w": 5}, {"x": INF, "y": 2, "w": 5, "h": 5},
    {"x": 1, "y": 2, "w": True, "h": 5},
])
def test_a_mark_without_a_usable_box_is_dropped(raw):
    assert _strokes_of([{"kind": "mark", **raw}]) == []


def test_spotlight_from_a_radius_or_a_box():
    import math
    (op,) = _spotlights_of([{"kind": "spotlight", "x": 100, "y": 200, "r": 120},
                            {"kind": "spotlight", "x": 100, "y": 200, "w": 300, "h": 400},
                            {"kind": "spotlight", "x": 1, "y": 2, "r": 1},
                            {"kind": "spotlight", "x": 1, "y": 2, "r": 99999},
                            {"kind": "spotlight", "x": 100, "y": 200, "r": 0, "w": 30, "h": 40}])
    assert op.replace is False
    geometries = [g for g, _ in op.items]
    assert geometries[0] == {"cx": 100.0, "cy": 200.0, "r": 120.0}
    assert geometries[1] == {"cx": 250.0, "cy": 400.0, "r": math.hypot(300, 400) / 2 + 12}
    assert geometries[2]["r"] == 16.0 and geometries[3]["r"] == 4000.0
    assert geometries[4] == {"cx": 115.0, "cy": 220.0, "r": 25.0 + 12}


@pytest.mark.parametrize("raw", [
    {"x": 1, "y": 2}, {"x": 1, "y": 2, "r": 0}, {"x": 1, "y": 2, "r": -3}, {"x": 1, "y": 2, "r": NAN},
    {"x": 1, "y": 2, "w": 5}, {"x": 1, "y": 2, "w": 0, "h": 5}, {"x": NAN, "y": 2, "r": 50}, {"y": 2, "r": 50},
])
def test_a_spotlight_with_neither_radius_nor_box_is_dropped(raw):
    assert _spotlights_of([{"kind": "spotlight", **raw}]) == []


def test_the_new_kinds_build_in_order_and_count_toward_the_cap():
    from src.overlay.drawing.model import PutSpotlights
    ops = to_store_ops(_shapes([
        {"kind": "spotlight", "x": 1, "y": 2, "r": 50},
        {"kind": "mark", "x": 1, "y": 2, "w": 5, "h": 5},
        {"kind": "ellipse", "x": 1, "y": 2, "rx": 9},
        {"kind": "line", "from": [0, 0], "to": [5, 5]},
    ]))
    assert [type(op) for op in ops] == [ClearOwner, PutStrokes, PutSpotlights]
    assert [i[0] for i in ops[1].items] == ["mark", "ellipse", "line"]
    cap = VISUAL_CONFIG.max_items_per_command
    shapes = [{"kind": "spotlight", "x": i, "y": 1, "r": 50} for i in range(cap + 10)]
    (op,) = _spotlights_of(shapes)
    assert len(op.items) == cap


def test_to_store_ops_stays_total_on_garbage_new_kinds():
    garbage = [{"kind": "ellipse"}, {"kind": "mark"}, {"kind": "spotlight"},
               {"kind": "ellipse", "x": 10 ** 400, "y": 1, "rx": 5}, {"kind": "mark", "x": 1, "y": 1, "w": "a", "h": []},
               {"kind": "spotlight", "x": {}, "y": [], "r": None}, {"kind": "ellipse", "x": 1, "y": 1, "rx": 5, "ry": {}}]
    for item in garbage:
        assert isinstance(to_store_ops(_shapes([item])), list)



def test_stroke_command_from_build_overlay_commands_goes_to_put_strokes_with_draw_on():
    from src.pointing import parse_reply_tags, build_overlay_commands, ScreenCapture
    from src.overlay.drawing.model import PutStrokes, DrawingStore
    from src.overlay.drawing.commands import to_store_ops
    from src.config import VISUAL_CONFIG

    capture = ScreenCapture("shot.png", 1000, 800, 0, 0, 1000, 800)
    tags = parse_reply_tags('Route: [PATH points=100,100;200,200;100,200;100,100 label="loop"]')
    cmds = build_overlay_commands(tags, capture, guidance_duration_sec=15, point_dwell_sec=3)
    assert len(cmds) == 1
    assert cmds[0]["action"] == "shapes"
    assert cmds[0]["effects"] == [{"type": "draw_on"}]

    ops = to_store_ops(cmds[0])
    put_strokes = [op for op in ops if isinstance(op, PutStrokes)]
    assert len(put_strokes) == 1
    stroke_op = put_strokes[0]
    assert len(stroke_op.items) == 1
    kind, geom, props = stroke_op.items[0]
    assert kind == "path"
    assert props["label"] == "loop"

    # Store resolves draw-on effect with default duration, and closed path arrives closed
    store = DrawingStore(clock=lambda: 0.0, geometry=(0, 0, 2000, 1000))
    store.apply(stroke_op)
    (drawing,) = store.drawings()
    draw_on_eff = [e for e in drawing.effects if e.kind == "draw_on"][0]
    assert dict(draw_on_eff.params)["duration_ms"] == VISUAL_CONFIG.draw_on_ms
    assert drawing.geometry["closed"] is True


# -- #143 P4b pin tests for _to_store_ops -----------------------------------------------------

@pytest.mark.parametrize("action, extra, expected_replace", [
    ("text", {}, False),
    ("text", {"clear_existing": None}, False),
    ("text", {"clear_existing": 0}, False),
    ("text", {"clear_existing": 1}, True),
    ("text", {"clear_existing": ""}, False),
    ("image", {"x": 1, "y": 2, "w": 3, "h": 4, "image_id": "fig-0123456789abcdef"}, False),
    ("image", {"x": 1, "y": 2, "w": 3, "h": 4, "image_id": "fig-0123456789abcdef", "clear_existing": None}, False),
    ("image", {"x": 1, "y": 2, "w": 3, "h": 4, "image_id": "fig-0123456789abcdef", "clear_existing": 0}, False),
    ("image", {"x": 1, "y": 2, "w": 3, "h": 4, "image_id": "fig-0123456789abcdef", "clear_existing": 1}, True),
    ("group", {"transform": {"affine": [1, 0, 0, 1, 0, 0]}}, False),
    ("group", {"transform": {"affine": [1, 0, 0, 1, 0, 0]}, "clear_existing": None}, False),
    ("group", {"transform": {"affine": [1, 0, 0, 1, 0, 0]}, "clear_existing": 0}, False),
    ("group", {"transform": {"affine": [1, 0, 0, 1, 0, 0]}, "clear_existing": 1}, True),
])
def test_pin_clear_existing_defaults_false_for_text_image_group(action, extra, expected_replace):
    (op,) = to_store_ops({"action": action, **extra})
    assert op.replace is expected_replace


def test_pin_image_fit_zero_size_and_duration():
    (op_neg,) = to_store_ops({
        "action": "image", "x": 1, "y": 2, "w": -10, "h": 0,
        "image_id": "fig-0123456789abcdef", "fit": "bogus", "duration": 0,
    })
    assert isinstance(op_neg, PutImage)
    assert (op_neg.w, op_neg.h) == (-10.0, 0.0)
    assert op_neg.fit == "contain"
    assert op_neg.duration is None

    (op_none_fit,) = to_store_ops({
        "action": "image", "x": 1, "y": 2, "w": 10, "h": 20,
        "image_id": "fig-0123456789abcdef", "fit": None, "duration": 3.5,
    })
    assert op_none_fit.fit == "contain"
    assert op_none_fit.duration == 3.5


def test_pin_group_transform_variants_and_logging(caplog):
    valid_quad = {
        "from": [[0, 0], [100, 0], [100, 100], [0, 100]],
        "to": [[10, 20], [120, 15], [110, 95], [5, 105]],
    }
    # Invalid affine does NOT fall back to a valid quad in the same dict.
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        assert to_store_ops({
            "action": "group", "owner": "frontline",
            "transform": {"affine": [1, 2, 3], "quad": valid_quad},
        }) == []
    assert any("invalid or degenerate transform" in r.getMessage() for r in caplog.records)

    # Tuple affine is accepted.
    (op_tuple,) = to_store_ops({
        "action": "group", "owner": "middleman",
        "transform": {"affine": (1, 0, 0, 1, 5, 6)},
        "children": "not-a-list",
        "duration": 9,
        "effects": ["fade"],
    })
    assert isinstance(op_tuple, PutGroup)
    assert op_tuple.children == ()
    assert op_tuple.duration == 9.0
    assert [e.kind for e in op_tuple.effects] == ["fade"]

    # Missing/malformed quad and empty transform dict return [].
    for idx, bad_t in enumerate([
        {},
        {"affine": "not-a-list"},
        {"quad": "not-a-dict"},
        {"quad": {"from": valid_quad["from"]}},
        {"quad": {"to": valid_quad["to"]}},
        {"quad": {"from": [[0, 0], [1, 0], [2, 0], [3, 0]], "to": valid_quad["to"]}},
    ]):
        assert to_store_ops({"action": "group", "owner": "outside", "transform": bad_t}) == [], idx

    # Non-dict transform logs its own message when not yet logged for that owner.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        assert to_store_ops({"action": "group", "owner": "orchestrator"}) == []
    assert any("missing or non-dict transform" in r.getMessage() for r in caplog.records)


def test_pin_group_children_edge_cases(caplog):
    with caplog.at_level(logging.WARNING, logger="src.overlay.drawing.commands"):
        (op,) = to_store_ops({
            "action": "group",
            "owner": "outside",
            "transform": {"affine": [1, 0, 0, 1, 0, 0]},
            "children": [
                "not-a-dict",
                {"kind": "unknown_kind", "x": 1, "y": 1},
                {"kind": "marker", "x": 1},
                {"kind": "marker", "y": 1},
                {"kind": "highlight", "x": 1, "y": 2, "w": 3},
                {"kind": "text", "x": 1},
                {"kind": "text", "x": 1, "y": 2, "text": 999, "style": 123},
                {"kind": "image", "x": 1, "y": 2, "w": 3, "h": 4, "image_id": "fig-0123456789abcdef", "fit": "bogus"},
                {"kind": "image", "x": 1, "y": 2, "w": 3, "h": 4, "image_id": "fig-0123456789abcdef", "fit": "stretch"},
                {"kind": "image", "x": 1, "y": 2, "w": 3, "image_id": "fig-0123456789abcdef"},
            ],
        })
    assert not caplog.records
    assert op.children == (
        {"kind": "text", "x": 1.0, "y": 2.0, "text": "", "color": None, "style": 123},
        {"kind": "image", "x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0, "image_id": "fig-0123456789abcdef", "fit": "contain"},
        {"kind": "image", "x": 1.0, "y": 2.0, "w": 3.0, "h": 4.0, "image_id": "fig-0123456789abcdef", "fit": "stretch"},
    )


def test_pin_clear_pointer_and_text_edge_cases():
    assert to_store_ops({"action": "clear", "owner": "invalid"}) == [
        ClearOwner(Owner.OUTSIDE), ResetFlight(Owner.OUTSIDE),
    ]
    ptr = {"action": "cursor", "x": 1, "y": 2, "effects": ["pulse"]}
    assert to_store_ops(ptr) == [PointerCommand(ptr)]
    (text_op,) = to_store_ops({
        "action": "text", "x": 5, "y": 6, "text": "hi", "color": "", "style": None, "duration": -2,
    })
    assert text_op == AddText(Owner.OUTSIDE, 5.0, 6.0, "hi", color=None, style="auto", replace=False, duration=None, effects=())
    assert to_store_ops({"action": "shapes", "shapes": [{"kind": "marker", "x": 1, "y": 2}], "effects": ["pulse"]})[1].effects[0].kind == "pulse"
    assert to_store_ops({"action": "caption", "text": "c", "effects": ["bad"]}) == [AddCaption(Owner.OUTSIDE, "c", 4.0, effects=())]
