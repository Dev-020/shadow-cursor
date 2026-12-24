"""
Tests for the in-memory conversation model and store-backed thread paging
(`src/conversation.py`, #062 phase H1).

Uses a `QApplication` with no windows, and temporary `runs_root` folders only.
Run: python -m pytest -q tests/test_conversation.py
"""

from __future__ import annotations

import ast
import os
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from PyQt6.QtCore import QEventLoop, QThread, QTimer
from PyQt6.QtWidgets import QApplication

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src import conversation_store as store
from src.cli_session import EnginePool, TurnContext
from src.config import HISTORY_CONFIG
from src.conversation import (
    AGENT_NAMES,
    Conversations,
    Exchange,
    Part,
    Thread,
    exchange_from_store,
    part_label,
)
from src.orchestration import ledger
from src.orchestration.ledger import LedgerError
from src.pointing import ScreenCapture
from src.prompt_bar import PromptBarWindow
from src.transcript import (
    OUTCOME_ANSWERED,
    OUTCOME_CANCELLED,
    OUTCOME_ERROR,
    TranscriptRecorder,
    TurnRecord,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


@pytest.fixture(autouse=True)
def _forbid_default_runs_root(monkeypatch):
    def _boom():
        raise AssertionError("default_runs_root() must not be called in conversation tests")

    monkeypatch.setattr(ledger, "default_runs_root", _boom)


def _make_history_config(tmp_path: Path, **overrides):
    return replace(
        HISTORY_CONFIG,
        transcripts_dir=str(tmp_path / "transcripts"),
        archive_dir=str(tmp_path / "archive"),
        **overrides,
    )


def test_conversation_module_imports_no_widgets():
    import src.conversation as conv_mod

    tree = ast.parse(Path(conv_mod.__file__).read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
    assert not any("QtWidgets" in mod or "QtGui" in mod for mod in imported_modules)


@pytest.mark.medium
def test_turn_context_has_exchange_id_and_prompt_bar_records_it(app, tmp_path):
    c1 = TurnContext(prompt="first")
    c2 = TurnContext(prompt="second")
    assert isinstance(c1.exchange_id, str) and len(c1.exchange_id) == 32
    assert c1.exchange_id != c2.exchange_id

    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    pool = EnginePool()
    bar = PromptBarWindow(pool, recorder=TranscriptRecorder(history, store=cs))
    recorded: list[dict] = []
    bar.turn_recorded.connect(recorded.append)
    try:
        ctx = TurnContext(prompt="check id", surface="hud")
        bar._record_turn("claude", ctx, reply="done", outcome=OUTCOME_ANSWERED)
        assert cs.flush() is True
        assert len(recorded) == 1
        assert recorded[0]["id"] == ctx.exchange_id

        exs = store.exchanges(role="frontline", runs_root=runs_root)
        assert len(exs) == 1
        assert exs[0].exchange_id == ctx.exchange_id
        assert exs[0].prompt is not None
        assert exs[0].prompt.surface == "hud"
        assert exs[0].entries[0].shown_on == "panel"
    finally:
        bar.response_card.dismiss()
        pool.shutdown()
        cs.stop()


@pytest.mark.medium
def test_store_write_turn_sets_shown_on_from_surface(tmp_path):
    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    try:
        ctx_cap = TurnContext(prompt="from capsule", surface="capsule", generation=1)
        r_cap = TurnRecord(
            engine="claude",
            model="sonnet",
            prompt=ctx_cap.prompt,
            reply="cap reply",
            display_text="cap reply",
            id=ctx_cap.exchange_id,
        )
        ctx_hud = TurnContext(prompt="from hud", surface="hud", generation=1)
        r_hud = TurnRecord(
            engine="claude",
            model="sonnet",
            prompt=ctx_hud.prompt,
            reply="hud reply",
            display_text="hud reply",
            id=ctx_hud.exchange_id,
        )
        cs.record_turn(r_cap, ctx_cap)
        cs.record_turn(r_hud, ctx_hud)
        assert cs.flush() is True

        exs = store.exchanges(role="frontline", runs_root=runs_root)
        assert [ex.exchange_id for ex in exs] == [ctx_cap.exchange_id, ctx_hud.exchange_id]
        assert exs[0].prompt.surface == "capsule"
        assert exs[0].entries[0].shown_on == "card"
        assert exs[1].prompt.surface == "hud"
        assert exs[1].entries[0].shown_on == "panel"
    finally:
        cs.stop()


def test_part_labels_for_reply_shown_on_and_error():
    assert AGENT_NAMES == {"frontline": "Frontline", "middleman": "Middle-man"}

    p_card = Part(kind="reply", agent="frontline", form="short", shown_on="card", text="hi")
    assert part_label(p_card) == "Short · Frontline · shown on card"

    p_panel = Part(kind="reply", agent="frontline", form="short", shown_on="panel", text="hi")
    assert part_label(p_panel) == "Short · Frontline · shown in panel"

    p_long = Part(kind="reply", agent="middleman", form="long", shown_on="panel", text="deep")
    assert part_label(p_long) == "Long · Middle-man · shown in panel"

    p_err_fl = Part(kind="error", agent="frontline", text="boom")
    assert part_label(p_err_fl) == "Error · Frontline"

    p_err_mm = Part(kind="error", agent="middleman", text="boom")
    assert part_label(p_err_mm) == "Error · Middle-man"


def test_visible_parts_collapses_short_reply_when_long_reply_exists():
    short_part = Part(
        kind="reply", agent="frontline", form="short", shown_on="card", text="brief"
    )
    ex = Exchange(exchange_id="ex-1", parts=[short_part])
    assert ex.visible_parts() == [short_part]

    long_part = Part(
        kind="reply", agent="middleman", form="long", shown_on="panel", text="detailed"
    )
    ex.parts.append(long_part)
    assert ex.visible_parts() == [long_part]


@pytest.mark.medium
def test_live_lifecycle_prompt_started_status_twice_then_reply(app):
    thread = Thread("frontline", run_async=False)
    events: list[tuple[str, str]] = []
    thread.exchange_added.connect(lambda ex_id: events.append(("added", ex_id)))
    thread.exchange_updated.connect(lambda ex_id: events.append(("updated", ex_id)))

    capture = ScreenCapture("C:/tmp/screen.jpg", 1920, 1080, 0, 0, 1920, 1080)
    ctx = TurnContext(
        prompt="where is the settings icon?",
        capture=capture,
        submitted_at=1_800_000_000.0,
        surface="capsule",
    )

    ex = thread.add_prompt(ctx, "claude")
    assert ex is not None
    assert len(thread.exchanges) == 1
    assert thread.exchanges[0] is ex
    assert ex.exchange_id == ctx.exchange_id
    assert ex.target == "frontline"
    assert ex.engine == "claude"
    assert ex.prompt == "where is the settings icon?"
    assert ex.surface == "capsule"
    assert ex.has_screenshot is True
    assert ex.submitted_at == 1_800_000_000.0
    assert ex.state == "queued"
    assert ex.status == ""
    assert ex.started_at is None
    assert ex.parts == []
    assert ex.first_seq is None

    thread.mark_started(ctx)
    assert thread.exchanges == [ex]
    assert ex.state == "running"
    assert ex.started_at is not None
    assert ex.status == "Thinking..."

    thread.set_status("claude", "Looking at your screen...")
    assert thread.exchanges == [ex]
    assert ex.state == "running"
    assert ex.status == "Looking at your screen..."

    thread.set_status("claude", "Using view_file...")
    assert thread.exchanges == [ex]
    assert ex.status == "Using view_file..."

    thread.add_reply(
        ctx,
        "Top-right gear icon.",
        shown_on="card",
        note='point (1800, 40) "Settings"',
        duration_sec=1.8,
    )
    assert thread.exchanges == [ex]
    assert ex.state == "answered"
    assert ex.status == ""
    assert len(ex.parts) == 1
    part = ex.parts[0]
    assert part == Part(
        kind="reply",
        agent="frontline",
        form="short",
        shown_on="card",
        text="Top-right gear icon.",
        note='point (1800, 40) "Settings"',
        duration_sec=1.8,
    )

    assert events == [
        ("added", ctx.exchange_id),
        ("updated", ctx.exchange_id),
        ("updated", ctx.exchange_id),
        ("updated", ctx.exchange_id),
        ("updated", ctx.exchange_id),
    ]


@pytest.mark.medium
def test_set_status_for_non_running_engine_and_unknown_exchange_id_are_ignored(app):
    thread = Thread("frontline", run_async=False)
    events: list[tuple[str, str]] = []
    thread.exchange_added.connect(lambda ex_id: events.append(("added", ex_id)))
    thread.exchange_updated.connect(lambda ex_id: events.append(("updated", ex_id)))

    # No exchange running at all
    thread.set_status("claude", "Thinking...")
    thread.set_status("agy", "Reading file...")
    assert events == []
    assert thread.exchanges == []

    # Unknown exchange_id updates never raise or emit
    stranger = TurnContext(prompt="sent before thread existed")
    thread.mark_started(stranger)
    thread.add_reply(stranger, "answer", shown_on="card")
    thread.add_error(stranger, "boom", OUTCOME_ERROR)
    assert events == []

    # Start a claude turn; set_status for agy changes nothing
    ctx = TurnContext(prompt="hello", surface="hud")
    ex = thread.add_prompt(ctx, "claude")
    thread.mark_started(ctx)
    events.clear()

    thread.set_status("agy", "Using tool...")
    assert events == []
    assert ex.status == "Thinking..."

    # Error and cancelled outcomes
    thread.add_error(ctx, "Cancelled.", OUTCOME_CANCELLED)
    assert ex.state == "cancelled"
    assert ex.status == ""
    assert len(ex.parts) == 1
    assert ex.parts[0].kind == "error"
    assert ex.parts[0].text == "Cancelled."
    assert events == [("updated", ctx.exchange_id)]

    # Once finished, set_status for claude is ignored
    events.clear()
    thread.set_status("claude", "Late status")
    assert events == []
    assert ex.status == ""


@pytest.mark.medium
def test_max_in_memory_bound_trims_oldest_and_emits_trimmed(app):
    older_store_ex = store.Exchange(
        exchange_id="store-old-1",
        session_id="sess-1",
        prompt=store.Entry(
            seq=1,
            session_id="sess-1",
            exchange_id="store-old-1",
            kind="prompt",
            agent="frontline",
            text="older store prompt",
            surface="capsule",
            ts="2026-09-28T10:00:00.000+02:00",
        ),
        entries=[
            store.Entry(
                seq=2,
                session_id="sess-1",
                exchange_id="store-old-1",
                kind="reply",
                agent="frontline",
                text="older store reply",
                form="short",
                shown_on="card",
                ts="2026-09-28T10:00:01.000+02:00",
            )
        ],
    )
    thread = Thread(
        "frontline",
        reader=lambda before_seq, limit: [older_store_ex],
        page_size=2,
        max_in_memory=3,
        run_async=False,
    )
    trimmed_batches: list[list[str]] = []
    thread.trimmed.connect(trimmed_batches.append)

    contexts = [TurnContext(prompt=f"p-{i}") for i in range(6)]
    for ctx in contexts[:3]:
        thread.add_prompt(ctx, "claude")
    assert [e.exchange_id for e in thread.exchanges] == [c.exchange_id for c in contexts[:3]]
    assert trimmed_batches == []

    thread.add_prompt(contexts[3], "claude")
    assert [e.exchange_id for e in thread.exchanges] == [c.exchange_id for c in contexts[1:4]]
    assert trimmed_batches == [[contexts[0].exchange_id]]
    assert thread.get(contexts[0].exchange_id) is None

    thread.add_prompt(contexts[4], "claude")
    assert [e.exchange_id for e in thread.exchanges] == [c.exchange_id for c in contexts[2:5]]
    assert trimmed_batches == [[contexts[0].exchange_id], [contexts[1].exchange_id]]

    # load_older may take the thread past max_in_memory until the next append trims it again.
    thread.load_older()
    assert len(thread.exchanges) == 4
    assert [e.exchange_id for e in thread.exchanges] == [
        "store-old-1",
        contexts[2].exchange_id,
        contexts[3].exchange_id,
        contexts[4].exchange_id,
    ]
    assert thread.has_older is False

    thread.add_prompt(contexts[5], "claude")
    assert len(thread.exchanges) == 3
    assert [e.exchange_id for e in thread.exchanges] == [
        contexts[3].exchange_id,
        contexts[4].exchange_id,
        contexts[5].exchange_id,
    ]
    assert trimmed_batches[-1] == ["store-old-1", contexts[2].exchange_id]
    # Because a store-backed exchange (first_seq=1) was trimmed, has_older is True again.
    assert thread.has_older is True


@pytest.mark.medium
def test_load_latest_and_load_older_over_real_store_with_dedupe_and_has_older(app, tmp_path):
    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    try:
        contexts: list[TurnContext] = []
        for i in range(5):
            surface = "hud" if i % 2 == 1 else "capsule"
            ctx = TurnContext(
                prompt=f"question {i}",
                submitted_at=1_800_000_000.0 + i * 10,
                generation=1,
                surface=surface,
            )
            contexts.append(ctx)
            rec = TurnRecord(
                engine="claude",
                model="claude-sonnet-4-6",
                effort="low",
                prompt=ctx.prompt,
                outcome=OUTCOME_ANSWERED if i != 2 else OUTCOME_ERROR,
                error="network error" if i == 2 else None,
                reply=f"answer {i}" if i != 2 else "",
                display_text=f"answer {i}" if i != 2 else "",
                submitted_at=ctx.submitted_at,
                completed_at=ctx.submitted_at + 1.5,
                id=ctx.exchange_id,
            )
            cs.record_turn(rec, ctx)
        assert cs.flush() is True

        convs = Conversations(runs_root=runs_root, page_size=2, run_async=False)
        thread = convs.thread("frontline")
        loaded_batches: list[list[str]] = []
        thread.older_loaded.connect(loaded_batches.append)

        # Put exchange 4 in memory as a live exchange before loading from the store:
        # it must not be doubled when load_latest brings back [3, 4].
        live_ex = thread.add_prompt(contexts[4], "claude")
        thread.mark_started(contexts[4])
        thread.add_reply(contexts[4], "live answer 4", shown_on="card", duration_sec=1.5)
        assert thread.has_older is True

        # Page 1 (load_latest): store returns [3, 4]; 4 is already in memory -> only 3 inserted above 4.
        thread.load_latest()
        assert [ex.exchange_id for ex in thread.exchanges] == [
            contexts[3].exchange_id,
            contexts[4].exchange_id,
        ]
        assert thread.exchanges[1] is live_ex
        assert live_ex.parts[0].text == "live answer 4"
        assert loaded_batches[-1] == [contexts[3].exchange_id]
        assert thread.has_older is True
        assert thread.exchanges[0].surface == "hud"
        assert thread.exchanges[0].parts[0].shown_on == "panel"
        assert part_label(thread.exchanges[0].parts[0]) == "Short · Frontline · shown in panel"

        # Page 2 (load_older): store returns [1, 2] before 3's first_seq.
        thread.load_older()
        assert [ex.exchange_id for ex in thread.exchanges] == [
            contexts[1].exchange_id,
            contexts[2].exchange_id,
            contexts[3].exchange_id,
            contexts[4].exchange_id,
        ]
        assert loaded_batches[-1] == [contexts[1].exchange_id, contexts[2].exchange_id]
        assert thread.has_older is True
        assert thread.exchanges[1].state == "error"
        assert part_label(thread.exchanges[1].parts[0]) == "Error · Frontline"

        # Page 3 (load_older): store returns [0] (1 item < page_size=2) -> has_older turns False.
        thread.load_older()
        assert [ex.exchange_id for ex in thread.exchanges] == [
            c.exchange_id for c in contexts
        ]
        assert loaded_batches[-1] == [contexts[0].exchange_id]
        assert thread.has_older is False

        # Calling load_older again when has_older is False is a no-op.
        count_before = len(loaded_batches)
        thread.load_older()
        assert len(loaded_batches) == count_before
    finally:
        cs.stop()


@pytest.mark.medium
def test_async_paging_delivers_on_qt_thread_and_cleans_up_connections(app, tmp_path):
    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    try:
        created_ids: list[str] = []
        for i in range(3):
            ctx = TurnContext(
                prompt=f"async q {i}",
                submitted_at=1_800_000_100.0 + i * 5,
                generation=1,
                surface="hud",
            )
            created_ids.append(ctx.exchange_id)
            rec = TurnRecord(
                engine="claude",
                model="claude-sonnet-4-6",
                prompt=ctx.prompt,
                reply=f"async a {i}",
                display_text=f"async a {i}",
                submitted_at=ctx.submitted_at,
                completed_at=ctx.submitted_at + 1.0,
                id=ctx.exchange_id,
            )
            cs.record_turn(rec, ctx)
        assert cs.flush() is True
    finally:
        cs.stop()

    convs = Conversations(runs_root=runs_root, page_size=2, run_async=True)
    thread = convs.thread("frontline")

    qt_thread = QThread.currentThread()
    delivered_threads: list[QThread | None] = []
    delivered_batches: list[list[str]] = []

    def _wait_for_older_loaded(trigger):
        loop = QEventLoop()
        timed_out = {"flag": False}

        def _on_timeout():
            timed_out["flag"] = True
            loop.quit()

        def _on_loaded(ids: list[str]):
            delivered_threads.append(QThread.currentThread())
            delivered_batches.append(ids)
            loop.quit()

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(_on_timeout)
        thread.older_loaded.connect(_on_loaded)
        try:
            timer.start(5000)
            trigger()
            loop.exec()
            assert not timed_out["flag"], "Timed out waiting for async older_loaded signal"
        finally:
            timer.stop()
            try:
                thread.older_loaded.disconnect(_on_loaded)
            except TypeError:
                pass

    _wait_for_older_loaded(thread.load_latest)
    assert delivered_threads == [qt_thread]
    assert delivered_batches[-1] == created_ids[1:]
    assert thread.has_older is True

    _wait_for_older_loaded(thread.load_older)
    assert delivered_threads == [qt_thread, qt_thread]
    assert delivered_batches[-1] == [created_ids[0]]
    assert [ex.exchange_id for ex in thread.exchanges] == created_ids
    assert thread.has_older is False


@pytest.mark.medium
def test_concurrent_load_ignored_and_reader_ledger_error_leaves_thread_untouched(app):
    gate = threading.Event()
    entered = threading.Event()
    calls = {"count": 0}

    def _slow_reader(before_seq, limit):
        calls["count"] += 1
        entered.set()
        gate.wait(timeout=5.0)
        return []

    thread = Thread("frontline", reader=_slow_reader, page_size=2, run_async=True)
    loop = QEventLoop()
    thread.older_loaded.connect(lambda _ids: loop.quit())
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    timer.start(5000)

    thread.load_latest()
    assert entered.wait(timeout=2.0) is True
    # Second call while first is still running is ignored
    thread.load_latest()
    thread.load_older()
    gate.set()
    loop.exec()
    timer.stop()
    assert calls["count"] == 1

    # Reader raising LedgerError leaves the thread as it was
    def _failing_reader(before_seq, limit):
        raise LedgerError("simulated store failure")

    err_thread = Thread("frontline", reader=_failing_reader, page_size=2, run_async=False)
    ctx = TurnContext(prompt="keep me")
    err_thread.add_prompt(ctx, "claude")
    err_thread.load_latest()
    assert [ex.exchange_id for ex in err_thread.exchanges] == [ctx.exchange_id]
    assert err_thread.has_older is True


@pytest.mark.medium
def test_bare_conversations_returns_same_thread_and_never_opens_a_database(app, monkeypatch):
    def _forbid_exchanges(*args, **kwargs):
        raise AssertionError("store.exchanges must not be called by bare Conversations()")

    monkeypatch.setattr(store, "exchanges", _forbid_exchanges)

    convs = Conversations()
    t1 = convs.thread("frontline")
    t2 = convs.thread("frontline")
    t_mm = convs.thread("middleman")

    assert t1 is t2
    assert t1 is not t_mm
    assert t1.reader is None
    assert t1.has_older is False

    # Calling load_latest / load_older on a bare thread is a safe no-op
    t1.load_latest()
    t1.load_older()
    assert t1.exchanges == []


@pytest.mark.medium
def test_load_latest_chains_past_full_page_of_live_exchanges(app, tmp_path):
    """When >= page_size live turns are already in memory with `first_seq=None` and also recorded
    in `ConversationStore`, a single `load_latest()` call populates their `first_seq` values and
    chains to load the older turns behind them instead of stopping on an empty page (SF1)."""
    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    try:
        all_ctxs: list[TurnContext] = []
        for i in range(4):
            ctx = TurnContext(
                prompt=f"turn {i}",
                submitted_at=1_800_000_000.0 + i * 10,
                generation=1 if i < 2 else 2,
                surface="capsule",
            )
            all_ctxs.append(ctx)
            rec = TurnRecord(
                engine="claude",
                model="claude-sonnet-4-6",
                prompt=ctx.prompt,
                outcome=OUTCOME_ANSWERED,
                reply=f"reply {i}",
                display_text=f"reply {i}",
                submitted_at=ctx.submitted_at,
                completed_at=ctx.submitted_at + 1.0,
                id=ctx.exchange_id,
            )
            cs.record_turn(rec, ctx)
        assert cs.flush() is True

        convs = Conversations(runs_root=runs_root, page_size=2, run_async=False)
        thread = convs.thread("frontline")
        loaded_batches: list[list[str]] = []
        thread.older_loaded.connect(loaded_batches.append)

        for live_ctx in all_ctxs[2:]:
            thread.add_prompt(live_ctx, "claude")
            thread.mark_started(live_ctx)
            thread.add_reply(
                live_ctx,
                f"live {live_ctx.prompt}",
                shown_on="card",
                duration_sec=1.0,
            )

        thread.load_latest()

        assert [ex.exchange_id for ex in thread.exchanges] == [
            c.exchange_id for c in all_ctxs
        ]
        assert loaded_batches == [[all_ctxs[0].exchange_id, all_ctxs[1].exchange_id]]
    finally:
        cs.stop()
        ledger.close_connections(runs_root)


@pytest.mark.medium
def test_trimming_live_exchange_sets_has_older_on_store_backed_thread(app, tmp_path):
    """When `has_older` is False and live exchanges (`first_seq=None` in memory) are trimmed past
    `max_in_memory` on a store-backed thread, `has_older` becomes True again so `load_older()` can
    page the trimmed exchange back in from `ConversationStore` (SF2)."""
    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    assert cs.flush() is True
    try:
        convs = Conversations(
            runs_root=runs_root, page_size=2, max_in_memory=2, run_async=False
        )
        thread = convs.thread("frontline")

        thread.load_latest()
        assert thread.has_older is False

        ctxs: list[TurnContext] = []
        for i in range(3):
            ctx = TurnContext(
                prompt=f"live {i}",
                submitted_at=1_800_000_000.0 + i * 10,
                generation=1,
                surface="hud",
            )
            ctxs.append(ctx)
            thread.add_prompt(ctx, "claude")
            thread.mark_started(ctx)
            thread.add_reply(ctx, f"ans {i}", shown_on="panel", duration_sec=1.0)
            rec = TurnRecord(
                engine="claude",
                model="claude-sonnet-4-6",
                prompt=ctx.prompt,
                outcome=OUTCOME_ANSWERED,
                reply=f"ans {i}",
                display_text=f"ans {i}",
                submitted_at=ctx.submitted_at,
                completed_at=ctx.submitted_at + 1.0,
                id=ctx.exchange_id,
            )
            cs.record_turn(rec, ctx)
        assert cs.flush() is True

        assert [ex.exchange_id for ex in thread.exchanges] == [
            ctxs[1].exchange_id,
            ctxs[2].exchange_id,
        ]
        assert thread.has_older is True

        thread.load_older()
        assert [ex.exchange_id for ex in thread.exchanges] == [
            c.exchange_id for c in ctxs
        ]
    finally:
        cs.stop()
        ledger.close_connections(runs_root)


@pytest.mark.medium
def test_tags_only_turn_round_trips_through_store_with_note_and_empty_text(app, tmp_path):
    """A tags-only reply (`display_text == ""`) written to `ConversationStore` and read back via
    `exchange_from_store` preserves `Part.text == ""` and formats `Part.note` from
    `overlay_commands` to match the live thread (N1)."""
    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    pool = EnginePool()
    bar = PromptBarWindow(pool, recorder=TranscriptRecorder(history, store=cs))
    try:
        cap = ScreenCapture(str(tmp_path / "cap.jpg"), 1000, 1000, 0, 0, 1000, 1000)
        ctx = TurnContext(prompt="where is save", capture=cap, surface="capsule")
        bar.thread.add_prompt(ctx, "claude")
        bar._on_turn_started("claude", ctx)
        bar._on_engine_done("claude", "[POINT:250,500:Save button]", ctx)
        assert cs.flush() is True

        live_part = bar.thread.get(ctx.exchange_id).parts[0]
        assert live_part.text == ""
        assert live_part.note == 'point (250, 500) "Save button"'

        stored = store.exchanges(role="frontline", runs_root=runs_root)
        assert len(stored) == 1
        loaded_ex = exchange_from_store(stored[0], "frontline")
        assert len(loaded_ex.parts) == 1
        loaded_part = loaded_ex.parts[0]
        assert loaded_part.text == ""
        assert loaded_part.note == 'point (250, 500) "Save button"'
    finally:
        bar.response_card.dismiss()
        pool.shutdown()
        cs.stop()
        ledger.close_connections(runs_root)


def test_exchange_from_store_mixed_frontline_and_middleman():
    """An exchange with a frontline short reply on card and a middleman long reply
    collapses the short reply in visible_parts and produces expected labels and target."""
    p_prompt = store.Entry(
        seq=1,
        session_id="s1",
        exchange_id="ex-mixed",
        kind="prompt",
        agent="user",
        text="explain this error",
        surface="hud",
        ts=1_800_000_000.0,
    )
    p_short = store.Entry(
        seq=2,
        session_id="s1",
        exchange_id="ex-mixed",
        kind="reply",
        agent="frontline",
        text="Quick summary",
        form="short",
        shown_on="card",
        ts=1_800_000_001.0,
    )
    p_long = store.Entry(
        seq=3,
        session_id="s2",
        exchange_id="ex-mixed",
        kind="reply",
        agent="middleman",
        text="Detailed analysis",
        form="long",
        shown_on=None,
        ts=1_800_000_005.0,
    )
    store_ex = store.Exchange(
        exchange_id="ex-mixed",
        session_id="s1",
        role="frontline",
        prompt=p_prompt,
        entries=[p_prompt, p_short, p_long],
    )
    ex = exchange_from_store(store_ex, "frontline")
    assert ex.target == "frontline"
    assert len(ex.parts) == 2
    assert part_label(ex.parts[0]) == "Short · Frontline · shown on card"
    assert part_label(ex.parts[1]) == "Long · Middle-man"
    assert ex.visible_parts() == [ex.parts[1]]


def test_exchange_from_store_keeps_thought_tool_notice_skips_status():
    """`exchange_from_store` keeps thought, tool, and notice entries as parts, and skips status."""
    p_prompt = store.Entry(
        seq=1,
        session_id="s1",
        exchange_id="ex-parts",
        kind="prompt",
        agent="user",
        text="run diagnostic",
        surface="capsule",
        ts=1_800_000_000.0,
    )
    p_thought = store.Entry(
        seq=2,
        session_id="s1",
        exchange_id="ex-parts",
        kind="thought",
        agent="frontline",
        text="analyzing command",
        duration_sec=0.4,
        data={"step": 1},
        ts=1_800_000_001.0,
    )
    p_status = store.Entry(
        seq=3,
        session_id="s1",
        exchange_id="ex-parts",
        kind="status",
        agent="frontline",
        text="working...",
        ts=1_800_000_002.0,
    )
    p_tool = store.Entry(
        seq=4,
        session_id="s1",
        exchange_id="ex-parts",
        kind="tool",
        agent="frontline",
        text="ran ps",
        duration_sec=1.1,
        data={"cmd": "ps aux"},
        ts=1_800_000_003.0,
    )
    p_notice = store.Entry(
        seq=5,
        session_id="s2",
        exchange_id="ex-parts",
        kind="notice",
        agent="middleman",
        text="background check complete",
        duration_sec=None,
        data=None,
        ts=1_800_000_004.0,
    )
    p_reply = store.Entry(
        seq=6,
        session_id="s1",
        exchange_id="ex-parts",
        kind="reply",
        agent="frontline",
        text="All systems go",
        form="short",
        shown_on="card",
        ts=1_800_000_005.0,
    )
    store_ex = store.Exchange(
        exchange_id="ex-parts",
        session_id="s1",
        role="frontline",
        prompt=p_prompt,
        entries=[p_prompt, p_thought, p_status, p_tool, p_notice, p_reply],
    )
    ex = exchange_from_store(store_ex, "frontline")
    assert [p.kind for p in ex.parts] == ["thought", "tool", "notice", "reply"]
    assert ex.parts[0] == Part(
        kind="thought",
        agent="frontline",
        text="analyzing command",
        duration_sec=0.4,
        data={"step": 1},
    )
    assert ex.parts[1] == Part(
        kind="tool",
        agent="frontline",
        text="ran ps",
        duration_sec=1.1,
        data={"cmd": "ps aux"},
    )
    assert ex.parts[2] == Part(
        kind="notice",
        agent="middleman",
        text="background check complete",
        duration_sec=None,
        data=None,
    )
    assert ex.state == "answered"


@pytest.mark.medium
def test_timeline_thread_add_reply_and_add_error_label_by_exchange_target(app):
    """On a timeline thread, add_reply and add_error label parts by exchange.target, never 'Timeline'."""
    thread = Thread("timeline", run_async=False)

    ctx_fl = TurnContext(prompt="fl prompt")
    ex_fl = thread.add_prompt(ctx_fl, "claude")  # target defaults to "frontline"
    assert ex_fl.target == "frontline"
    thread.mark_started(ctx_fl)
    thread.add_reply(ctx_fl, "answer", shown_on="card")
    assert ex_fl.parts[0].agent == "frontline"
    assert part_label(ex_fl.parts[0]) == "Short · Frontline · shown on card"
    assert "Timeline" not in part_label(ex_fl.parts[0])

    ctx_mm = TurnContext(prompt="mm prompt")
    ex_mm = thread.add_prompt(ctx_mm, "claude", target="middleman")
    assert ex_mm.target == "middleman"
    thread.mark_started(ctx_mm, target="middleman")
    thread.add_error(ctx_mm, "fatal error")
    assert ex_mm.parts[0].agent == "middleman"
    assert part_label(ex_mm.parts[0]) == "Error · Middle-man"
    assert "Timeline" not in part_label(ex_mm.parts[0])


@pytest.mark.medium
def test_set_partial_and_add_part_lifecycle(app):
    """`set_partial` creates and updates a partial part; `add_part(kind='reply')` replaces it."""
    thread = Thread("timeline", run_async=False)
    events: list[str] = []
    thread.exchange_updated.connect(events.append)

    ctx = TurnContext(prompt="stream test")
    ex = thread.add_prompt(ctx, "claude")
    thread.mark_started(ctx)
    events.clear()

    # 1. Create partial reply
    thread.set_partial(ctx.exchange_id, "middleman", "Partial draft")
    assert events == [ctx.exchange_id]
    assert len(ex.parts) == 1
    assert ex.parts[0] == Part(
        kind="reply",
        agent="middleman",
        form="long",
        text="Partial draft",
        partial=True,
    )

    # 2. Update partial reply
    thread.set_partial(ctx.exchange_id, "middleman", "Partial draft updated")
    assert events == [ctx.exchange_id, ctx.exchange_id]
    assert len(ex.parts) == 1
    assert ex.parts[0].text == "Partial draft updated"
    assert ex.parts[0].partial is True

    # 3. Add tool part does not replace partial reply, and is placed before it (MM4, decision 16)
    thread.add_part(ctx.exchange_id, "tool", agent="middleman", text="running query")
    assert len(events) == 3
    assert len(ex.parts) == 2
    assert ex.parts[0].kind == "tool"
    assert ex.parts[1].partial is True

    # 4. Final reply replaces the partial reply
    final_part = thread.add_part(
        ctx.exchange_id,
        "reply",
        agent="middleman",
        form="long",
        shown_on="panel",
        text="Finished answer",
    )
    assert len(events) == 4
    assert len(ex.parts) == 2
    assert ex.parts[1] == final_part  # replaced in place
    assert ex.parts[1].text == "Finished answer"
    assert ex.parts[1].partial is False
    assert ex.parts[1].shown_on == "panel"
    assert ex.parts[0].kind == "tool"

    # Unknown exchange id is ignored without error
    thread.set_partial("unknown-ex", "middleman", "foo")
    assert thread.add_part("unknown-ex", "reply", agent="middleman", text="bar") is None
    assert len(events) == 4


@pytest.mark.medium
def test_set_state_and_running_by_target_and_engine(app):
    """`set_state` updates state/status, and running exchanges per engine are keyed by target."""
    thread = Thread("timeline", run_async=False)
    events: list[str] = []
    thread.exchange_updated.connect(events.append)

    ctx_fl = TurnContext(prompt="frontline prompt")
    ctx_mm = TurnContext(prompt="middleman prompt")
    ex_fl = thread.add_prompt(ctx_fl, "claude", target="frontline")
    ex_mm = thread.add_prompt(ctx_mm, "claude", target="middleman")

    thread.mark_started(ctx_fl, target="frontline")
    thread.mark_started(ctx_mm, target="middleman")

    thread.set_status("claude", "frontline thinking", target="frontline")
    thread.set_status("claude", "middleman searching", target="middleman")

    assert ex_fl.status == "frontline thinking"
    assert ex_mm.status == "middleman searching"

    thread.set_state(ctx_fl.exchange_id, "answered", status="")
    assert ex_fl.state == "answered"
    assert ex_fl.status == ""

    thread.set_state(ctx_mm.exchange_id, "error", status="request failed")
    assert ex_mm.state == "error"
    assert ex_mm.status == "request failed"

    # Unknown exchange is safe no-op
    thread.set_state("unknown-ex", "answered")


@pytest.mark.medium
def test_conversations_timeline_caching_paging_and_live_merge(app, tmp_path):
    """`Conversations.timeline()` caches the thread; paging and live-merge work across roles."""
    history = _make_history_config(tmp_path)
    runs_root = tmp_path / "runs"
    cs = store.ConversationStore(history, runs_root=runs_root)
    cs.start()
    try:
        # 1. Frontline exchange
        ctx1 = TurnContext(prompt="prompt 1", submitted_at=1_800_000_000.0, surface="capsule")
        rec1 = TurnRecord(
            engine="claude",
            model="claude-sonnet-4-6",
            prompt=ctx1.prompt,
            outcome=OUTCOME_ANSWERED,
            reply="fl ans 1",
            display_text="fl ans 1",
            submitted_at=ctx1.submitted_at,
            completed_at=ctx1.submitted_at + 1.0,
            id=ctx1.exchange_id,
        )
        cs.record_turn(rec1, ctx1)

        # 2. Middleman exchange
        s2 = cs.begin_session("middleman", engine="claude", model="sonnet")
        ctx2 = TurnContext(prompt="prompt 2", submitted_at=1_800_000_010.0, surface="hud")
        cs.add_entry(s2, ctx2.exchange_id, "prompt", agent="user", text=ctx2.prompt, surface="hud")
        cs.add_entry(s2, ctx2.exchange_id, "reply", agent="middleman", text="mm ans 2", form="long", shown_on="panel")
        cs.end_session(s2)

        # 3. Mixed exchange: frontline prompt + short reply, middleman long reply
        ctx3 = TurnContext(prompt="prompt 3", submitted_at=1_800_000_020.0, surface="hud")
        rec3 = TurnRecord(
            engine="claude",
            model="claude-sonnet-4-6",
            prompt=ctx3.prompt,
            outcome=OUTCOME_ANSWERED,
            reply="fl ans 3",
            display_text="fl ans 3",
            submitted_at=ctx3.submitted_at,
            completed_at=ctx3.submitted_at + 1.0,
            id=ctx3.exchange_id,
        )
        cs.record_turn(rec3, ctx3)
        s3 = cs.begin_session("middleman", engine="claude", model="sonnet")
        cs.add_entry(s3, ctx3.exchange_id, "reply", agent="middleman", text="mm ans 3", form="long", shown_on="panel")
        cs.end_session(s3)

        assert cs.flush() is True

        convs = Conversations(runs_root=runs_root, page_size=2, run_async=False)
        t1 = convs.timeline()
        t2 = convs.timeline()
        assert t1 is t2
        assert t1.target == "timeline"

        # Paging: latest page of size 2 gives ex2 and ex3
        t1.load_latest()
        assert [ex.exchange_id for ex in t1.exchanges] == [ctx2.exchange_id, ctx3.exchange_id]
        assert t1.has_older is True

        # Older page gives ex1
        t1.load_older()
        assert [ex.exchange_id for ex in t1.exchanges] == [
            ctx1.exchange_id,
            ctx2.exchange_id,
            ctx3.exchange_id,
        ]
        assert t1.has_older is False

        # Live append merge works
        ctx_live = TurnContext(prompt="live prompt", surface="hud")
        ex_live = t1.add_prompt(ctx_live, "claude")
        t1.mark_started(ctx_live)
        t1.add_reply(ctx_live, "live reply", shown_on="card")
        assert t1.exchanges[-1] is ex_live
        assert len(t1.exchanges) == 4
    finally:
        cs.stop()
        ledger.close_connections(runs_root)


@pytest.mark.medium
def test_cancelling_queued_exchange_preserves_running_exchange_status(app):
    """Finding C1: Cancelling/finishing a queued exchange must not pop the running exchange's marker."""
    thread = Thread("timeline", run_async=False)

    ctx1 = TurnContext(prompt="first")
    ctx2 = TurnContext(prompt="second")
    ex1 = thread.add_prompt(ctx1, "claude", target="frontline")
    ex2 = thread.add_prompt(ctx2, "claude", target="frontline")

    thread.mark_started(ctx1, target="frontline")
    assert ex1.state == "running"
    assert ex2.state == "queued"

    # Cancel the second exchange while it is still queued
    thread.set_state(ctx2.exchange_id, "cancelled", status="aborted")
    assert ex2.state == "cancelled"

    # The running marker for frontline/claude should still belong to ex1
    thread.set_status("claude", "still running", target="frontline")
    assert ex1.status == "still running"

    # Also test add_error on another queued exchange
    ctx3 = TurnContext(prompt="third")
    ex3 = thread.add_prompt(ctx3, "claude", target="frontline")
    thread.add_error(ctx3, "failed in queue", outcome=OUTCOME_CANCELLED)
    assert ex3.state == "cancelled"

    thread.set_status("claude", "still working", target="frontline")
    assert ex1.status == "still working"

    # Completing the running exchange pops the marker
    thread.add_reply(ctx1, "finished", shown_on="card")
    assert ex1.state == "answered"
    thread.set_status("claude", "should be ignored", target="frontline")
    assert ex1.status == ""


@pytest.mark.medium
def test_add_reply_replaces_existing_partial_reply(app):
    """Finding M: add_reply must replace an existing partial reply instead of appending a duplicate."""
    thread = Thread("timeline", run_async=False)
    events: list[str] = []
    thread.exchange_updated.connect(events.append)

    ctx = TurnContext(prompt="test partial replace")
    ex = thread.add_prompt(ctx, "claude", target="frontline")
    thread.mark_started(ctx)

    # Set partial reply
    thread.set_partial(ctx.exchange_id, "frontline", "partial streaming reply")
    assert len(ex.parts) == 1
    assert ex.parts[0].kind == "reply"
    assert ex.parts[0].partial is True
    assert ex.parts[0].text == "partial streaming reply"

    # add_reply should replace the partial part
    thread.add_reply(ctx, "final complete reply", shown_on="card", note="test note", duration_sec=1.2)

    assert ex.state == "answered"
    assert len(ex.parts) == 1
    final_part = ex.parts[0]
    assert final_part.kind == "reply"
    assert final_part.agent == "frontline"
    assert final_part.partial is False
    assert final_part.text == "final complete reply"
    assert final_part.shown_on == "card"
    assert final_part.note == "test note"
    assert final_part.duration_sec == 1.2


@pytest.mark.medium
def test_set_state_running_keeps_the_first_start_unless_the_clock_is_restarted():
    """#063 MM9: a hand-off runs in an exchange the frontline started earlier and restarts the clock."""
    thread = Thread("frontline", run_async=False)
    context = TurnContext(prompt="q", exchange_id="e1")
    thread.add_prompt(context, "claude")
    thread.mark_started(context)
    ex = thread.get("e1")
    ex.started_at = 100.0
    thread.set_state("e1", "answered")
    thread.set_state("e1", "running", "Working")  # every existing caller: the first start stands
    assert (ex.state, ex.started_at) == ("running", 100.0)
    thread.set_state("e1", "answered")
    thread.set_state("e1", "running", "Writing", restart_clock=True)
    assert ex.state == "running" and ex.status == "Writing" and ex.started_at > 100.0
    ex.started_at = None
    thread.set_state("e1", "answered")
    thread.set_state("e1", "running")
    assert ex.started_at is not None
    thread.set_state("e1", "answered", restart_clock=True)  # only a running state takes a new clock
    assert ex.started_at is not None and ex.state == "answered"


# ---- #063 MM4 step 1: an exchange stored with a prompt and no answer ----------------------------------


def _prompt_only_store_exchange(exchange_id="ex-cut", *, role="middleman", agent="middleman", surface="hud",
                                 extra=()):
    prompt = store.Entry(seq=10, session_id="s1", exchange_id=exchange_id, kind="prompt", agent=agent,
                         text="Explain eigenvalues", surface=surface, ts="2026-10-03T10:00:00.000+00:00",
                         data={"engine": "claude"})
    return store.Exchange(exchange_id=exchange_id, session_id="s1", role=role, prompt=prompt, entries=list(extra))


@pytest.mark.parametrize("role,agent,surface,shown_on", [
    ("middleman", "middleman", "hud", "panel"),
    ("frontline", "frontline", "capsule", "card"),
    ("frontline", "frontline", "hud", "panel"),
])
def test_a_prompt_with_no_reply_or_error_reads_back_as_an_error_for_every_agent(role, agent, surface, shown_on):
    ex = exchange_from_store(_prompt_only_store_exchange(role=role, agent=agent, surface=surface), role)
    assert ex.state == "error"
    [part] = ex.parts
    assert (part.kind, part.agent, part.shown_on, part.text, part.partial) == (
        "error", role, shown_on, "No answer was recorded.", False)
    assert ex.prompt == "Explain eigenvalues" and ex.engine == "claude" and ex.first_seq == 10


def test_a_prompt_with_only_notices_keeps_them_and_ends_with_the_error():
    notice = store.Entry(seq=11, session_id="s1", exchange_id="ex-cut", kind="notice", agent="middleman",
                         text="Couldn't read C:/x", ts="2026-10-03T10:00:01.000+00:00")
    status = store.Entry(seq=12, session_id="s1", exchange_id="ex-cut", kind="status", agent="middleman",
                         text="Thinking", ts="2026-10-03T10:00:02.000+00:00")
    ex = exchange_from_store(_prompt_only_store_exchange(extra=[notice, status]))
    assert [(p.kind, p.text) for p in ex.parts] == [("notice", "Couldn't read C:/x"),
                                                    ("error", "No answer was recorded.")]
    assert ex.state == "error"


def test_an_exchange_with_a_reply_or_an_error_is_read_as_before():
    reply = store.Entry(seq=11, session_id="s1", exchange_id="ex-cut", kind="reply", agent="middleman",
                        text="Done.", form="long", shown_on="panel", ts="2026-10-03T10:00:05.000+00:00",
                        data={"engine": "claude", "outcome": "answered"})
    ex = exchange_from_store(_prompt_only_store_exchange(extra=[reply]))
    assert ex.state == "answered" and [(p.kind, p.text) for p in ex.parts] == [("reply", "Done.")]

    error = store.Entry(seq=11, session_id="s1", exchange_id="ex-cut", kind="error", agent="middleman",
                        text="Cancelled.", shown_on="panel", ts="2026-10-03T10:00:05.000+00:00",
                        data={"engine": "claude", "outcome": "cancelled"})
    ex = exchange_from_store(_prompt_only_store_exchange(extra=[error]))
    assert ex.state == "cancelled" and [(p.kind, p.text) for p in ex.parts] == [("error", "Cancelled.")]


@pytest.mark.medium
def test_a_load_never_replaces_an_exchange_the_thread_already_holds(app):
    """The store holds a running exchange's prompt (decision 1), so a page read can return it with
    no answer. `Thread._on_load_finished` keeps the exchange it has (only its `first_seq` is filled
    in), so the "no answer" reading never reaches a live exchange."""
    context = TurnContext(prompt="Explain eigenvalues", surface="hud")
    pages = []
    thread = Thread("timeline", reader=lambda before, limit: pages.pop(0), run_async=False)
    live = thread.add_prompt(context, "claude", target="middleman")
    thread.mark_started(context, target="middleman")
    thread.set_partial(context.exchange_id, "middleman", "So far")
    assert (live.state, live.first_seq) == ("running", None)

    pages.append([_prompt_only_store_exchange(context.exchange_id)])
    thread.load_latest()
    assert thread.get(context.exchange_id) is live and thread.exchanges == [live]
    assert live.state == "running" and [(p.kind, p.partial) for p in live.parts] == [("reply", True)]
    assert live.first_seq == 10

    # while an exchange the thread doesn't hold is read as ended
    pages.append([_prompt_only_store_exchange("ex-old")])
    thread.has_older = True
    thread.load_older()
    old = thread.get("ex-old")
    assert old is not None and old.state == "error" and thread.exchanges == [old, live]


# ---- #063 MM10: elevation proposals and decisions ------------------------------------------


def test_elevation_proposal_notice_becomes_elevation_part():
    proposal = store.Entry(
        seq=11, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="", ts="2026-10-08T10:00:01.000+00:00",
        data={
            "elevation": {
                "id": "elev-123",
                "goal": "Refactor parser",
                "notes": "Use ast module",
                "repo": "C:/Projects/repo",
                "mode": "start",
                "live_run_id": None,
                "sends": {"exchanges": 2, "screenshot": True},
            }
        },
    )
    reply = store.Entry(
        seq=12, session_id="s1", exchange_id="ex-1", kind="reply", agent="middleman",
        text="I proposed handing it over.", form="long", shown_on="panel",
        ts="2026-10-08T10:00:02.000+00:00",
        data={"engine": "claude", "outcome": "answered"},
    )
    ex = exchange_from_store(_prompt_only_store_exchange("ex-1", extra=[proposal, reply]))
    elevation_parts = [p for p in ex.parts if p.kind == "elevation"]
    assert len(elevation_parts) == 1
    part = elevation_parts[0]
    assert part.kind == "elevation"
    assert part.agent == "middleman"
    assert part.text == "Refactor parser"
    assert part.state == "expired"  # No decision notice -> expired
    assert part.result_text == ""
    assert part_label(part) == "Proposed for the orchestrator"


def test_elevation_proposal_with_approved_decision():
    proposal = store.Entry(
        seq=11, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="", ts="2026-10-08T10:00:01.000+00:00",
        data={
            "elevation": {
                "id": "elev-456",
                "goal": "Fix bug",
                "notes": "",
                "repo": "C:/repo",
                "mode": "start",
                "live_run_id": None,
                "sends": {"exchanges": 1, "screenshot": False},
            }
        },
    )
    decision = store.Entry(
        seq=12, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="", ts="2026-10-08T10:00:05.000+00:00",
        data={
            "elevation_decision": {
                "id": "elev-456",
                "decision": "approved",
                "result": {"started": True, "run_id": "run-42"},
            }
        },
    )
    reply = store.Entry(
        seq=13, session_id="s1", exchange_id="ex-1", kind="reply", agent="middleman",
        text="Done.", form="long", shown_on="panel", ts="2026-10-08T10:00:06.000+00:00",
        data={"engine": "claude", "outcome": "answered"},
    )
    ex = exchange_from_store(_prompt_only_store_exchange("ex-1", extra=[proposal, decision, reply]))
    elevation_parts = [p for p in ex.parts if p.kind == "elevation"]
    assert len(elevation_parts) == 1
    part = elevation_parts[0]
    assert part.state == "approved"
    assert part.result_text == "Handed to the orchestrator: run run-42."
    # Decision notice must NOT add a separate part
    assert not any(p.data and "elevation_decision" in p.data for p in ex.parts)
    assert len(ex.parts) == 2  # elevation + reply


def _approved_elevation_exchange(result):
    proposal = store.Entry(
        seq=11, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="", ts="2026-10-08T10:00:01.000+00:00",
        data={
            "elevation": {
                "id": "elev-789",
                "goal": "Fix bug",
                "notes": "",
                "repo": "C:/repo",
                "mode": "start",
                "live_run_id": None,
                "sends": {"exchanges": 1, "screenshot": False},
            }
        },
    )
    decision = store.Entry(
        seq=12, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="", ts="2026-10-08T10:00:05.000+00:00",
        data={"elevation_decision": {"id": "elev-789", "decision": "approved", "result": result}},
    )
    ex = exchange_from_store(_prompt_only_store_exchange("ex-1", extra=[proposal, decision]))
    return [p for p in ex.parts if p.kind == "elevation"][0]


def test_approved_decision_whose_hand_off_was_refused_reads_back_as_refused():
    part = _approved_elevation_exchange({"refused": "can't start a run in C:/tools/test: not a repository"})
    assert part.state == "refused"
    assert part.result_text == "Not handed off: can't start a run in C:/tools/test: not a repository"
    assert part.data["elevation"]["state"] == "refused"


def test_approved_decision_whose_hand_off_was_unavailable_reads_back_as_refused():
    part = _approved_elevation_exchange({"unavailable": True})
    assert part.state == "refused"
    assert part.result_text


def test_approved_decision_whose_hand_off_succeeded_stays_approved():
    part = _approved_elevation_exchange({"started": True, "run_id": "run-7"})
    assert part.state == "approved"
    assert part.result_text == "Handed to the orchestrator: run run-7."


@pytest.mark.medium
def test_thread_accepts_the_refused_elevation_state():
    thread = Thread("middleman", run_async=False)
    context = TurnContext(prompt="Help with code", surface="hud")
    ex = thread.add_prompt(context, "claude", target="middleman")
    part = thread.add_part(ex.exchange_id, "elevation", agent="middleman",
                           data={"elevation": {"id": "elev-r", "goal": "G", "repo": "C:/repo"}})
    thread.set_elevation_state(ex.exchange_id, "elev-r", "refused", result_text="Not handed off: x")
    assert part.state == "refused"
    assert part.result_text == "Not handed off: x"
    assert part.data["elevation"]["state"] == "refused"


def test_elevation_proposal_with_declined_decision():
    proposal = store.Entry(
        seq=11, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="", ts="2026-10-08T10:00:01.000+00:00",
        data={
            "elevation": {
                "id": "elev-789",
                "goal": "Optimize code",
                "notes": "",
                "repo": "C:/repo",
                "mode": "add",
                "live_run_id": "r-1",
                "sends": {},
            }
        },
    )
    decision = store.Entry(
        seq=12, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="", ts="2026-10-08T10:00:05.000+00:00",
        data={
            "elevation_decision": {
                "id": "elev-789",
                "decision": "declined",
                "result": {},
            }
        },
    )
    ex = exchange_from_store(_prompt_only_store_exchange("ex-1", extra=[proposal, decision]))
    [part, error] = ex.parts
    assert part.kind == "elevation"
    assert part.state == "declined"
    assert part.result_text == ""


def test_ordinary_notices_remain_unchanged():
    notice = store.Entry(
        seq=11, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="Ordinary notice", ts="2026-10-08T10:00:01.000+00:00",
        data={"some_key": "some_value"},
    )
    ex = exchange_from_store(_prompt_only_store_exchange("ex-1", extra=[notice]))
    assert ex.parts[0].kind == "notice"
    assert ex.parts[0].text == "Ordinary notice"


@pytest.mark.medium
def test_thread_live_elevation_updates_and_initial_pending_state():
    thread = Thread("middleman", run_async=False)
    context = TurnContext(prompt="Help with code", surface="hud")
    ex = thread.add_prompt(context, "claude", target="middleman")
    assert ex is not None

    updates = []
    thread.exchange_updated.connect(updates.append)

    # Adding an elevation part live starts in 'pending' state
    elev_part = thread.add_part(
        ex.exchange_id,
        "elevation",
        agent="middleman",
        data={
            "elevation": {
                "id": "elev-live-1",
                "goal": "Write tests",
                "repo": "C:/repo",
            }
        },
    )
    assert elev_part is not None
    assert elev_part.state == "pending"
    assert elev_part.data["elevation"]["state"] == "pending"
    assert updates == [ex.exchange_id]

    # Test each valid state transition
    states = ["approving", "approved", "declined", "expired", "pending"]
    for s in states:
        res = "Result line" if s == "approved" else ""
        thread.set_elevation_state(ex.exchange_id, "elev-live-1", s, result_text=res)
        assert elev_part.state == s
        assert elev_part.result_text == res
        assert elev_part.data["elevation"]["state"] == s
        assert elev_part.data["elevation"]["result_text"] == res

    # Invalid state is ignored
    thread.set_elevation_state(ex.exchange_id, "elev-live-1", "invalid_state")
    assert elev_part.state == "pending"

    # Non-matching elevation_id does nothing
    thread.set_elevation_state(ex.exchange_id, "different-id", "declined")
    assert elev_part.state == "pending"


# ---- #063 MM11: artifact parts in conversation ---------------------------------------------


def test_part_label_for_artifact():
    part = Part(kind="artifact", text="System Plan")
    assert part_label(part) == "Document"
    part_fig = Part(kind="artifact", text="Sin Plot", data={"artifact": {"kind": "figure"}})
    assert part_label(part_fig) == "Figure"
    part_doc = Part(kind="artifact", text="Doc", data={"artifact": {"kind": "document"}})
    assert part_label(part_doc) == "Document"



def test_artifact_notice_becomes_artifact_part_in_exchange_from_store():
    notice = store.Entry(
        seq=11, session_id="s1", exchange_id="ex-1", kind="notice", agent="middleman",
        text="Document: Implementation Notes v1", ts="2026-10-08T10:00:01.000+00:00",
        data={
            "artifact": {
                "artifact_id": "art-1",
                "title": "Implementation Notes",
                "version": 1,
                "path": "C:/fake/path.md",
            }
        },
    )
    reply = store.Entry(
        seq=12, session_id="s1", exchange_id="ex-1", kind="reply", agent="middleman",
        text="Here is your document.", form="long", shown_on="panel",
        ts="2026-10-08T10:00:02.000+00:00",
        data={"engine": "claude", "outcome": "answered"},
    )
    ex = exchange_from_store(_prompt_only_store_exchange("ex-1", extra=[notice, reply]))
    artifact_parts = [p for p in ex.parts if p.kind == "artifact"]
    assert len(artifact_parts) == 1
    part = artifact_parts[0]
    assert part.kind == "artifact"
    assert part.agent == "middleman"
    assert part.text == "Implementation Notes"
    assert part_label(part) == "Document"
    assert [p.kind for p in ex.parts] == ["artifact", "reply"]


@pytest.mark.medium
def test_thread_add_part_artifact_via_notice_placed_before_partial_reply():
    thread = Thread("middleman", run_async=False)
    context = TurnContext(prompt="Create plan", surface="hud")
    ex = thread.add_prompt(context, "claude", target="middleman")
    assert ex is not None

    thread.mark_started(context, target="middleman")
    thread.set_partial(context.exchange_id, "middleman", "Streaming...")
    assert [p.kind for p in ex.parts] == ["reply"]
    assert ex.parts[0].partial is True

    # add_part with notice kind and artifact data becomes artifact and sits above partial reply
    part = thread.add_part(
        ex.exchange_id,
        "notice",
        agent="middleman",
        data={"artifact": {"title": "System Architecture", "version": 1}},
    )
    assert part is not None
    assert part.kind == "artifact"
    assert part.text == "System Architecture"
    assert [p.kind for p in ex.parts] == ["artifact", "reply"]

    # When reply completes, it replaces partial reply in place
    thread.add_reply(context, "All done.", shown_on="panel")
    assert [p.kind for p in ex.parts] == ["artifact", "reply"]
    assert ex.parts[1].partial is False


@pytest.mark.medium
def test_thread_add_part_artifact_direct_placed_before_partial_reply():
    thread = Thread("middleman", run_async=False)
    context = TurnContext(prompt="Write notes", surface="hud")
    ex = thread.add_prompt(context, "agy", target="middleman")
    assert ex is not None

    thread.mark_started(context, target="middleman")
    thread.set_partial(context.exchange_id, "middleman", "Drafting...")

    part = thread.add_part(
        ex.exchange_id,
        "artifact",
        agent="middleman",
        text="Release Notes",
        data={"artifact": {"title": "Release Notes", "version": 1}},
    )
    assert part is not None
    assert part.kind == "artifact"
    assert part.text == "Release Notes"
    assert [p.kind for p in ex.parts] == ["artifact", "reply"]


# ---------------------------------------------------------------------------
# Pin tests for exchange_from_store (#143 P4c)
# ---------------------------------------------------------------------------

def _mk_entry(
    seq: int | None,
    kind: str,
    *,
    exchange_id: str = "ex-pin",
    agent: str | None = "frontline",
    text: str | None = "",
    form: str | None = None,
    shown_on: str | None = None,
    surface: str | None = None,
    screenshot_path: str | None = None,
    duration_sec: float | None = None,
    ts: str | None = "2026-10-01T12:00:00+00:00",
    data=None,
) -> store.Entry:
    return store.Entry(
        seq=seq,
        session_id="sess-pin",
        exchange_id=exchange_id,
        kind=kind,
        agent=agent,
        text=text,
        form=form,
        shown_on=shown_on,
        surface=surface,
        screenshot_path=screenshot_path,
        duration_sec=duration_sec,
        ts=ts,
        data=data,
    )


def test_exchange_from_store_pins_all_entry_kinds_and_outcomes():
    from src.conversation import EXCHANGE_STATES, NO_ANSWER_RECORDED_TEXT

    # Every valid outcome on reply / error overrides the default state
    for outcome in EXCHANGE_STATES:
        se = store.Exchange(
            exchange_id=f"ex-out-{outcome}",
            session_id="sess-pin",
            prompt=_mk_entry(1, "prompt", text="q", surface="hud"),
            entries=[
                _mk_entry(2, "reply", text="r", data={"outcome": outcome}),
            ],
        )
        assert exchange_from_store(se).state == outcome

    # Invalid outcome falls back: reply -> answered, error -> error
    se_bad_reply = store.Exchange(
        exchange_id="ex-bad-r",
        session_id="sess-pin",
        prompt=_mk_entry(1, "prompt", text="q", surface="capsule"),
        entries=[_mk_entry(2, "reply", text="r", data={"outcome": "bogus"})],
    )
    assert exchange_from_store(se_bad_reply).state == "answered"

    se_bad_err = store.Exchange(
        exchange_id="ex-bad-e",
        session_id="sess-pin",
        prompt=_mk_entry(1, "prompt", text="q", surface="capsule"),
        entries=[_mk_entry(2, "error", text="e", data={"outcome": 123})],
    )
    assert exchange_from_store(se_bad_err).state == "error"

    # Mixed entry kinds: status skipped (data ignored), thought/tool/plain notice kept,
    # unknown kind ignored as part while still contributing engine and seq.
    se_mixed = store.Exchange(
        exchange_id="ex-mixed",
        session_id="sess-pin",
        role="middleman",
        prompt=_mk_entry(
            5,
            "prompt",
            text="original prompt",
            surface="hud",
            screenshot_path="C:/tmp/s.png",
            data={"engine": "prompt-engine"},
        ),
        entries=[
            _mk_entry(2, "status", text="ignored", data={"engine": "status-engine"}),
            _mk_entry(3, "thought", agent=None, text=None, form="line", shown_on="hud"),
            _mk_entry(4, "tool", agent="middleman", text="Read", duration_sec=0.5),
            _mk_entry(6, "notice", agent="", text="Plain notice", data="not-a-dict"),
            _mk_entry(7, "notice", agent="middleman", text="Fallback artifact", data={"artifact": "bad"}),
            _mk_entry(8, "notice", agent="middleman", text="Valid artifact", data={"artifact": {"title": "Spec", "id": "a1"}}),
            _mk_entry(9, "mystery", agent="middleman", text="ignored", data={"engine": "entry-engine"}),
            _mk_entry(10, "reply", agent=None, text=None, form=None, shown_on=None, data=None),
            _mk_entry(11, "error", agent="middleman", text="warn", form="long", shown_on=None, data={"note": "err-note"}),
        ],
    )
    ex = exchange_from_store(se_mixed, target="frontline")
    assert ex.target == "middleman"  # role overrides target arg
    assert ex.engine == "entry-engine"  # entry engine beats prompt_entry engine; status skipped
    assert ex.has_screenshot is True
    assert ex.surface == "hud"
    assert ex.first_seq == 2
    assert ex.state == "error"
    assert [p.kind for p in ex.parts] == [
        "thought",
        "tool",
        "notice",
        "artifact",
        "artifact",
        "reply",
        "error",
    ]
    assert ex.parts[0].agent == "middleman" and ex.parts[0].text == ""
    assert ex.parts[1].duration_sec == 0.5
    assert ex.parts[2].text == "Plain notice" and ex.parts[2].data is None
    assert ex.parts[3].agent == "middleman" and ex.parts[3].text == "Fallback artifact"
    assert ex.parts[4].agent == "middleman" and ex.parts[4].text == "Spec"
    assert ex.parts[5].form == "short" and ex.parts[5].shown_on == "panel" and ex.parts[5].text is None
    assert ex.parts[6].form is None and ex.parts[6].shown_on is None and ex.parts[6].note == "err-note"

    # Prompt with only non-reply/non-error entries gets NO_ANSWER_RECORDED_TEXT
    se_cut = store.Exchange(
        exchange_id="ex-cut",
        session_id="sess-pin",
        role="middleman",
        prompt=_mk_entry(1, "prompt", text="q", surface="capsule"),
        entries=[_mk_entry(2, "thought", agent="middleman", text="thinking")],
    )
    ex_cut = exchange_from_store(se_cut)
    assert ex_cut.state == "error"
    assert [p.kind for p in ex_cut.parts] == ["thought", "error"]
    assert ex_cut.parts[1].text == NO_ANSWER_RECORDED_TEXT
    assert ex_cut.parts[1].shown_on == "panel"  # middleman always panel

    se_cut_fl = store.Exchange(
        exchange_id="ex-cut-fl",
        session_id="sess-pin",
        role="frontline",
        prompt=_mk_entry(1, "prompt", text="q", surface="capsule"),
        entries=[],
    )
    ex_cut_fl = exchange_from_store(se_cut_fl)
    assert ex_cut_fl.parts[0].shown_on == "card"


def test_exchange_from_store_pins_elevation_decisions_and_mutation():
    elev_ok_data = {"elevation": {"id": "e-ok", "goal": "Run build", "notes": "note1"}}
    elev_ref_data = {"elevation": {"id": "e-ref", "goal": "", "notes": None}}
    elev_unav_data = {"elevation": {"id": "e-unav", "goal": "Deploy"}}
    elev_nondict_res = {"elevation": {"id": "e-nd", "goal": "Check"}}
    elev_dec_data = {"elevation": {"id": "e-dec", "goal": "Skip"}}
    elev_unk_data = {"elevation": {"id": "e-unk", "goal": "Other"}}
    elev_miss_data = {"elevation": {"id": "e-miss", "goal": "No decision"}}
    elev_bad_data = {"elevation": "not-a-dict"}

    se = store.Exchange(
        exchange_id="ex-elev",
        session_id="sess-pin",
        role="middleman",
        prompt=_mk_entry(1, "prompt", text="elevate me", surface="hud"),
        entries=[
            _mk_entry(2, "notice", data={"elevation_decision": {"id": "e-ok", "decision": "declined"}}),
            _mk_entry(3, "notice", data={"engine": "dec-engine", "elevation_decision": {"id": "e-ok", "decision": "approved", "result": {"run_id": "run-7"}}}),
            # Presence of "refused" key triggers refused even if value is falsy
            _mk_entry(4, "notice", data={"elevation_decision": {"id": "e-ref", "decision": "approved", "result": {"refused": False}}}),
            _mk_entry(5, "notice", data={"elevation_decision": {"id": "e-unav", "decision": "approved", "result": {"unavailable": True}}}),
            _mk_entry(6, "notice", data={"elevation_decision": {"id": "e-nd", "decision": "approved", "result": "plain"}}),
            _mk_entry(7, "notice", data={"elevation_decision": {"id": "e-dec", "decision": "declined"}}),
            _mk_entry(8, "notice", data={"elevation_decision": {"id": "e-unk", "decision": "maybe"}}),
            _mk_entry(9, "notice", data={"elevation_decision": "bad"}),
            _mk_entry(10, "notice", data=elev_ok_data),
            _mk_entry(11, "notice", text="fallback goal", data=elev_ref_data),
            _mk_entry(12, "notice", data=elev_unav_data),
            _mk_entry(13, "notice", data=elev_nondict_res),
            _mk_entry(14, "notice", data=elev_dec_data),
            _mk_entry(15, "notice", data=elev_unk_data),
            _mk_entry(16, "notice", data=elev_miss_data),
            _mk_entry(17, "notice", text="bad elev", data=elev_bad_data),
            _mk_entry(18, "reply", agent="middleman", text="done", shown_on="panel"),
        ],
    )
    ex = exchange_from_store(se)
    assert ex.engine == "dec-engine"  # extracted from elevation_decision notice
    elev_parts = [p for p in ex.parts if p.kind == "elevation"]
    assert [(p.state, p.text, p.note) for p in elev_parts] == [
        ("approved", "Run build", "note1"),
        ("refused", "fallback goal", ""),
        ("refused", "Deploy", ""),
        ("approved", "Check", ""),
        ("declined", "Skip", ""),
        ("expired", "Other", ""),
        ("expired", "No decision", ""),
        ("expired", "bad elev", ""),
    ]
    assert elev_parts[3].result_text == ""
    assert elev_ok_data["elevation"]["state"] == "approved"
    assert elev_dec_data["elevation"]["result_text"] == ""
    assert elev_bad_data["elevation"] == "not-a-dict"


def test_exchange_from_store_pins_missing_prompt_and_tags_only_reply():
    # Missing prompt, entries empty -> zero timestamp, None first_seq, queued, no synthetic error
    se_empty = store.Exchange(exchange_id="ex-empty", session_id="sess-pin", prompt=None, entries=[])
    ex_empty = exchange_from_store(se_empty)
    assert ex_empty.prompt == ""
    assert ex_empty.surface == "capsule"
    assert ex_empty.has_screenshot is False
    assert ex_empty.submitted_at == 0.0
    assert ex_empty.first_seq is None
    assert ex_empty.state == "queued"
    assert ex_empty.parts == []

    # Missing prompt, prompt text and ts come from entries; tags-only reply with overlay_commands & note rules
    se_tags = store.Exchange(
        exchange_id="ex-tags",
        session_id="sess-pin",
        prompt=None,
        entries=[
            _mk_entry(
                None,
                "reply",
                agent="frontline",
                text="raw text",
                ts="not-a-timestamp",
                data={
                    "prompt": "recovered prompt",
                    "display_text": "",
                    "overlay_commands": [
                        {"action": "cursor", "x": 10, "y": 20, "label": "OK"},
                        {"action": "cursors", "markers": [{}, {}]},
                        {"action": "highlight", "regions": [{}]},
                        {"action": "shapes", "shapes": [{}, {}, {}]},
                        {"action": "caption", "text": "x" * 50},
                        {"action": "custom"},
                        "ignored-non-dict",
                    ],
                },
            ),
            _mk_entry(
                None,
                "reply",
                agent="frontline",
                text="keep-empty",
                ts=None,
                data={
                    "display_text": "",
                    "note": "existing note",
                    "tags": {"found_tag": True},
                },
            ),
            _mk_entry(
                None,
                "reply",
                agent="frontline",
                text="keep-text",
                ts=None,
                data={"display_text": "", "tags": {"found_tag": False}},
            ),
        ],
    )
    ex_tags = exchange_from_store(se_tags)
    assert ex_tags.prompt == "recovered prompt"
    assert ex_tags.submitted_at == 0.0
    assert ex_tags.first_seq is None
    assert ex_tags.parts[0].text == ""
    assert ex_tags.parts[0].note == (
        'point (10, 20) "OK", 2 marker(s), 1 highlight(s), 3 shape(s), '
        f'caption "{"x" * 40}", custom'
    )
    assert ex_tags.parts[1].text == ""
    assert ex_tags.parts[1].note == "existing note"
    assert ex_tags.parts[2].text == "keep-text"
    assert ex_tags.parts[0].shown_on == "card"

    # Prompt with missing engine falls back to prompt_entry.data["engine"]
    se_peng = store.Exchange(
        exchange_id="ex-peng",
        session_id="sess-pin",
        prompt=_mk_entry(1, "prompt", text="q", surface="hud", data={"engine": "from-prompt"}),
        entries=[_mk_entry(2, "reply", text="ok", data={"engine": ""})],
    )
    assert exchange_from_store(se_peng).engine == "from-prompt"


