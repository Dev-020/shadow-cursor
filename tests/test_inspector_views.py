"""
Unit tests for SwarmView, WorkLogView, and VisionView inspector components (Phase 3, #046).
"""

import sys
import pytest
from PyQt6.QtWidgets import QApplication
from src.inspector_views import SwarmCard, SwarmView, WorkLogEntry, WorkLogView, VisionCanvas, VisionView

pytestmark = pytest.mark.medium


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def test_swarm_card(app):
    card = SwarmCard(
        worker_id="worker-test",
        name="Test Worker",
        icon="⚡",
        status="RUNNING",
        command="python run.py",
        duration="00:05",
        tokens_str="1.2k",
        progress_pct=0.5,
    )
    assert card.worker_id == "worker-test"
    assert card.status == "RUNNING"
    assert card.bar.value() == 50
    assert not card.term_btn.isHidden()

    # Terminate: #038 O7 (decision 13) -- the first click only asks "Stop?"; the second confirms.
    # The card no longer sets its own state (decision 12): it keeps showing what the ledger says
    # until the stop lands there.
    terms = []
    card.terminate_requested.connect(terms.append)
    card.term_btn.click()
    assert terms == [] and card.confirming_stop and card.term_btn.text() == "Stop?"
    card.term_btn.click()
    assert terms == ["worker-test"]
    assert card.status == "RUNNING"
    assert not card.confirming_stop and card.term_btn.text() == "×"


def test_swarm_card_failed_status_is_distinct_from_cancelled(app):
    """[#050] item 1: FAILED gets its own style (color, icon, hidden terminate button, progress
    bar chunk color) rather than reusing CANCELLED's."""
    card = SwarmCard(
        worker_id="worker-test",
        name="Test Worker",
        icon="⚡",
        status="RUNNING",
        command="python run.py",
        duration="00:05",
        tokens_str="1.2k",
        progress_pct=0.5,
    )
    card.set_status("FAILED")
    assert card.status == "FAILED"
    assert card.term_btn.isHidden()
    assert "FAILED" in card.status_lbl.text()
    assert card.status_lbl.text() != "✕ CANCELLED"
    assert "#f2665c" in card.status_lbl.styleSheet()
    assert "#dc7f74" not in card.status_lbl.styleSheet()


def test_swarm_view(app):
    view = SwarmView(demo=True)
    assert len(view.cards) >= 4
    initial_running = view.get_running_count()
    assert initial_running >= 2

    # Terminate worker
    term_signals = []
    view.worker_terminated.connect(term_signals.append)
    view.terminate_worker("worker-892")

    assert term_signals == ["worker-892"]
    assert view.get_running_count() == initial_running - 1
    assert view.cards["worker-892"].status == "CANCELLED"

    # Add dynamic worker
    view.add_worker(
        worker_id="worker-dynamic",
        name="Dynamic Subagent",
        icon="🤖",
        status="RUNNING",
        command="pytest -q",
    )
    assert "worker-dynamic" in view.cards
    assert view.get_running_count() == initial_running


def test_work_log_entry_filtering(app):
    think_entry = WorkLogEntry(
        timestamp="12:00:00",
        category="thinking",
        title="thinking",
        body="Analyzing options",
    )
    assert think_entry.matches_filter("All") is True
    assert think_entry.matches_filter("Thinking") is True
    assert think_entry.matches_filter("Plan") is False
    assert think_entry.matches_filter("Tools") is False

    tool_entry = WorkLogEntry(
        timestamp="12:00:05",
        category="tool",
        title="shell · cargo build",
        body="cargo build",
        status_text="exit 0",
    )
    assert tool_entry.matches_filter("All") is True
    assert tool_entry.matches_filter("Thinking") is False
    assert tool_entry.matches_filter("Tools") is True


def test_work_log_view(app):
    view = WorkLogView(demo=True)
    assert len(view.entries) >= 6

    # Test filtering
    view.set_filter("Thinking")
    visible_thinking = sum(1 for e in view.entries if not e.isHidden())
    assert visible_thinking >= 1
    assert "entries · live" in view.count_lbl.text()

    view.set_filter("Tools")
    visible_tools = sum(1 for e in view.entries if not e.isHidden())
    assert visible_tools >= 1

    view.set_filter("All")
    visible_all = sum(1 for e in view.entries if not e.isHidden())
    assert visible_all == len(view.entries)


def test_vision_view(app):
    view = VisionView()
    assert "Target Focus" in view.coords_lbl.text()
    assert "Clamped" in view.clamped_badge.text()
    assert isinstance(view.canvas, VisionCanvas)
    assert len(view.canvas.highlights) >= 2


def test_work_log_entry_prompt_category(app):
    entry = WorkLogEntry(
        timestamp="13:38:42",
        category="prompt",
        title="[hermes] What is this document?",
        body="This document is an outline about...",
        status_text="answered · 2.5s",
    )
    assert entry.matches_filter("All") is True
    assert entry.matches_filter("Prompts") is True
    assert entry.matches_filter("Thinking") is False
    assert entry.matches_filter("Tools") is False
    assert entry._get_category_icon() == "💬"


def test_work_log_view_load_daily_transcripts(app, tmp_path):
    trans_dir = tmp_path / "transcripts"
    trans_dir.mkdir(parents=True, exist_ok=True)
    file_path = trans_dir / "2026-09-20.jsonl"
    file_path.write_text(
        '{"submitted_at": "2026-09-20T13:38:42.000+08:00", "engine": "hermes", "model": "ollama/gemma4", '
        '"prompt": "What is this doc?", "display_text": "An outline.", "outcome": "answered", "duration_sec": 2.5}\n',
        encoding="utf-8"
    )

    view = WorkLogView(demo=False)
    assert len(view.entries) == 0

    view.load_daily_transcripts(date_str="2026-09-20", transcripts_dir=str(trans_dir))
    assert len(view.entries) == 1
    assert "[hermes · gemma4] What is this doc?" in view.entries[0].title
    assert "An outline." in view.entries[0].body
    assert "mirrors transcripts\\2026-09-20.jsonl" in view.mirror_lbl.text()

    # Dynamic turn append
    view.add_prompt_turn({
        "submitted_at": "2026-09-20T13:40:00.000+08:00",
        "engine": "claude",
        "prompt": "Next question",
        "display_text": "Next answer",
        "outcome": "answered",
        "duration_sec": 1.2
    })
    assert len(view.entries) == 2

    # Filter to Prompts
    view.set_filter("Prompts")
    visible = sum(1 for e in view.entries if not e.isHidden())
    assert visible == 2


def test_work_log_view_loads_imported_day_from_conversation_store(app, tmp_path):
    from src import conversation_store as store_mod
    from src.config import HistoryConfig
    from src.conversation_store import ConversationStore

    runs_root = tmp_path / "runs_root"
    trans_dir = tmp_path / "transcripts"
    trans_dir.mkdir(parents=True, exist_ok=True)
    file_path = trans_dir / "2026-09-20.jsonl"
    file_path.write_text(
        '{"id": "turn-1", "submitted_at": "2026-09-20T13:38:42.000+08:00", '
        '"completed_at": "2026-09-20T13:38:44.500+08:00", "engine": "hermes", '
        '"model": "ollama/gemma4", "prompt": "What is this doc?", '
        '"display_text": "An outline from store.", "outcome": "answered", "duration_sec": 2.5}\n'
        '{"id": "turn-2", "submitted_at": "2026-09-20T13:41:00.000+08:00", '
        '"completed_at": "2026-09-20T13:41:01.000+08:00", "engine": "claude", '
        '"model": "claude-sonnet-4-6", "prompt": "Failing turn?", '
        '"display_text": "", "outcome": "error", "error": "CLI process exited", "duration_sec": 1.0}\n',
        encoding="utf-8",
    )

    store_mod.import_daily_transcripts(trans_dir, runs_root=runs_root)
    assert store_mod.is_day_imported("2026-09-20", trans_dir, runs_root=runs_root) is True

    # Overwrite the file on disk after import to prove WorkLogView reads the store, not the file.
    file_path.write_text(
        '{"submitted_at": "2026-09-20T13:38:42.000+08:00", "engine": "hermes", '
        '"prompt": "STALE FILE PROMPT", "display_text": "STALE FILE BODY", "outcome": "answered"}\n',
        encoding="utf-8",
    )

    # 1. With the conversation_store module + runs_root injected:
    view = WorkLogView(demo=False, conversation_store=store_mod, runs_root=runs_root)
    view.load_daily_transcripts(date_str="2026-09-20", transcripts_dir=str(trans_dir))
    assert len(view.entries) == 2
    assert "[hermes · gemma4] What is this doc?" in view.entries[0].title
    assert "An outline from store." in view.entries[0].body
    assert view.entries[0].status_text == "answered · 2.5s"
    assert "[claude · claude-sonnet-4-6] Failing turn?" in view.entries[1].title
    assert "error: CLI process exited" in view.entries[1].status_text
    assert view.mirror_lbl.text() == "frontline turns · 2026-09-20 · conversation store"

    # 2. With a ConversationStore instance injected (as main.py passes through DashboardCanvas):
    cfg = HistoryConfig(
        archive_dir=str(tmp_path / "archive"),
        transcripts_dir=str(trans_dir),
        record_transcript=True,
    )
    store_instance = ConversationStore(cfg, runs_root=runs_root)
    view2 = WorkLogView(demo=False, conversation_store=store_instance)
    view2.load_daily_transcripts(date_str="2026-09-20")
    assert len(view2.entries) == 2
    assert "[hermes · gemma4] What is this doc?" in view2.entries[0].title
    assert view2.mirror_lbl.text() == "frontline turns · 2026-09-20 · conversation store"


def test_work_log_view_falls_back_to_file_when_day_not_yet_imported(app, tmp_path):
    from src import conversation_store as store_mod
    from src.orchestration import ledger

    runs_root = tmp_path / "runs_root"
    ledger.open_database(runs_root)
    trans_dir = tmp_path / "transcripts"
    trans_dir.mkdir(parents=True, exist_ok=True)
    file_path = trans_dir / "2026-09-21.jsonl"
    file_path.write_text(
        '{"submitted_at": "2026-09-21T09:15:00.000+08:00", "engine": "agy", "model": "gemini-2.5-pro", '
        '"prompt": "Unimported turn?", "display_text": "Loaded from JSONL fallback.", '
        '"outcome": "answered", "duration_sec": 1.8}\n',
        encoding="utf-8",
    )

    assert store_mod.is_day_imported("2026-09-21", trans_dir, runs_root=runs_root) is False

    view = WorkLogView(demo=False, conversation_store=store_mod, runs_root=runs_root)
    view.load_daily_transcripts(date_str="2026-09-21", transcripts_dir=str(trans_dir))
    assert len(view.entries) == 1
    assert "[agy · gemini-2.5-pro] Unimported turn?" in view.entries[0].title
    assert "Loaded from JSONL fallback." in view.entries[0].body
    assert view.mirror_lbl.text() == "frontline turns · 2026-09-21 · transcripts\\2026-09-21.jsonl"


def test_work_log_view_module_store_falls_back_to_default_history_config_dir(
    app, tmp_path, monkeypatch
):
    from src import conversation_store as store_mod
    from src.config import HISTORY_CONFIG
    from src.orchestration import ledger

    runs_root = tmp_path / "runs_root"
    ledger.open_database(runs_root)
    trans_dir = tmp_path / "transcripts"
    trans_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(HISTORY_CONFIG, "transcripts_dir", str(trans_dir))

    file_path = trans_dir / "2026-09-22.jsonl"
    file_path.write_text(
        '{"submitted_at": "2026-09-22T10:00:00.000+08:00", "engine": "claude", '
        '"model": "claude-sonnet-4-6", "prompt": "Default dir fallback?", '
        '"display_text": "Loaded via HISTORY_CONFIG.transcripts_dir.", '
        '"outcome": "answered", "duration_sec": 0.9}\n',
        encoding="utf-8",
    )

    assert store_mod.is_day_imported("2026-09-22", runs_root=runs_root) is False

    view = WorkLogView(demo=False, conversation_store=store_mod, runs_root=runs_root)
    view.load_daily_transcripts(date_str="2026-09-22")
    assert len(view.entries) == 1
    assert "[claude · claude-sonnet-4-6] Default dir fallback?" in view.entries[0].title
    assert "Loaded via HISTORY_CONFIG.transcripts_dir." in view.entries[0].body
    assert view.mirror_lbl.text() == "frontline turns · 2026-09-22 · transcripts\\2026-09-22.jsonl"



