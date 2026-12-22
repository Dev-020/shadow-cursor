"""
Tests for the central conversation store schema (migration 6), synchronous API,
one-time daily transcript import, and session read layer (src/conversation_store.py, #062 phase H0).

No Qt, no CLI, and never touches the live user database or transcripts folder.
Run: python -m pytest -q tests/test_conversation_store.py
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from ledger_test_helpers import close_task_for_tests, start_worker_for_tests
from src import conversation_store as store
from src.orchestration import ledger, orchestrator
from src.pointing import ReplyTags, ScreenCapture
from src.transcript import (
    OUTCOME_ANSWERED,
    OUTCOME_ERROR,
    OUTCOME_TIMEOUT,
    TurnRecord,
    tags_json,
)

pytestmark = pytest.mark.medium


@pytest.fixture(autouse=True)
def _forbid_default_runs_root(monkeypatch, tmp_path):
    """Rule: a test that reaches the default runs_root is a bug."""
    def _boom():
        raise AssertionError("default_runs_root() was called; every test must pass runs_root")

    monkeypatch.setattr(ledger, "default_runs_root", _boom)


@pytest.fixture(autouse=True)
def _isolate_history_config(monkeypatch, tmp_path):
    """Rule (#102): isolate HISTORY_CONFIG and HistoryConfig defaults so ConversationStore.start() never reads another file's transcripts."""
    from src.config import HISTORY_CONFIG, HistoryConfig
    t_dir = str(tmp_path / "transcripts")
    a_dir = str(tmp_path / "archive")
    monkeypatch.setattr(HISTORY_CONFIG, "transcripts_dir", t_dir)
    monkeypatch.setattr(HISTORY_CONFIG, "archive_dir", a_dir)
    orig_defaults = HistoryConfig.__init__.__defaults__ or ()
    if len(orig_defaults) >= 2:
        monkeypatch.setattr(HistoryConfig.__init__, "__defaults__", (t_dir, a_dir) + orig_defaults[2:])


def test_conversation_store_is_qt_free():
    source_path = Path(store.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "PyQt6" not in imported
    assert "PyQt5" not in imported
    assert "PySide6" not in imported


def test_fresh_database_reaches_version_6_with_new_tables_and_indexes(tmp_path):
    sid = store.open_session("frontline", engine="claude", model="sonnet", runs_root=tmp_path)
    assert sid

    conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7 == ledger._SCHEMA_VERSION
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"sessions", "entries", "conversation_imports"} <= tables

        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {
            "idx_entries_session_seq",
            "idx_entries_exchange_id",
            "idx_entries_ts",
            "idx_sessions_role_started_at",
        } <= indexes
    finally:
        conn.close()


def test_existing_v5_database_with_a_run_migrates_to_v6_with_run_untouched(tmp_path, monkeypatch):
    # Build a genuine version-5 database with an existing orchestration run and task.
    monkeypatch.setattr(ledger, "_SCHEMA_VERSION", 5)
    run = ledger.open_run("ship H0", engine="claude", base_branch="main", runs_root=tmp_path)
    task = ledger.open_task(run.run_id, "migrate schema", runs_root=tmp_path)
    event = ledger.append_event(run.run_id, "plan", "created v5 run", runs_root=tmp_path)
    ledger.close_connections(tmp_path)

    raw_conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        assert raw_conn.execute("PRAGMA user_version").fetchone()[0] == 5
        v5_tables = {
            r[0] for r in raw_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "sessions" not in v5_tables
        assert "entries" not in v5_tables
        assert "conversation_imports" not in v5_tables
    finally:
        raw_conn.close()

    # Reopen under schema version 7: migration 6 and 7 run additively and preserve the v5 run.
    monkeypatch.undo()
    assert ledger._SCHEMA_VERSION == 7

    sid = store.open_session(
        "frontline", engine="claude", model="opus", run_id=run.run_id, runs_root=tmp_path
    )
    session = store.get_session(sid, runs_root=tmp_path)
    assert session is not None
    assert session.run_id == run.run_id

    assert ledger.get_run(run.run_id, runs_root=tmp_path) == run
    assert ledger.get_task(run.run_id, task.id, runs_root=tmp_path) == task
    assert ledger.list_events(run.run_id, runs_root=tmp_path) == [event]

    raw_conn = sqlite3.connect(str(ledger.db_path(tmp_path)))
    try:
        assert raw_conn.execute("PRAGMA user_version").fetchone()[0] == 7
    finally:
        raw_conn.close()

    # Rollback check (plan §7): a v5 build opening a v6 database returns early and keeps working.
    ledger.close_connections(tmp_path)
    monkeypatch.setattr(ledger, "_SCHEMA_VERSION", 5)
    assert ledger.get_run(run.run_id, runs_root=tmp_path) == run


def test_session_and_entry_write_read_round_trip(tmp_path):
    first_sid = store.open_session(
        "frontline",
        engine="claude",
        model="claude-sonnet-4-6",
        effort="low",
        raw_stream_path=str(tmp_path / "stream-1.jsonl"),
        started_at="2026-09-28T10:00:00.000+02:00",
        runs_root=tmp_path,
    )
    first = store.get_session(first_sid, runs_root=tmp_path)
    assert first == store.SessionInfo(
        session_id=first_sid,
        role="frontline",
        engine="claude",
        model="claude-sonnet-4-6",
        effort="low",
        started_at="2026-09-28T10:00:00.000+02:00",
        ended_at=None,
        run_id=None,
        previous_session_id=None,
        raw_stream_path=str(tmp_path / "stream-1.jsonl"),
        legacy=False,
        source="store",
    )

    store.close_session(first_sid, ended_at="2026-09-28T10:05:00.000+02:00", runs_root=tmp_path)
    closed_first = store.get_session(first_sid, runs_root=tmp_path)
    assert closed_first is not None
    assert closed_first.ended_at == "2026-09-28T10:05:00.000+02:00"

    second_sid = store.open_session(
        "frontline",
        engine="claude",
        model="claude-sonnet-4-6",
        previous_session_id=first_sid,
        legacy=True,
        runs_root=tmp_path,
    )
    second = store.get_session(second_sid, runs_root=tmp_path)
    assert second is not None
    assert second.previous_session_id == first_sid
    assert second.legacy is True
    # Default started_at is local ISO with explicit UTC offset.
    assert "T" in second.started_at and (
        "+" in second.started_at[10:] or "-" in second.started_at[10:]
    )

    assert store.get_session("nonexistent-session", runs_root=tmp_path) is None

    # Add an exchange with prompt, thought, tool, status, and reply entries.
    ex_id = "turn-001"
    s1 = store.add_entry(
        first_sid,
        ex_id,
        "prompt",
        agent="frontline",
        text="Where is the save button?",
        surface="hud",
        screenshot_path="C:/archive/2026-09-28/screen-1.jpg",
        ts="2026-09-28T10:01:00.000+02:00",
        runs_root=tmp_path,
    )
    s2 = store.add_entry(
        first_sid,
        ex_id,
        "thought",
        agent="frontline",
        text="Scanning toolbar...",
        ts="2026-09-28T10:01:01.000+02:00",
        runs_root=tmp_path,
    )
    s3 = store.add_entry(
        first_sid,
        ex_id,
        "tool",
        agent="frontline",
        text="point(120, 45)",
        data={"tool": "point", "x": 120, "y": 45},
        ts="2026-09-28T10:01:02.000+02:00",
        runs_root=tmp_path,
    )
    s4 = store.add_entry(
        first_sid,
        ex_id,
        "reply",
        agent="frontline",
        text="Top-left toolbar.",
        form="short",
        shown_on="panel",
        duration_sec=2.34,
        ts="2026-09-28T10:01:03.000+02:00",
        runs_root=tmp_path,
    )
    assert [s1, s2, s3, s4] == [1, 2, 3, 4]

    loaded = store.exchanges(session_id=first_sid, runs_root=tmp_path)
    assert len(loaded) == 1
    ex = loaded[0]
    assert ex.exchange_id == ex_id
    assert ex.session_id == first_sid
    assert ex.prompt is not None
    assert ex.prompt.seq == s1
    assert ex.prompt.kind == "prompt"
    assert ex.prompt.text == "Where is the save button?"
    assert ex.prompt.surface == "hud"
    assert ex.prompt.screenshot_path == "C:/archive/2026-09-28/screen-1.jpg"
    assert [e.seq for e in ex.entries] == [s2, s3, s4]
    assert [e.kind for e in ex.entries] == ["thought", "tool", "reply"]
    assert ex.entries[2].form == "short"
    assert ex.entries[2].shown_on == "panel"
    assert ex.entries[2].duration_sec == pytest.approx(2.34)


def test_exchange_without_prompt_entry_sets_prompt_none(tmp_path):
    sid = store.open_session("frontline", engine="claude", runs_root=tmp_path)
    seq = store.add_entry(
        sid, "notice-only", "notice", agent="frontline", text="Session recycled", runs_root=tmp_path
    )
    [ex] = store.exchanges(session_id=sid, runs_root=tmp_path)
    assert ex.exchange_id == "notice-only"
    assert ex.prompt is None
    assert len(ex.entries) == 1
    assert ex.entries[0].seq == seq
    assert ex.entries[0].kind == "notice"


def test_paging_with_before_seq_and_limit_across_two_sessions_of_one_role(tmp_path):
    s1 = store.open_session("frontline", engine="claude", runs_root=tmp_path)
    s2 = store.open_session(
        "frontline", engine="claude", previous_session_id=s1, runs_root=tmp_path
    )
    other_role_sid = store.open_session("middleman", engine="claude", runs_root=tmp_path)

    # 3 exchanges in s1, 2 exchanges in s2, and 1 exchange in middleman (which role='frontline' must ignore).
    seqs_by_ex: dict[str, tuple[int, int]] = {}
    for session_id, names in [(s1, ["ex-1", "ex-2", "ex-3"]), (s2, ["ex-4", "ex-5"])]:
        for name in names:
            p_seq = store.add_entry(
                session_id, name, "prompt", agent="frontline", text=f"Q {name}", surface="hud",
                runs_root=tmp_path,
            )
            r_seq = store.add_entry(
                session_id, name, "reply", agent="frontline", text=f"A {name}", form="short",
                shown_on="panel", runs_root=tmp_path,
            )
            seqs_by_ex[name] = (p_seq, r_seq)

    store.add_entry(
        other_role_sid, "mm-1", "prompt", agent="middleman", text="deep question", surface="hud",
        runs_root=tmp_path,
    )

    # Page 1: newest 2 frontline exchanges -> ex-4, ex-5 (oldest first).
    page1 = store.exchanges(role="frontline", limit=2, runs_root=tmp_path)
    assert [ex.exchange_id for ex in page1] == ["ex-4", "ex-5"]
    assert [ex.session_id for ex in page1] == [s2, s2]
    assert page1[0].prompt is not None and len(page1[0].entries) == 1

    # Page 2: 2 exchanges before ex-4's prompt seq -> spans s1 (ex-2, ex-3).
    page2 = store.exchanges(
        role="frontline", before_seq=page1[0].prompt.seq, limit=2, runs_root=tmp_path
    )
    assert [ex.exchange_id for ex in page2] == ["ex-2", "ex-3"]
    assert [ex.session_id for ex in page2] == [s1, s1]

    # Page crossing the session boundary: 2 exchanges before ex-5's prompt seq -> ex-3 (s1), ex-4 (s2).
    cross = store.exchanges(
        role="frontline", before_seq=page1[1].prompt.seq, limit=2, runs_root=tmp_path
    )
    assert [(ex.exchange_id, ex.session_id) for ex in cross] == [("ex-3", s1), ("ex-4", s2)]

    # Page 3: remaining exchange before ex-2's prompt seq -> ex-1.
    page3 = store.exchanges(
        role="frontline", before_seq=page2[0].prompt.seq, limit=2, runs_root=tmp_path
    )
    assert [ex.exchange_id for ex in page3] == ["ex-1"]
    assert page3[0].prompt is not None
    assert [e.seq for e in page3[0].entries] == [seqs_by_ex["ex-1"][1]]

    # Page 4: nothing before ex-1.
    page4 = store.exchanges(
        role="frontline", before_seq=page3[0].prompt.seq, limit=2, runs_root=tmp_path
    )
    assert page4 == []

    # limit <= 0 returns empty list.
    assert store.exchanges(role="frontline", limit=0, runs_root=tmp_path) == []
    assert store.exchanges(role="frontline", limit=-5, runs_root=tmp_path) == []


def test_update_entry_updates_in_place_and_sets_updated_at(tmp_path):
    sid = store.open_session("frontline", engine="claude", runs_root=tmp_path)
    p_seq = store.add_entry(
        sid, "ex-status", "prompt", agent="frontline", text="help", surface="capsule",
        runs_root=tmp_path,
    )
    st_seq = store.add_entry(
        sid,
        "ex-status",
        "status",
        agent="frontline",
        text="Capturing screen...",
        data={"phase": "capture"},
        duration_sec=0.1,
        ts="2026-09-28T12:00:00.000+02:00",
        runs_root=tmp_path,
    )

    before = store.exchanges(session_id=sid, runs_root=tmp_path)[0].entries[0]
    assert before.seq == st_seq
    assert before.updated_at is None

    # Update only text first: data and duration_sec stay intact, updated_at is populated.
    store.update_entry(st_seq, text="Thinking...", runs_root=tmp_path)
    mid = store.exchanges(session_id=sid, runs_root=tmp_path)[0].entries[0]
    assert mid.seq == st_seq
    assert mid.text == "Thinking..."
    assert mid.data == {"phase": "capture"}
    assert mid.duration_sec == pytest.approx(0.1)
    assert mid.updated_at is not None

    # Update data and duration_sec in place.
    store.update_entry(
        st_seq,
        text="Done",
        data={"phase": "complete", "tokens": 42},
        duration_sec=1.75,
        runs_root=tmp_path,
    )
    after = store.exchanges(session_id=sid, runs_root=tmp_path)[0]
    assert after.prompt is not None and after.prompt.seq == p_seq
    assert len(after.entries) == 1
    status_entry = after.entries[0]
    assert status_entry.seq == st_seq
    assert status_entry.text == "Done"
    assert status_entry.data == {"phase": "complete", "tokens": 42}
    assert status_entry.duration_sec == pytest.approx(1.75)
    assert status_entry.updated_at is not None


def test_tags_and_data_survive_as_json(tmp_path):
    sid = store.open_session("frontline", engine="claude", runs_root=tmp_path)
    reply_tags = ReplyTags(
        display_text="Click here",
        found_tag=True,
        clear=False,
        point=(400, 300, "Submit"),
        markers=[(10, 20, "1"), (30, 40, "2")],
        highlights=[(100, 200, 50, 60, "Box")],
        caption=" Look at Submit ",
    )
    serialized_tags = tags_json(reply_tags, coordinate_grid=1000)
    extra_data = {
        "outcome": "answered",
        "overlay_commands": [{"action": "point", "x": 400, "y": 300}],
        "unicode": "α ≤ β — arrow →",
    }

    # Pass dict for tags and data on first entry, JSON str on second entry.
    store.add_entry(
        sid,
        "ex-json",
        "reply",
        agent="frontline",
        text="Click here",
        form="short",
        shown_on="card",
        tags=serialized_tags,
        data=extra_data,
        runs_root=tmp_path,
    )
    store.add_entry(
        sid,
        "ex-json",
        "tool",
        agent="frontline",
        text="raw json string input",
        tags=json.dumps(serialized_tags, ensure_ascii=False),
        data=json.dumps(extra_data, ensure_ascii=False),
        runs_root=tmp_path,
    )

    [ex] = store.exchanges(session_id=sid, runs_root=tmp_path)
    assert len(ex.entries) == 2
    for entry in ex.entries:
        assert entry.tags == serialized_tags
        assert entry.tags["point"] == {"x": 400, "y": 300, "label": "Submit"}
        assert entry.tags["coordinate_grid"] == 1000
        assert entry.data == extra_data
        assert entry.data["unicode"] == "α ≤ β — arrow →"


def test_validation_refusals_raise_ledger_error_naming_bad_value(tmp_path):
    # Invalid role on open_session and exchanges
    with pytest.raises(ledger.LedgerError, match="not_a_role"):
        store.open_session("not_a_role", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError, match="bad_role"):
        store.exchanges(role="bad_role", runs_root=tmp_path)

    sid = store.open_session("frontline", engine="claude", runs_root=tmp_path)

    # Unknown previous_session_id
    with pytest.raises(ledger.LedgerError, match="missing-prev"):
        store.open_session("frontline", previous_session_id="missing-prev", runs_root=tmp_path)

    # Unknown session_id on close_session and add_entry
    with pytest.raises(ledger.LedgerError, match="no-such-session"):
        store.close_session("no-such-session", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError, match="no-such-session"):
        store.add_entry("no-such-session", "ex-1", "prompt", agent="frontline", runs_root=tmp_path)

    # Invalid kind
    with pytest.raises(ledger.LedgerError, match="whisper"):
        store.add_entry(sid, "ex-1", "whisper", agent="frontline", runs_root=tmp_path)

    # Invalid form
    with pytest.raises(ledger.LedgerError, match="medium"):
        store.add_entry(
            sid, "ex-1", "reply", agent="frontline", form="medium", runs_root=tmp_path
        )

    # Invalid surface
    with pytest.raises(ledger.LedgerError, match="tray"):
        store.add_entry(
            sid, "ex-1", "prompt", agent="frontline", surface="tray", runs_root=tmp_path
        )

    # Invalid shown_on
    with pytest.raises(ledger.LedgerError, match="toast"):
        store.add_entry(
            sid, "ex-1", "reply", agent="frontline", shown_on="toast", runs_root=tmp_path
        )

    # Invalid agent / exchange_id
    with pytest.raises(ledger.LedgerError, match="agent"):
        store.add_entry(sid, "ex-1", "prompt", agent="", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError, match="exchange_id"):
        store.add_entry(sid, "", "prompt", agent="frontline", runs_root=tmp_path)

    # Invalid JSON in tags or data
    with pytest.raises(ledger.LedgerError, match="tags"):
        store.add_entry(
            sid, "ex-1", "reply", agent="frontline", tags="{not valid json", runs_root=tmp_path
        )
    with pytest.raises(ledger.LedgerError, match="data"):
        store.add_entry(
            sid, "ex-1", "reply", agent="frontline", data="[1, 2, 3]", runs_root=tmp_path
        )

    # Unknown / invalid seq on update_entry
    with pytest.raises(ledger.LedgerError, match="9999"):
        store.update_entry(9999, text="nope", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError, match="-1"):
        store.update_entry(-1, text="nope", runs_root=tmp_path)


def _build_fixture_transcripts(transcripts_dir: Path) -> tuple[Path, Path, list[dict], list[dict]]:
    """Builds two daily JSONL files with two engines on day 1, a screenshot turn, an error turn,
    a turn missing `id`, and corrupt/partial lines."""
    transcripts_dir.mkdir(parents=True, exist_ok=True)

    capture = ScreenCapture(
        path=str(transcripts_dir / "archive" / "2026-09-20" / "screen-1001.jpg"),
        monitor_left=0,
        monitor_top=0,
        monitor_width=1920,
        monitor_height=1080,
        image_width=1920,
        image_height=1080,
    )
    t1 = TurnRecord(
        engine="claude",
        model="claude-sonnet-4-6",
        effort="low",
        prompt="Where is the File menu?",
        outcome=OUTCOME_ANSWERED,
        reply="[POINT: 40, 20 | File] Top-left corner.",
        display_text="Top-left corner.",
        tags=ReplyTags(
            display_text="Top-left corner.",
            found_tag=True,
            point=(40, 20, "File"),
        ),
        coordinate_grid=None,
        overlay_commands=[{"action": "point", "x": 40, "y": 20, "label": "File"}],
        capture=capture,
        id="turn-day1-claude-1",
        screenshot_path=capture.path,
        screenshot_archived=True,
    ).to_json_dict()
    t1["submitted_at"] = "2026-09-20T09:00:00.000+02:00"
    t1["completed_at"] = "2026-09-20T09:00:02.100+02:00"
    t1["duration_sec"] = 2.1

    t2 = TurnRecord(
        engine="agy",
        model="gemini-2.5-flash",
        prompt="Click the Run button",
        outcome=OUTCOME_ANSWERED,
        reply="[POINT: 500, 100 | Run] Click Run.",
        display_text="Click Run.",
        tags=ReplyTags(
            display_text="Click Run.",
            found_tag=True,
            point=(500, 100, "Run"),
        ),
        coordinate_grid=1000,
        id="turn-day1-agy-1",
    ).to_json_dict()
    t2["submitted_at"] = "2026-09-20T09:05:00.000+02:00"
    t2["completed_at"] = "2026-09-20T09:05:01.500+02:00"
    t2["duration_sec"] = 1.5

    t3 = TurnRecord(
        engine="claude",
        model="claude-sonnet-4-6",
        effort="low",
        prompt="Why did the build fail?",
        outcome=OUTCOME_ERROR,
        error="CLI process exited with code 1",
        reply="",
        display_text="",
        id="turn-day1-claude-err",
    ).to_json_dict()
    t3["submitted_at"] = "2026-09-20T09:10:00.000+02:00"
    t3["completed_at"] = "2026-09-20T09:10:00.400+02:00"
    t3["duration_sec"] = 0.4

    day1_file = transcripts_dir / "2026-09-20.jsonl"
    day1_lines = [
        json.dumps(t1, ensure_ascii=False),
        "{corrupt json line",
        json.dumps(["not", "a", "dict"]),
        json.dumps({"engine": "claude", "submitted_at": "2026-09-20T09:02:00.000+02:00"}),
        "",
        json.dumps(t2, ensure_ascii=False),
        json.dumps(t3, ensure_ascii=False),
    ]
    day1_file.write_text("\n".join(day1_lines) + "\n", encoding="utf-8")

    # Day 2: one turn with no `id` (gets a fresh uuid) and one timeout turn without `error` text
    # (falls back to `outcome` as the error entry's text).
    t4 = TurnRecord(
        engine="claude",
        model="claude-opus-4-5",
        effort="high",
        prompt="Summarize this window",
        outcome=OUTCOME_ANSWERED,
        reply="It shows the settings dialog.",
        display_text="",  # empty display_text -> falls back to `reply`
    ).to_json_dict()
    t4.pop("id", None)
    t4["submitted_at"] = "2026-09-21T14:00:00.000+02:00"
    t4["completed_at"] = "2026-09-21T14:00:03.250+02:00"
    t4["duration_sec"] = 3.25

    t5 = TurnRecord(
        engine="claude",
        model="claude-opus-4-5",
        effort="high",
        prompt="Long running query",
        outcome=OUTCOME_TIMEOUT,
        error=None,
        id="turn-day2-timeout",
    ).to_json_dict()
    t5["submitted_at"] = "2026-09-21T14:10:00.000+02:00"
    t5["completed_at"] = "2026-09-21T14:11:00.000+02:00"
    t5["duration_sec"] = 60.0

    day2_file = transcripts_dir / "2026-09-21.jsonl"
    day2_lines = [
        json.dumps(t4, ensure_ascii=False),
        json.dumps({"prompt": 12345, "submitted_at": "2026-09-21T14:05:00.000+02:00"}),
        json.dumps(t5, ensure_ascii=False),
    ]
    day2_file.write_text("\n".join(day2_lines) + "\n", encoding="utf-8")

    # Non-matching file in the same directory must be ignored completely.
    (transcripts_dir / "notes.txt").write_text("ignore me\n", encoding="utf-8")

    # Pin past mtimes so any accidental rewrite or touch is caught.
    os.utime(day1_file, (1_700_000_000, 1_700_000_000))
    os.utime(day2_file, (1_700_086_400, 1_700_086_400))

    return day1_file, day2_file, [t1, t2, t3], [t4, t5]


def test_import_daily_transcripts_two_days_two_engines_corrupt_lines_and_idempotency(tmp_path):
    transcripts_dir = tmp_path / "transcripts"
    day1_file, day2_file, day1_turns, day2_turns = _build_fixture_transcripts(transcripts_dir)

    day1_bytes_before = day1_file.read_bytes()
    day2_bytes_before = day2_file.read_bytes()
    day1_mtime_before = day1_file.stat().st_mtime_ns
    day2_mtime_before = day2_file.stat().st_mtime_ns

    # Before import: existing daily files are not yet imported; a non-existent day is True.
    assert store.is_day_imported("2026-09-20", transcripts_dir, runs_root=tmp_path) is False
    assert store.is_day_imported("2026-09-21", transcripts_dir, runs_root=tmp_path) is False
    assert store.is_day_imported("2026-09-19", transcripts_dir, runs_root=tmp_path) is True

    res1 = store.import_daily_transcripts(transcripts_dir, runs_root=tmp_path)
    assert res1 == store.ImportResult(
        files_imported=2,
        turns_imported=5,
        skipped_lines=4,  # 3 corrupt on day 1 + 1 corrupt on day 2
        imported_files=["2026-09-20.jsonl", "2026-09-21.jsonl"],
    )

    # Daily files are never modified, moved, or deleted (bytes and mtime unchanged).
    assert day1_file.read_bytes() == day1_bytes_before
    assert day2_file.read_bytes() == day2_bytes_before
    assert day1_file.stat().st_mtime_ns == day1_mtime_before
    assert day2_file.stat().st_mtime_ns == day2_mtime_before

    # Both days now report as imported.
    assert store.is_day_imported("2026-09-20", transcripts_dir, runs_root=tmp_path) is True
    assert store.is_day_imported("2026-09-21", transcripts_dir, runs_root=tmp_path) is True
    assert store.is_day_imported("2026-09-19", transcripts_dir, runs_root=tmp_path) is True

    # Verify sessions created: 2 on day 1 (claude, agy) + 1 on day 2 (claude) = 3 legacy sessions.
    sessions = store.list_sessions(roles="frontline", runs_root=tmp_path)
    assert len(sessions) == 3
    assert all(s.legacy is True and s.source == "store" and s.role == "frontline" for s in sessions)

    by_key = {(s.raw_stream_path, s.engine): s for s in sessions}
    s_day1_claude = by_key[(str(day1_file), "claude")]
    assert s_day1_claude.started_at == "2026-09-20T09:00:00.000+02:00"
    assert s_day1_claude.ended_at == "2026-09-20T09:10:00.400+02:00"
    assert s_day1_claude.model == "claude-sonnet-4-6"
    assert s_day1_claude.effort == "low"

    s_day1_agy = by_key[(str(day1_file), "agy")]
    assert s_day1_agy.started_at == "2026-09-20T09:05:00.000+02:00"
    assert s_day1_agy.ended_at == "2026-09-20T09:05:01.500+02:00"
    assert s_day1_agy.model == "gemini-2.5-flash"

    s_day2_claude = by_key[(str(day2_file), "claude")]
    assert s_day2_claude.started_at == "2026-09-21T14:00:00.000+02:00"
    assert s_day2_claude.ended_at == "2026-09-21T14:11:00.000+02:00"
    assert s_day2_claude.model == "claude-opus-4-5"
    assert s_day2_claude.effort == "high"

    # Verify exchanges and entries details (prompt + reply/error, screenshot, tags, data).
    all_exchanges = store.exchanges(role="frontline", limit=50, runs_root=tmp_path)
    assert len(all_exchanges) == 5

    ex1, ex2, ex3, ex4, ex5 = all_exchanges
    # Turn 1: answered turn with screenshot
    assert ex1.exchange_id == "turn-day1-claude-1"
    assert ex1.session_id == s_day1_claude.session_id
    assert ex1.prompt is not None
    assert ex1.prompt.text == "Where is the File menu?"
    assert ex1.prompt.surface == "capsule"
    assert ex1.prompt.ts == "2026-09-20T09:00:00.000+02:00"
    assert ex1.prompt.screenshot_path == day1_turns[0]["screenshot"]["path"]
    assert len(ex1.entries) == 1
    rep1 = ex1.entries[0]
    assert rep1.kind == "reply"
    assert rep1.form == "short"
    assert rep1.shown_on == "card"
    assert rep1.agent == "frontline"
    assert rep1.text == "Top-left corner."
    assert rep1.ts == "2026-09-20T09:00:02.100+02:00"
    assert rep1.duration_sec == pytest.approx(2.1)
    assert rep1.tags == day1_turns[0]["tags"]
    assert rep1.data == day1_turns[0]

    # Turn 2: AGY turn on day 1
    assert ex2.exchange_id == "turn-day1-agy-1"
    assert ex2.session_id == s_day1_agy.session_id
    assert ex2.entries[0].kind == "reply"
    assert ex2.entries[0].text == "Click Run."
    assert ex2.entries[0].data == day1_turns[1]

    # Turn 3: error turn on day 1
    assert ex3.exchange_id == "turn-day1-claude-err"
    assert ex3.session_id == s_day1_claude.session_id
    err3 = ex3.entries[0]
    assert err3.kind == "error"
    assert err3.form is None
    assert err3.shown_on == "card"
    assert err3.agent == "frontline"
    assert err3.text == "CLI process exited with code 1"
    assert err3.ts == "2026-09-20T09:10:00.400+02:00"
    assert err3.duration_sec == pytest.approx(0.4)
    assert err3.data == day1_turns[2]

    # Turn 4: turn without `id` in JSONL got a fresh uuid hex, and fell back to `reply` when display_text was ""
    assert len(ex4.exchange_id) == 32
    assert ex4.entries[0].kind == "reply"
    assert ex4.entries[0].text == "It shows the settings dialog."
    assert ex4.entries[0].data == day2_turns[0]

    # Turn 5: timeout turn without `error` string fell back to `outcome` ("timeout")
    assert ex5.exchange_id == "turn-day2-timeout"
    assert ex5.entries[0].kind == "error"
    assert ex5.entries[0].form is None
    assert ex5.entries[0].text == OUTCOME_TIMEOUT
    assert ex5.entries[0].data == day2_turns[1]

    # `frontline_turns` returns the original record dicts for each day, oldest first.
    assert store.frontline_turns("2026-09-20", runs_root=tmp_path) == day1_turns
    assert store.frontline_turns("2026-09-21", runs_root=tmp_path) == day2_turns
    assert store.frontline_turns("2026-09-19", runs_root=tmp_path) == []

    # Running the import a second time is a complete no-op.
    res2 = store.import_daily_transcripts(transcripts_dir, runs_root=tmp_path)
    assert res2 == store.ImportResult(
        files_imported=0,
        turns_imported=0,
        skipped_lines=0,
        imported_files=[],
    )
    assert len(store.list_sessions(roles="frontline", runs_root=tmp_path)) == 3
    assert len(store.exchanges(role="frontline", limit=50, runs_root=tmp_path)) == 5
    assert day1_file.read_bytes() == day1_bytes_before
    assert day1_file.stat().st_mtime_ns == day1_mtime_before


def test_import_crash_mid_file_rolls_back_and_next_run_imports_whole(tmp_path, monkeypatch):
    transcripts_dir = tmp_path / "transcripts"
    _day1_file, _day2_file, day1_turns, day2_turns = _build_fixture_transcripts(transcripts_dir)

    real_insert = store._insert_imported_exchange
    calls = {"count": 0}

    def _boom_on_fifth_turn(conn, session_id, record, **kwargs):
        calls["count"] += 1
        # Day 1 has 3 turns (calls 1..3). Day 2 has 2 turns (calls 4..5); crash on call 5 (mid-day-2).
        if calls["count"] == 5:
            raise RuntimeError("simulated mid-file crash on day 2 turn 2")
        return real_insert(conn, session_id, record, **kwargs)

    monkeypatch.setattr(store, "_insert_imported_exchange", _boom_on_fifth_turn)

    with pytest.raises(RuntimeError, match="simulated mid-file crash"):
        store.import_daily_transcripts(transcripts_dir, runs_root=tmp_path)

    # Day 1 committed in its own transaction; Day 2 rolled back completely (no session, no entries, no marker).
    assert store.is_day_imported("2026-09-20", transcripts_dir, runs_root=tmp_path) is True
    assert store.is_day_imported("2026-09-21", transcripts_dir, runs_root=tmp_path) is False
    assert store.frontline_turns("2026-09-20", runs_root=tmp_path) == day1_turns
    assert store.frontline_turns("2026-09-21", runs_root=tmp_path) == []
    assert len(store.exchanges(role="frontline", limit=50, runs_root=tmp_path)) == 3

    # Restore and re-run: Day 1 is skipped and Day 2 is imported whole.
    monkeypatch.undo()
    res_retry = store.import_daily_transcripts(transcripts_dir, runs_root=tmp_path)
    assert res_retry == store.ImportResult(
        files_imported=1,
        turns_imported=2,
        skipped_lines=1,
        imported_files=["2026-09-21.jsonl"],
    )
    assert store.is_day_imported("2026-09-21", transcripts_dir, runs_root=tmp_path) is True
    assert store.frontline_turns("2026-09-21", runs_root=tmp_path) == day2_turns
    assert len(store.exchanges(role="frontline", limit=50, runs_root=tmp_path)) == 5


def test_import_missing_or_unreadable_files_handled_gracefully(tmp_path, monkeypatch):
    # Non-existent transcripts_dir returns empty ImportResult without raising.
    empty_res = store.import_daily_transcripts(tmp_path / "does_not_exist", runs_root=tmp_path)
    assert empty_res == store.ImportResult()

    transcripts_dir = tmp_path / "transcripts"
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    bad_file = transcripts_dir / "2026-09-22.jsonl"
    bad_file.write_bytes(b"\xff\xfe\x00\x00invalid utf-8")

    res = store.import_daily_transcripts(transcripts_dir, runs_root=tmp_path)
    assert res == store.ImportResult()
    # Unreadable file is left unmarked in conversation_imports.
    assert store.is_day_imported("2026-09-22", transcripts_dir, runs_root=tmp_path) is False


def test_list_sessions_includes_store_and_ledger_orchestrator_and_workers_with_filters(tmp_path):
    # 1. Create store sessions (frontline + middleman).
    fl_sid = store.open_session(
        "frontline",
        engine="claude",
        model="claude-sonnet-4-6",
        effort="low",
        started_at="2026-09-20T08:00:00.000+00:00",
        raw_stream_path=str(tmp_path / "frontline-stream.jsonl"),
        runs_root=tmp_path,
    )
    mm_sid = store.open_session(
        "middleman",
        engine="claude",
        model="claude-opus-4-5",
        effort="high",
        run_id="run-0001",
        started_at="2026-09-29T12:00:00.000+00:00",
        runs_root=tmp_path,
    )

    # 2. Create two orchestration runs in the ledger with workers using ledger API + ledger_test_helpers.
    run1 = ledger.open_run(
        "build conversation store",
        engine="claude",
        repo=str(tmp_path / "repo"),
        base_branch="main",
        runs_root=tmp_path,
    )
    t1 = ledger.open_task(run1.run_id, "schema", runs_root=tmp_path)
    t2 = ledger.open_task(run1.run_id, "import", runs_root=tmp_path)

    w1 = start_worker_for_tests(
        run1.run_id, f"w-{run1.run_id}-1", [t1.id], name="worker-1", runs_root=tmp_path
    )
    ledger.update_worker_telemetry(
        run1.run_id,
        w1.worker_id,
        started_at="2026-09-29T10:00:00.000+00:00",
        runs_root=tmp_path,
    )
    w2 = start_worker_for_tests(
        run1.run_id, f"w-{run1.run_id}-2", [t2.id], name="worker-2", runs_root=tmp_path
    )
    ledger.update_worker_telemetry(
        run1.run_id,
        w2.worker_id,
        started_at="2026-09-29T11:00:00.000+00:00",
        runs_root=tmp_path,
    )

    run2 = ledger.open_run(
        "second run",
        engine="agy",
        repo=str(tmp_path / "repo"),
        base_branch="main",
        runs_root=tmp_path,
    )
    t3 = ledger.open_task(run2.run_id, "task in run 2", runs_root=tmp_path)
    w3 = start_worker_for_tests(
        run2.run_id, f"w-{run2.run_id}-1", [t3.id], name="worker-run2", runs_root=tmp_path
    )
    close_task_for_tests(run2.run_id, t3.id, "done", runs_root=tmp_path)

    # 3. Query all sessions across store and ledger.
    all_sessions = store.list_sessions(runs_root=tmp_path)
    by_id = {s.session_id: s for s in all_sessions}

    assert set(by_id) == {
        fl_sid,
        mm_sid,
        f"{run1.run_id}/orchestrator",
        f"{run1.run_id}/{w1.worker_id}",
        f"{run1.run_id}/{w2.worker_id}",
        f"{run2.run_id}/orchestrator",
        f"{run2.run_id}/{w3.worker_id}",
    }

    # Verify newest-first ordering by started_at descending.
    assert [s.started_at for s in all_sessions] == sorted(
        (s.started_at for s in all_sessions), reverse=True
    )

    # Check orchestrator row details and raw_stream_path.
    orch1 = by_id[f"{run1.run_id}/orchestrator"]
    assert orch1.role == "orchestrator"
    assert orch1.engine == "claude"
    assert orch1.model is None
    assert orch1.started_at == run1.created_at
    assert orch1.ended_at is None
    assert orch1.run_id == run1.run_id
    assert orch1.previous_session_id is None
    assert orch1.raw_stream_path == str(
        orchestrator.orchestrator_transcript_path(run1.run_id, runs_root=tmp_path)
    )
    assert orch1.legacy is False
    assert orch1.source == "ledger"

    orch2 = by_id[f"{run2.run_id}/orchestrator"]
    assert orch2.engine == "agy"
    assert orch2.source == "ledger"

    # Check worker row details and raw_stream_path (<runs_root>/runs/<run_id>/transcripts/<worker_id>.jsonl).
    worker1_info = by_id[f"{run1.run_id}/{w1.worker_id}"]
    assert worker1_info.role == "worker"
    assert worker1_info.started_at == "2026-09-29T10:00:00.000+00:00"
    assert worker1_info.ended_at is None
    assert worker1_info.run_id == run1.run_id
    assert worker1_info.raw_stream_path == str(
        tmp_path / "runs" / run1.run_id / "transcripts" / f"{w1.worker_id}.jsonl"
    )
    assert worker1_info.legacy is False
    assert worker1_info.source == "ledger"

    # Ledger-derived sessions are never written into the `sessions` table.
    assert store.get_session(f"{run1.run_id}/orchestrator", runs_root=tmp_path) is None
    assert store.get_session(f"{run1.run_id}/{w1.worker_id}", runs_root=tmp_path) is None

    # Filter by roles (single role string and collection of roles).
    only_orch = store.list_sessions(roles="orchestrator", runs_root=tmp_path)
    assert {s.session_id for s in only_orch} == {
        f"{run1.run_id}/orchestrator",
        f"{run2.run_id}/orchestrator",
    }

    only_workers = store.list_sessions(roles=["worker"], runs_root=tmp_path)
    assert {s.session_id for s in only_workers} == {
        f"{run1.run_id}/{w1.worker_id}",
        f"{run1.run_id}/{w2.worker_id}",
        f"{run2.run_id}/{w3.worker_id}",
    }

    store_only = store.list_sessions(roles=("frontline", "middleman"), runs_root=tmp_path)
    assert {s.session_id for s in store_only} == {fl_sid, mm_sid}

    assert store.list_sessions(roles=[], runs_root=tmp_path) == []

    # Filter by run_id (includes store sessions with that run_id + ledger orchestrator & workers).
    run1_sessions = store.list_sessions(run_id=run1.run_id, runs_root=tmp_path)
    assert {s.session_id for s in run1_sessions} == {
        mm_sid,
        f"{run1.run_id}/orchestrator",
        f"{run1.run_id}/{w1.worker_id}",
        f"{run1.run_id}/{w2.worker_id}",
    }

    # Combined filter: roles + run_id.
    run1_workers = store.list_sessions(roles="worker", run_id=run1.run_id, runs_root=tmp_path)
    assert {s.session_id for s in run1_workers} == {
        f"{run1.run_id}/{w1.worker_id}",
        f"{run1.run_id}/{w2.worker_id}",
    }

    # Unknown role or bad run_id raises LedgerError.
    with pytest.raises(ledger.LedgerError, match="bogus_role"):
        store.list_sessions(roles="bogus_role", runs_root=tmp_path)
    with pytest.raises(ledger.LedgerError, match="run_id"):
        store.list_sessions(run_id="", runs_root=tmp_path)


# ---- Step 3: ConversationStore background writer -----------------------------------------------


def _make_history_config(tmp_path: Path, **overrides):
    from dataclasses import replace
    from src.config import HISTORY_CONFIG

    return replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
        **overrides,
    )


def _ctx(prompt: str = "q", generation: int | None = 1, surface: str = "capsule"):
    import types

    return types.SimpleNamespace(prompt=prompt, generation=generation, surface=surface)


def test_writer_two_turns_in_one_generation_share_a_session(tmp_path):
    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    try:
        cs.start()
        r1 = TurnRecord(
            engine="claude",
            model="claude-sonnet-4-6",
            effort="low",
            prompt="first question",
            reply="first answer",
            display_text="first answer",
            submitted_at=1_800_000_000.0,
            completed_at=1_800_000_001.5,
        )
        r2 = TurnRecord(
            engine="claude",
            model="claude-sonnet-4-6",
            effort="low",
            prompt="second question",
            reply="second answer",
            display_text="second answer",
            submitted_at=1_800_000_010.0,
            completed_at=1_800_000_012.0,
        )
        cs.record_turn(r1, _ctx("first question", generation=1, surface="capsule"))
        cs.record_turn(r2, _ctx("second question", generation=1, surface="capsule"))
        assert cs.flush() is True

        sessions = store.list_sessions(roles="frontline", runs_root=tmp_path)
        assert len(sessions) == 1
        sess = sessions[0]
        assert sess.engine == "claude"
        assert sess.model == "claude-sonnet-4-6"
        assert sess.effort == "low"
        assert sess.previous_session_id is None
        assert sess.ended_at is None
        assert sess.legacy is False

        exs = store.exchanges(session_id=sess.session_id, runs_root=tmp_path)
        assert [ex.exchange_id for ex in exs] == [r1.id, r2.id]
        assert [ex.prompt.text for ex in exs] == ["first question", "second question"]
        assert [ex.entries[0].text for ex in exs] == ["first answer", "second answer"]
    finally:
        cs.stop()


def test_writer_new_generation_opens_linked_session_and_closes_previous(tmp_path):
    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    try:
        cs.start()
        r1 = TurnRecord(
            engine="claude",
            model="claude-sonnet-4-6",
            effort="low",
            prompt="gen 1 turn",
            reply="gen 1 reply",
            display_text="gen 1 reply",
            submitted_at=1_800_000_000.0,
            completed_at=1_800_000_002.0,
        )
        # A turn with generation=None (e.g. discarded from queue before starting) attaches to the
        # engine's current session in this run.
        r_discarded = TurnRecord(
            engine="claude",
            model="claude-sonnet-4-6",
            effort="low",
            prompt="queued then cancelled",
            outcome=OUTCOME_ERROR,
            error="Cancelled while queued.",
            submitted_at=1_800_000_003.0,
            completed_at=1_800_000_004.0,
        )
        r2 = TurnRecord(
            engine="claude",
            model="claude-sonnet-4-6",
            effort="low",
            prompt="gen 2 turn after recycle",
            reply="gen 2 reply",
            display_text="gen 2 reply",
            submitted_at=1_800_000_020.0,
            completed_at=1_800_000_022.0,
        )

        cs.record_turn(r1, _ctx("gen 1 turn", generation=1))
        cs.record_turn(r_discarded, _ctx("queued then cancelled", generation=None))
        cs.record_turn(r2, _ctx("gen 2 turn after recycle", generation=2))
        assert cs.flush() is True

        sessions = store.list_sessions(roles="frontline", runs_root=tmp_path)
        assert len(sessions) == 2
        s_gen2, s_gen1 = sessions  # newest first
        assert s_gen1.previous_session_id is None
        assert s_gen1.ended_at == r_discarded.to_json_dict()["completed_at"]
        assert s_gen2.previous_session_id == s_gen1.session_id
        assert s_gen2.ended_at is None

        ex_gen1 = store.exchanges(session_id=s_gen1.session_id, runs_root=tmp_path)
        assert [ex.exchange_id for ex in ex_gen1] == [r1.id, r_discarded.id]
        ex_gen2 = store.exchanges(session_id=s_gen2.session_id, runs_root=tmp_path)
        assert [ex.exchange_id for ex in ex_gen2] == [r2.id]
    finally:
        cs.stop()


def test_writer_two_engines_keep_separate_chains(tmp_path):
    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    try:
        cs.start()
        c1 = TurnRecord(
            engine="claude", model="sonnet", prompt="c1", reply="rc1", display_text="rc1",
            submitted_at=1_800_000_000.0, completed_at=1_800_000_001.0,
        )
        a1 = TurnRecord(
            engine="agy", model="flash", prompt="a1", reply="ra1", display_text="ra1",
            submitted_at=1_800_000_010.0, completed_at=1_800_000_011.0,
        )
        c2 = TurnRecord(
            engine="claude", model="sonnet", prompt="c2", reply="rc2", display_text="rc2",
            submitted_at=1_800_000_020.0, completed_at=1_800_000_021.0,
        )
        a2 = TurnRecord(
            engine="agy", model="flash", prompt="a2", reply="ra2", display_text="ra2",
            submitted_at=1_800_000_030.0, completed_at=1_800_000_031.0,
        )

        cs.record_turn(c1, _ctx("c1", generation=1))
        cs.record_turn(a1, _ctx("a1", generation=1))
        cs.record_turn(c2, _ctx("c2", generation=2))
        cs.record_turn(a2, _ctx("a2", generation=2))
        assert cs.flush() is True

        sessions = store.list_sessions(roles="frontline", runs_root=tmp_path)
        claude_sessions = [s for s in sessions if s.engine == "claude"]
        agy_sessions = [s for s in sessions if s.engine == "agy"]
        assert len(claude_sessions) == 2
        assert len(agy_sessions) == 2

        c_gen2, c_gen1 = claude_sessions
        assert c_gen1.previous_session_id is None
        assert c_gen1.ended_at is not None
        assert c_gen2.previous_session_id == c_gen1.session_id
        assert c_gen2.ended_at is None

        a_gen2, a_gen1 = agy_sessions
        assert a_gen1.previous_session_id is None
        assert a_gen1.ended_at is not None
        assert a_gen2.previous_session_id == a_gen1.session_id
        assert a_gen2.ended_at is None
        assert c_gen2.previous_session_id != a_gen1.session_id
        assert a_gen2.previous_session_id != c_gen1.session_id
    finally:
        cs.stop()


def test_writer_record_transcript_off_writes_nothing(tmp_path):
    cfg = _make_history_config(tmp_path, record_transcript=False)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    try:
        cs.start()
        r = TurnRecord(
            engine="claude", model="sonnet", prompt="secret", reply="hidden", display_text="hidden"
        )
        cs.record_turn(r, _ctx("secret", generation=1))
        assert cs.flush() is True
        assert store.list_sessions(roles="frontline", runs_root=tmp_path) == []
        assert store.exchanges(role="frontline", runs_root=tmp_path) == []
    finally:
        cs.stop()


def test_writer_stale_sessions_closed_and_daily_files_imported_at_start(tmp_path):
    cfg = _make_history_config(tmp_path)
    _build_fixture_transcripts(Path(cfg.transcripts_dir))

    # Create two stale frontline sessions left open by an earlier app run:
    # one with entries, one without entries, plus an open middleman session (untouched).
    stale_with_entries = store.open_session(
        "frontline",
        engine="claude",
        started_at="2026-09-25T10:00:00.000+02:00",
        runs_root=tmp_path,
    )
    store.add_entry(
        stale_with_entries,
        "ex-old",
        "prompt",
        agent="frontline",
        text="old prompt",
        surface="capsule",
        ts="2026-09-25T10:01:00.000+02:00",
        runs_root=tmp_path,
    )
    store.add_entry(
        stale_with_entries,
        "ex-old",
        "reply",
        agent="frontline",
        text="old reply",
        form="short",
        shown_on="card",
        ts="2026-09-25T10:01:04.500+02:00",
        runs_root=tmp_path,
    )
    stale_empty = store.open_session(
        "frontline",
        engine="agy",
        started_at="2026-09-25T11:00:00.000+02:00",
        runs_root=tmp_path,
    )
    open_middleman = store.open_session(
        "middleman",
        engine="claude",
        started_at="2026-09-25T12:00:00.000+02:00",
        runs_root=tmp_path,
    )

    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    try:
        cs.start()
        cs.start()  # idempotent when already running
        assert cs.flush() is True

        s1 = store.get_session(stale_with_entries, runs_root=tmp_path)
        assert s1 is not None
        assert s1.ended_at == "2026-09-25T10:01:04.500+02:00"

        s2 = store.get_session(stale_empty, runs_root=tmp_path)
        assert s2 is not None
        assert s2.ended_at == "2026-09-25T11:00:00.000+02:00"

        sm = store.get_session(open_middleman, runs_root=tmp_path)
        assert sm is not None
        assert sm.ended_at == "2026-09-25T12:00:00.000+02:00"

        # The daily files in config.transcripts_dir were also imported by the startup job.
        assert store.is_day_imported("2026-09-20", cfg.transcripts_dir, runs_root=tmp_path) is True
        assert store.is_day_imported("2026-09-21", cfg.transcripts_dir, runs_root=tmp_path) is True
    finally:
        cs.stop()


def test_writer_stop_flushes_and_closes_run_sessions(tmp_path):
    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    cs.start()
    r1 = TurnRecord(
        engine="  claude  ",
        model="sonnet",
        prompt="before stop 1",
        reply="ans 1",
        display_text="ans 1",
        submitted_at=1_800_000_000.0,
        completed_at=1_800_000_001.0,
    )
    r2 = TurnRecord(
        engine="claude",
        model="sonnet",
        prompt="before stop 2",
        reply="ans 2",
        display_text="ans 2",
        submitted_at=1_800_000_005.0,
        completed_at=1_800_000_007.5,
    )
    cs.record_turn(r1, _ctx("before stop 1", generation=1))
    cs.record_turn(r2, _ctx("before stop 2", generation=1))

    # stop() without prior flush() drains queued turns and closes the session opened in this run.
    cs.stop()
    cs.stop()  # safe to call twice

    assert cs._open_sessions == set()
    assert cs._sessions_by_gen == {}
    assert cs._current_session_by_engine == {}
    assert cs._last_ts_by_session == {}

    sessions = store.list_sessions(roles="frontline", runs_root=tmp_path)
    assert len(sessions) == 1
    assert sessions[0].engine == "claude"
    assert sessions[0].ended_at == r2.to_json_dict()["completed_at"]

    exs = store.exchanges(session_id=sessions[0].session_id, runs_root=tmp_path)
    assert [ex.exchange_id for ex in exs] == [r1.id, r2.id]



def test_writer_failing_write_does_not_kill_writer(tmp_path, monkeypatch):
    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    real_insert = store._insert_imported_exchange
    calls = {"n": 0}

    def _fail_first(conn, session_id, record, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated writer failure on first turn")
        return real_insert(conn, session_id, record, **kwargs)

    monkeypatch.setattr(store, "_insert_imported_exchange", _fail_first)
    try:
        cs.start()
        r_bad = TurnRecord(
            engine="claude", model="sonnet", prompt="fails", reply="r1", display_text="r1"
        )
        r_good = TurnRecord(
            engine="claude", model="sonnet", prompt="succeeds", reply="r2", display_text="r2"
        )
        cs.record_turn(r_bad, _ctx("fails", generation=1))
        cs.record_turn(r_good, _ctx("succeeds", generation=1))
        assert cs.flush() is True

        exs = store.exchanges(role="frontline", runs_root=tmp_path)
        assert [ex.exchange_id for ex in exs] == [r_good.id]
        assert exs[0].prompt.text == "succeeds"
    finally:
        cs.stop()


def test_writer_record_turn_returns_at_once_while_writer_is_blocked(tmp_path, monkeypatch):
    import threading
    import time

    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    entered_startup = threading.Event()
    release_startup = threading.Event()
    real_startup = cs._run_startup

    def _blocking_startup():
        entered_startup.set()
        release_startup.wait(timeout=5.0)
        real_startup()

    monkeypatch.setattr(cs, "_run_startup", _blocking_startup)
    try:
        cs.start()
        assert entered_startup.wait(timeout=2.0) is True

        r = TurnRecord(
            engine="claude", model="sonnet", prompt="non-blocking", reply="ok", display_text="ok"
        )
        t0 = time.perf_counter()
        cs.record_turn(r, _ctx("non-blocking", generation=1))
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.1, f"record_turn blocked for {elapsed:.3f}s while writer was busy"

        # While still blocked, flush with a tiny timeout returns False.
        assert cs.flush(timeout=0.02) is False

        release_startup.set()
        assert cs.flush(timeout=5.0) is True
        exs = store.exchanges(role="frontline", runs_root=tmp_path)
        assert [ex.exchange_id for ex in exs] == [r.id]
    finally:
        release_startup.set()
        cs.stop()


def test_writer_middleman_session_and_entries_of_every_kind(tmp_path):
    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    cs.start()
    try:
        sid = cs.begin_session("middleman", engine="claude", model="sonnet", effort="high")
        assert sid is not None and isinstance(sid, str) and len(sid) == 32

        # prompt
        cs.add_entry(
            sid,
            "ex-mm-1",
            "prompt",
            agent="middleman",
            text="Explain quantum teleportation",
            surface="hud",
            shown_on="panel",
            screenshot_path="C:/screens/test.png",
            ts="2026-10-02T10:00:00.000+02:00",
        )
        # thought
        cs.add_entry(
            sid,
            "ex-mm-1",
            "thought",
            agent="middleman",
            text="Thinking through Bell states...",
            ts="2026-10-02T10:00:01.000+02:00",
        )
        # tool
        cs.add_entry(
            sid,
            "ex-mm-1",
            "tool",
            agent="middleman",
            text="look",
            data={"action": "look", "status": "ok"},
            ts="2026-10-02T10:00:02.000+02:00",
        )
        # notice
        cs.add_entry(
            sid,
            "ex-mm-1",
            "notice",
            agent="middleman",
            text="Read 2 files",
            ts="2026-10-02T10:00:03.000+02:00",
        )
        # status
        cs.add_entry(
            sid,
            "ex-mm-1",
            "status",
            agent="middleman",
            text="Drafting response...",
            ts="2026-10-02T10:00:04.000+02:00",
        )
        # reply
        cs.add_entry(
            sid,
            "ex-mm-1",
            "reply",
            agent="middleman",
            text="Quantum teleportation involves entangled pairs.",
            form="long",
            shown_on="panel",
            duration_sec=5.2,
            ts="2026-10-02T10:00:05.000+02:00",
        )
        # error
        cs.add_entry(
            sid,
            "ex-mm-2",
            "prompt",
            agent="middleman",
            text="Bad prompt",
            ts="2026-10-02T10:01:00.000+02:00",
        )
        cs.add_entry(
            sid,
            "ex-mm-2",
            "error",
            agent="middleman",
            text="Timeout waiting for engine",
            ts="2026-10-02T10:01:05.000+02:00",
        )

        cs.end_session(sid)
        assert cs.flush() is True

        sess = store.get_session(sid, runs_root=tmp_path)
        assert sess is not None
        assert sess.role == "middleman"
        assert sess.engine == "claude"
        assert sess.model == "sonnet"
        assert sess.effort == "high"
        assert sess.ended_at is not None

        exs = store.exchanges(session_id=sid, runs_root=tmp_path)
        assert len(exs) == 2
        ex1 = exs[0]
        assert ex1.exchange_id == "ex-mm-1"
        assert ex1.session_id == sid
        assert ex1.role == "middleman"
        assert ex1.prompt is not None
        assert ex1.prompt.text == "Explain quantum teleportation"
        assert ex1.prompt.screenshot_path == "C:/screens/test.png"
        assert [e.kind for e in ex1.entries] == ["thought", "tool", "notice", "status", "reply"]
        assert ex1.entries[1].data == {"action": "look", "status": "ok"}
        assert ex1.entries[4].form == "long"
        assert ex1.entries[4].duration_sec == pytest.approx(5.2)

        ex2 = exs[1]
        assert ex2.exchange_id == "ex-mm-2"
        assert ex2.role == "middleman"
        assert ex2.prompt.text == "Bad prompt"
        assert len(ex2.entries) == 1
        assert ex2.entries[0].kind == "error"
        assert ex2.entries[0].text == "Timeout waiting for engine"
    finally:
        cs.stop()


def test_writer_begin_session_returns_id_before_insert_has_run(tmp_path, monkeypatch):
    import threading

    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)

    entered_startup = threading.Event()
    release_startup = threading.Event()
    real_startup = cs._run_startup

    def _blocking_startup():
        entered_startup.set()
        release_startup.wait(timeout=5.0)
        real_startup()

    monkeypatch.setattr(cs, "_run_startup", _blocking_startup)
    try:
        cs.start()
        assert entered_startup.wait(timeout=2.0) is True

        sid = cs.begin_session("middleman", engine="agy", model="gemini")
        assert sid is not None and isinstance(sid, str) and len(sid) == 32

        # The row does not exist in SQLite yet because the writer thread is blocked in startup.
        assert store.get_session(sid, runs_root=tmp_path) is None

        release_startup.set()
        assert cs.flush(timeout=5.0) is True

        # Now it has been written and has that exact id.
        sess = store.get_session(sid, runs_root=tmp_path)
        assert sess is not None
        assert sess.session_id == sid
        assert sess.role == "middleman"
        assert sess.engine == "agy"
        assert sess.model == "gemini"
    finally:
        release_startup.set()
        cs.stop()


def test_writer_stop_closes_open_middleman_session(tmp_path):
    cfg = _make_history_config(tmp_path)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    cs.start()
    try:
        sid = cs.begin_session("middleman", engine="claude")
        cs.add_entry(
            sid,
            "ex-1",
            "prompt",
            agent="middleman",
            text="hello",
            ts="2026-10-02T10:00:00.000+02:00",
        )
        cs.add_entry(
            sid,
            "ex-1",
            "reply",
            agent="middleman",
            text="world",
            form="long",
            ts="2026-10-02T10:00:05.000+02:00",
        )
        assert cs.flush() is True

        sess = store.get_session(sid, runs_root=tmp_path)
        assert sess is not None
        assert sess.ended_at is None
    finally:
        cs.stop()

    closed_sess = store.get_session(sid, runs_root=tmp_path)
    assert closed_sess is not None
    assert closed_sess.ended_at == "2026-10-02T10:00:05.000+02:00"


def test_writer_record_transcript_off_writes_nothing_for_generic_methods(tmp_path):
    cfg = _make_history_config(tmp_path, record_transcript=False)
    cs = store.ConversationStore(cfg, runs_root=tmp_path)
    cs.start()
    try:
        sid = cs.begin_session("middleman", engine="claude")
        assert sid is None

        cs.add_entry("nonexistent", "ex-1", "prompt", agent="middleman", text="hello")
        cs.end_session("nonexistent")
        assert cs.flush() is True
    finally:
        cs.stop()

    assert store.list_sessions(runs_root=tmp_path) == []
    assert store.exchanges(timeline=True, runs_root=tmp_path) == []


def test_timeline_read_unifies_mixed_exchange_across_sessions(tmp_path):
    s_front = store.open_session(
        "frontline",
        engine="claude",
        started_at="2026-10-02T10:00:00.000+02:00",
        runs_root=tmp_path,
    )
    s_mid = store.open_session(
        "middleman",
        engine="claude",
        started_at="2026-10-02T10:05:00.000+02:00",
        runs_root=tmp_path,
    )

    # 1. Frontline exchange
    store.add_entry(
        s_front, "ex-front", "prompt", agent="frontline", text="Front prompt", ts="2026-10-02T10:01:00.000+02:00", runs_root=tmp_path
    )
    store.add_entry(
        s_front, "ex-front", "reply", agent="frontline", text="Front reply", form="short", ts="2026-10-02T10:01:02.000+02:00", runs_root=tmp_path
    )

    # 2. Middle-man exchange
    store.add_entry(
        s_mid, "ex-mid", "prompt", agent="middleman", text="Mid prompt", ts="2026-10-02T10:06:00.000+02:00", runs_root=tmp_path
    )
    store.add_entry(
        s_mid, "ex-mid", "reply", agent="middleman", text="Mid reply", form="long", ts="2026-10-02T10:06:05.000+02:00", runs_root=tmp_path
    )

    # 3. Mixed exchange: frontline prompt + short reply, and middle-man long reply in another session
    store.add_entry(
        s_front, "ex-mixed", "prompt", agent="frontline", text="Mixed prompt", ts="2026-10-02T10:10:00.000+02:00", runs_root=tmp_path
    )
    store.add_entry(
        s_front, "ex-mixed", "reply", agent="frontline", text="Mixed short reply", form="short", ts="2026-10-02T10:10:02.000+02:00", runs_root=tmp_path
    )
    store.add_entry(
        s_mid, "ex-mixed", "reply", agent="middleman", text="Mixed long reply", form="long", ts="2026-10-02T10:10:10.000+02:00", runs_root=tmp_path
    )

    # Without timeline: ex-mixed is split into two separate exchange objects (one per session)
    non_tl = store.exchanges(timeline=False, runs_root=tmp_path)
    assert len(non_tl) == 4
    mixed_groups = [ex for ex in non_tl if ex.exchange_id == "ex-mixed"]
    assert len(mixed_groups) == 2
    front_group = next(ex for ex in mixed_groups if ex.session_id == s_front)
    mid_group = next(ex for ex in mixed_groups if ex.session_id == s_mid)
    assert front_group.role == "frontline"
    assert front_group.prompt is not None and front_group.prompt.text == "Mixed prompt"
    assert len(front_group.entries) == 1 and front_group.entries[0].text == "Mixed short reply"
    assert mid_group.role == "middleman"
    assert mid_group.prompt is None
    assert len(mid_group.entries) == 1 and mid_group.entries[0].text == "Mixed long reply"

    # With timeline=True: ex-mixed comes back as ONE exchange with three entries
    tl = store.exchanges(timeline=True, runs_root=tmp_path)
    assert len(tl) == 3
    assert [ex.exchange_id for ex in tl] == ["ex-front", "ex-mid", "ex-mixed"]

    tl_mixed = tl[2]
    assert tl_mixed.exchange_id == "ex-mixed"
    assert tl_mixed.session_id == s_front
    assert tl_mixed.role == "frontline"
    assert tl_mixed.prompt is not None
    assert tl_mixed.prompt.text == "Mixed prompt"
    assert tl_mixed.prompt.agent == "frontline"
    assert len(tl_mixed.entries) == 2
    assert tl_mixed.entries[0].text == "Mixed short reply"
    assert tl_mixed.entries[0].agent == "frontline"
    assert tl_mixed.entries[0].form == "short"
    assert tl_mixed.entries[1].text == "Mixed long reply"
    assert tl_mixed.entries[1].agent == "middleman"
    assert tl_mixed.entries[1].form == "long"


def test_timeline_paging_across_mixed_exchange(tmp_path):
    s_front = store.open_session("frontline", engine="claude", runs_root=tmp_path)
    s_mid = store.open_session("middleman", engine="claude", runs_root=tmp_path)

    # Ex A: seq 1, 2
    store.add_entry(s_front, "ex-A", "prompt", agent="frontline", text="A prompt", runs_root=tmp_path)
    store.add_entry(s_front, "ex-A", "reply", agent="frontline", text="A reply", runs_root=tmp_path)

    # Ex B (mixed): first_seq is 3, but its last entry will be seq 10!
    store.add_entry(s_front, "ex-B", "prompt", agent="frontline", text="B prompt", runs_root=tmp_path)  # seq 3
    store.add_entry(s_front, "ex-B", "reply", agent="frontline", text="B short reply", runs_root=tmp_path)  # seq 4

    # Ex C: seq 5, 6
    store.add_entry(s_mid, "ex-C", "prompt", agent="middleman", text="C prompt", runs_root=tmp_path)  # seq 5
    store.add_entry(s_mid, "ex-C", "reply", agent="middleman", text="C reply", runs_root=tmp_path)  # seq 6

    # Ex D: seq 7, 8
    store.add_entry(s_front, "ex-D", "prompt", agent="frontline", text="D prompt", runs_root=tmp_path)  # seq 7
    store.add_entry(s_front, "ex-D", "reply", agent="frontline", text="D reply", runs_root=tmp_path)  # seq 8

    # Ex E: seq 9
    store.add_entry(s_mid, "ex-E", "prompt", agent="middleman", text="E prompt", runs_root=tmp_path)  # seq 9

    # Ex B's late entry: seq 10 (newest seq in the database!)
    store.add_entry(s_mid, "ex-B", "reply", agent="middleman", text="B late long reply", runs_root=tmp_path)  # seq 10

    # First page (limit=2): newest by first_seq.
    # first_seqs are: A:1, B:3, C:5, D:7, E:9.
    # The newest 2 are E (9) and D (7). Returned oldest first: [D, E].
    p1 = store.exchanges(timeline=True, limit=2, runs_root=tmp_path)
    assert [ex.exchange_id for ex in p1] == ["ex-D", "ex-E"]

    # Second page: before_seq = 7 (the smallest first_seq on p1).
    # Exchanges with first_seq < 7 are C (5), B (3), A (1).
    # The newest 2 are C (5) and B (3). Returned oldest first: [B, C].
    p2 = store.exchanges(timeline=True, before_seq=7, limit=2, runs_root=tmp_path)
    assert [ex.exchange_id for ex in p2] == ["ex-B", "ex-C"]
    # Even though ex-B has entry seq 10, it belongs to page 2 and has all its entries!
    ex_b = p2[0]
    assert ex_b.exchange_id == "ex-B"
    assert ex_b.prompt.text == "B prompt"
    assert [e.text for e in ex_b.entries] == ["B short reply", "B late long reply"]
    assert ex_b.entries[1].seq == 10

    # Third page: before_seq = 3.
    # Exchanges with first_seq < 3: only A (1).
    p3 = store.exchanges(timeline=True, before_seq=3, limit=2, runs_root=tmp_path)
    assert [ex.exchange_id for ex in p3] == ["ex-A"]

    # Fourth page: before_seq = 1.
    p4 = store.exchanges(timeline=True, before_seq=1, limit=2, runs_root=tmp_path)
    assert p4 == []


def test_timeline_validation_and_session_id_refusal(tmp_path):
    s1 = store.open_session("frontline", runs_root=tmp_path)
    store.add_entry(s1, "ex-1", "prompt", agent="frontline", text="hi", runs_root=tmp_path)

    with pytest.raises(ledger.LedgerError, match="cannot combine timeline=True with session_id"):
        store.exchanges(timeline=True, session_id=s1, runs_root=tmp_path)

    with pytest.raises(ledger.LedgerError, match="invalid timeline"):
        store.exchanges(timeline="yes", runs_root=tmp_path)

    with pytest.raises(ledger.LedgerError, match="invalid role"):
        store.exchanges(timeline=True, role="unknown_role", runs_root=tmp_path)

    # Role filter on timeline
    s2 = store.open_session("middleman", runs_root=tmp_path)
    store.add_entry(s2, "ex-2", "prompt", agent="middleman", text="mid", runs_root=tmp_path)

    front_only = store.exchanges(timeline=True, role="frontline", runs_root=tmp_path)
    assert [ex.exchange_id for ex in front_only] == ["ex-1"]

    mid_only = store.exchanges(timeline=True, role="middleman", runs_root=tmp_path)
    assert [ex.exchange_id for ex in mid_only] == ["ex-2"]


def test_close_session_is_idempotent(tmp_path):
    """Finding K: calling close_session twice on the same session does not raise."""
    sid = store.open_session("frontline", runs_root=tmp_path)
    store.close_session(sid, ended_at="2026-10-02T10:00:00.000+02:00", runs_root=tmp_path)
    # Calling close_session a second time is an idempotent no-op
    store.close_session(sid, ended_at="2026-10-02T10:05:00.000+02:00", runs_root=tmp_path)

    sess = store.get_session(sid, runs_root=tmp_path)
    assert sess is not None
    assert sess.ended_at == "2026-10-02T10:00:00.000+02:00"


def test_flush_before_start_returns_false_when_jobs_unfinished(tmp_path):
    """Finding F: calling add_entry before start() and then flush() returns False when _unfinished > 0."""
    cs = store.ConversationStore(runs_root=tmp_path)
    assert cs.flush() is True

    # Queue an entry before starting the store
    cs.add_entry("sess-1", "ex-1", "prompt", agent="user", text="hello")
    assert cs._unfinished > 0
    assert cs.flush() is False


def test_write_turn_acquires_cond_when_modifying_session_tracking(tmp_path):
    """Finding G: _write_turn acquires self._cond when modifying _open_sessions and _last_ts_by_session."""
    cs = store.ConversationStore(runs_root=tmp_path)

    cond_held_during_open_sessions: list[tuple[str, bool]] = []
    cond_held_during_last_ts: list[tuple[str, bool]] = []

    class TrackedSet(set):
        def add(self, item):
            cond_held_during_open_sessions.append(("add", cs._cond._is_owned()))
            return super().add(item)

        def discard(self, item):
            cond_held_during_open_sessions.append(("discard", cs._cond._is_owned()))
            return super().discard(item)

    class TrackedDict(dict):
        def __setitem__(self, key, value):
            cond_held_during_last_ts.append(("set", cs._cond._is_owned()))
            return super().__setitem__(key, value)

    cs._open_sessions = TrackedSet()
    cs._last_ts_by_session = TrackedDict()

    rec1 = TurnRecord(
        engine="claude",
        model="claude-sonnet-4-6",
        prompt="first prompt",
        outcome=OUTCOME_ANSWERED,
        reply="first reply",
        display_text="first reply",
        submitted_at=1_800_000_000.0,
        completed_at=1_800_000_001.0,
        id="ex-turn-1",
    )
    cs._write_turn(rec1, 1, "capsule")

    rec2 = TurnRecord(
        engine="claude",
        model="claude-sonnet-4-6",
        prompt="second prompt",
        outcome=OUTCOME_ANSWERED,
        reply="second reply",
        display_text="second reply",
        submitted_at=1_800_000_010.0,
        completed_at=1_800_000_011.0,
        id="ex-turn-2",
    )
    cs._write_turn(rec2, 2, "capsule")

    # Verify that all updates acquired self._cond
    assert cond_held_during_open_sessions == [
        ("add", True),
        ("discard", True),
        ("add", True),
    ]
    assert cond_held_during_last_ts == [
        ("set", True),
        ("set", True),
    ]





# ---- #063 MM4 step 1: the prompt entry's screenshot path is filled in after the turn -------------------


def test_set_prompt_screenshot_fills_in_the_path_through_the_writers_queue(tmp_path):
    cs = store.ConversationStore(_make_history_config(tmp_path), runs_root=tmp_path)
    cs.start()
    try:
        sid = cs.begin_session("middleman", engine="claude")
        cs.add_entry(sid, "ex-a", "prompt", agent="middleman", text="look at this", surface="hud",
                     data={"engine": "claude"})
        cs.add_entry(sid, "ex-b", "prompt", agent="middleman", text="and this", surface="hud")
        cs.set_prompt_screenshot("ex-a", tmp_path / "archive" / "a.jpg")  # queued behind the prompt it updates
        cs.add_entry(sid, "ex-a", "reply", agent="middleman", text="done", form="long", shown_on="panel")
        assert cs.flush() is True
        first, second = store.exchanges(timeline=True, runs_root=tmp_path)
        assert first.exchange_id == "ex-a" and first.prompt.screenshot_path == str(tmp_path / "archive" / "a.jpg")
        assert first.prompt.updated_at is not None
        assert (first.prompt.text, first.prompt.data) == ("look at this", {"engine": "claude"})
        assert [e.kind for e in first.entries] == ["reply"] and first.entries[0].screenshot_path is None
        assert second.prompt.screenshot_path is None  # another exchange is untouched
    finally:
        cs.stop()


def test_set_prompt_screenshot_keeps_an_exchanges_place_on_the_timeline(tmp_path):
    cs = store.ConversationStore(_make_history_config(tmp_path), runs_root=tmp_path)
    cs.start()
    try:
        sid = cs.begin_session("middleman", engine="claude")
        cs.add_entry(sid, "ex-1", "prompt", agent="middleman", text="one", surface="hud")
        cs.add_entry(sid, "ex-2", "prompt", agent="middleman", text="two", surface="hud")
        cs.set_prompt_screenshot("ex-1", "C:/archive/1.jpg")
        assert cs.flush() is True
        assert [e.exchange_id for e in store.exchanges(timeline=True, runs_root=tmp_path)] == ["ex-1", "ex-2"]
    finally:
        cs.stop()


def test_set_prompt_screenshot_with_recording_off_writes_nothing(tmp_path):
    cs = store.ConversationStore(_make_history_config(tmp_path, record_transcript=False), runs_root=tmp_path)
    cs.start()
    try:
        cs.set_prompt_screenshot("ex-1", "C:/archive/1.jpg")
        assert cs.flush() is True
    finally:
        cs.stop()
    assert store.list_sessions(runs_root=tmp_path) == []
    assert store.exchanges(timeline=True, runs_root=tmp_path) == []


def test_set_prompt_screenshot_for_a_missing_prompt_does_not_kill_the_writer(tmp_path):
    cs = store.ConversationStore(_make_history_config(tmp_path), runs_root=tmp_path)
    cs.start()
    try:
        sid = cs.begin_session("middleman", engine="claude")
        cs.set_prompt_screenshot("no-such-exchange", "C:/archive/x.jpg")
        cs.add_entry(sid, "ex-1", "prompt", agent="middleman", text="after", surface="hud")
        assert cs.flush() is True
        [ex] = store.exchanges(timeline=True, runs_root=tmp_path)
        assert ex.prompt.text == "after" and ex.prompt.screenshot_path is None
        cs.stop()
        cs.set_prompt_screenshot("ex-1", "C:/archive/late.jpg")  # after stop: dropped
    finally:
        cs.stop()


def test_update_prompt_screenshot_validates_and_touches_only_the_prompt_entry(tmp_path):
    sid = store.open_session("middleman", engine="claude", runs_root=tmp_path)
    store.add_entry(sid, "ex-1", "prompt", agent="middleman", text="q", surface="hud", runs_root=tmp_path)
    store.add_entry(sid, "ex-1", "reply", agent="middleman", text="a", form="long", runs_root=tmp_path)
    store.update_prompt_screenshot("ex-1", "C:/archive/1.jpg", runs_root=tmp_path)
    [ex] = store.exchanges(session_id=sid, runs_root=tmp_path)
    assert ex.prompt.screenshot_path == "C:/archive/1.jpg" and ex.entries[0].screenshot_path is None
    for args in (("", "C:/x.jpg"), ("ex-1", ""), ("ex-1", None), ("nope", "C:/x.jpg")):
        with pytest.raises(store.LedgerError):
            store.update_prompt_screenshot(*args, runs_root=tmp_path)
