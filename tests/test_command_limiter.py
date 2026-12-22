"""
Overlay update rate limiter (src/command_limiter.py, backlog #013), driven by a fake clock.
Run: python -m pytest tests/test_command_limiter.py
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.command_limiter import OverlayCommandLimiter, coalesce_commands


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_limiter(rate=3.0, burst=5):
    clock, logs = FakeClock(), []
    return OverlayCommandLimiter(rate, burst, clock=clock, log=logs.append), clock, logs


def point(x):
    return {"action": "cursor", "x": x, "y": 0, "label": str(x)}


PROMPT_BAR_ANSWER = [
    {"action": "clear"},
    {"action": "highlight", "regions": [{"x": 0, "y": 0, "w": 10, "h": 10, "label": "box"}], "clear_existing": True},
    {"action": "cursors", "markers": [{"x": 1, "y": 1, "label": "1. Step"}], "clear_existing": True},
    {"action": "caption", "text": "Banner"},
    {"action": "cursor", "x": 5, "y": 5, "label": "here"},
]


def test_single_prompt_bar_answer_is_applied_immediately_and_intact():
    limiter, _, logs = make_limiter()
    limiter.add(list(PROMPT_BAR_ANSWER))
    assert limiter.take_ready() == PROMPT_BAR_ANSWER  # same tick, same order, nothing dropped
    assert logs == []


def test_flood_is_capped_at_the_configured_rate_and_ends_on_latest_state():
    limiter, clock, logs = make_limiter(rate=3.0, burst=5)
    applied_updates = []  # (time, commands)
    # 60 ticks per second for 4 seconds, an agent sending a new point every tick
    for tick in range(240):
        clock.now = 1000.0 + tick / 60.0
        limiter.add([point(tick)])
        ready = limiter.take_ready()
        if ready:
            applied_updates.append((clock.now, ready))

    # Burst of 5 up front, then about 3 per second for the remaining time
    assert len(applied_updates) <= 5 + 3 * 4 + 1
    after_burst = [t for t, _ in applied_updates[5:]]
    gaps = [b - a for a, b in zip(after_burst, after_burst[1:])]
    assert gaps and min(gaps) >= 1 / 3.0 - 1 / 60.0      # never faster than the rate (one-tick slack)
    assert all(len(commands) == 1 for _, commands in applied_updates)  # each update is one coalesced point

    # The flood stops: the newest point is eventually applied, then throttling ends
    last_sent = 239
    for tick in range(240, 300):
        clock.now = 1000.0 + tick / 60.0
        ready = limiter.take_ready()
        if ready:
            applied_updates.append((clock.now, ready))
    assert applied_updates[-1][1] == [point(last_sent)]
    assert len(logs) == 2                                  # one "throttling" and one "ended" line
    assert "throttling updates" in logs[0] and "ended" in logs[1]


def test_clear_drops_everything_queued_before_it():
    commands = [point(1), {"action": "caption", "text": "old"}, {"action": "clear"}, point(2)]
    assert coalesce_commands(commands) == [{"action": "clear"}, point(2)]


def test_newest_command_of_each_kind_wins_and_order_follows_last_arrival():
    # In #081 A2b Decision 13, captions are no longer coalesced (captions stack);
    # cursor coalesces to the latest position while keeping captions in arrival order.
    commands = [point(1), {"action": "caption", "text": "a"}, point(2), {"action": "caption", "text": "b"}]
    assert coalesce_commands(commands) == [{"action": "caption", "text": "a"}, point(2), {"action": "caption", "text": "b"}]


def test_captions_are_not_coalesced_and_stack():
    commands = [
        {"action": "caption", "owner": "frontline", "text": "c1"},
        {"action": "caption", "owner": "frontline", "text": "c2"},
        {"action": "caption", "owner": "middleman", "text": "c3"},
    ]
    assert coalesce_commands(commands) == commands


def test_cursor_state_survives_an_agents_clear_and_stays_last():
    # Decision 3 & 13: An agent's clear never drops cursor_state; cursor_state stays last
    commands = [
        {"action": "cursor_state", "owner": "frontline", "state": "thinking"},
        {"action": "clear", "owner": "frontline"},
    ]
    assert coalesce_commands(commands) == [
        {"action": "clear", "owner": "frontline"},
        {"action": "cursor_state", "owner": "frontline", "state": "thinking"},
    ]


def test_owner_aware_coalescing_table_row_by_row():
    # 1. cursors and highlight: latest per (owner, action) wins
    cmds = [
        {"action": "cursors", "owner": "frontline", "markers": [{"x": 1, "y": 1}], "clear_existing": True},
        {"action": "cursors", "owner": "middleman", "markers": [{"x": 2, "y": 2}], "clear_existing": True},
        {"action": "cursors", "owner": "frontline", "markers": [{"x": 3, "y": 3}], "clear_existing": True},
    ]
    # Middleman's marker and Frontline's second marker survive
    assert coalesce_commands(cmds) == [
        {"action": "cursors", "owner": "middleman", "markers": [{"x": 2, "y": 2}], "clear_existing": True},
        {"action": "cursors", "owner": "frontline", "markers": [{"x": 3, "y": 3}], "clear_existing": True},
    ]

    # 2. cursor: global latest wins across owners
    cmds2 = [
        {"action": "cursor", "owner": "frontline", "x": 10, "y": 10},
        {"action": "cursor", "owner": "middleman", "x": 20, "y": 20},
    ]
    assert coalesce_commands(cmds2) == [{"action": "cursor", "owner": "middleman", "x": 20, "y": 20}]

    # 3. clear: latest per owner wins, drops only that owner's drawings
    cmds3 = [
        {"action": "cursors", "owner": "frontline", "markers": [{"x": 1, "y": 1}]},
        {"action": "cursors", "owner": "middleman", "markers": [{"x": 2, "y": 2}]},
        {"action": "clear", "owner": "frontline"},
    ]
    assert coalesce_commands(cmds3) == [
        {"action": "cursors", "owner": "middleman", "markers": [{"x": 2, "y": 2}]},
        {"action": "clear", "owner": "frontline"},
    ]


def test_mixed_owners_keep_arrival_order_and_clear_isolation():
    cmds = [
        {"action": "cursors", "owner": "frontline", "markers": [{"x": 1, "y": 1}]},
        {"action": "highlight", "owner": "middleman", "regions": [{"x": 10, "y": 10, "w": 20, "h": 20}]},
        {"action": "caption", "owner": "frontline", "text": "FL"},
        {"action": "clear", "owner": "middleman"},
    ]
    # Middleman clear drops Middleman highlight, but Frontline's cursors & caption stay intact
    assert coalesce_commands(cmds) == [
        {"action": "cursors", "owner": "frontline", "markers": [{"x": 1, "y": 1}]},
        {"action": "caption", "owner": "frontline", "text": "FL"},
        {"action": "clear", "owner": "middleman"},
    ]


def test_limiter_clear_resets_throttling_and_pending_commands():
    limiter, clock, logs = make_limiter(rate=3.0, burst=5)
    # Exhaust burst
    for _ in range(5):
        limiter.add([point(1)])
        limiter.take_ready()

    # Now throttled
    limiter.add([point(2)])
    assert limiter.take_ready() == []
    assert limiter.throttling is True
    assert len(limiter.pending) == 1

    # Call clear()
    limiter.clear()
    assert limiter.pending == []
    assert limiter.throttling is False
    # F7: bucket is NOT refilled by clear()
    assert limiter.tokens < 1.0
    limiter.add([point(3)])
    assert limiter.take_ready() == []


def test_appending_marker_commands_merge_their_items():
    first = {"action": "cursors", "markers": [{"x": 1, "y": 1}], "clear_existing": True}
    second = {"action": "cursors", "markers": [{"x": 2, "y": 2}], "clear_existing": False}
    merged = coalesce_commands([first, second])
    assert merged == [{"action": "cursors", "markers": [{"x": 1, "y": 1}, {"x": 2, "y": 2}], "clear_existing": True}]
    replacing = {"action": "cursors", "markers": [{"x": 3, "y": 3}], "clear_existing": True}
    assert coalesce_commands([first, second, replacing]) == [replacing]


def test_unknown_actions_pass_through():
    unknown = {"action": "future_thing", "value": 1}
    assert coalesce_commands([unknown, point(1)]) == [point(1), unknown]


def test_coalesced_cross_owner_cursor_and_clear_cancels_without_ending_prior_flight():
    # Outside cursor then outside clear in same batch cancel each other out (F8)
    cmds = [
        {"action": "cursor", "owner": "outside", "x": 100, "y": 200},
        {"action": "clear", "owner": "outside"},
    ]
    # Coalescing drops the outside cursor because it came from the clearing owner
    assert coalesce_commands(cmds) == [{"action": "clear", "owner": "outside"}]


def test_text_notes_are_not_coalesced_and_dropped_on_clear():
    # #081 A4a Decision 3: text is treated like caption (never coalesced, drops on owner clear)
    commands = [
        {"action": "text", "owner": "frontline", "text": "t1"},
        {"action": "text", "owner": "frontline", "text": "t2"},
        {"action": "text", "owner": "middleman", "text": "t3"},
    ]
    assert coalesce_commands(commands) == commands

    # An agent's clear drops that owner's prior text notes
    with_clear = [
        {"action": "text", "owner": "frontline", "text": "t1"},
        {"action": "clear", "owner": "frontline"},
        {"action": "text", "owner": "middleman", "text": "t3"},
    ]
    assert coalesce_commands(with_clear) == [
        {"action": "clear", "owner": "frontline"},
        {"action": "text", "owner": "middleman", "text": "t3"},
    ]

def test_images_and_groups_are_not_coalesced_and_dropped_on_clear():
    # #081 A4b Decision 4 & limiter rule: image and group are never coalesced, like text; clear drops them
    commands = [
        {"action": "image", "owner": "frontline", "image_id": "fig-0123456789abcdef", "x": 10, "y": 10, "w": 100, "h": 100},
        {"action": "group", "owner": "frontline", "children": []},
        {"action": "image", "owner": "middleman", "image_id": "fig-abcdef0123456789", "x": 20, "y": 20, "w": 100, "h": 100},
    ]
    assert coalesce_commands(commands) == commands

    # Clear drops that owner's prior images and groups
    with_clear = [
        {"action": "image", "owner": "frontline", "image_id": "fig-0123456789abcdef", "x": 10, "y": 10, "w": 100, "h": 100},
        {"action": "group", "owner": "frontline", "children": []},
        {"action": "clear", "owner": "frontline"},
        {"action": "image", "owner": "middleman", "image_id": "fig-abcdef0123456789", "x": 20, "y": 20, "w": 100, "h": 100},
    ]
    assert coalesce_commands(with_clear) == [
        {"action": "clear", "owner": "frontline"},
        {"action": "image", "owner": "middleman", "image_id": "fig-abcdef0123456789", "x": 20, "y": 20, "w": 100, "h": 100},
    ]


# -- shapes (#082 P1) --------------------------------------------------------------------------

import random

import pytest

from src.config import VISUAL_CONFIG
from src.overlay.drawing.commands import PointerCommand, ResetFlight, to_store_ops
from src.overlay.drawing.model import DrawingLimits, DrawingStore


def shapes_cmd(owner="outside", n=1, clear_existing=None, **extra):
    cmd = {"action": "shapes", "owner": owner,
           "shapes": [{"kind": "marker", "x": i, "y": 1, "label": f"m{i}"} for i in range(n)]}
    if clear_existing is not None:
        cmd["clear_existing"] = clear_existing
    cmd.update(extra)
    return cmd


def test_shapes_replacing_drops_the_owners_earlier_drawings_but_not_clear_cursor_or_others():
    batch = [
        {"action": "cursors", "owner": "outside", "markers": [{"x": 1, "y": 1}]},
        {"action": "highlight", "owner": "outside", "regions": [{"x": 1, "y": 1, "w": 2, "h": 2}]},
        {"action": "caption", "owner": "outside", "text": "c"},
        {"action": "text", "owner": "outside", "text": "t"},
        {"action": "image", "owner": "outside", "image_id": "fig-0123456789abcdef", "x": 0, "y": 0, "w": 1, "h": 1},
        {"action": "group", "owner": "outside", "children": []},
        shapes_cmd(n=1),
        {"action": "clear", "owner": "frontline"},
        {"action": "text", "owner": "frontline", "text": "kept"},
    ]
    earlier = [
        {"action": "clear", "owner": "outside"},
        {"action": "cursor", "owner": "outside", "x": 1, "y": 1},
        {"action": "cursors", "owner": "middleman", "markers": [{"x": 9, "y": 9}]},
        {"action": "cursor_state", "owner": "outside", "state": "idle"},
    ]
    result = coalesce_commands(earlier + batch)
    assert result == [earlier[0], earlier[1], earlier[2], batch[6], batch[7], batch[8], earlier[3]]


def test_shapes_appending_merges_only_with_the_latest_last_entry_and_equal_duration_and_effects():
    first = shapes_cmd(n=1, duration=5, effects=["fade"])
    second = shapes_cmd(n=2, clear_existing=False, duration=5, effects=["fade"])
    merged = coalesce_commands([first, second])
    assert len(merged) == 1
    assert merged[0]["clear_existing"] is True  # the earlier entry's
    assert merged[0]["shapes"] == first["shapes"] + second["shapes"]

    for other in (shapes_cmd(n=2, clear_existing=False, duration=6, effects=["fade"]),
                  shapes_cmd(n=2, clear_existing=False, duration=5),
                  shapes_cmd(n=2, clear_existing=False, duration=5, effects=["pulse"])):
        assert coalesce_commands([first, other]) == [first, other]

    between = {"action": "cursors", "owner": "outside", "markers": [{"x": 1, "y": 1}]}
    assert coalesce_commands([first, between, second]) == [first, between, second]
    other_owner = {"action": "text", "owner": "frontline", "text": "x"}
    assert len(coalesce_commands([first, other_owner, second])) == 2  # the other owner's entry doesn't block


def test_appending_cursors_do_not_merge_across_a_shapes_entry():
    c1 = {"action": "cursors", "owner": "outside", "markers": [{"x": 1, "y": 1}]}
    s = shapes_cmd(clear_existing=False)
    c2 = {"action": "cursors", "owner": "outside", "markers": [{"x": 2, "y": 2}], "clear_existing": False}
    assert coalesce_commands([c1, s, c2]) == [c1, s, c2]


# The equivalence contract: for one owner (and across owners, captions aside), applying the coalesced
# batch leaves the same live drawings as applying the commands one at a time.

class _Clock:
    def __call__(self):
        return 500.0


def _new_store():
    return DrawingStore(clock=_Clock(), geometry=(0, 0, 4000, 4000),
                        limits=DrawingLimits.from_visual_config(VISUAL_CONFIG))


def _apply_all(commands):
    store = _new_store()
    for command in commands:
        for op in to_store_ops(command):
            if not isinstance(op, (ResetFlight, PointerCommand)):
                store.apply(op)
    return store


def _live(store, with_captions=True):
    """Each owner's live drawings (kind, geometry, props, lifetime, effects) in paint order. The contract
    is this set of drawings only: the order across owners, the z order across kinds, and which drawings
    fill the animating slots (`max_animating`) when more than that many pulse are not part of it."""
    live = {}
    for d in store.drawings():
        if d.state != "leaving" and (with_captions or d.kind != "caption"):
            live.setdefault(d.owner.value, []).append((d.kind, dict(d.geometry), dict(d.props), d.expires_at, d.effects))
    return live


def assert_equivalent(batch, with_captions=True):
    one_by_one = _live(_apply_all(batch), with_captions)
    coalesced = _live(_apply_all(coalesce_commands(batch)), with_captions)
    assert coalesced == one_by_one, batch


def _hand_batches(owner):
    def s(**kw):
        return shapes_cmd(owner=owner, **kw)

    def cur(x, **kw):
        return {"action": "cursors", "owner": owner, "markers": [{"x": x, "y": 1, "label": f"c{x}"}], **kw}

    def hl(x, **kw):
        return {"action": "highlight", "owner": owner, "regions": [{"x": x, "y": 1, "w": 5, "h": 5}], **kw}

    def txt(t, **kw):
        return {"action": "text", "owner": owner, "x": 3, "y": 3, "text": t, **kw}

    cap = {"action": "caption", "owner": owner, "text": "cap"}
    clr = {"action": "clear", "owner": owner}
    ptr = {"action": "cursor", "owner": owner, "x": 1, "y": 1}
    return [
        [s(n=2), s(n=1, clear_existing=False), s(n=1, clear_existing=False)],
        [s(n=2, duration=5), s(n=1, clear_existing=False, duration=9), s(n=1, clear_existing=False, duration=9)],
        [s(n=2, effects=["pulse"]), s(n=1, clear_existing=False), s(n=2, clear_existing=False, effects=["pulse"])],
        [cur(1), s(n=1, clear_existing=False), cur(2, clear_existing=False)],
        [cur(1), s(n=1, clear_existing=False), cur(2)],
        [hl(1), s(n=1, clear_existing=False), hl(2, clear_existing=False), s(n=1, clear_existing=False)],
        [cur(1), txt("a"), cap, s(n=1), txt("b"), cur(3, clear_existing=False)],
        [s(n=2), clr, s(n=1, clear_existing=False), ptr],
        [txt("a"), s(n=1, clear_existing=False), txt("b", clear_existing=True), s(n=1, clear_existing=False)],
        [s(n=1), cap, cap, cap, cap, s(n=1, clear_existing=False)],
        [s(n=1, clear_existing=False), s(n=1, clear_existing=False), clr, s(n=1, clear_existing=False)],
        [cur(1), hl(1), cap, txt("a"), s(n=1), cur(2), hl(2, clear_existing=False)],
        [s(n=0), s(n=1, clear_existing=False), s(n=0)],
        [s(n=0, clear_existing=False), s(n=1, clear_existing=False)],
    ]


@pytest.mark.parametrize("batch", _hand_batches("outside"))
def test_coalescing_equals_applying_one_by_one_for_one_owner(batch):
    assert_equivalent(batch)


def test_coalescing_equals_applying_one_by_one_for_two_owners():
    for first, second in zip(_hand_batches("outside"), _hand_batches("frontline")):
        zipped = [c for pair in zip(first, second) for c in pair] + first[len(second):] + second[len(first):]
        for interleaved in (first + second, zipped):
            assert_equivalent(interleaved, with_captions=False)  # captions across owners: see the docstring


def _random_command(rng, owner):
    kind = rng.choice(["cursors", "highlight", "caption", "text", "shapes", "shapes", "shapes", "clear", "cursor"])
    replace = rng.choice([True, False, None])
    extra = {} if replace is None else {"clear_existing": replace}
    if kind == "cursors":
        return {"action": "cursors", "owner": owner, "markers": [{"x": rng.randint(0, 99), "y": 1}], **extra}
    if kind == "highlight":
        return {"action": "highlight", "owner": owner, "regions": [{"x": rng.randint(0, 99), "y": 1, "w": 4, "h": 4}], **extra}
    if kind == "caption":
        return {"action": "caption", "owner": owner, "text": f"cap{rng.randint(0, 9)}"}
    if kind == "text":
        return {"action": "text", "owner": owner, "x": 1, "y": 2, "text": f"t{rng.randint(0, 9)}", **extra}
    if kind == "shapes":
        items = []
        for _ in range(rng.randint(0, 3)):
            which = rng.choice(["marker", "highlight", "note"])
            item = {"kind": which, "x": rng.randint(0, 99), "y": rng.randint(0, 99)}
            if which == "highlight":
                item.update(w=3, h=3)
            if which == "note":
                item["text"] = f"n{rng.randint(0, 9)}"
            items.append(item)
        cmd = {"action": "shapes", "owner": owner, "shapes": items, **extra}
        if rng.random() < 0.5:
            cmd["duration"] = rng.choice([5, 9])
        if rng.random() < 0.3:
            cmd["effects"] = rng.choice([["fade"], ["pulse"]])
        return cmd
    if kind == "clear":
        return {"action": "clear", "owner": owner}
    return {"action": "cursor", "owner": owner, "x": 1, "y": 1}


def test_coalescing_equals_applying_one_by_one_over_200_seeded_batches():
    rng = random.Random(8201)
    for index in range(200):
        owners = ["outside"] if index % 2 == 0 else ["outside", "frontline"]
        batch = [_random_command(rng, rng.choice(owners)) for _ in range(rng.randint(1, 7))]
        assert_equivalent(batch, with_captions=len(owners) == 1)


@pytest.mark.parametrize("action,item_key", [("cursors", "markers"), ("highlight", "regions")])
def test_list_actions_do_not_merge_over_max_items_per_command(action, item_key):
    from src.config import VISUAL_CONFIG

    cap = VISUAL_CONFIG.max_items_per_command
    half = cap // 2
    half_plus = half + 1
    at_cap_first = {"action": action, item_key: [{"x": i, "y": 1} for i in range(half)], "clear_existing": True}
    at_cap_second = {"action": action, item_key: [{"x": i, "y": 2} for i in range(cap - half)], "clear_existing": False}
    merged = coalesce_commands([at_cap_first, at_cap_second])
    assert len(merged) == 1
    assert len(merged[0][item_key]) == cap

    first = {"action": action, item_key: [{"x": i, "y": 1} for i in range(half_plus)], "clear_existing": True}
    second = {"action": action, item_key: [{"x": i, "y": 2} for i in range(half_plus)], "clear_existing": False}
    out = coalesce_commands([first, second])
    assert len(out) == 2
    assert len(out[0][item_key]) == half_plus
    assert len(out[1][item_key]) == half_plus


@pytest.mark.parametrize("action,item_key", [("cursors", "markers"), ("highlight", "regions")])
def test_list_actions_do_not_merge_across_group(action, item_key):
    first = {"action": action, item_key: [{"x": 1, "y": 1}], "clear_existing": True}
    group = {"action": "group", "id": "g1", "commands": []}
    second = {"action": action, item_key: [{"x": 2, "y": 2}], "clear_existing": False}
    out = coalesce_commands([first, group, second])
    assert [c["action"] for c in out] == [action, "group", action]
