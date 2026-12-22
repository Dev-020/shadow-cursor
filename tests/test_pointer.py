"""
Tests for the Pointer (#081 A1a): the Shadow Cursor's state and state machine, moved off
OverlayWindow with no change in behaviour.

GOLDEN was recorded from the OverlayWindow of the S1 commit (0e3c763), before the Pointer
existed, by driving it through `run_scenario` below on a fixed clock and a fixed mouse. The new
Pointer, driven directly, and the delegating OverlayWindow must both reproduce it to 1e-9; that
proves "no behaviour change" independently of the older overlay tests.

The scenario: six idle ticks following the mouse at (500, 300); a flight to (800, 600) with a
0.5 s dwell, the mouse moving to (700, 200) before the return; the #043 visual states (thinking
with an elapsed time, run_active, approval_waiting with a badge, back to thinking and idle); and
a `clear` in the middle of a flight while approval_waiting. The window is (0, 0, 1920, 1079).
"""

import os
import queue
import sys
import types

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QApplication

import src.overlay.window as window_module
from src.config import ANIMATION_CONFIG, NOCTURNE_PALETTE
from src.overlay.pointer import Pointer
from src.overlay.window import OverlayWindow


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


# -- the scenario, and what it recorded from the old OverlayWindow ----------------------------

T0 = 1000.0
S0 = 2000.0
C0 = 3000.0


def snap(h):
    p = h.state()
    return (p.cursor_x, p.cursor_y, p.cursor_angle, p.cursor_scale, p.cursor_color.name(),
            p.mode, p.current_label, p.cursor_state, p.spinner_angle, p.turn_started_at,
            p.approval_badge_text, p.breathe_phase, p.flight_start_time, p.flight_duration,
            p.dwell_start_time, p.dwell_duration)


def run_scenario(h):
    """Drive a harness through a fixed sequence on a fixed clock and mouse; one snapshot per step."""
    out = []
    # 1. idle: follow the mouse
    h.set_mouse(500, 300)
    for k in range(6):
        h.tick(T0 + k / 60)
        out.append(snap(h))
    # 2. a flight, its dwell and the return (the mouse moves before the return starts)
    h.start_flight(800, 600, "here", 0.5, "#FF0000", T0 + 0.1)
    out.append(snap(h))
    h.set_mouse(700, 200)
    for k in range(2, 24):
        h.tick(T0 + k / 10)
        out.append(snap(h))
    # 3. visual states
    h.set_state("thinking", 3.0, None, S0)
    out.append(snap(h))
    for k in range(1, 4):
        h.tick(S0 + k / 60)
        out.append(snap(h))
    h.set_state("run_active", None, None, S0 + 0.1)
    out.append(snap(h))
    h.tick(S0 + 0.12)
    out.append(snap(h))
    h.set_state("approval_waiting", None, "Confirm tool execution", S0 + 0.2)
    out.append(snap(h))
    for k in range(1, 4):
        h.tick(S0 + 0.2 + k / 60)
        out.append(snap(h))
    h.set_state("thinking", None, None, S0 + 0.3)
    out.append(snap(h))
    h.tick(S0 + 0.32)
    out.append(snap(h))
    h.set_state("idle", None, None, S0 + 0.4)
    out.append(snap(h))
    h.set_state("approval_waiting", None, None, S0 + 0.5)
    out.append(snap(h))
    # 4. a clear in the middle of a flight, during a visual state
    h.start_flight(300, 300, "x", 1.0, "#00FF00", C0)
    h.tick(C0 + 0.2)
    out.append(snap(h))
    h.reset(C0 + 0.3)
    out.append(snap(h))
    h.tick(C0 + 0.4)
    out.append(snap(h))
    return out

# Recorded from the S1 OverlayWindow (0e3c763): one tuple per snapshot, in FIELDS order.
GOLDEN = [
    (176.32, 140.32, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 0.0, 0.75, 0.0, 3.0),
    (238.9024, 173.3824, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 0.0, 0.75, 0.0, 3.0),
    (290.219968, 200.49356799999998, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 0.0, 0.75, 0.0, 3.0),
    (332.30037376, 222.72472575999998, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 0.0, 0.75, 0.0, 3.0),
    (366.8063064832, 240.95427512319998, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 0.0, 0.75, 0.0, 3.0),
    (395.101171316224, 255.902505601024, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 0.0, 0.75, 0.0, 3.0),
    (395.101171316224, 255.902505601024, -135.0, 1.0, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (398.9402120622654, 256.5354163846811, 9.72701442257383, 1.013148216186566, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (425.8134972845027, 262.3754002104613, 14.746501849518994, 1.098137687791403, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (498.75527145922354, 290.6615441671377, 27.129182167964082, 1.2666495999999206, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (635.4011280135559, 392.56485681735495, 44.39573033266099, 1.3377656976680592, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (740.0149883431443, 513.6865166048156, 53.19467267241658, 1.1766803840877915, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (787.043237482125, 580.3156001792416, 56.25888946659999, 1.043366399999981, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (799.5201199067432, 599.2607222014225, 56.997660591998745, 1.0016572927297736, '#ff0000', 'flying', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 0.0, 0.5),
    (800.0, 600.0, -135.0, 1.0, '#ff0000', 'dwelling', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 1000.9, 0.5),
    (800.0, 600.0, -135.0, 1.0, '#ff0000', 'dwelling', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 1000.9, 0.5),
    (800.0, 600.0, -135.0, 1.0, '#ff0000', 'dwelling', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 1000.9, 0.5),
    (800.0, 600.0, -135.0, 1.0, '#ff0000', 'dwelling', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 1000.9, 0.5),
    (800.0, 600.0, -135.0, 1.0, '#ff0000', 'dwelling', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1000.1, 0.75, 1000.9, 0.5),
    (800.0, 600.0, -135.0, 1.0, '#ff0000', 'returning', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (798.5925925925916, 588.1564790786819, -96.82948430984935, 1.025445816186574, '#ff0000', 'returning', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (788.740740740733, 510.40864858545217, -97.66158749591582, 1.176680384087891, '#ff0000', 'returning', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (761.9999999999741, 344.86930657279635, -101.42710159395057, 1.35, '#ff0000', 'returning', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (735.2592592592631, 245.81605599292607, -112.11344250430906, 1.1766803840878415, '#ff0000', 'returning', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (725.4074074074074, 226.0824050046159, -122.91237092641052, 1.025445816186557, '#ff0000', 'returning', 'here', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 0.0, None, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'thinking', 0.0, 1997.0, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'thinking', 6.0, 1997.0, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'thinking', 12.0, 1997.0, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'thinking', 18.0, 1997.0, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'run_active', 18.0, 1997.0, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'run_active', 18.0, 1997.0, 'Approval waiting', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'approval_waiting', 18.0, None, 'Confirm tool execution', 0.0, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'approval_waiting', 18.0, None, 'Confirm tool execution', 0.08, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'approval_waiting', 18.0, None, 'Confirm tool execution', 0.16, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'approval_waiting', 18.0, None, 'Confirm tool execution', 0.24, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'thinking', 18.0, 2000.3, 'Confirm tool execution', 0.24, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'thinking', 24.0, 2000.3, 'Confirm tool execution', 0.24, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'idle', 24.0, None, 'Confirm tool execution', 0.24, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (724.0, 224.0, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'approval_waiting', 24.0, None, 'Confirm tool execution', 0.24, 1001.4, 0.6000000000000001, 1000.9, 0.5),
    (691.8388148149025, 210.13720318247513, -159.14564185971005, 1.0981376877912494, '#00ff00', 'flying', 'x', 'approval_waiting', 24.0, None, 'Confirm tool execution', 0.32, 3000.0, 0.75, 1000.9, 1.0),
    (691.8388148149025, 210.13720318247513, -135.0, 1.0981376877912494, '#2b2741', 'idle_shadow', '', 'approval_waiting', 24.0, None, 'Confirm tool execution', 0.32, 3000.0, 0.75, 1000.9, 1.0),
    (697.62782814822, 212.63250660962962, -135.0, 1.0, '#2b2741', 'idle_shadow', '', 'approval_waiting', 24.0, None, 'Confirm tool execution', 0.4, 3000.0, 0.75, 1000.9, 1.0),
]

FIELDS = ("cursor_x cursor_y cursor_angle cursor_scale cursor_color mode current_label "
          "cursor_state spinner_angle turn_started_at approval_badge_text breathe_phase "
          "flight_start_time flight_duration dwell_start_time dwell_duration").split()


def assert_matches_golden(recorded):
    assert len(recorded) == len(GOLDEN)
    for step, (got, want) in enumerate(zip(recorded, GOLDEN)):
        for name, g, w in zip(FIELDS, got, want):
            if isinstance(w, float):
                assert g == pytest.approx(w, abs=1e-9, rel=0), f"step {step}: {name} {g!r} != {w!r}"
            else:
                assert g == w, f"step {step}: {name} {g!r} != {w!r}"


# -- two harnesses: the Pointer driven directly, and the OverlayWindow delegating -------------

class PointerHarness:
    def __init__(self):
        self.pointer = Pointer()
        self.mouse = (0, 0)

    def state(self):
        return self.pointer

    def set_mouse(self, x, y):
        self.mouse = (x, y)

    def tick(self, now):
        # vx = vy = 0 in the scenario's window
        self.pointer.tick(now, (self.mouse[0] + ANIMATION_CONFIG.shadow_offset_x,
                                self.mouse[1] + ANIMATION_CONFIG.shadow_offset_y))

    def start_flight(self, x, y, label, dwell, color, now):
        self.pointer.start_flight(x, y, label, dwell, color, now)

    def set_state(self, state, elapsed, badge, now):
        self.pointer.set_state(state, elapsed, badge, now=now)

    def reset(self, now):
        self.pointer.reset_flight()


class WindowHarness:
    def __init__(self, monkeypatch, origin=(0, 0)):
        self.clock = [0.0]
        self.mouse = [0, 0]
        self.origin = origin
        monkeypatch.setattr(window_module, "time", types.SimpleNamespace(time=lambda: self.clock[0]))
        # The real mouse is in global pixels: the scenario's overlay-local position plus the origin.
        monkeypatch.setattr(window_module, "get_current_mouse_pos",
                            lambda: (self.mouse[0] + self.origin[0], self.mouse[1] + self.origin[1]))
        monkeypatch.setattr(window_module, "get_overlay_geometry",
                            lambda log=None: (self.origin[0], self.origin[1], 1920, 1079))
        self.window = OverlayWindow(queue.Queue())
        self.window.timer.stop()

    def state(self):
        return self.window

    def set_mouse(self, x, y):
        self.mouse[:] = [x, y]

    def tick(self, now):
        self.clock[0] = now
        self.window._animation_tick()

    def start_flight(self, x, y, label, dwell, color, now):
        self.clock[0] = now
        self.window._start_flight(x, y, label, dwell, color)

    def set_state(self, state, elapsed, badge, now):
        self.clock[0] = now
        self.window.set_cursor_state(state, elapsed, badge)

    def reset(self, now):
        self.clock[0] = now
        self.window._apply_command({"action": "clear"})


def test_the_pointer_reproduces_the_golden_positions():
    assert_matches_golden(run_scenario(PointerHarness()))


@pytest.mark.medium
@pytest.mark.parametrize("origin", [(0, 0), (-1920, 1)], ids=["origin-0-0", "origin-left-monitor"])
def test_the_overlay_window_still_reproduces_the_golden_positions(app, monkeypatch, origin):
    """Same GOLDEN numbers at any origin: the window subtracts (vx, vy) from the global mouse."""
    harness = WindowHarness(monkeypatch, origin)
    try:
        assert_matches_golden(run_scenario(harness))
    finally:
        harness.window.close()


# -- the Pointer's own surface -----------------------------------------------------------------

def test_a_new_pointer_holds_todays_defaults():
    p = Pointer()
    assert (p.id, p.owner, p.flight_owner) == ("shadow", None, None)
    assert (p.cursor_x, p.cursor_y, p.cursor_scale) == (100.0, 100.0, 1.0)
    assert p.cursor_angle == ANIMATION_CONFIG.idle_cursor_angle
    assert isinstance(p.cursor_color, QColor) and p.cursor_color == QColor(NOCTURNE_PALETTE.accent_900)
    assert (p.mode, p.cursor_state, p.turn_started_at) == ("idle_shadow", "idle", None)
    assert (p.spinner_angle, p.breathe_phase, p.approval_badge_text) == (0.0, 0.0, "Approval waiting")
    assert (p.active_flight, p.current_label) == (None, "")
    assert p.flight_duration == ANIMATION_CONFIG.flight_duration_sec
    assert p.dwell_duration == ANIMATION_CONFIG.default_dwell_sec
    assert (p.flight_start_time, p.dwell_start_time) == (0.0, 0.0)


def busy_pointer():
    """A pointer mid-flight, thinking, with a custom badge: the state a clear must undo or keep."""
    p = Pointer()
    p.start_flight(300, 300, "label", 2.0, "#00FF00", 50.0)
    p.set_state("thinking", 3.0, "Custom badge", now=50.0)
    p.tick(50.2, (0, 0))
    p.cursor_angle = 12.0
    return p


def test_reset_is_what_clear_does_to_the_cursor():
    p = busy_pointer()
    x, y, flight = p.cursor_x, p.cursor_y, p.active_flight
    p.reset()
    assert p.mode == "idle_shadow" and p.cursor_state == "idle" and p.turn_started_at is None
    assert p.current_label == "" and p.cursor_angle == ANIMATION_CONFIG.idle_cursor_angle
    assert p.cursor_color == QColor(NOCTURNE_PALETTE.accent_900)
    # what the old clear did not touch
    assert (p.cursor_x, p.cursor_y, p.active_flight) == (x, y, flight)
    assert p.approval_badge_text == "Custom badge"


def test_reset_flight_goes_back_to_following_without_touching_the_visual_state():
    p = busy_pointer()
    turn_started, badge, state = p.turn_started_at, p.approval_badge_text, p.cursor_state
    assert p.mode == "flying"
    p.reset_flight()
    assert p.mode == "idle_shadow" and p.current_label == ""
    assert p.cursor_color == QColor(NOCTURNE_PALETTE.accent_900)
    assert p.cursor_angle == ANIMATION_CONFIG.idle_cursor_angle
    assert (p.cursor_state, p.turn_started_at, p.approval_badge_text) == (state, turn_started, badge)
    assert p.cursor_state == "thinking" and turn_started is not None


def test_reset_flight_by_another_owner_does_nothing():
    p = busy_pointer()
    p.flight_owner = "middleman"
    p.reset_flight(owner="frontline")
    assert p.mode == "flying" and p.current_label == "label" and p.cursor_angle == 12.0
    assert p.flight_owner == "middleman"
    p.reset_flight()  # no owner is "another owner" too
    assert p.mode == "flying"


def test_reset_flight_by_the_flight_owner_works():
    p = busy_pointer()
    p.flight_owner = "middleman"
    p.reset_flight(owner="middleman")
    assert p.mode == "idle_shadow" and p.current_label == "" and p.flight_owner is None


def test_reset_flight_works_for_anyone_when_no_owner_is_recorded():
    for owner in (None, "frontline", "middleman"):
        p = busy_pointer()
        assert p.flight_owner is None
        p.reset_flight(owner=owner)
        assert p.mode == "idle_shadow"


def test_start_flight_does_not_set_a_flight_owner():
    p = Pointer()
    p.start_flight(10, 10, "x", 1.0, "#112233", 5.0)
    assert p.flight_owner is None and p.owner is None


def test_the_pointer_reads_no_clock():
    """Same inputs, same result, whatever the wall clock says: the caller passes `now`."""
    a, b = Pointer(), Pointer()
    for p in (a, b):
        p.start_flight(400, 200, "t", 1.0, "#ABCDEF", 10.0)
    for now in (10.1, 10.3, 10.9):
        a.tick(now, (50, 50))
        b.tick(now, (50, 50))
        assert (a.cursor_x, a.cursor_y, a.mode) == (b.cursor_x, b.cursor_y, b.mode)


# -- OverlayWindow's delegation -----------------------------------------------------------------

DELEGATED = ("cursor_x cursor_y cursor_angle cursor_scale cursor_color mode active_flight "
             "flight_start_time flight_duration current_label dwell_start_time dwell_duration "
             "cursor_state spinner_angle turn_started_at approval_badge_text breathe_phase").split()


@pytest.fixture
def overlay(app):
    window = OverlayWindow(queue.Queue())
    window.timer.stop()
    yield window
    window.close()


@pytest.mark.medium
def test_the_window_holds_one_pointer_and_its_attributes_are_the_pointers(overlay):
    assert isinstance(overlay.pointer, Pointer)
    for name in DELEGATED:
        assert getattr(overlay, name) == getattr(overlay.pointer, name), name


@pytest.mark.medium
@pytest.mark.parametrize("name", DELEGATED)
def test_each_delegated_attribute_round_trips_in_both_directions(overlay, name):
    sentinel = object()
    setattr(overlay, name, sentinel)
    assert getattr(overlay.pointer, name) is sentinel
    other = object()
    setattr(overlay.pointer, name, other)
    assert getattr(overlay, name) is other


@pytest.mark.medium
def test_set_cursor_state_goes_through_the_pointer(overlay):
    overlay.set_cursor_state("approval_waiting", badge_text="Confirm")
    assert overlay.pointer.cursor_state == "approval_waiting"
    assert overlay.pointer.approval_badge_text == "Confirm"
    assert overlay.pointer.turn_started_at is None


@pytest.mark.medium
def test_the_clear_command_resets_the_pointer_and_the_drawings(overlay):
    overlay._start_flight(10, 10, "x", 1.0, "#112233")
    overlay.set_cursor_state("thinking", 1.0)
    overlay.command_queue.put({"action": "clear"})
    overlay._process_commands()
    assert overlay.pointer.mode == "idle_shadow" and overlay.pointer.cursor_state == "thinking"
    assert overlay.pointer.turn_started_at is not None and overlay.current_label == ""
