"""
Unit and widget tests for the middle-man elevation card in the HUD reading panel
(`src/hud.py`, #063 MM10 step 1).

Fast tests using temporary in-memory thread and widgets: no CLI, no subprocesses,
no sleeps, no real app data or profiles.
Run: python -m pytest -q tests/test_hud_elevation.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from src.config import HUD_CONFIG
from src.conversation import Exchange, Part, Thread
from src.hud import ElevationCard, ExchangeView, HudWindow, ReadingPanel, format_elevation_sends


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _make_elevation_part(
    elevation_id: str = "elev-101",
    goal: str = "Add new feature",
    notes: str = "Line 1\nLine 2\nLine 3\nLine 4",
    repo: str = "C:/Projects/repo-alpha",
    mode: str = "start",
    live_run_id: str | None = None,
    sends: dict | None = None,
    state: str = "pending",
    result_text: str = "",
) -> Part:
    if sends is None:
        sends = {"exchanges": 2, "screenshot": True}
    data = {
        "elevation": {
            "id": elevation_id,
            "goal": goal,
            "notes": notes,
            "repo": repo,
            "mode": mode,
            "live_run_id": live_run_id,
            "sends": sends,
            "state": state,
            "result_text": result_text,
        }
    }
    return Part(
        kind="elevation",
        agent="middleman",
        text=goal,
        note=notes,
        data=data,
        state=state,
        result_text=result_text,
    )


def test_elevation_sends_formatting():
    assert format_elevation_sends(None) == ""
    assert format_elevation_sends({}) == ""
    assert format_elevation_sends({"exchanges": 1, "screenshot": False}) == "The last exchange of this conversation"
    assert format_elevation_sends({"exchanges": 3, "screenshot": False}) == "The last 3 exchanges of this conversation"
    assert format_elevation_sends({"exchanges": 1, "screenshot": True}) == "The last exchange of this conversation and a screenshot"
    assert format_elevation_sends({"exchanges": 4, "screenshot": True}) == "The last 4 exchanges of this conversation and a screenshot"
    assert format_elevation_sends({"screenshot": True}) == "a screenshot"
    # Artifact documents (#063 MM11) and figures (#063 MM12)
    assert format_elevation_sends({"artifacts": ["Project Notes"]}) == "1 document: Project Notes"
    assert format_elevation_sends({"artifacts": ["Project Notes", "Architecture Plan"]}) == "2 documents: Project Notes, Architecture Plan"
    assert format_elevation_sends({"exchanges": 1, "artifacts": ["Project Notes"]}) == "The last exchange of this conversation and 1 document: Project Notes"
    assert format_elevation_sends({"screenshot": True, "artifacts": ["Project Notes"]}) == "a screenshot and 1 document: Project Notes"
    assert format_elevation_sends({"exchanges": 2, "screenshot": True, "artifacts": ["Project Notes"]}) == "The last 2 exchanges of this conversation, a screenshot, and 1 document: Project Notes"
    assert format_elevation_sends({"exchanges": 1, "screenshot": True, "artifacts": ["Notes", "Plan"]}) == "The last exchange of this conversation, a screenshot, and 2 documents: Notes, Plan"
    assert format_elevation_sends({"artifacts": [{"title": "Doc 1"}, {"title": "Doc 2"}]}) == "2 documents: Doc 1, Doc 2"
    assert format_elevation_sends({"artifacts": [{"title": "Sine Wave", "kind": "figure"}]}) == "1 figure: Sine Wave"
    assert format_elevation_sends({"artifacts": [{"title": "Fig 1", "kind": "figure"}, {"title": "Fig 2", "kind": "figure"}]}) == "2 figures: Fig 1, Fig 2"
    assert format_elevation_sends({"artifacts": [{"title": "Doc 1"}, {"title": "Sine Wave", "kind": "figure"}]}) == "1 document, 1 figure: Doc 1, Sine Wave"
    assert format_elevation_sends({"artifacts": [{"title": "Doc 1"}, {"title": "Doc 2"}, {"title": "Sine Wave", "kind": "figure"}]}) == "2 documents, 1 figure: Doc 1, Doc 2, Sine Wave"
    assert format_elevation_sends({"artifacts": [{"title": "Doc 1"}, {"title": "Fig 1", "kind": "figure"}, {"title": "Fig 2", "kind": "figure"}]}) == "1 document, 2 figures: Doc 1, Fig 1, Fig 2"
    assert format_elevation_sends({
        "exchanges": 1,
        "screenshot": True,
        "artifacts": [{"title": "Doc 1"}, {"title": "Fig 1", "kind": "figure"}],
    }) == "The last exchange of this conversation, a screenshot, and 1 document, 1 figure: Doc 1, Fig 1"


@pytest.mark.medium
def test_card_pending_state(app):
    part = _make_elevation_part(state="pending")
    card = ElevationCard("ex-1", part)

    assert card.header_label.text() == "Proposed for the orchestrator"
    assert card.goal_label.text() == "Add new feature"
    assert card.repo_label.text() == "repo-alpha"
    assert card.repo_label.toolTip() == "C:/Projects/repo-alpha"
    assert card.mode_label.text() == "Starts a new run"
    assert card.sends_label.text() == "The last 2 exchanges of this conversation and a screenshot"

    # Buttons visible and status line hidden in pending
    assert not card.approve_button.isHidden()
    assert not card.decline_button.isHidden()
    assert card.approve_button.isEnabled()
    assert card.decline_button.isEnabled()
    assert card.status_line.isHidden()

    # Focus policy matches HUD rules (no focus stolen)
    assert card.approve_button.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert card.decline_button.focusPolicy() == Qt.FocusPolicy.NoFocus


@pytest.mark.medium
def test_card_mode_variations(app):
    part_start = _make_elevation_part(mode="start")
    card_start = ElevationCard("ex-1", part_start)
    assert card_start.mode_label.text() == "Starts a new run"

    part_add = _make_elevation_part(mode="add", live_run_id="run-77")
    card_add = ElevationCard("ex-1", part_add)
    assert card_add.mode_label.text() == "Adds to run run-77, which is running"


@pytest.mark.medium
def test_card_notes_collapsing_and_expanding(app):
    # Short notes (<= 2 lines): shown in full, toggle hidden
    short_part = _make_elevation_part(notes="Short line 1\nShort line 2")
    short_card = ElevationCard("ex-1", short_part)
    assert short_card.notes_label.text() == "Short line 1\nShort line 2"
    assert short_card.notes_toggle.isHidden()
    assert short_card.notes_collapsed is False

    # Multi-line notes (> 2 lines): collapsed to 2 lines initially
    long_part = _make_elevation_part(notes="Line A\nLine B\nLine C\nLine D")
    long_card = ElevationCard("ex-1", long_part)
    assert long_card.notes_label.text() == "Line A\nLine B"
    assert not long_card.notes_toggle.isHidden()
    assert long_card.notes_toggle.text() == "Show more"
    assert long_card.notes_collapsed is True

    # Expand
    long_card.toggle_notes()
    assert long_card.notes_label.text() == "Line A\nLine B\nLine C\nLine D"
    assert long_card.notes_toggle.text() == "Show less"
    assert long_card.notes_collapsed is False

    # Collapse again
    long_card.toggle_notes()
    assert long_card.notes_label.text() == "Line A\nLine B"
    assert long_card.notes_toggle.text() == "Show more"
    assert long_card.notes_collapsed is True


@pytest.mark.medium
def test_card_states_text_and_button_visibility(app):
    # approving
    p_approving = _make_elevation_part(state="approving")
    card_approving = ElevationCard("ex-1", p_approving)
    assert card_approving.approve_button.isHidden()
    assert card_approving.decline_button.isHidden()
    assert not card_approving.status_line.isHidden()
    assert card_approving.status_line.text() == "Handing it over…"

    # approved
    p_approved = _make_elevation_part(state="approved", result_text="Handed to the orchestrator: run r-1.")
    card_approved = ElevationCard("ex-1", p_approved)
    assert card_approved.approve_button.isHidden()
    assert card_approved.decline_button.isHidden()
    assert not card_approved.status_line.isHidden()
    assert card_approved.status_line.text() == "Approved: Handed to the orchestrator: run r-1."

    # refused: the result line alone, no "Approved:" prefix, no buttons
    p_refused = _make_elevation_part(state="refused", result_text="Not handed off: can't start a run in C:/tools/test")
    card_refused = ElevationCard("ex-1", p_refused)
    assert card_refused.approve_button.isHidden()
    assert card_refused.decline_button.isHidden()
    assert not card_refused.status_line.isHidden()
    assert card_refused.status_line.text() == "Not handed off: can't start a run in C:/tools/test"

    # declined
    p_declined = _make_elevation_part(state="declined")
    card_declined = ElevationCard("ex-1", p_declined)
    assert card_declined.approve_button.isHidden()
    assert card_declined.decline_button.isHidden()
    assert not card_declined.status_line.isHidden()
    assert card_declined.status_line.text() == "Declined"

    # expired
    p_expired = _make_elevation_part(state="expired")
    card_expired = ElevationCard("ex-1", p_expired)
    assert card_expired.approve_button.isHidden()
    assert card_expired.decline_button.isHidden()
    assert not card_expired.status_line.isHidden()
    assert card_expired.status_line.text() == (
        "Expired: proposed in an earlier session. Ask again to hand it over."
    )


@pytest.mark.medium
def test_approve_click_emits_once_and_disables_buttons(app):
    part = _make_elevation_part(elevation_id="elev-press-1", state="pending")
    card = ElevationCard("ex-press", part)

    approved_emits = []
    declined_emits = []
    card.approved.connect(lambda eid, elid: approved_emits.append((eid, elid)))
    card.declined.connect(lambda eid, elid: declined_emits.append((eid, elid)))

    # First press
    card.approve()
    assert approved_emits == [("ex-press", "elev-press-1")]
    assert declined_emits == []
    assert not card.approve_button.isEnabled()
    assert not card.decline_button.isEnabled()

    # Second press does nothing
    card.approve()
    card.decline()
    assert approved_emits == [("ex-press", "elev-press-1")]
    assert declined_emits == []


@pytest.mark.medium
def test_decline_click_emits_once_and_disables_buttons(app):
    part = _make_elevation_part(elevation_id="elev-press-2", state="pending")
    card = ElevationCard("ex-press", part)

    approved_emits = []
    declined_emits = []
    card.approved.connect(lambda eid, elid: approved_emits.append((eid, elid)))
    card.declined.connect(lambda eid, elid: declined_emits.append((eid, elid)))

    # First decline press
    card.decline()
    assert declined_emits == [("ex-press", "elev-press-2")]
    assert approved_emits == []
    assert not card.approve_button.isEnabled()
    assert not card.decline_button.isEnabled()

    # Second press does nothing
    card.decline()
    card.approve()
    assert declined_emits == [("ex-press", "elev-press-2")]
    assert approved_emits == []


@pytest.mark.medium
def test_exchange_view_builds_card_and_retains_it_across_rebuild(app):
    part = _make_elevation_part(elevation_id="elev-retain-1", state="pending")
    exchange = Exchange(
        exchange_id="ex-retain",
        target="middleman",
        prompt="Please help",
        parts=[part],
    )

    view = ExchangeView(exchange, config=HUD_CONFIG)
    assert len(view.elevation_cards) == 1
    initial_card = view.elevation_cards[0]
    assert initial_card.part is part

    # Rebuild when another part is added (e.g. streaming reply)
    reply_part = Part(kind="reply", agent="middleman", text="I am working on it", partial=True)
    exchange.parts.append(reply_part)

    view.rebuild(exchange)
    assert len(view.elevation_cards) == 1
    # Card widget instance is retained
    assert view.elevation_cards[0] is initial_card

    # Model live state update
    part.state = "approving"
    view.rebuild(exchange)
    assert view.elevation_cards[0] is initial_card
    assert initial_card.status_line.text() == "Handing it over…"


@pytest.mark.medium
def test_signal_forwarding_from_card_through_view_and_reading_panel(app):
    thread = Thread("middleman", run_async=False)
    panel = ReadingPanel(thread, config=HUD_CONFIG)

    approved_events = []
    declined_events = []
    panel.elevation_approved.connect(lambda ex_id, el_id: approved_events.append((ex_id, el_id)))
    panel.elevation_declined.connect(lambda ex_id, el_id: declined_events.append((ex_id, el_id)))

    part = _make_elevation_part(elevation_id="elev-forward-1", state="pending")
    exchange = Exchange(
        exchange_id="ex-fwd",
        target="middleman",
        prompt="Elevate please",
        parts=[part],
    )
    thread.exchanges.append(exchange)
    thread._by_id[exchange.exchange_id] = exchange

    view = panel._insert_view_at_end(exchange)
    card = view.elevation_cards[0]

    # Approve through card triggers panel signal
    card.approve()
    assert approved_events == [("ex-fwd", "elev-forward-1")]
    assert declined_events == []


@pytest.mark.medium
def test_hud_window_elevation_signals_reach_turns_callbacks(app):
    from src.hud import HudWindow

    class FakePool:
        def __init__(self):
            self.running = False

        def is_busy(self):
            return self.running

    class FakeTurns:
        def __init__(self):
            self.approved = []
            self.declined = []

        def approve_elevation(self, ex_id, el_id):
            self.approved.append((ex_id, el_id))

        def decline_elevation(self, ex_id, el_id):
            self.declined.append((ex_id, el_id))

    pool = FakePool()
    thread = Thread("middleman", run_async=False)
    turns = FakeTurns()
    hud = HudWindow(pool, thread)
    try:
        hud.elevation_approved.connect(turns.approve_elevation)
        hud.elevation_declined.connect(turns.decline_elevation)

        part = _make_elevation_part(elevation_id="elev-hw-1", state="pending")
        exchange = Exchange(
            exchange_id="ex-hw",
            target="middleman",
            prompt="Need elevation",
            parts=[part],
        )
        thread.exchanges.append(exchange)
        thread._by_id[exchange.exchange_id] = exchange
        view = hud.reading_panel._insert_view_at_end(exchange)
        card = view.elevation_cards[0]

        card.approve()
        assert turns.approved == [("ex-hw", "elev-hw-1")]
        assert turns.declined == []

        part2 = _make_elevation_part(elevation_id="elev-hw-2", state="pending")
        exchange2 = Exchange(
            exchange_id="ex-hw2",
            target="middleman",
            prompt="Another elevation",
            parts=[part2],
        )
        thread.exchanges.append(exchange2)
        thread._by_id[exchange2.exchange_id] = exchange2
        view2 = hud.reading_panel._insert_view_at_end(exchange2)
        card2 = view2.elevation_cards[0]

        card2.decline()
        assert turns.declined == [("ex-hw2", "elev-hw-2")]
    finally:
        hud.close()


@pytest.mark.medium
def test_elevation_card_long_metadata_minimum_width(app):
    """#074: Long goal, notes, repo, run id, or sends do not widen ElevationCard.minimumSizeHint()."""
    short_part = _make_elevation_part(
        goal="Goal",
        notes="Note",
        repo="C:/r",
        mode="add",
        live_run_id="r1",
        sends=[{"path": "a.py"}],
    )
    short_card = ElevationCard("ex-s", short_part)

    long_part = _make_elevation_part(
        goal="G" * 120,
        notes="N" * 200,
        repo="C:/very/long/path/" + "r" * 120,
        mode="add",
        live_run_id="run-" + "x" * 100,
        sends=[{"path": "file_" + "a" * 100 + ".py"}],
    )
    long_card = ElevationCard("ex-l", long_part)

    assert long_card.minimumSizeHint().width() <= short_card.minimumSizeHint().width()


@pytest.mark.medium
@pytest.mark.parametrize("middleman_available", [False, True])
def test_hud_smallest_width_elevation_card_not_cut_off(app, middleman_available):
    """AC #2 (#074): On a summoned HUD at smallest width, ElevationCard and reply parts stay within the panel."""
    class FakePool:
        def is_busy(self):
            return False

    class FakeTurns:
        pass

    pool = FakePool()
    thread = Thread("middleman" if middleman_available else "frontline", run_async=False)
    hud = HudWindow(pool, thread, turns=FakeTurns() if middleman_available else None)
    try:
        min_w = hud._effective_min_width()
        hud.resize(min_w, 500)
        hud.summon(previous_hwnd=0)
        app.processEvents()

        assert hud.reading_panel.isVisible()
        vp_w = hud.reading_panel.viewport().width()
        assert vp_w >= 350
        assert hud.target_chip.isVisible() is middleman_available

        reply_part = Part(kind="reply", text="Elevation summary. " + ("word " * 30))
        long_part = _make_elevation_part(
            goal="G" * 120,
            notes="N" * 200,
            repo="C:/very/long/path/" + "r" * 120,
            mode="add",
            live_run_id="run-" + "x" * 100,
            sends=[{"path": "file_" + "a" * 100 + ".py"}],
        )
        ex = Exchange(
            exchange_id="ex-el-min",
            target="middleman" if middleman_available else "frontline",
            prompt="Elevate",
            parts=[reply_part, long_part],
        )
        thread.exchanges.append(ex)
        thread._by_id[ex.exchange_id] = ex
        view = hud.reading_panel._insert_view_at_end(ex)
        app.processEvents()

        card = view.elevation_cards[0]
        assert view.width() <= vp_w
        assert view.part_views[0].width() <= vp_w
        assert card.width() <= vp_w
    finally:
        hud.close()


def test_elevation_card_update_part_skips_redundant_stylesheets(app):
    """Hard Rule 6: ElevationCard.update_part only calls setStyleSheet when pending state changes."""
    part = _make_elevation_part(goal="Run tests", notes="Some notes", state="pending")
    card = ElevationCard("ex-ss", part)
    calls = 0
    orig_goal = card.goal_label.setStyleSheet
    orig_notes = card.notes_label.setStyleSheet

    def _count_goal(css):
        nonlocal calls
        calls += 1
        orig_goal(css)

    def _count_notes(css):
        nonlocal calls
        calls += 1
        orig_notes(css)

    card.goal_label.setStyleSheet = _count_goal
    card.notes_label.setStyleSheet = _count_notes

    try:
        for i in range(20):
            card.update_part(_make_elevation_part(goal=f"Run tests {i}", notes="Some notes", state="pending"))
        assert calls == 0

        card.update_part(_make_elevation_part(goal="Run tests", notes="Some notes", state="approved"))
        assert calls == 2

        card.update_part(_make_elevation_part(goal="Run tests", notes="Some notes", state="declined"))
        assert calls == 2
    finally:
        card.close()


def test_elevation_card_uses_purple_tint_and_accent_border(app):
    """#136: ElevationCard fill uses color.surface.tint and border uses color.accent.line."""
    import src.theme as theme

    part = _make_elevation_part(goal="Run tests", notes="Some notes", state="pending")
    card = ElevationCard("ex-tint", part)
    try:
        css = card.styleSheet()
        assert hasattr(theme, "COLOR_SURFACE_TINT")
        assert theme.COLOR_SURFACE_TINT == "rgba(30, 27, 46, 0.7)"
        assert f"background: {theme.COLOR_SURFACE_TINT};" in css
        assert f"solid {theme.COLOR_ACCENT_LINE};" in css
    finally:
        card.close()


