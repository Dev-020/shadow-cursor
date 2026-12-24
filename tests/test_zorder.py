"""
The wanted window layering, as data (backlog #029).

The order this file asserts — prompt bar, shadow cursor, response card, drawings — is the
feature: the card must stay readable under highlights and markers, and the cursor must stay
visible over the card.

Two measured Win32 facts are encoded here and are easy to get backwards, so each has its own
test (evidence: internal notes §8):

  * `hWndInsertAfter` places the positioned window BEHIND the named window, so the chain
    starts at the frontmost layer;
  * inserting after a non-topmost window clears `WS_EX_TOPMOST`, so a hidden layer must be
    skipped rather than used as an anchor.

No Qt, no Windows: src/zorder.py is pure functions over plain tuples.
Run: python -m pytest tests/test_zorder.py
"""
# QT_QPA_PLATFORM: desktop-only (measured 2026-12-23, 1/20 failed offscreen:
# test_visible_tooltip_stays_in_front_of_restacked_layers_and_hidden_takes_no_part; #151).

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest

from src.zorder import (
    HWND_TOPMOST,
    LAYER_ORDER,
    Layer,
    WindowStack,
    plan_layer_names,
    stacking_plan,
)

# Stand-in window handles, distinct and readable in a failure message.
BAR, CURSOR, CARD, HUD, DRAWINGS = 0xB1, 0xC0, 0xCA, 0x4D, 0xD0


def all_layers(**visibility):
    """Every layer visible unless a keyword says otherwise."""
    handles = {"bar": BAR, "cursor": CURSOR, "card": CARD, "drawings": DRAWINGS}
    return [Layer(name, hwnd, visibility.get(name, True)) for name, hwnd in handles.items()]


# ---- the order itself ----------------------------------------------------

def test_the_wanted_order_is_bar_cursor_card_drawings():
    assert LAYER_ORDER == ("bar", "cursor", "card", "hud", "drawings")


def test_the_plan_chains_from_the_front_so_the_card_lands_between_cursor_and_drawings():
    """
    The whole point of #029: the card sits under the cursor and over the drawings.

    Read the pairs as "put A behind B": the cursor goes to the top of the topmost band, the
    card goes behind the cursor, the drawings go behind the card.
    """
    plan = stacking_plan(all_layers(bar=False))
    assert plan == [
        (CURSOR, HWND_TOPMOST),
        (CARD, CURSOR),
        (DRAWINGS, CARD),
    ]


def test_the_bar_goes_in_front_of_everything_while_it_is_visible():
    plan = stacking_plan(all_layers())
    assert plan == [
        (BAR, HWND_TOPMOST),
        (CURSOR, BAR),
        (CARD, CURSOR),
        (DRAWINGS, CARD),
    ]


def test_registration_order_does_not_matter():
    shuffled = list(reversed(all_layers()))
    assert stacking_plan(shuffled) == stacking_plan(all_layers())


def test_the_plan_is_stable():
    """Applying the same plan twice is a no-op, so the ~2 s watchdog cannot drift the order."""
    assert stacking_plan(all_layers()) == stacking_plan(all_layers())


# ---- skipping, and never anchoring to a window that is not topmost -------

def test_a_hidden_card_is_skipped_and_the_drawings_anchor_to_the_cursor():
    """
    Measured: inserting after a non-topmost window clears WS_EX_TOPMOST. A hidden card is not
    in the topmost band, so anchoring the drawings to it would silently demote them.
    """
    plan = stacking_plan(all_layers(bar=False, card=False))
    assert plan == [(CURSOR, HWND_TOPMOST), (DRAWINGS, CURSOR)]
    assert all(insert_after != CARD for _hwnd, insert_after in plan)


def test_a_layer_without_a_handle_is_skipped():
    layers = [Layer("cursor", 0, True), Layer("card", CARD, True), Layer("drawings", DRAWINGS, True)]
    assert stacking_plan(layers) == [(CARD, HWND_TOPMOST), (DRAWINGS, CARD)]


def test_only_the_frontmost_visible_layer_uses_hwnd_topmost():
    for hidden in ({}, {"bar": False}, {"bar": False, "cursor": False}, {"card": False}):
        plan = stacking_plan(all_layers(**hidden))
        assert plan[0][1] == HWND_TOPMOST
        assert all(insert_after != HWND_TOPMOST for _hwnd, insert_after in plan[1:])


def test_every_anchor_after_the_first_is_a_window_placed_earlier_in_the_same_plan():
    plan = stacking_plan(all_layers())
    placed = []
    for hwnd, insert_after in plan:
        if insert_after != HWND_TOPMOST:
            assert insert_after in placed, f"{hex(hwnd)} anchored to a window not yet placed"
        placed.append(hwnd)


def test_an_empty_or_all_hidden_stack_plans_nothing():
    assert stacking_plan([]) == []
    assert stacking_plan(all_layers(bar=False, cursor=False, card=False, drawings=False)) == []


def test_an_unknown_layer_name_raises_rather_than_being_dropped():
    with pytest.raises(ValueError):
        stacking_plan([Layer("tray", 0x7A, True)])


def test_plan_layer_names_reports_front_to_back():
    assert plan_layer_names(all_layers() + [Layer("hud", HUD)]) == [
        "bar", "cursor", "card", "hud", "drawings"
    ]
    assert plan_layer_names(all_layers(bar=False, card=False)) == ["cursor", "drawings"]


def test_the_hud_lands_between_the_card_and_the_drawings():
    plan = stacking_plan(all_layers(bar=False) + [Layer("hud", HUD)])
    assert plan == [
        (CURSOR, HWND_TOPMOST),
        (CARD, CURSOR),
        (HUD, CARD),
        (DRAWINGS, HUD),
    ]


# ---- WindowStack ---------------------------------------------------------

class RecordingApply:
    def __init__(self):
        self.plans = []

    def __call__(self, plan):
        self.plans.append(list(plan))


def test_the_stack_reads_handles_and_visibility_at_restack_time():
    applied = RecordingApply()
    stack = WindowStack(applied)
    state = {"card_visible": False}
    stack.register("cursor", lambda: (CURSOR, True))
    stack.register("card", lambda: (CARD, state["card_visible"]))
    stack.register("drawings", lambda: (DRAWINGS, True))

    assert stack.restack() == [(CURSOR, HWND_TOPMOST), (DRAWINGS, CURSOR)]
    state["card_visible"] = True
    assert stack.restack() == [(CURSOR, HWND_TOPMOST), (CARD, CURSOR), (DRAWINGS, CARD)]
    assert applied.plans[-1] == stack.last_plan


def test_the_stack_always_applies_even_when_the_plan_is_unchanged():
    """
    A foreign window raising itself to HWND_TOPMOST changes the Z-order without changing our
    plan. Skipping an unchanged plan would skip exactly what the ~2 s watchdog is for.
    """
    applied = RecordingApply()
    stack = WindowStack(applied)
    stack.register("cursor", lambda: (CURSOR, True))
    stack.register("drawings", lambda: (DRAWINGS, True))
    for _ in range(3):
        stack.restack()
    assert len(applied.plans) == 3
    assert applied.plans[0] == applied.plans[1] == applied.plans[2]


def test_a_source_that_raises_drops_only_its_own_layer():
    """A window closed between registration and the restack must not break the 60 FPS tick."""
    def gone():
        raise RuntimeError("window already destroyed")

    applied = RecordingApply()
    stack = WindowStack(applied)
    stack.register("cursor", lambda: (CURSOR, True))
    stack.register("card", gone)
    stack.register("drawings", lambda: (DRAWINGS, True))
    assert stack.restack() == [(CURSOR, HWND_TOPMOST), (DRAWINGS, CURSOR)]


def test_nothing_is_applied_when_no_layer_is_stackable():
    applied = RecordingApply()
    stack = WindowStack(applied)
    stack.register("cursor", lambda: (CURSOR, False))
    assert stack.restack() == []
    assert applied.plans == []


def test_registering_an_unknown_layer_raises():
    stack = WindowStack(RecordingApply())
    with pytest.raises(ValueError):
        stack.register("tray", lambda: (0x7A, True))


def test_a_zero_false_layer_is_skipped_by_window_stack():
    """A source returning (0, False) (e.g. a hidden card without a native HWND) is skipped."""
    applied = RecordingApply()
    stack = WindowStack(applied)
    stack.register("cursor", lambda: (CURSOR, True))
    stack.register("card", lambda: (0, False))
    stack.register("drawings", lambda: (DRAWINGS, True))
    assert stack.restack() == [(CURSOR, HWND_TOPMOST), (DRAWINGS, CURSOR)]


@pytest.mark.medium
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Z-order check")
def test_visible_tooltip_stays_in_front_of_restacked_layers_and_hidden_takes_no_part():
    """After WindowStack.restack() -> apply_stacking(), a visible ToolTip is above all layers and a hidden one is untouched (#110)."""
    import win32con
    import win32gui
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication, QWidget

    from src.win32_window import apply_stacking

    app = QApplication.instance() or QApplication(sys.argv)
    layer_a = QWidget(
        None,
        Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool,
    )
    layer_b = QWidget(
        None,
        Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool,
    )
    visible_tip = QWidget(None, Qt.WindowType.ToolTip)
    hidden_tip = QWidget(None, Qt.WindowType.ToolTip)

    def _z_index(hwnd: int) -> int:
        # Walk GW_HWNDPREV from hwnd to the top of the Z-order; smaller = closer to front.
        pos = 0
        cur = hwnd
        while cur:
            cur = win32gui.GetWindow(cur, win32con.GW_HWNDPREV)
            if cur:
                pos += 1
        return pos

    try:
        layer_a.setGeometry(100, 100, 120, 80)
        layer_b.setGeometry(120, 120, 120, 80)
        visible_tip.setGeometry(110, 110, 80, 30)
        # Show tooltip first, then layer_a/layer_b, then restack via WindowStack.
        visible_tip.show()
        layer_a.show()
        layer_b.show()
        for _ in range(5):
            app.processEvents()

        stack = WindowStack(apply_stacking)
        stack.register("cursor", lambda: (int(layer_a.winId()), layer_a.isVisible()))
        stack.register("hud", lambda: (int(layer_b.winId()), layer_b.isVisible()))
        plan = stack.restack()
        for _ in range(5):
            app.processEvents()

        assert plan == [(int(layer_a.winId()), HWND_TOPMOST), (int(layer_b.winId()), int(layer_a.winId()))]
        tip_z = _z_index(int(visible_tip.winId()))
        a_z = _z_index(int(layer_a.winId()))
        b_z = _z_index(int(layer_b.winId()))
        assert tip_z < a_z < b_z, f"Expected tip ({tip_z}) in front of layer_a ({a_z}) and layer_b ({b_z})"
        assert not hidden_tip.isVisible()
        assert not hidden_tip.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
    finally:
        hidden_tip.close()
        visible_tip.close()
        layer_b.close()
        layer_a.close()
