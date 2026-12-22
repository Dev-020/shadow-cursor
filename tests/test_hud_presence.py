"""
Unit tests for `src.hud_presence`: `HudPresence` state machine, `PresenceView` outputs,
and `HudState` persistence (no Qt required).
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from src.config import HUD_CONFIG, HudConfig
from src.hud_presence import (
    STATE_CLEARING,
    STATE_DORMANT,
    STATE_IN_USE,
    STATE_MINIMIZED,
    STATE_ROLLED_UP,
    HudPresence,
    HudState,
    PresenceView,
    load_hud_state,
    save_hud_state,
)


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


# ---------------------------------------------------------------------------
# PresenceView table & decay boundaries
# ---------------------------------------------------------------------------


def test_every_transition_in_table_and_default_timing_boundaries():
    clock = FakeClock()
    cfg = HudConfig()
    presence = HudPresence(cfg, clock=clock)

    # Initial state is dormant
    assert presence.state == STATE_DORMANT
    assert presence.view == PresenceView(
        state=STATE_DORMANT,
        rolled_down=False,
        panel_alpha=0.0,
        bar_alpha=cfg.dormant_hit_alpha,
        outline_alpha=cfg.dormant_outline_alpha,
        controls_visible=False,
        unread=False,
    )

    # Focus in -> in_use at once
    assert presence.focus_in() is True
    assert presence.view == PresenceView(
        state=STATE_IN_USE,
        rolled_down=True,
        panel_alpha=cfg.panel_alpha,
        bar_alpha=cfg.bar_alpha,
        outline_alpha=1.0,
        controls_visible=True,
        unread=False,
    )
    assert presence.focus_in() is False

    # Focus out with no pointer -> clearing at once (clear_after_sec == 0.0)
    assert presence.focus_out() is True
    assert presence.view == PresenceView(
        state=STATE_CLEARING,
        rolled_down=True,
        panel_alpha=0.0,
        bar_alpha=cfg.bar_alpha,
        outline_alpha=1.0,
        controls_visible=True,
        unread=False,
    )

    # Boundary: at 3.9 s after clearing it is still clearing; at 4.0 s it is rolled_up
    clock.advance(3.9)
    assert presence.tick() is False
    assert presence.state == STATE_CLEARING

    clock.advance(0.1)
    assert presence.tick() is True
    assert presence.view == PresenceView(
        state=STATE_ROLLED_UP,
        rolled_down=False,
        panel_alpha=0.0,
        bar_alpha=cfg.bar_alpha,
        outline_alpha=1.0,
        controls_visible=True,
        unread=False,
    )

    # Boundary: at 1.9 s after rolled_up it is still rolled_up; at 2.0 s it is dormant
    clock.advance(1.9)
    assert presence.tick() is False
    assert presence.state == STATE_ROLLED_UP

    clock.advance(0.1)
    assert presence.tick() is True
    assert presence.view == PresenceView(
        state=STATE_DORMANT,
        rolled_down=False,
        panel_alpha=0.0,
        bar_alpha=cfg.dormant_hit_alpha,
        outline_alpha=cfg.dormant_outline_alpha,
        controls_visible=False,
        unread=False,
    )

    # Minimize -> minimized view
    assert presence.minimize() is True
    assert presence.view == PresenceView(
        state=STATE_MINIMIZED,
        rolled_down=False,
        panel_alpha=0.0,
        bar_alpha=0.0,
        outline_alpha=0.0,
        controls_visible=False,
        unread=False,
    )


def test_custom_nonzero_clear_after_sec_counts_down_before_clearing():
    clock = FakeClock()
    cfg = HudConfig(clear_after_sec=1.5)
    presence = HudPresence(cfg, clock=clock)

    presence.focus_in()
    assert presence.focus_out() is False
    assert presence.state == STATE_IN_USE
    assert presence.needs_tick() is True

    clock.advance(1.4)
    assert presence.tick() is False
    assert presence.state == STATE_IN_USE

    clock.advance(0.1)
    assert presence.tick() is True
    assert presence.state == STATE_CLEARING


# ---------------------------------------------------------------------------
# Hover without focus & focus wake
# ---------------------------------------------------------------------------


def test_hover_without_focus_wakes_after_0_5s_and_never_sets_focus(monkeypatch):
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    focus_in_calls = []
    orig_focus_in = presence.focus_in

    def tracked_focus_in():
        focus_in_calls.append(clock.now)
        return orig_focus_in()

    monkeypatch.setattr(presence, "focus_in", tracked_focus_in)

    assert presence.pointer_enter() is False
    assert presence.state == STATE_DORMANT
    assert presence.has_focus is False
    assert presence.needs_tick() is True

    clock.advance(0.49)
    assert presence.tick() is False
    assert presence.state == STATE_DORMANT
    assert presence.has_focus is False

    clock.advance(0.01)
    assert presence.tick() is True
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is False
    assert focus_in_calls == []


@pytest.mark.parametrize("start_state", [STATE_DORMANT, STATE_ROLLED_UP, STATE_CLEARING])
def test_focus_in_wakes_at_once_from_dormant_rolled_up_and_clearing(start_state):
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    if start_state in (STATE_CLEARING, STATE_ROLLED_UP):
        presence.focus_in()
        presence.focus_out()
        assert presence.state == STATE_CLEARING
        if start_state == STATE_ROLLED_UP:
            clock.advance(4.0)
            presence.tick()
            assert presence.state == STATE_ROLLED_UP

    assert presence.state == start_state
    assert presence.focus_in() is True
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is True
    assert presence.view.rolled_down is True
    assert presence.view.panel_alpha == pytest.approx(HUD_CONFIG.panel_alpha)


# ---------------------------------------------------------------------------
# Leaving mid-roll & pointer stopping decay
# ---------------------------------------------------------------------------


def test_leaving_mid_roll_resumes_countdown_from_where_it_stopped():
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    presence.focus_in()
    presence.focus_out()
    clock.advance(4.0)
    assert presence.tick() is True
    assert presence.state == STATE_ROLLED_UP

    # Advance 1.2 s into the 2.0 s fade_after_sec countdown (0.8 s left)
    clock.advance(1.2)
    assert presence.tick() is False
    assert presence.state == STATE_ROLLED_UP

    # Pointer enters during rolled_up and leaves after 0.2 s (< 0.5 s wake_hover_sec)
    assert presence.pointer_enter() is False
    clock.advance(0.2)
    assert presence.tick() is False
    assert presence.state == STATE_ROLLED_UP
    assert presence.pointer_leave() is False
    assert presence.state == STATE_ROLLED_UP

    # Countdown resumes with 0.8 s remaining: at +0.7 s still rolled_up, at +0.8 s dormant
    clock.advance(0.7)
    assert presence.tick() is False
    assert presence.state == STATE_ROLLED_UP

    clock.advance(0.1)
    assert presence.tick() is True
    assert presence.state == STATE_DORMANT


def test_leaving_mid_clearing_resumes_countdown_from_where_it_stopped():
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    presence.focus_in()
    presence.focus_out()
    assert presence.state == STATE_CLEARING

    # 1.5 s into the 4.0 s roll_up_after_sec countdown (2.5 s left)
    clock.advance(1.5)
    assert presence.pointer_enter() is False
    clock.advance(0.3)
    assert presence.tick() is False
    assert presence.state == STATE_CLEARING
    assert presence.pointer_leave() is False

    clock.advance(2.4)
    assert presence.tick() is False
    assert presence.state == STATE_CLEARING

    clock.advance(0.1)
    assert presence.tick() is True
    assert presence.state == STATE_ROLLED_UP


def test_pointer_on_hud_stops_all_decay_however_long_it_stays():
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    # Wake via hover, then lose focus/never have focus and stay for 1000 s
    presence.pointer_enter()
    clock.advance(0.5)
    assert presence.tick() is True
    assert presence.state == STATE_IN_USE

    for _ in range(50):
        clock.advance(20.0)
        assert presence.tick() is False
        assert presence.state == STATE_IN_USE

    # Once pointer leaves, it immediately transitions to clearing
    assert presence.pointer_leave() is True
    assert presence.state == STATE_CLEARING


# ---------------------------------------------------------------------------
# Answer wake & minimized unread dot
# ---------------------------------------------------------------------------


def test_answer_wake_from_dormant_holds_then_clears_and_pointer_keeps_in_use():
    clock = FakeClock()
    cfg = HudConfig()
    presence = HudPresence(cfg, clock=clock)

    assert presence.state == STATE_DORMANT
    assert presence.answer_arrived() is True
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is False
    assert presence.needs_tick() is True

    # Held for answer_hold_sec (6.0 s): at 5.9 s still in_use, at 6.0 s clearing
    clock.advance(5.9)
    assert presence.tick() is False
    assert presence.state == STATE_IN_USE

    clock.advance(0.1)
    assert presence.tick() is True
    assert presence.state == STATE_CLEARING

    # Now wake again from dormant and have pointer arrive during the hold
    clock.advance(4.0)
    presence.tick()
    clock.advance(2.0)
    presence.tick()
    assert presence.state == STATE_DORMANT

    assert presence.answer_arrived() is True
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is False

    clock.advance(2.0)
    assert presence.pointer_enter() is False

    # Even well past answer_hold_sec, pointer keeps it in_use
    clock.advance(10.0)
    assert presence.tick() is False
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is False

    # Leaving after hold has expired transitions to clearing at once
    assert presence.pointer_leave() is True
    assert presence.state == STATE_CLEARING


def test_while_minimized_answer_sets_unread_restore_clears_it_and_focus_in_stays_minimized():
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    assert presence.minimize() is True
    assert presence.state == STATE_MINIMIZED
    assert presence.view.unread is False

    # focus_in does not leave minimized
    assert presence.focus_in() is False
    assert presence.state == STATE_MINIMIZED
    assert presence.has_focus is False

    # answer_arrived sets unread in minimized
    assert presence.answer_arrived() is True
    assert presence.state == STATE_MINIMIZED
    assert presence.view.unread is True
    assert presence.unread is True
    # Calling answer_arrived again when unread is already True does not change view
    assert presence.answer_arrived() is False

    # restore clears unread, goes to in_use, and counts as focus
    assert presence.restore() is True
    assert presence.state == STATE_IN_USE
    assert presence.view.unread is False
    assert presence.unread is False
    assert presence.has_focus is True


def test_answer_arrived_while_focused_holds_after_focus_out_and_reset_clears_state():
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    presence.focus_in()
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is True

    # Answer arrives while HUD is focused -> sets _answer_hold_until
    assert presence.answer_arrived() is False
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is True
    assert presence.needs_tick() is False

    # 1.0 s later user unfocuses (e.g. Esc): holds in in_use for remaining 5.0 s of answer_hold_sec
    clock.advance(1.0)
    assert presence.focus_out() is False
    assert presence.state == STATE_IN_USE
    assert presence.has_focus is False
    assert presence.needs_tick() is True

    clock.advance(4.9)
    assert presence.tick() is False
    assert presence.state == STATE_IN_USE

    clock.advance(0.1)
    assert presence.tick() is True
    assert presence.state == STATE_CLEARING

    # reset() returns the machine to dormant with no focus, pointer, unread, or pending timers
    assert presence.reset() is True
    assert presence.state == STATE_DORMANT
    assert presence.has_focus is False
    assert presence.has_pointer is False
    assert presence.unread is False
    assert presence.needs_tick() is False


# ---------------------------------------------------------------------------
# Invariants: bar_alpha > 0 outside minimized, and needs_tick()
# ---------------------------------------------------------------------------


def test_bar_alpha_is_positive_in_every_state_except_minimized():
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    # dormant
    assert presence.state == STATE_DORMANT
    assert presence.view.bar_alpha > 0.0

    # in_use
    presence.focus_in()
    assert presence.state == STATE_IN_USE
    assert presence.view.bar_alpha > 0.0

    # clearing
    presence.focus_out()
    assert presence.state == STATE_CLEARING
    assert presence.view.bar_alpha > 0.0

    # rolled_up
    clock.advance(4.0)
    presence.tick()
    assert presence.state == STATE_ROLLED_UP
    assert presence.view.bar_alpha > 0.0

    # minimized
    presence.minimize()
    assert presence.state == STATE_MINIMIZED
    assert presence.view.bar_alpha == 0.0


def test_needs_tick_is_false_when_idle_or_focused_and_true_only_when_pending():
    clock = FakeClock()
    presence = HudPresence(HudConfig(), clock=clock)

    # dormant with no pointer -> False
    assert presence.state == STATE_DORMANT
    assert presence.needs_tick() is False

    # dormant with pointer -> True (hover wake pending)
    presence.pointer_enter()
    assert presence.needs_tick() is True
    presence.pointer_leave()
    assert presence.needs_tick() is False

    # in_use with focus -> False
    presence.focus_in()
    assert presence.state == STATE_IN_USE
    assert presence.needs_tick() is False

    # clearing / rolled_up -> True
    presence.focus_out()
    assert presence.state == STATE_CLEARING
    assert presence.needs_tick() is True

    clock.advance(4.0)
    presence.tick()
    assert presence.state == STATE_ROLLED_UP
    assert presence.needs_tick() is True

    # minimized -> False (even if pointer_enter or answer_arrived is called)
    presence.minimize()
    assert presence.state == STATE_MINIMIZED
    assert presence.needs_tick() is False
    presence.pointer_enter()
    assert presence.needs_tick() is False
    presence.answer_arrived()
    assert presence.needs_tick() is False


# ---------------------------------------------------------------------------
# hud.json persistence (HudState, load_hud_state, save_hud_state)
# ---------------------------------------------------------------------------


@pytest.mark.medium
def test_hud_state_round_trip_and_missing_parent_folder(tmp_path: Path):
    target = tmp_path / "nested" / "sub" / "hud.json"
    state = HudState(pinned=True, x=140, y=85, width=760, panel_height=420)

    assert save_hud_state(target, state) is True
    assert target.is_file()

    loaded = load_hud_state(target)
    assert loaded == state


@pytest.mark.medium
@pytest.mark.parametrize(
    "raw_content",
    [
        None,  # missing file
        "{not valid json",  # corrupt JSON
        "[1, 2, 3]",  # JSON list instead of object
        json.dumps({"pinned": "yes"}),  # wrong type for pinned
        json.dumps({"pinned": 1}),  # int instead of bool for pinned
        json.dumps({"pinned": True, "x": "100"}),  # wrong type for x
        json.dumps({"pinned": True, "y": True}),  # bool instead of int for y
        json.dumps({"width": 450.5}),  # float instead of int for width
        json.dumps({"panel_height": [300]}),  # list instead of int for panel_height
        json.dumps({"version": False}),  # bool instead of int for version
    ],
)
def test_load_hud_state_falls_back_to_defaults_and_logs_one_line(
    tmp_path: Path, raw_content: str | None, capsys
):
    target = tmp_path / "hud.json"
    if raw_content is not None:
        target.write_text(raw_content, encoding="utf-8")

    loaded = load_hud_state(target)
    assert loaded == HudState()

    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1
    assert "[Shadow Cursor]" in out[0]


@pytest.mark.medium
def test_save_hud_state_to_read_only_target_returns_false_without_raising(tmp_path: Path, capsys):
    target = tmp_path / "hud.json"
    target.write_text("{}", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)
    try:
        ok = save_hud_state(target, HudState(pinned=True, x=10, y=20))
        assert ok is False
        out = capsys.readouterr().out.strip().splitlines()
        assert len(out) == 1
        assert "[Shadow Cursor]" in out[0]
        # Temporary file must be cleaned up
        leftover_tmps = [p for p in tmp_path.iterdir() if p.name != "hud.json"]
        assert leftover_tmps == []
    finally:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)


# ---------------------------------------------------------------------------
# Registry rule check
# ---------------------------------------------------------------------------


def test_neither_hud_nor_hud_presence_references_qsettings_or_winreg():
    repo_root = Path(__file__).resolve().parent.parent
    forbidden = ("QSettings", "winreg")
    for rel_path in ("src/hud.py", "src/hud_presence.py"):
        source = (repo_root / rel_path).read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in source, f"{rel_path} must not contain {token!r}"
# ---------------------------------------------------------------------------

def test_keep_shown_init_flag_changes_no_state():
    clock = FakeClock()
    cfg = HudConfig()
    p_true = HudPresence(cfg, clock=clock, keep_shown=True)
    assert p_true.keep_shown is True
    assert p_true.state == STATE_DORMANT
    assert p_true.needs_tick() is False
    assert p_true.view.state == STATE_DORMANT

    p_false = HudPresence(cfg, clock=clock, keep_shown=False)
    assert p_false.keep_shown is False
    assert p_false.state == STATE_DORMANT


def test_keep_shown_on_from_each_decayed_state_returns_to_in_use():
    clock = FakeClock()
    cfg = HudConfig()

    # From clearing
    p1 = HudPresence(cfg, clock=clock)
    p1.focus_in()
    p1.focus_out()
    assert p1.state == STATE_CLEARING
    assert p1.set_keep_shown(True) is True
    assert p1.keep_shown is True
    assert p1.state == STATE_IN_USE
    assert p1.view.state == STATE_IN_USE
    assert p1.view.rolled_down is True
    assert p1.view.controls_visible is True

    # From rolled_up
    p2 = HudPresence(cfg, clock=clock)
    p2.focus_in()
    p2.focus_out()
    clock.advance(cfg.roll_up_after_sec)
    p2.tick()
    assert p2.state == STATE_ROLLED_UP
    assert p2.set_keep_shown(True) is True
    assert p2.state == STATE_IN_USE
    assert p2.view.state == STATE_IN_USE

    # From dormant
    p3 = HudPresence(cfg, clock=clock)
    assert p3.state == STATE_DORMANT
    assert p3.set_keep_shown(True) is True
    assert p3.state == STATE_IN_USE
    assert p3.view.state == STATE_IN_USE

    # Calling again when already in_use with keep_shown=True -> False (no change)
    assert p3.set_keep_shown(True) is False

    # Calling set_keep_shown(True) when already in_use with keep_shown=False -> False (view didn't change)
    p4 = HudPresence(cfg, clock=clock)
    p4.focus_in()
    assert p4.state == STATE_IN_USE
    assert p4.set_keep_shown(True) is False
    assert p4.keep_shown is True
    assert p4.state == STATE_IN_USE


def test_keep_shown_prevents_decay_past_all_timings():
    clock = FakeClock(100.0)
    cfg = HudConfig()
    p = HudPresence(cfg, clock=clock, keep_shown=True)
    p.focus_in()
    assert p.state == STATE_IN_USE

    # Focus out does not start decay
    assert p.focus_out() is False
    assert p.has_focus is False
    assert p.state == STATE_IN_USE

    # Pointer enter and leave does not start decay
    p.pointer_enter()
    assert p.pointer_leave() is False
    assert p.has_pointer is False
    assert p.state == STATE_IN_USE

    # Advance clock far beyond clear + roll_up + fade
    clock.advance(cfg.clear_after_sec + cfg.roll_up_after_sec + cfg.fade_after_sec + 3600.0)
    assert p.tick() is False
    assert p.state == STATE_IN_USE
    assert p.view.state == STATE_IN_USE
    assert p.view.rolled_down is True
    assert p.view.panel_alpha == cfg.panel_alpha
    assert p.needs_tick() is False


def test_keep_shown_needs_tick_false_except_hover_wake():
    clock = FakeClock(100.0)
    cfg = HudConfig()
    p = HudPresence(cfg, clock=clock, keep_shown=True)
    p.focus_in()
    p.focus_out()
    assert p.needs_tick() is False

    # With an answer hold set under keep-shown, needs_tick() is still False
    p.answer_arrived()
    assert p.needs_tick() is False

    # But while dormant, hover wake IS pending when pointer enters
    p2 = HudPresence(cfg, clock=clock, keep_shown=True)
    assert p2.state == STATE_DORMANT
    assert p2.needs_tick() is False
    p2.pointer_enter()
    assert p2.needs_tick() is True
    clock.advance(cfg.wake_hover_sec)
    assert p2.tick() is True
    assert p2.state == STATE_IN_USE
    # Now in_use, hover wake finished -> needs_tick() is False
    assert p2.needs_tick() is False


def test_keep_shown_turn_off_while_focused_stays_in_use():
    clock = FakeClock(100.0)
    cfg = HudConfig()
    p = HudPresence(cfg, clock=clock)
    p.focus_in()
    p.set_keep_shown(True)

    # Turning off while focused stays in_use, view does not change
    assert p.set_keep_shown(False) is False
    assert p.keep_shown is False
    assert p.state == STATE_IN_USE
    assert p.has_focus is True
    assert p.needs_tick() is False


def test_keep_shown_turn_off_with_no_focus_and_no_pointer_starts_decay():
    clock = FakeClock(100.0)
    cfg = HudConfig()
    p = HudPresence(cfg, clock=clock)
    p.focus_in()
    p.set_keep_shown(True)
    p.focus_out()
    assert p.state == STATE_IN_USE
    assert p.has_focus is False
    assert p.has_pointer is False

    # Turning off starts decay from in_use immediately
    # With default clear_after_sec == 0.0, it enters clearing
    assert p.set_keep_shown(False) is True
    assert p.keep_shown is False
    assert p.state == STATE_CLEARING
    assert p.view.state == STATE_CLEARING

    clock.advance(cfg.roll_up_after_sec)
    assert p.tick() is True
    assert p.state == STATE_ROLLED_UP

    clock.advance(cfg.fade_after_sec)
    assert p.tick() is True
    assert p.state == STATE_DORMANT


def test_keep_shown_turn_off_honours_or_expires_answer_hold():
    clock = FakeClock(100.0)
    cfg = HudConfig()

    # Case A: turned off while answer hold is still running -> hold is kept
    pA = HudPresence(cfg, clock=clock)
    pA.focus_in()
    pA.set_keep_shown(True)
    pA.answer_arrived()  # hold set to 100 + 5.0 = 105.0
    pA.focus_out()
    assert pA.state == STATE_IN_USE

    clock.advance(2.0)  # now 102.0 < 105.0
    # Turning off keep-shown does not start decay yet because hold is running
    assert pA.set_keep_shown(False) is False
    assert pA.state == STATE_IN_USE
    assert pA.needs_tick() is True

    clock.advance(3.9)  # now 105.9 < 106.0
    assert pA.tick() is False
    assert pA.state == STATE_IN_USE

    clock.advance(0.2)  # now 106.1 >= 106.0
    assert pA.tick() is True
    assert pA.state == STATE_CLEARING

    # Case B: turned off after answer hold has already expired -> decay starts immediately
    pB = HudPresence(cfg, clock=clock)
    pB.focus_in()
    pB.set_keep_shown(True)
    pB.answer_arrived()  # hold set
    pB.focus_out()
    assert pB.state == STATE_IN_USE

    clock.advance(20.0)  # hold expired while keep-shown was on
    assert pB.set_keep_shown(False) is True
    assert pB.state == STATE_CLEARING


def test_keep_shown_preserved_across_reset_minimize_restore():
    clock = FakeClock(100.0)
    cfg = HudConfig()
    p = HudPresence(cfg, clock=clock)
    p.set_keep_shown(True)
    assert p.keep_shown is True

    # reset() leaves flag alone
    p.reset()
    assert p.keep_shown is True
    assert p.state == STATE_DORMANT

    # minimize() leaves flag alone
    p.focus_in()
    p.minimize()
    assert p.keep_shown is True
    assert p.state == STATE_MINIMIZED

    # restore() leaves flag alone
    p.restore()
    assert p.keep_shown is True
    assert p.state == STATE_IN_USE

@pytest.mark.medium
def test_hud_state_keep_shown_json_persistence(tmp_path: Path):
    target = tmp_path / "hud.json"

    # Round trip with keep_shown=True
    state_true = HudState(pinned=True, keep_shown=True, x=50, y=60, width=500, panel_height=300)
    assert state_true.to_json_dict()["keep_shown"] is True
    assert save_hud_state(target, state_true) is True
    loaded_true = load_hud_state(target)
    assert loaded_true == state_true
    assert loaded_true.keep_shown is True

    # Round trip with keep_shown=False
    state_false = HudState(pinned=False, keep_shown=False, x=10, y=20, width=420, panel_height=200)
    assert state_false.to_json_dict()["keep_shown"] is False
    assert save_hud_state(target, state_false) is True
    loaded_false = load_hud_state(target)
    assert loaded_false == state_false
    assert loaded_false.keep_shown is False


@pytest.mark.medium
def test_hud_state_keep_shown_missing_key_and_invalid_type(tmp_path: Path):
    target = tmp_path / "hud.json"

    # Missing keep_shown key defaults to False
    target.write_text('{"pinned": true, "x": 10}', encoding="utf-8")
    loaded = load_hud_state(target)
    assert loaded.pinned is True
    assert loaded.keep_shown is False

    # Non-boolean keep_shown defaults to False and doesn't crash
    target.write_text('{"pinned": true, "keep_shown": "yes"}', encoding="utf-8")
    loaded_str = load_hud_state(target)
    assert loaded_str.keep_shown is False

    target.write_text('{"keep_shown": 1}', encoding="utf-8")
    loaded_int = load_hud_state(target)
    assert loaded_int.keep_shown is False


def test_set_keep_shown_flag_updates_flag_without_changing_state():
    """#111 item 1: set_keep_shown_flag sets keep_shown without changing state or timers."""
    p = HudPresence(HUD_CONFIG, keep_shown=False)
    assert p.state == STATE_DORMANT
    p.set_keep_shown_flag(True)
    assert p.keep_shown is True
    assert p.state == STATE_DORMANT
    p.set_keep_shown_flag(False)
    assert p.keep_shown is False
    assert p.state == STATE_DORMANT


def test_no_write_to_private_keep_shown_outside_hud_presence():
    """#111 AC #1: No write to HudPresence._keep_shown outside src/hud_presence.py."""
    import re
    src_root = Path(__file__).resolve().parent.parent / "src"
    pattern = re.compile(r"\._keep_shown\s*=")
    offenders = []
    for py_file in src_root.rglob("*.py"):
        if py_file.name == "hud_presence.py":
            continue
        text = py_file.read_text(encoding="utf-8")
        if pattern.search(text):
            offenders.append(str(py_file.relative_to(src_root)))
    assert offenders == [], f"Private _keep_shown written outside hud_presence.py: {offenders}"


