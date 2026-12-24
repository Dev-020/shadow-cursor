"""Pin tests for ExchangeView.rebuild (#143 P4c).

Covers the same exchange states rendered by internal notes:
- queued_empty, answered_empty, short_only_answered, running_streaming
- all_parts_collapsed and all_parts_open (every part kind and elevation state)
- mid-stream rebuild inserting a tool run before a streaming reply and ending streaming
- widget types, order, object names, texts, visibility, reuse vs deletion, and no doubled signals
- ReadingPanel keeping scroll position when rebuilding an exchange in place
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.conversation import Exchange, Part, Thread
from src.hud import (
    ArtifactRow,
    CollapsedReplyRow,
    ElevationCard,
    ExchangeView,
    PartView,
    ReadingPanel,
    ToolLine,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def _elev_part(elev_id: str, goal: str, state: str, result_text: str = "") -> Part:
    return Part(
        kind="elevation",
        agent="middleman",
        form="card",
        shown_on="hud",
        text=goal,
        note="Details for " + elev_id,
        state=state,
        result_text=result_text,
        data={
            "elevation": {
                "id": elev_id,
                "goal": goal,
                "notes": "Details for " + elev_id,
                "repo": "C:/repo/shadow-cursor",
                "mode": "start",
                "state": state,
                "result_text": result_text,
            }
        },
    )


def _make_all_parts_exchange(tmp_path: Path) -> Exchange:
    art_doc = tmp_path / "notes.md"
    art_doc.write_text("# Notes\nLine one of the document.\n", encoding="utf-8")

    parts = [
        Part(
            kind="reply",
            agent="frontline",
            form="short",
            shown_on="card",
            text="Short frontline answer.",
            duration_sec=1.2,
        ),
        Part(
            kind="thought",
            agent="middleman",
            form="line",
            shown_on="hud",
            text="Checking layout geometry.",
        ),
        Part(kind="tool", agent="middleman", form="line", shown_on="hud", text="Read"),
        Part(kind="tool", agent="middleman", form="line", shown_on="hud", text="Read"),
        Part(kind="tool", agent="frontline", form="line", shown_on="hud", text="Point"),
        Part(
            kind="notice",
            agent="middleman",
            form="line",
            shown_on="hud",
            text="Context window reset.",
        ),
        Part(
            kind="reply",
            agent="middleman",
            form="long",
            shown_on="hud",
            text="Detailed middle-man reply explaining the split.",
            duration_sec=3.4,
        ),
        Part(
            kind="error",
            agent="middleman",
            shown_on="hud",
            text="Minor warning.",
        ),
        Part(
            kind="artifact",
            agent="middleman",
            form="card",
            shown_on="hud",
            data={
                "artifact": {
                    "id": "art-doc-ok",
                    "kind": "document",
                    "title": "Architecture Notes",
                    "version": 2,
                    "first_line": "Line one of the document.",
                    "path": str(art_doc),
                }
            },
        ),
        Part(
            kind="artifact",
            agent="middleman",
            form="card",
            shown_on="hud",
            data={
                "artifact": {
                    "id": "art-doc-missing",
                    "kind": "document",
                    "title": "Missing Draft",
                    "version": 1,
                    "first_line": "Gone.",
                    "path": str(tmp_path / "missing.md"),
                }
            },
        ),
        Part(
            kind="artifact",
            agent="middleman",
            form="card",
            shown_on="hud",
            data={
                "artifact": {
                    "id": "art-fig-missing",
                    "kind": "figure",
                    "title": "Missing Plot",
                    "version": 1,
                    "path": str(tmp_path / "missing.png"),
                }
            },
        ),
        _elev_part("elev-pending", "Pending goal", "pending"),
        _elev_part("elev-approved", "Approved goal", "approved", "Started run-1"),
        _elev_part("elev-declined", "Declined goal", "declined"),
        _elev_part("elev-refused", "Refused goal", "refused", "Refused: dirty tree"),
        _elev_part("elev-expired", "Expired goal", "expired"),
    ]
    return Exchange(
        exchange_id="ex-all",
        target="middleman",
        engine="claude",
        prompt="Show every part kind",
        surface="hud",
        submitted_at=1700000300.0,
        state="answered",
        parts=parts,
    )


def test_rebuild_pins_empty_short_and_running_states(app):
    queued = Exchange(
        exchange_id="ex-queued",
        target="frontline",
        engine="claude",
        prompt="Waiting in queue?",
        surface="capsule",
        submitted_at=1700000000.0,
        state="queued",
        parts=[],
    )
    ev = ExchangeView(queued)
    try:
        assert ev.objectName() == "HudExchangeView"
        assert ev.item_views == []
        assert ev.part_views == []
        assert ev.collapsed_rows == []
        assert ev.elevation_cards == []
        assert ev.artifact_rows == []
        assert ev.parts_container.isHidden()
        assert not ev.status_label.isHidden()
        assert ev.status_label.text() == "Queued"

        answered_empty = Exchange(
            exchange_id="ex-queued",
            target="frontline",
            engine="claude",
            prompt="Empty answered?",
            surface="hud",
            submitted_at=1700000050.0,
            state="answered",
            parts=[],
        )
        ev.rebuild(answered_empty, now=1005.0)
        assert ev.parts_container.isHidden()
        assert ev.status_label.isHidden()
        assert ev.item_views == []

        short_only = Exchange(
            exchange_id="ex-queued",
            target="frontline",
            engine="agy",
            prompt="Quick question?",
            surface="capsule",
            has_screenshot=True,
            submitted_at=1700000100.0,
            state="answered",
            parts=[
                Part(
                    kind="reply",
                    agent="frontline",
                    form="short",
                    shown_on="card",
                    text="Short only answer.",
                    duration_sec=0.8,
                )
            ],
        )
        ev.rebuild(short_only, now=1005.0)
        assert not ev.parts_container.isHidden()
        assert ev.status_label.isHidden()
        assert [type(w) for w in ev.item_views] == [PartView]
        assert ev.collapsed_rows == []
        assert ev.part_views[0].body_view.text() == "Short only answer."
        assert ev.parts_layout.count() == 1
        assert ev.parts_layout.itemAt(0).widget() is ev.item_views[0]

        running = Exchange(
            exchange_id="ex-queued",
            target="middleman",
            engine="claude",
            prompt="Stream a reply",
            surface="hud",
            submitted_at=1700000200.0,
            state="running",
            status="Thinking...",
            started_at=1000.0,
            parts=[
                Part(
                    kind="reply",
                    agent="middleman",
                    form="long",
                    shown_on="hud",
                    text="Streaming so far...",
                    partial=True,
                )
            ],
        )
        ev.rebuild(running, now=1005.0)
        assert not ev.parts_container.isHidden()
        assert not ev.status_label.isHidden()
        assert ev.status_label.text() == "Thinking... · 5s"
        assert [type(w) for w in ev.item_views] == [PartView]
        assert ev.part_views[0].is_streaming is True
    finally:
        ev.close()


def test_rebuild_pins_all_parts_order_object_names_and_collapsed_toggle(app, tmp_path):
    ex = _make_all_parts_exchange(tmp_path)
    ev = ExchangeView(ex)
    try:
        ev.rebuild(ex, now=1005.0)
        expected_types = [
            CollapsedReplyRow,
            PartView,  # thought
            ToolLine,  # middleman Read x2
            ToolLine,  # frontline Point
            PartView,  # notice
            PartView,  # long reply
            PartView,  # error
            ArtifactRow,  # doc ok
            ArtifactRow,  # doc missing
            ArtifactRow,  # fig missing
            ElevationCard,  # pending
            ElevationCard,  # approved
            ElevationCard,  # declined
            ElevationCard,  # refused
            ElevationCard,  # expired
        ]
        assert [type(w) for w in ev.item_views] == expected_types
        assert [ev.parts_layout.itemAt(i).widget() for i in range(ev.parts_layout.count())] == ev.item_views
        assert [w.objectName() for w in ev.item_views] == [
            "CollapsedReplyRow",
            "",
            "ExchangeToolLine",
            "ExchangeToolLine",
            "",
            "",
            "",
            "ArtifactRow",
            "ArtifactRow",
            "ArtifactRow",
            "ElevationCard",
            "ElevationCard",
            "ElevationCard",
            "ElevationCard",
            "ElevationCard",
        ]

        assert len(ev.collapsed_rows) == 1
        assert len(ev.part_views) == 4
        assert len(ev.artifact_rows) == 3
        assert len(ev.elevation_cards) == 5

        row = ev.collapsed_rows[0]
        assert row.collapsed is True
        assert row.body_view.isHidden()
        assert row.toggle_button.text() == "Short · Frontline"

        # Toggle open and confirm visibility flips
        row.toggle()
        assert row.collapsed is False
        assert not row.body_view.isHidden()

        # Tool lines merged by agent run
        assert ev.item_views[2].text() == "Middle-man used Read ×2"
        assert ev.item_views[3].text() == "Frontline used Point"

        # Artifacts visibility
        assert not ev.artifact_rows[0].buttons_container.isHidden()
        assert ev.artifact_rows[0].file_missing_label.isHidden()
        assert ev.artifact_rows[1].buttons_container.isHidden()
        assert not ev.artifact_rows[1].file_missing_label.isHidden()
        assert ev.artifact_rows[2].buttons_container.isHidden()
        assert not ev.artifact_rows[2].file_missing_label.isHidden()
        assert ev.artifact_rows[2].doc_label.text() == "Figure · v1"

        # Elevation states
        assert [c.state for c in ev.elevation_cards] == [
            "pending",
            "approved",
            "declined",
            "refused",
            "expired",
        ]
        assert [c.goal_label.text() for c in ev.elevation_cards] == [
            "Pending goal",
            "Approved goal",
            "Declined goal",
            "Refused goal",
            "Expired goal",
        ]
    finally:
        ev.close()


def test_rebuild_pins_widget_reuse_deletion_and_no_doubled_signals(app, tmp_path):
    ex = _make_all_parts_exchange(tmp_path)
    ev = ExchangeView(ex)
    try:
        ev.rebuild(ex, now=1005.0)
        first_items = list(ev.item_views)
        first_row = ev.collapsed_rows[0]
        first_row.toggle()  # open

        approved: list[tuple[str, str]] = []
        declined: list[tuple[str, str]] = []
        opened: list[tuple[str, str, int]] = []
        saved: list[tuple[str, str, int, str]] = []
        ev.elevation_approved.connect(lambda a, b: approved.append((a, b)))
        ev.elevation_declined.connect(lambda a, b: declined.append((a, b)))
        ev.artifact_open_requested.connect(lambda a, b, c: opened.append((a, b, c)))
        ev.artifact_save_as_requested.connect(lambda a, b, c, d: saved.append((a, b, c, d)))

        # Rebuild twice with fresh Part instances having matching ids/metadata
        for _ in range(2):
            fresh = _make_all_parts_exchange(tmp_path)
            ev.rebuild(fresh, now=1006.0)

        # Every single widget is reused in place (including open collapsed row)
        assert ev.item_views == first_items
        assert first_row.collapsed is False

        # Signals fire exactly once per emission (never doubled on reuse)
        pending_card = ev.elevation_cards[0]
        pending_card.approved.emit("ex-all", "elev-pending")
        pending_card.declined.emit("ex-all", "elev-pending")
        art_card = ev.artifact_rows[0]
        art_card.open_clicked.emit("ex-all", "art-doc-ok", 2)
        art_card.save_as_clicked.emit("ex-all", "art-doc-ok", 2, "Architecture Notes")
        assert approved == [("ex-all", "elev-pending")]
        assert declined == [("ex-all", "elev-pending")]
        assert opened == [("ex-all", "art-doc-ok", 2)]
        assert saved == [("ex-all", "art-doc-ok", 2, "Architecture Notes")]

        # Rebuild with a reduced part list: removed widgets are detached from layout
        reduced = Exchange(
            exchange_id="ex-all",
            target="middleman",
            engine="claude",
            prompt="Show every part kind",
            surface="hud",
            submitted_at=1700000300.0,
            state="answered",
            parts=[fresh.parts[6]],  # only the long reply
        )
        ev.rebuild(reduced, now=1007.0)
        assert len(ev.item_views) == 1
        assert ev.parts_layout.count() == 1
        assert ev.item_views[0] is first_items[5]
        for old in first_items:
            if old is not first_items[5]:
                assert old.parent() is None
                assert old.isHidden()
    finally:
        ev.close()


def test_rebuild_pins_midstream_tool_insert_and_streaming_end(app):
    stream_part = Part(
        kind="reply",
        agent="middleman",
        form="long",
        shown_on="hud",
        text="Streaming so far...",
        partial=True,
    )
    start_ex = Exchange(
        exchange_id="ex-running",
        target="middleman",
        engine="claude",
        prompt="Stream a reply",
        surface="hud",
        submitted_at=1700000200.0,
        state="running",
        status="Thinking...",
        started_at=1000.0,
        parts=[stream_part],
    )
    ev = ExchangeView(start_ex)
    try:
        ev.rebuild(start_ex, now=1005.0)
        stream_view = ev.part_views[0]
        assert stream_view.is_streaming is True

        # Mid-stream tool insertion keeps the exact streaming PartView instance
        mid_ex = Exchange(
            exchange_id="ex-running",
            target="middleman",
            engine="claude",
            prompt="Stream a reply",
            surface="hud",
            submitted_at=1700000200.0,
            state="running",
            status="Using Read...",
            started_at=1000.0,
            parts=[
                Part(kind="tool", agent="middleman", form="line", shown_on="hud", text="Read"),
                Part(kind="tool", agent="middleman", form="line", shown_on="hud", text="Grep"),
                stream_part,
            ],
        )
        ev.rebuild(mid_ex, now=1008.0)
        assert [type(w) for w in ev.item_views] == [ToolLine, PartView]
        assert ev.item_views[0].text() == "Middle-man used Read, Grep"
        assert ev.item_views[1] is stream_view
        assert stream_view.is_streaming is True
        assert ev.status_label.text() == "Using Read... · 8s"

        # Finishing reuses the streaming PartView and turns partial off
        fin_ex = Exchange(
            exchange_id="ex-running",
            target="middleman",
            engine="claude",
            prompt="Stream a reply",
            surface="hud",
            submitted_at=1700000200.0,
            state="answered",
            parts=[
                Part(kind="tool", agent="middleman", form="line", shown_on="hud", text="Read"),
                Part(kind="tool", agent="middleman", form="line", shown_on="hud", text="Grep"),
                Part(
                    kind="reply",
                    agent="middleman",
                    form="long",
                    shown_on="hud",
                    text="Final streamed answer.",
                    partial=False,
                    duration_sec=9.0,
                ),
            ],
        )
        assert ev.streaming_parts_ending(fin_ex) == [stream_view]
        ev.rebuild(fin_ex, now=1009.0)
        assert [type(w) for w in ev.item_views] == [ToolLine, PartView]
        assert ev.item_views[1] is stream_view
        assert stream_view.is_streaming is False
        assert stream_view.body_view.text() == "Final streamed answer."
        assert ev.status_label.isHidden()
    finally:
        ev.close()


def test_rebuild_pins_panel_scroll_anchor_when_rebuilding_above(app):
    thread = Thread("middleman", run_async=False)
    panel = ReadingPanel(thread)
    panel.resize(480, 260)
    try:
        for i in range(6):
            ex = Exchange(
                exchange_id=f"ex-{i}",
                target="middleman",
                engine="claude",
                prompt=f"Prompt {i}",
                surface="hud",
                submitted_at=1700000000.0 + i,
                state="answered",
                parts=[
                    Part(
                        kind="reply",
                        agent="middleman",
                        form="long",
                        shown_on="hud",
                        text="\n\n".join(f"Paragraph {j} of {i}" for j in range(4)),
                    )
                ],
            )
            thread.exchanges.append(ex)
            thread._by_id[ex.exchange_id] = ex
            thread.exchange_added.emit(ex.exchange_id)
        panel._sync_layout_and_scrollbar()
        vbar = panel.verticalScrollBar()
        vbar.setValue(vbar.maximum() // 2)
        val_before = vbar.value()
        panel._follow_bottom = False
        app.processEvents()

        # Grow an exchange above the viewport via rebuild and verify view identity stays put
        v0 = panel.view_for("ex-0")
        assert v0 is not None
        updated = Exchange(
            exchange_id="ex-0",
            target="middleman",
            engine="claude",
            prompt="Prompt 0",
            surface="hud",
            submitted_at=1700000000.0,
            state="answered",
            parts=[
                Part(
                    kind="reply",
                    agent="middleman",
                    form="long",
                    shown_on="hud",
                    text="\n\n".join(f"Expanded line {j}" for j in range(12)),
                )
            ],
        )
        thread.exchanges[0] = updated
        thread._by_id["ex-0"] = updated
        thread.exchange_updated.emit("ex-0")
        app.processEvents()

        assert panel.view_for("ex-0") is v0
        assert vbar.value() >= val_before
    finally:
        panel.close()
